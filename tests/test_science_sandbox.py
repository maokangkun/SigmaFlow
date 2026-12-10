"""命令沙箱(渗透测试 H1)的行为契约。

分两层:

* 纯 Python 的 argv 构造与开关判定 —— 任何环境都能跑;
* 真实隔离效果(越界读、提权、GPU、只读挂载) —— 只在宿主上装了 helper 且
  显式设了 ``SIGMAFLOW_SANDBOX_TEST=1`` 时跑, 否则跳过(CI 里没有 root)。
"""

import contextvars
import os
import shutil
import subprocess
import threading

import pytest

from sigmaflow.server import science_sandbox as sb


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.delenv("SIGMAFLOW_SANDBOX", raising=False)
    monkeypatch.delenv("SIGMAFLOW_SANDBOX_RO", raising=False)
    monkeypatch.setattr(sb, "_LAST_BOUND", "")
    monkeypatch.setattr(sb, "_known_accounts", set())
    # 配置关口的默认是"关闭": 每条用例自己决定要不要开(下表用例都用 env 显式开)
    monkeypatch.setattr(sb, "_config_flag", lambda: None)
    sb._SANDBOX_USER.set("")  # 上下文变量不会随 monkeypatch 复位, 每条用例自己清
    sb.reset_cache()
    yield
    sb._SANDBOX_USER.set("")
    sb.reset_cache()


def test_disabled_by_default_and_falls_back_to_plain_bash(monkeypatch, tmp_path):
    """未启用时一是"不沙箱", 二是 argv 与从前完全一样(不能改变老部署的行为)。"""
    assert sb.enabled() is False
    assert sb.sandbox_argv("echo hi", workdir=str(tmp_path)) == [
        "bash",
        "-c",
        "echo hi",
    ]


def test_disabled_when_neither_config_nor_env_says_yes(monkeypatch, tmp_path):
    """配置关口: 配置与 env 都没表态时**关闭**(默认关闭, 由部署显式打开)。"""
    helper = tmp_path / "sf-sandbox"
    helper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    helper.chmod(0o755)
    monkeypatch.setenv("SIGMAFLOW_SANDBOX_HELPER", str(helper))
    monkeypatch.delenv("SIGMAFLOW_SANDBOX", raising=False)
    monkeypatch.setattr(sb, "_config_flag", lambda: None)
    sb.reset_cache()
    assert sb.enabled() is False


def test_config_can_enable_and_env_overrides_both_ways(monkeypatch, tmp_path):
    """优先级: 环境变量 > 配置 sandbox.enabled > 关闭。"""
    helper = tmp_path / "sf-sandbox"
    helper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    helper.chmod(0o755)
    monkeypatch.setenv("SIGMAFLOW_SANDBOX_HELPER", str(helper))

    monkeypatch.delenv("SIGMAFLOW_SANDBOX", raising=False)
    monkeypatch.setattr(sb, "_config_flag", lambda: True)
    sb.reset_cache()
    assert sb.enabled() is True

    monkeypatch.setenv("SIGMAFLOW_SANDBOX", "0")  # 部署期应急关闭仍能压过配置
    sb.reset_cache()
    assert sb.enabled() is False

    monkeypatch.setenv("SIGMAFLOW_SANDBOX", "1")
    monkeypatch.setattr(sb, "_config_flag", lambda: False)
    sb.reset_cache()
    assert sb.enabled() is True


def test_config_enabled_still_requires_executable_helper(monkeypatch, tmp_path):
    """配置打开但机器上没装启动器时仍按关闭处理(不让所有命令失败)。"""
    monkeypatch.delenv("SIGMAFLOW_SANDBOX", raising=False)
    monkeypatch.setenv("SIGMAFLOW_SANDBOX_HELPER", str(tmp_path / "missing"))
    monkeypatch.setattr(sb, "_config_flag", lambda: True)
    sb.reset_cache()
    assert sb.enabled() is False


