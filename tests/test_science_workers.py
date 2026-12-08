"""分片/运行时/认证工具的行为契约。

对应"1000 并发"压测暴露的三类问题: 端口规划(会撞既有拓扑)、默认线程池上限、
密码哈希出事件循环; 以及多 worker 共用 users.json 的跨进程锁。
"""

import os
import threading

from sigmaflow.server import science_runtime as rt
from sigmaflow.server import science_workers as sw
from sigmaflow.server.science_auth import _hash_password, _verify_password


# ---------------------------------------------------------------- 端口规划

def test_worker_port_base_derived_from_listen_port(monkeypatch):
    monkeypatch.delenv("SIGMAFLOW_WORKER_PORT_BASE", raising=False)
    # 4110/4121 是线上两套部署的真实端口: 端口段必须由监听端口派生,
    # 否则两套部署会抢同一批 worker 端口(实测把 pathoseer 的流量转给了 sigmaflow)
    a, b = sw.worker_port_base(4110), sw.worker_port_base(4121)
    assert a != b
    assert a != 4110 and b != 4121
    assert not (a <= 4110 <= a + 63) and not (b <= 4121 <= b + 63)


def test_worker_port_ranges_never_overlap(monkeypatch):
    """两套部署的号段在 --workers 16/32 时也不能重叠。

    早期写法 20000+port 只留 10 个号: 16 个 worker 时 4110 的号段
    (24110..24125)会盖住 4121 的起点(24121), 代理就把请求转给
    "另一套部署的 worker", 共享目录与进程内状态全部串号。
    """
    monkeypatch.delenv("SIGMAFLOW_WORKER_PORT_BASE", raising=False)
    for workers in (4, 16, 32):
        a = sw.worker_port_base(4110)
        b = sw.worker_port_base(4121)
        ra = set(range(a, a + workers))
        rb = set(range(b, b + workers))
        assert not (ra & rb), f"workers={workers} 号段重叠"
        assert 4110 not in ra and 4121 not in rb
        assert max(ra | rb) <= 65535


def test_worker_port_base_env_override_and_guard(monkeypatch):
    monkeypatch.setenv("SIGMAFLOW_WORKER_PORT_BASE", "31000")
    assert sw.worker_port_base(4110) == 31000
    # 覆盖值等于监听端口时不采用(否则 worker 与代理抢同一端口)
    monkeypatch.setenv("SIGMAFLOW_WORKER_PORT_BASE", "4110")
    assert sw.worker_port_base(4110) != 4110


def test_worker_count_bounds(monkeypatch):
    monkeypatch.delenv("SIGMAFLOW_WORKERS", raising=False)
    assert sw.worker_count() == 1          # 默认单进程
    monkeypatch.setenv("SIGMAFLOW_WORKERS", "4")
    assert sw.worker_count() == 4
    monkeypatch.setenv("SIGMAFLOW_WORKERS", "999")
    assert sw.worker_count() == 64          # 上限
    monkeypatch.setenv("SIGMAFLOW_WORKERS", "0")
    assert sw.worker_count() == 1           # 下限
    monkeypatch.setenv("SIGMAFLOW_WORKERS", "abc")
    assert sw.worker_count() == 1


# ---------------------------------------------------------------- 线程池上限

def test_executor_workers_default_and_override(monkeypatch):
    monkeypatch.delenv("SIGMAFLOW_EXECUTOR_WORKERS", raising=False)
    default = rt.executor_workers()
    assert 32 <= default <= 200
    monkeypatch.setenv("SIGMAFLOW_EXECUTOR_WORKERS", "0")
    assert rt.executor_workers() == 0       # 0 = 保持解释器默认
    monkeypatch.setenv("SIGMAFLOW_EXECUTOR_WORKERS", "77")
    assert rt.executor_workers() == 77


# ---------------------------------------------------------------- 密码校验

def test_verify_password_roundtrip():
    salt = b"0123456789abcdef"
    stored = _hash_password("secret-1", salt)
    assert _verify_password("secret-1", salt.hex(), stored) is True
    assert _verify_password("secret-2", salt.hex(), stored) is False
    assert _verify_password("secret-1", "not-hex", stored) is False
    assert _verify_password("secret-1", salt.hex(), "") is False   # 无密码账号


# ---------------------------------------------------------------- 跨进程锁

def test_registry_guard_serialises_threads(monkeypatch, tmp_path):
    """守卫必须串行化: 两个线程不能同时在临界区(否则读改写会互相吞)。"""
    from sigmaflow.server import science_auth as auth

    monkeypatch.setattr(auth, "_users_registry_path", lambda: str(tmp_path / "users.json"))
    order = []
    barrier = threading.Barrier(2, timeout=5)

    def worker(tag):
        barrier.wait()
        with auth._users_registry_guard():
            order.append((tag, "in"))
            threading.Event().wait(0.05)
            order.append((tag, "out"))

    threads = [threading.Thread(target=worker, args=(t,)) for t in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # 两个临界区不能交错: 一定是 in,out,in,out
    assert [x[1] for x in order] == ["in", "out", "in", "out"]
    assert os.path.exists(str(tmp_path / "users.json.lock"))
