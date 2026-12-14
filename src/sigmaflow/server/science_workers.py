"""按会话粘性的多 worker 分片(``sigmaflow serve --workers N``)。

为什么不是 ``uvicorn --workers``:
    science 的会话状态(在飞 chat、断线 journal、store 缓存)都在进程内, 项目库
    是整库 JSON 重写, 模型/项目两条库路径没有跨进程文件锁。通用多 worker 会把
    "同一个会话的后续请求"落到另一个进程 —— 那里的 store 缓存是旧的, 而且是
    另一把锁, 于是两个进程会互相覆盖 ``projects.json``(实测过串号)。

做法:
    前置代理按**会话 cookie 里的用户名**做哈希, 把同一用户的请求固定到同一个
    worker。这样进程内状态永远只在负责该用户的进程里使用, 库文件也只会被同一个
    进程写 —— 不需要给库加锁, 也没有串号风险。

拓扑::

    :PORT            science_workers.py(引导 + 前置代理)
      ├─ :PORT+1     worker 0
      ├─ :PORT+2     worker 1
      └─ ...

单实例(``--workers 1``, 默认)完全不启用本模块, 走原来的单进程路径。
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import signal
import socket
import subprocess
import sys
import time
from typing import List, Optional

WORKER_ROLE_ENV = "SIGMAFLOW_WORKER_ROLE"
WORKER_INDEX_ENV = "SIGMAFLOW_WORKER_INDEX"
_WORKER_MARK = "worker"


def worker_port_base(listen_port: int) -> int:
    """worker 的端口基址。

    不能用 ``LISTEN_PORT+1``: 线上既有拓扑里 4111/4122 是前缀代理、4120 是面板,
    ``+1`` 正好撞上, worker 绑不上就退出, 表现为整站 502(实测踩到)。
    默认用 9000 起的独立段, 可用 SIGMAFLOW_WORKER_PORT_BASE 覆盖。
    """
    raw = str(os.getenv("SIGMAFLOW_WORKER_PORT_BASE", "") or "").strip()
    # 默认按监听端口派生: 4110 -> 61100.., 4121 -> 61210..
    # 乘 10 是必需的: 早期写法 20000+port 只留 10 个号, --workers 16 时
    # 4110 的号段(24110..24125)会盖住 4121 的起点(24121), 两套部署抢同一批端口
    # —— 谁的 worker 先绑上, 另一套的代理就把流量转给"别人的 worker",
    # 数据目录混用(4 worker 时用固定段 9000 已经实测踩到过一次)。
    base = int(raw) if raw.isdigit() else 20000 + listen_port * 10
    if base == listen_port or base < 1024 or base > 64000:
        base = 20000 + listen_port * 10
    return base


def worker_count() -> int:
    raw = str(os.getenv("SIGMAFLOW_WORKERS", "") or "").strip()
    if not raw.isdigit():
        return 1
    return max(1, min(int(raw), 64))


def _data_root() -> str:
    root = os.getenv("SIGMAFLOW_SCIENCE_DIR") or os.path.join(
        os.path.expanduser("~"), ".sigmaflow", "science"
    )
    return root


def _lock_path(port: int) -> str:
    return os.path.join(_data_root(), f".serve-{port}.lock")


def _acquire_nonblocking(path: str) -> Optional[int]:
    """拿一把排他 flock; 成功返回 fd(必须一直持有), 失败返回 None。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError as err:
        os.close(fd)
        if err.errno in (errno.EACCES, errno.EAGAIN):
            return None
        return None


def _block_until_free(path: str) -> int:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _release(fd: Optional[int]) -> None:
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def _write_state(path: str, payload: dict) -> None:
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError:
        pass


def _proxy_script() -> str:
    return os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "science_shard_proxy.js"
    )


