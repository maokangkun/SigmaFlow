"""工作机器(工作位置)注册表: 会话命令在哪台机器上执行。

设计(与产品对齐 —— Claude Science 的 compute targets):
* 部署级注册表 ``<science_dir>/machines.json``: 管理员登记 SSH 机器
  (name/host/port/user/identityFile/remoteWorkdir)。"此计算机"(local)恒在,
  恒为默认, 不可删除。
* 登录用户**只能选择**, 不能注册 —— 注册任意 host 等于开放内网横向移动,
  所以增删/探测全部走管理员门(/me 的同一套白名单)。
* 自动导入: 默认读取 SIGMAFLOW_SSH_CONFIG(缺省服务账号 ~/.ssh/config)
  里的 SSH 机器, 实时解析、只读、不落库; 与注册表同名时以注册表为准。
  IdentityFile 的 ~/ 按配置文件属主 home 展开, 可读性由部署方用 ACL 保证。
* 选择按**沙箱账号**持久化在 ``<science_dir>/machine-selection.json``,
  agent 的 bash 工具跑在后台线程里没有请求上下文, 按账号读文件最稳。
* 执行集成: 选中 SSH 机器时, ``machine_argv`` 把命令包成 ssh 调用,
  **替换**本地沙箱 argv(远端没有 sf-sandbox, 也不该把服务端隔离假设带过去);
  BatchMode(仅密钥) + ConnectTimeout + StrictHostKeyChecking=accept-new
  (管理员登记的主机做 TOFU, 不做交互式确认)。
* 功能开关: ``features.machineSelector``(部署配置), 默认开。
  关闭时: 路由不存在(404), 前端不渲染按钮, 选择被忽略(一律 local)。

安全边界(重要):
* ssh 以**服务账号**发起, 私钥也是服务账号的 —— 目标机的 authorized_keys
  由管理员维护。命令内容本身仍是用户自己的(agent bash), 这里只决定"在哪跑"。
* 探测/增删全部过管理员门; 列表对登录用户开放(只含展示字段)。
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional

from .science_admin import _atomic_write_json
from .science_common import _science_data_root

_LOG = logging.getLogger("sigmaflow.machines")

_LOCAL_ID = "local"
_LOCAL_NAME = "此计算机"

_LOCK = threading.Lock()


def feature_enabled() -> bool:
    """部署开关 features.machineSelector; 默认开。"""
    try:
        from .science_deployment import current as _deploy

        return _deploy().feature("machineSelector", True)
    except Exception:  # noqa: BLE001 —— 部署模块不可用时按关处理(不出现入口)
        return False


def _machines_path() -> str:
    return os.path.join(_science_data_root(), "machines.json")


def _selection_path() -> str:
    return os.path.join(_science_data_root(), "machine-selection.json")


def _load_registry() -> List[Dict[str, Any]]:
    try:
        with open(_machines_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return []
    if isinstance(data, dict):
        data = data.get("machines")
    out = []
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            host = str(item.get("host") or "").strip()
            if not host:
                continue
            out.append(
                {
                    "id": str(item.get("id") or "").strip(),
                    "name": str(item.get("name") or "").strip()[:60] or host,
                    "host": host[:255],
                    "port": int(item.get("port") or 22),
                    "user": str(item.get("user") or "").strip()[:64],
                    "identityFile": str(item.get("identityFile") or "").strip()[:300],
                    "remoteWorkdir": str(item.get("remoteWorkdir") or "").strip()[:300],
                }
            )
    return [m for m in out if m["id"]]


def _save_registry(machines: List[Dict[str, Any]]) -> None:
    path = _machines_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    _atomic_write_json(
        path,
        {"machines": machines, "updatedAt": int(time.time() * 1000)},
    )
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _ssh_config_path() -> str:
    return os.environ.get("SIGMAFLOW_SSH_CONFIG", "").strip() or os.path.expanduser(
        "~/.ssh/config"
    )


def _ssh_config_machines() -> List[Dict[str, Any]]:
    # 解析 ssh config(每次实时读, 不缓存): 每个 Host 块变成一台只读机器。
    # 只收具体 Host(带 * ? ! 的模式行跳过); HostName 缺省用 Host 名。
    # ~/ 按 config 属主 home 展开(config 约定位于 <home>/.ssh/)。
    # 文件不可读/不存在时返回空列表, 不报错。
    import hashlib

    path = _ssh_config_path()
    if not path:
        return []
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return []
    home = os.path.dirname(os.path.dirname(os.path.abspath(path)))
    out = []
    cur = None

    def _flush():
        nonlocal cur
        if cur and cur.get("name"):
            if cur.get("_hn"):
                cur["host"] = cur["_hn"]
            cur.pop("_hn", None)
            out.append(cur)
        cur = None

    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, _, val = line.partition("=")
        if "=" not in line or key.strip().lower() not in {
            "host",
            "hostname",
            "user",
            "port",
            "identityfile",
        }:
            parts = line.split(None, 1)
            if len(parts) != 2:
                continue
            key, val = parts
        key = key.strip().lower()
        val = val.strip().strip('"')
        if key == "host":
            _flush()
            names = [t for t in val.split() if not any(c in t for c in "*?!")]
            if names:
                cur = {
                    "id": "cfg-" + hashlib.sha1(names[0].encode()).hexdigest()[:10],
                    "name": names[0],
                    "host": names[0],
                    "port": 22,
                    "user": "",
                    "identityFile": "",
                    "remoteWorkdir": "",
                    "source": "ssh-config",
                }
            continue
        if cur is None:
            continue
        if key == "hostname":
            if cur.get("_hn") is None:
                cur["_hn"] = val
        elif key == "user":
            if not cur["user"]:
                cur["user"] = val[:64]
        elif key == "port":
            if cur["port"] == 22:
                try:
                    cur["port"] = int(val)
                except ValueError:
                    pass
        elif key == "identityfile":
            if not cur["identityFile"]:
                ident = val
                if ident.startswith("~/"):
                    ident = home + ident[1:]
                # 服务账号读不到配置属主的私钥(ssh 也拒读 ACL/共享组化的私钥),
                # 所以约定: 部署方把允许服务用的私钥**拷贝**到服务 HOME 的同相对
                # 路径下; 镜像存在就用镜像, 否则保留原路径(连接时由 ssh 报错)。
                svc = os.path.expanduser("~")
                if svc != home and ident.startswith(home + "/"):
                    mirror = svc + ident[len(home) :]
                    if os.path.isfile(mirror):
                        ident = mirror
                cur["identityFile"] = ident[:300]
    _flush()
    return out


def _all_machines() -> List[Dict[str, Any]]:
    # 注册表 + ssh config 导入。
    # - id 以 cfg- 开头的注册表条目是**导入覆盖**(如远程工作目录): 与相同 id 的
    #   导入条目合并, 覆盖字段优先, 其余字段取导入值。
    # - 其余注册表条目(管理员手工登记)按名字替换同名导入条目。
    reg = _load_registry()
    imports = _ssh_config_machines()
    overrides = [m for m in reg if str(m.get("id") or "").startswith("cfg-")]
    standalone = [m for m in reg if not str(m.get("id") or "").startswith("cfg-")]
    merged = []
    used_names = set()
    for m in imports:
        ov = next((o for o in overrides if o.get("id") == m["id"]), None)
        if ov:
            merged.append({**m, **{k: v for k, v in ov.items() if v not in ("", None)}})
            used_names.add(m["name"])
    for m in standalone:
        merged.append(m)
        used_names.add(m["name"])
    merged.extend(m for m in imports if m["name"] not in used_names)
    return merged


def list_machines() -> List[Dict[str, Any]]:
    """给前端的列表: local 恒在最前, SSH 机器随后(展示字段)。"""
    out = [
        {"id": _LOCAL_ID, "name": _LOCAL_NAME, "kind": "local", "host": "", "user": ""}
    ]
    for m in _all_machines():
        out.append(
            {
                "id": m["id"],
                "name": m["name"],
                "kind": "ssh",
                "host": m["host"],
                "port": m["port"],
                "user": m["user"],
                "remoteWorkdir": str(m.get("remoteWorkdir") or ""),
            }
        )
    return out


def get_machine(machine_id: str) -> Optional[Dict[str, Any]]:
    mid = str(machine_id or "").strip()
    if not mid or mid == _LOCAL_ID:
        return None  # local 不是 registry 条目
    for m in _all_machines():
        if m["id"] == mid:
            return m
    return None


def add_machine(payload: dict) -> Dict[str, Any]:
    import secrets
    import re

    host = str(payload.get("host") or "").strip()
    name = str(payload.get("name") or "").strip()[:60]
    user = str(payload.get("user") or "").strip()[:64]
    if not re.fullmatch(r"[A-Za-z0-9.\-_]+", host):
        raise ValueError("host 格式非法(只允许字母数字.-_)")
    if not user or not re.fullmatch(r"[A-Za-z0-9._\-]+", user):
        raise ValueError("user 格式非法")
    port = payload.get("port") or 22
    try:
        port = int(port)
    except Exception:
        port = 22
    if not (1 <= port <= 65535):
        port = 22
    machine = {
        "id": "m-" + secrets.token_hex(6),
        "name": name or host,
        "host": host,
        "port": port,
        "user": user,
        "identityFile": str(payload.get("identityFile") or "").strip()[:300],
        "remoteWorkdir": str(payload.get("remoteWorkdir") or "").strip()[:300],
    }
    with _LOCK:
        machines = _load_registry()
        machines.append(machine)
        _save_registry(machines)
    return machine


def delete_machine(machine_id: str) -> bool:
    with _LOCK:
        machines = _load_registry()
        rest = [m for m in machines if m["id"] != machine_id]
        if len(rest) == len(machines):
            return False
        _save_registry(rest)
    # 删除的机器若正被选中, 一律回落 local
    _clear_selection(machine_id)
    return True


def update_machine(machine_id: str, remote_workdir: str) -> Dict[str, Any]:
    # 管理员更新机器配置(v1 仅远程工作目录)。
    # m-* 条目直接改注册表; cfg-* 条目是导入覆盖 —— 写 machines.json 的覆盖条目,
    # 导入本体不动; 清空(空串)即删除覆盖。
    mid = str(machine_id or "").strip()
    wd = str(remote_workdir or "").strip()[:300]
    if wd and not wd.startswith("~") and not wd.startswith("/"):
        raise ValueError("远程工作目录必须是绝对路径或以 ~ 开头")
    with _LOCK:
        machines = _load_registry()
        if mid.startswith("cfg-"):
            machines = [m for m in machines if m.get("id") != mid]
            if wd:
                machines.append({"id": mid, "remoteWorkdir": wd})
            _save_registry(machines)
        else:
            entry = next((m for m in machines if m.get("id") == mid), None)
            if entry is None:
                raise ValueError("机器不存在或已删除")
            entry["remoteWorkdir"] = wd
            _save_registry(machines)
    return next((m for m in _all_machines() if m["id"] == mid), {})


def probe_machine(machine_id: str) -> dict:
    """SSH 连通性探测: BatchMode, 8s 超时; 返回 {ok, latencyMs, error}。"""
    m = get_machine(machine_id)
    if not m:
        return {"ok": False, "error": "机器不存在或已删除"}
    argv = _ssh_base_argv(m) + ["printf", "__sf_ok_%s__", "$HOSTNAME"]
    started = time.time()
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=15)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "连接超时(15s)"}
    latency = int((time.time() - started) * 1000)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        return {
            "ok": False,
            "latencyMs": latency,
            "error": err[-1][:200] if err else f"ssh 退出码 {proc.returncode}",
        }
    if "__sf_ok_" not in (proc.stdout or ""):
        return {"ok": False, "latencyMs": latency, "error": "连接成功但校验未回显"}
    return {"ok": True, "latencyMs": latency, "host": proc.stdout.strip()}


def _ssh_base_argv(machine: dict) -> List[str]:
    argv = ["ssh"]
    argv += ["-o", "BatchMode=yes"]
    argv += ["-o", "ConnectTimeout=8"]
    argv += ["-o", "StrictHostKeyChecking=accept-new"]
    port = int(machine.get("port") or 22)
    if port != 22:
        argv += ["-p", str(port)]
    ident = str(machine.get("identityFile") or "").strip()
    if ident:
        argv += ["-i", ident]
    target = machine["host"]
    if machine.get("user"):
        target = f"{machine['user']}@{machine['host']}"
    argv += [target]
    return argv


# ---------------------------------------------------------------- 选择状态
#: 按沙箱账号持久化: {account: {"machineId": "...", "updatedAt": ...}}
_SEL_LOCK = threading.Lock()


def _read_selections() -> Dict[str, Any]:
    try:
        with open(_selection_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def get_selection(account: str) -> str:
    data = _read_selections()
    entry = data.get(str(account or ""))
    if not isinstance(entry, dict):
        return _LOCAL_ID
    mid = str(entry.get("machineId") or "").strip()
    if not mid or mid == _LOCAL_ID:
        return _LOCAL_ID
    return mid if get_machine(mid) else _LOCAL_ID


def set_selection(account: str, machine_id: str) -> str:
    account = str(account or "").strip()
    mid = str(machine_id or "").strip() or _LOCAL_ID
    if mid != _LOCAL_ID and not get_machine(mid):
        raise ValueError("机器不存在或已删除")
    with _LOCK:
        data = _read_selections()
        if mid == _LOCAL_ID:
            data.pop(account, None)
        else:
            data[account] = {"machineId": mid, "updatedAt": int(time.time() * 1000)}
        path = _selection_path()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        _atomic_write_json(path, data)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return mid


def _clear_selection(machine_id: str) -> None:
    with _LOCK:
        data = _read_selections()
        changed = False
        for account, entry in list(data.items()):
            if isinstance(entry, dict) and entry.get("machineId") == machine_id:
                data.pop(account, None)
                changed = True
        if changed:
            _atomic_write_json(_selection_path(), data)


# ---------------------------------------------------------------- 执行包装
def selected_machine(account: str) -> Optional[Dict[str, Any]]:
    """该账号当前选中的 SSH 机器; local(默认)返回 None。

    功能关闭时恒 None(一律本机)。"""
    if not feature_enabled():
        return None
    try:
        mid = get_selection(account)
        return get_machine(mid) if mid != _LOCAL_ID else None
    except Exception:  # noqa: BLE001 —— 选择状态损坏不该打断执行
        return None


def machine_argv(machine: dict, command: str, workdir: str) -> List[str]:
    """把一条命令送到远端跑: ``ssh … "cd <workdir> && <command>"``。

    返回**完整替换**后的 argv —— 远端机器没有本地沙箱启动器, 也**不该**
    带上本地沙箱的隔离假设(远端由远端自己管)。workdir 映射: 机器条目配了
    remoteWorkdir 时用它, 否则原样使用本地路径(共享存储/同布局的场景)。
    """
    remote_dir = str(machine.get("remoteWorkdir") or "").strip() or workdir
    inner = f"cd {shlex.quote(remote_dir or '.')} 2>/dev/null || cd ~\n" + command
    return _ssh_base_argv(machine) + ["bash", "-c", inner]


def wrap_argv(argv: List[str], command: str, workdir: str, account: str) -> List[str]:
    """执行入口统一走这里: 选中 SSH 机器时替换成 ssh argv, 否则原样返回。"""
    machine = selected_machine(account)
    if machine:
        return machine_argv(machine, command, workdir)
    return argv