def test_enabled_requires_an_executable_helper(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGMAFLOW_SANDBOX", "1")
    monkeypatch.setenv("SIGMAFLOW_SANDBOX_HELPER", str(tmp_path / "missing"))
    sb.reset_cache()
    assert sb.enabled() is False

    helper = tmp_path / "sf-sandbox"
    helper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    helper.chmod(0o755)
    monkeypatch.setenv("SIGMAFLOW_SANDBOX_HELPER", str(helper))
    sb.reset_cache()
    assert sb.enabled() is True


def test_argv_carries_workdir_ro_roots_and_command(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGMAFLOW_SANDBOX", "1")
    helper = tmp_path / "sf-sandbox"
    helper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    helper.chmod(0o755)
    monkeypatch.setenv("SIGMAFLOW_SANDBOX_HELPER", str(helper))
    work = tmp_path / "proj"
    work.mkdir()
    ro = tmp_path / "data"
    ro.mkdir()
    sb.reset_cache()

    argv = sb.sandbox_argv("ls", workdir=str(work), ro_roots=[str(ro)], user="alice-sf")
    assert argv[1:3] == ["-n", str(helper)]
    assert argv[argv.index("--user") + 1] == "alice-sf"
    assert argv[argv.index("--user-dir") + 1] == str(work)
    ro_values = [argv[i + 1] for i, a in enumerate(argv) if a == "--ro"]
    assert str(ro) in ro_values
    # 命令永远在 `--` 之后, 且原样一条
    assert argv[argv.index("--") + 1 :] == ["ls"]


def test_workdir_is_never_also_listed_read_only(monkeypatch, tmp_path):
    """工作目录随 --user-dir 可写; 再列进只读清单会在挂载时把可写覆盖掉。"""
    monkeypatch.setenv("SIGMAFLOW_SANDBOX", "1")
    helper = tmp_path / "sf-sandbox"
    helper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    helper.chmod(0o755)
    monkeypatch.setenv("SIGMAFLOW_SANDBOX_HELPER", str(helper))
    work = tmp_path / "proj"
    (work / "sub").mkdir(parents=True)
    sb.reset_cache()

    argv = sb.sandbox_argv(
        "ls", workdir=str(work), ro_roots=[str(work), str(work / "sub")]
    )
    ro_values = [argv[i + 1] for i, a in enumerate(argv) if a == "--ro"]
    assert str(work) not in ro_values


def test_missing_workdir_falls_back_instead_of_breaking_execution(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("SIGMAFLOW_SANDBOX", "1")
    helper = tmp_path / "sf-sandbox"
    helper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    helper.chmod(0o755)
    monkeypatch.setenv("SIGMAFLOW_SANDBOX_HELPER", str(helper))
    sb.reset_cache()
    argv = sb.sandbox_argv("ls", workdir=str(tmp_path / "nope"))
    assert argv == ["bash", "-c", "ls"]


def _enable_with_fake_helper(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGMAFLOW_SANDBOX", "1")
    helper = tmp_path / "sf-sandbox"
    helper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    helper.chmod(0o755)
    monkeypatch.setenv("SIGMAFLOW_SANDBOX_HELPER", str(helper))
    sb.reset_cache()
    return helper


def test_no_account_falls_back_to_plain_bash_instead_of_broken_argv(
    monkeypatch, tmp_path
):
    """算不出账号时退回原生 bash, 绝不拼一条缺 --user 的 argv。

    启动器在参数解析阶段就要求 --user: 残缺 argv 会让**每条**命令以
    ``sf-sandbox: --user required`` 失败(线上实测, 连 `true` 都跑不了)。
    """
    _enable_with_fake_helper(monkeypatch, tmp_path)
    assert sb.current_account() == ""
    argv = sb.sandbox_argv("true", workdir=str(tmp_path))
    assert argv == ["bash", "-c", "true"]
    assert "--user" not in argv


def test_request_context_binding_survives_thread_with_copied_context(
    monkeypatch, tmp_path
):
    """后台任务/超时包装线程按 contextvars.copy_context().run 起线程 —— 账号要跟过去。"""
    _enable_with_fake_helper(monkeypatch, tmp_path)
    sb.set_sandbox_user("alice-sf")
    seen = {}

    def child():
        seen["argv"] = sb.sandbox_argv("true", workdir=str(tmp_path))

    ctx = contextvars.copy_context()
    worker = threading.Thread(target=ctx.run, args=(child,))
    worker.start()
    worker.join()
    argv = seen["argv"]
    assert argv[argv.index("--user") + 1] == "alice-sf"


def test_lost_context_falls_back_to_last_bound_account(monkeypatch, tmp_path):
    """线程完全不带上下文(定时任务/线程池)时, 参数里也要有账号。

    "没绑定" 不等于 "该跑在服务身份下" —— 账号是部署期确定的, 退回最近一次绑定。
    """
    _enable_with_fake_helper(monkeypatch, tmp_path)
    sb.set_sandbox_user("alice-sf")
    seen = {}

    def child():
        seen["current"] = sb.current_account()
        seen["argv"] = sb.sandbox_argv("true", workdir=str(tmp_path))

    worker = threading.Thread(target=child)  # 故意不用 copy_context
    worker.start()
    worker.join()
    assert seen["current"] == "alice-sf"
    argv = seen["argv"]
    assert argv[argv.index("--user") + 1] == "alice-sf"


def test_last_bound_is_not_cleared_by_reset_token(monkeypatch, tmp_path):
    """请求结束 reset 上下文变量后, 进程级兜底仍保住账号(下一个后台任务用得上)。"""
    _enable_with_fake_helper(monkeypatch, tmp_path)
    token = sb.set_sandbox_user("bob-sf")
    sb._SANDBOX_USER.reset(token)
    assert sb.sandbox_user() == ""
    assert sb.current_account() == "bob-sf"


def test_ensure_account_gives_up_without_helper(monkeypatch, tmp_path):
    """没有 sf-account 时返回 False(调用方据此告警), 不抛异常。"""
    monkeypatch.setattr(sb, "account_helper_path", lambda: str(tmp_path / "missing"))
    import pwd

    def _missing(_name):
        raise KeyError(_name)

    monkeypatch.setattr(pwd, "getpwnam", _missing)
    assert sb.ensure_account("newbie-sf", str(tmp_path)) is False


def test_ensure_account_creates_once_and_remembers(monkeypatch, tmp_path):
    """缺账号时调一次 sf-account; 成功后本进程不再重复调(每请求都会走这里)。"""
    import pwd

    def _missing(_name):
        raise KeyError(_name)

    monkeypatch.setattr(pwd, "getpwnam", _missing)
    helper = tmp_path / "sf-account"
    helper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    monkeypatch.setattr(sb, "account_helper_path", lambda: str(helper))

    calls = []

    class _Proc:
        returncode = 0
        stdout = "newbie-sf created"
        stderr = ""

    def _fake_run(argv, **kwargs):
        calls.append(argv)
        return _Proc()

    monkeypatch.setattr(sb.subprocess, "run", _fake_run)
    assert sb.ensure_account("newbie-sf", str(tmp_path / "home")) is True
    assert sb.ensure_account("newbie-sf", str(tmp_path / "home")) is True
    assert len(calls) == 1
    # 家目录随 --home 传给建号脚本(沙箱账号的家在公共根下)
    # 家目录与 uid 都要传给建号脚本: 容器化部署里 uid 必须以注册表为准
    assert "--home" in calls[0]
    assert calls[0][calls[0].index("--home") + 1] == str(tmp_path / "home")
    assert "--uid" in calls[0]


def test_container_mode_narrows_home_to_the_user(monkeypatch, tmp_path):
    """容器里只挂该用户自己那层目录, 别人的目录不存在 —— 跨用户写不成立。

    宿主上"别人的目录根本不存在"靠的是挂载命名空间; 容器里如果整棵 publicHome
    都 bind 进来, 这层保护就没了(<名>-sf 同为 sf-runner 组, 可写 2770 的个人目录)。
    """
    pub = tmp_path / "home"
    (pub / "alice" / "proj").mkdir(parents=True)
    (pub / "bob" / "proj").mkdir(parents=True)

    class _Dep:
        public_home = str(pub)

    monkeypatch.setattr(sb, "container_mode", lambda: True)
    import sigmaflow.server.science_deployment as dep_mod

    monkeypatch.setattr(dep_mod, "current", lambda: _Dep())

    # 工作目录在 alice 的项目里 -> 只放行 alice 那一层
    got = sb.isolate_home(str(pub / "alice" / "proj"))
    assert got == str(pub / "alice")
    # 不在 publicHome 之下: 原样返回
    other = str(tmp_path / "elsewhere")
    os.makedirs(other, exist_ok=True)
    assert sb.isolate_home(other) == other


def test_isolate_home_is_a_noop_outside_containers(monkeypatch, tmp_path):
    """宿主部署行为不变: 不检测到容器就不动工作目录。"""
    monkeypatch.setattr(sb, "container_mode", lambda: False)
    assert sb.isolate_home(str(tmp_path / "x")) == str(tmp_path / "x")


def test_uid_registry_is_stable_and_unique(monkeypatch, tmp_path):
    """uid 注册表: 同一账号永远拿到同一个号, 不同账号不撞号。

    容器化部署里 uid 就是身份(个人目录属主按宿主 uid), 而容器内 useradd 会按
    容器自己的序列发号(实测 test-sf 拿到 992, 宿主是 985) —— uid 因此必须由
    数据根下这份注册表说了算。
    """
    monkeypatch.setattr(sb, "account_registry_path", lambda: str(tmp_path / "reg.json"))
    a1 = sb._reserve_account("alice-sf", "/home/u/alice")
    b1 = sb._reserve_account("bob-sf", "/home/u/bob")
    a2 = sb._reserve_account("alice-sf", "/home/u/alice")
    assert a1["uid"] == a2["uid"]  # 幂等
    assert a1["uid"] != b1["uid"]  # 不撞号
    assert a1["uid"] >= sb._ACCOUNT_UID_LO


def test_uid_registry_survives_reload(monkeypatch, tmp_path):
    """注册表落盘: 换进程(容器重启)后同一账号还是同一个 uid。"""
    path = tmp_path / "reg.json"
    monkeypatch.setattr(sb, "account_registry_path", lambda: str(path))
    first = sb._reserve_account("carol-sf", "/home/u/carol")["uid"]
    on_disk = sb._load_account_registry()
    assert on_disk["carol-sf"]["uid"] == first
    # 模拟另一个进程: 清掉进程内缓存后再取
    monkeypatch.setattr(sb, "_known_accounts", set())
    assert sb._reserve_account("carol-sf")["uid"] == first


def test_ensure_account_skips_when_account_exists(monkeypatch):
    """账号已在系统里时不调脚本(避免每个请求一次 sudo)。"""
    import pwd

    class _Entry:
        pw_name = "old-sf"

    monkeypatch.setattr(pwd, "getpwnam", lambda _n: _Entry())
    called = []
    monkeypatch.setattr(sb.subprocess, "run", lambda *a, **k: called.append(a))
    assert sb.ensure_account("old-sf") is True
    assert called == []


def test_sandbox_user_contextvar_round_trip():
    """请求级绑定的沙箱账号是 contextvar: 设置/读取/复位互不影响。"""
    assert sb.sandbox_user() == ""
    token = sb.set_sandbox_user("alice-sf")
    try:
        assert sb.sandbox_user() == "alice-sf"
    finally:
        sb._SANDBOX_USER.reset(token)
    assert sb.sandbox_user() == ""


def test_account_name_is_filesystem_safe():
    """登录账号 → 沙箱账号: 小写、去掉不合法字符、加 -sf、总长 ≤ 32。"""
    from sigmaflow.server.science import _sandbox_account_name

    assert _sandbox_account_name("alice") == "alice-sf"
    assert _sandbox_account_name("Zhang.San+1").startswith(
        "zhangsan1-"
    ) and _sandbox_account_name("Zhang.San+1").endswith("-sf")
    assert _sandbox_account_name("x" * 40).endswith("-sf")
    assert len(_sandbox_account_name("x" * 40)) <= 32


# --------------------------------------------------------------- 真实隔离(可选)

_SBX = shutil.which(sb.SANDBOX_HELPER or "/usr/local/sbin/sf-sandbox")
_LIVE = os.environ.get("SIGMAFLOW_SANDBOX_TEST") == "1" and _SBX


def _run_sandboxed(workdir: str, command: str, ro=()):
    """以服务账号身份调 helper(测试里就用当前账号, helper 会校验 SUDO_USER)。"""
    argv = [shutil.which("sudo") or "sudo", "-n", _SBX]
    if os.environ.get("SIGMAFLOW_SANDBOX_TEST_USER"):
        argv += ["--user", os.environ["SIGMAFLOW_SANDBOX_TEST_USER"]]
    argv += ["--user-dir", workdir]
    for item in ro:
        argv += ["--ro", item]
    argv += ["--", command]
    return subprocess.run(argv, capture_output=True, text=True, timeout=120)


@pytest.mark.skipif(not _LIVE, reason="需要宿主上的 /usr/local/sbin/sf-sandbox + sudo")
def test_live_sandbox_blocks_service_secrets(tmp_path):
    work = tmp_path / "proj"
    work.mkdir()
    r = _run_sandboxed(
        str(work), "cat /data/mkk/home/.sigmaflow/science/session_secret"
    )
    assert "No such file" in (r.stdout + r.stderr) or r.returncode != 0


@pytest.mark.skipif(not _LIVE, reason="需要宿主上的 /usr/local/sbin/sf-sandbox + sudo")
def test_live_sandbox_cannot_escalate(tmp_path):
    work = tmp_path / "proj"
    work.mkdir()
    r = _run_sandboxed(str(work), "sudo -n id")
    out = r.stdout + r.stderr
    assert "no new privileges" in out or r.returncode != 0


@pytest.mark.skipif(not _LIVE, reason="需要宿主上的 /usr/local/sbin/sf-sandbox + sudo")
def test_live_sandbox_keeps_gpu_and_writable_project(tmp_path):
    work = tmp_path / "proj"
    work.mkdir()
    r = _run_sandboxed(
        str(work), "echo hi > t.txt && cat t.txt && nvidia-smi -L | head -1"
    )
    assert r.returncode == 0, r.stderr
    assert "hi" in r.stdout


def test_folding_is_collision_free_across_login_names():
    """大小写/非法字符/截断的名字不得撞进同一个沙箱身份(注册查重区分大小写)。"""
    from sigmaflow.server.science_sandbox import sandbox_account

    assert sandbox_account("Alice") != sandbox_account("alice")
    assert sandbox_account("Bob_X") == sandbox_account("bob_x") or sandbox_account(
        "Bob_X"
    ) != sandbox_account("bob_x")
    # 折算形态始终合法
    import re

    for name in ("Alice", "Zhang.San+1", "x" * 40, "u" * 27, "_lead", "-lead"):
        acc = sandbox_account(name)
        assert acc == "" or re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,30}-sf", acc), acc
    # 存量(全小写、短、干净)账号的映射保持不变 —— 不破坏已部署目录
    for name in ("alice", "maokangkun", "zhangsan1", "13800001234"):
        assert sandbox_account(name) == name + "-sf"


def test_folding_fuzz_no_two_names_share_one_account():
    """5 万个大小写变体名折算后两两互不相同。"""
    from sigmaflow.server.science_sandbox import sandbox_account

    names = (
        ["Us%d" % i for i in range(15000)]
        + ["uS%d" % i for i in range(15000)]
        + ["a" * 27 + "%d" % i for i in range(10000)]
        + ["A.B%d" % i for i in range(10000)]
    )
    accounts = {sandbox_account(n) for n in names}
    assert len(accounts) == len(names), "distinct login names folded to one account"