def _cmdline(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return fh.read().replace(b"\x00", b" ").decode("utf-8", "replace")
    except OSError:
        return ""


def _reap_stale(port: int, worker_ports: list) -> list:
    """回收上一轮遗留的本服务子进程(只认命令行里带本服务标识的)。

    匹配条件写得很窄: 必须含 science_shard_proxy 或 science.cmd:build_server,
    且端口属于本轮 —— 绝不误杀别人的进程。kill -9 掉引导进程时 finally 不会执行,
    孤儿 worker/代理会占住端口, 下一轮启动就 EADDRINUSE。
    """
    state_path = os.path.join(_data_root(), f".serve-{port}.state.json")
    ports = set(worker_ports) | {port}
    candidates = []
    try:
        with open(state_path, encoding="utf-8") as fh:
            payload = json.load(fh)
        for pid in payload.get("pids") or []:
            if isinstance(pid, int):
                candidates.append(pid)
    except (OSError, ValueError, AttributeError):
        pass
    killed = []
    for pid in candidates:
        if pid == os.getpid():
            continue
        cmd = _cmdline(pid)
        if not cmd:
            continue
        if "science_shard_proxy" not in cmd and "science.cmd:build_server" not in cmd:
            continue
        if not any(f"--port {p}" in cmd for p in ports):
            continue
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.kill(pid, sig)
            except OSError:
                break
            time.sleep(0.6)
            if _cmdline(pid) == "":
                break
        killed.append(f"{pid}")
    if killed:
        print(
            f"[serve] 回收上一轮遗留子进程: {', '.join(killed)}",
            file=sys.stderr,
            flush=True,
        )
    return killed


def _proc_scan():
    # /proc 全量 pid 枚举(用于孤儿识别; _cmdline 已有)。
    for _entry in os.listdir("/proc"):
        if _entry.isdigit():
            yield int(_entry)


def _port_busy(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
            return False
        except OSError:
            return True


def _health(port: int, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _wait_listening(port: int, seconds: float = 120.0) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if _health(port):
            return True
        time.sleep(0.4)
    return False


def serve_sharded(port: int, config: Optional[str], workers: int) -> int:
    """引导进程: 抢排他锁 → 起 N 个 worker + 前置代理 → 值守到退出。

    返回进程退出码; 非 leader(同机已有实例占着该端口)会阻塞等锁, 拿到后立即退出,
    由 systemd 的 Restart 把它重新拉起 —— 此时原来的 leader 已经没了。
    """
    lock_path = _lock_path(port)
    fd = _acquire_nonblocking(lock_path)
    if fd is None:
        print(
            f"[serve] {port} 已有实例在跑, 等待其退出后接管(不重复启动)",
            file=sys.stderr,
            flush=True,
        )
        fd = _block_until_free(lock_path)

    cfg = os.path.abspath(config) if config else ""
    if cfg:
        os.environ["SIGMAFLOW_DEPLOYMENT"] = cfg
    os.environ["SIGMAFLOW_WORKERS"] = str(workers)
    os.environ["SIGMAFLOW_SHARD_PORT"] = str(port)

    base = worker_port_base(port)
    worker_ports = [base + i for i in range(workers)]
    if port in worker_ports or base <= port <= base + workers - 1:
        raise RuntimeError(
            f"worker 端口段 {base}..{base + workers - 1} 与监听端口 {port} 重叠"
        )
    _reap_stale(port, worker_ports)
    # systemd 重启时旧实例的 node 分片代理释放监听端口有几秒延迟; 旧的立即失败
    # 会让单元进入 5s 一轮的崩溃循环(实测连续 7 轮), 期间网关一直 502。
    # 有界等待: 30s 内端口释放就继续, 超时才报真实占用。
    _deadline = time.monotonic() + 30.0
    while _port_busy(port):
        # 等待期间识别并清掉孤儿: kill -9 引导进程时 finally 不执行, 上一轮的
        # node 分片代理不在 state 文件里, _reap_stale 认不出 —— 它会永远占住端口,
        # 光等 30s 等不来释放。按命令行窄匹配(本服务标识+本端口号)SIGKILL,
        # 与 _reap_stale 同一鉴别标准, 只是数据源从 state 文件换成 /proc 全扫。
        for _pid in _proc_scan():
            _cmd = _cmdline(_pid)
            if not _cmd:
                continue
            if (
                "science_shard_proxy" in _cmd or "science.cmd:build_server" in _cmd
            ) and f"--port {port} " in _cmd + " ":
                try:
                    os.kill(_pid, signal.SIGKILL)
                    print(
                        f"[serve] 清掉占用端口的孤儿进程 {port}: {_pid}",
                        file=sys.stderr,
                        flush=True,
                    )
                except OSError:
                    pass
        if time.monotonic() >= _deadline:
            raise RuntimeError(f"端口 {port} 已被非本服务进程占用, 请先停掉占用者")
        time.sleep(2.0)
    if worker_ports[-1] > 65535:
        raise RuntimeError(
            f"worker 端口段越界({worker_ports[0]}..{worker_ports[-1]}), "
            f"调小 --workers 或用 SIGMAFLOW_WORKER_PORT_BASE 指定"
        )
    busy = [p for p in worker_ports if _port_busy(p)]
    if busy:
        raise RuntimeError(
            f"worker 端口 {busy} 已被占用(可能是另一套部署或残留进程): "
            f"用 SIGMAFLOW_WORKER_PORT_BASE 指定独立端口段"
        )
    procs: List[subprocess.Popen] = []
    try:
        for idx, wport in enumerate(worker_ports):
            env = dict(os.environ)
            env[WORKER_ROLE_ENV] = _WORKER_MARK
            env[WORKER_INDEX_ENV] = str(idx)
            cmd = [
                sys.executable,
                "-m",
                "uvicorn",
                "sigmaflow.cmd:build_server",
                "--factory",
                "--host",
                "127.0.0.1",
                "--port",
                str(wport),
                "--log-level",
                os.getenv("LOGGING_LEVEL", "info").lower(),
            ]
            if os.getenv("SIGMAFLOW_WORKER_ACCESS_LOG", "") == "1":
                cmd.remove("--log-level")
                cmd += ["--log-level", "info", "--access-log"]
            log_dir = _data_root()
            os.makedirs(log_dir, exist_ok=True)
            log_path = os.path.join(log_dir, f"worker-{idx}.log")
            # 0o660: 服务(属主)要写, 组(sf-runner)可读便于排查; 不能让组外读 ——
            # 日志里有请求路径与错误堆栈。用 os.open 显式给 mode: open() 走
            # 0666 & umask, 在 umask 0007 的机器上会落成 664。
            log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o660)
            log = os.fdopen(log_fd, "ab", buffering=0)
            procs.append(subprocess.Popen(cmd, env=env, stdout=log, stderr=log))
        print(
            f"[serve] 分片: listen={port} workers={worker_ports}",
            file=sys.stderr,
            flush=True,
        )
        for idx, wport in enumerate(worker_ports):
            proc = procs[idx]
            deadline = time.time() + 180
            ready = False
            while time.time() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(
                        f"worker {idx} 启动即退出(rc={proc.returncode}), 端口 {wport}"
                    )
                if _health(wport):
                    ready = True
                    break
                time.sleep(0.4)
            if not ready:
                raise RuntimeError(f"worker {idx} 未能在端口 {wport} 就绪")

        # 前置代理: 按会话 cookie 的用户名哈希选 worker
        from .science_common import _session_cookie_name

        penv = dict(os.environ)
        penv.update(
            {
                "LISTEN_HOST": "127.0.0.1",
                "LISTEN_PORT": str(port),
                "UPSTREAM_HOST": "127.0.0.1",
                "UPSTREAM_PORTS": ",".join(str(p) for p in worker_ports),
                "COOKIE_NAME": _session_cookie_name(),
                "PRESERVE_HOST": "1",
            }
        )
        proxy = subprocess.Popen(
            ["node", _proxy_script()], env=penv, stdout=sys.stdout, stderr=sys.stderr
        )
        procs.append(proxy)
        _write_state(
            os.path.join(_data_root(), f".serve-{port}.state.json"),
            {
                "port": port,
                "workers": workers,
                "workerPorts": worker_ports,
                "pids": [p.pid for p in procs],
                "startedAt": int(time.time() * 1000),
            },
        )
        if not _wait_listening(port, 60):
            raise RuntimeError(f"前置代理未能在端口 {port} 就绪")

        stopping = {"now": False}

        def _on_signal(signum, _frame):
            stopping["now"] = True

        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)

        rc = 0
        while not stopping["now"]:
            time.sleep(1.0)
            dead = [p for p in procs if p.poll() is not None]
            if dead:
                # 非 0 退出: 否则 systemd 视作"成功结束", 不会重启, 站点就一直 502
                rc = dead[0].returncode if dead[0].returncode not in (None, 0) else 1
                print(
                    f"[serve] 子进程退出({dead[0].pid}, rc={dead[0].returncode}), "
                    f"整体收尾并触发重启",
                    file=sys.stderr,
                    flush=True,
                )
                break
        return rc
    finally:
        for p in reversed(procs):
            if p.poll() is None:
                try:
                    p.terminate()
                except OSError:
                    pass
        deadline = time.time() + 20
        for p in reversed(procs):
            remaining = max(0.5, deadline - time.time())
            try:
                p.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                try:
                    p.kill()
                except OSError:
                    pass
        _release(fd)


def is_worker_process() -> bool:
    return os.getenv(WORKER_ROLE_ENV, "") == _WORKER_MARK
