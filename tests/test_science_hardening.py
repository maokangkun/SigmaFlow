"""渗透测试报告(2026-12-09)里本轮修复项的回归测试。

覆盖:
  C2 普通用户 cookie 不得冒充管理员调用管理写接口;
  C3 自助注册默认关闭、开放时也不泄露"用户名是否已存在";
  C4/C5 预览与目录浏览不再能读到服务账号家目录下的隐藏凭据;
  C6 /fs/mkdir 只能在允许的根目录内建目录;
  H4 服务端出站(模型供应商/展示台/MCP)默认只允许公网, 内网需部署白名单;
  L2 密码策略(长度/弱口令);
  L4 采购价与内部路由只给管理员;
  M2 500 不再回显 Python 堆栈;
  M3 登录失败锁定;
  M4 登出/改密后旧 cookie 在服务端失效。
"""

import json
import os
from pathlib import Path

import pytest
from fastapi import APIRouter, Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

from sigmaflow.server import science_admin, science_auth, science_deployment as dep
from sigmaflow.server.science import ScienceAPI, _auth_http, _current_user
from sigmaflow.server.science_auth import (
    _SESSION_COOKIE,
    _hash_password,
    _session_token,
    append_user_record,
)


def _reset_limits() -> None:
    """本进程内的计数表(登录锁定/注册限流/会话版本缓存)清空。

    同一个 pytest 进程里别的测试文件也会用 127.0.0.1 打登录接口, 不清的话
    IP 维度的计数会跨文件累积, 让这里的用例莫名其妙拿到 429。
    """
    science_auth._login_fails.clear()
    science_auth._register_hits.clear()
    science_auth._session_ver_cache.update(
        {"path": "", "sig": None, "data": {}, "at": 0.0}
    )


def _isolate(monkeypatch, root: Path) -> None:
    _reset_limits()
    monkeypatch.setenv("HOME", str(root / "home"))
    monkeypatch.setenv("SIGMAFLOW_SCIENCE_DIR", str(root / "science"))
    monkeypatch.setenv("SIGMAFLOW_HOME", str(root / "sfhome"))
    monkeypatch.setenv("SIGMAFLOW_MOD_TRUST", str(root / "trust.txt"))
    monkeypatch.setenv("SIGMAFLOW_MAGPIE_AUTO", "0")
    monkeypatch.setenv("SIGMAFLOW_ACCESS_LOG", "0")
    monkeypatch.setenv("SIGMAFLOW_MULTI_USER", "1")
    monkeypatch.setenv("SIGMAFLOW_ADMIN_USERS", "boss")
    monkeypatch.delenv("SIGMAFLOW_SELF_REGISTER", raising=False)
    sci = root / "science"
    sci.mkdir(parents=True, exist_ok=True)
    (root / "home").mkdir(parents=True, exist_ok=True)
    (sci / "mcp.json").write_text(
        json.dumps({"servers": {}, "removedBuiltins": ["medical-apis", "anysearch"]}),
        encoding="utf-8",
    )
    # 部署配置: 既有的 ~/.sigmaflow 配置与真实部署无关
    monkeypatch.setattr(dep, "_DEPLOY", dep.Deployment(""))


def _cookie(user: str) -> dict:
    if user not in science_auth._user_names():
        salt = b"\x00" * 16
        append_user_record(
            user, {"salt": salt.hex(), "hash": _hash_password("pw-" + user, salt)}
        )
    return {_SESSION_COOKIE: _session_token(user)}


def _auth_client() -> TestClient:
    """只挂 auth 子路由(轻量, 不装配整个 ScienceAPI)。"""
    api = object.__new__(ScienceAPI)
    auth_router = APIRouter(prefix="/api/auth")
    ScienceAPI._register_auth_routes(api, auth_router)
    app = FastAPI()
    guarded = APIRouter(prefix="/api", dependencies=[Depends(_auth_http)])

    @guarded.get("/probe")
    async def probe():
        return {"user": _current_user()}

    app.include_router(guarded)
    app.include_router(auth_router)
    return TestClient(app, raise_server_exceptions=False)


def _admin_client(root: Path) -> TestClient:
    """只挂旧后台路由器(/admin/api, 独立存储目录), 与线上装配一致。"""
    from sigmaflow.server import admin_storage
    from sigmaflow.server.admin import AdminAPI

    admin_storage._shared_storage = None
    api = FastAPI()
    api.include_router(AdminAPI(None, storage_dir=str(root / "admin")).router)
    return TestClient(api)


# ------------------------------------------------------------------ C3 注册


def test_self_registration_defaults_on_and_can_be_closed(monkeypatch, tmp_path):
    """注册默认开启; 只留登录的部署用 SIGMAFLOW_SELF_REGISTER=0 / 部署配置关掉。

    历史: C3 期间默认关闭 —— 当时开放注册确实是提权链入口。管理端旁路后来单独
    收口(普通会话建管理员一律 403), 注册放开后新人只是普通用户, 故默认改回开启。
    """
    _isolate(monkeypatch, tmp_path)
    monkeypatch.delenv("SIGMAFLOW_SELF_REGISTER", raising=False)
    c = _auth_client()
    r = c.post(
        "/api/auth/register", json={"username": "eve", "password": "Str0ng!pass"}
    )
    assert r.status_code == 200, r.text
    assert "eve" in science_auth._user_names()

    # 显式关闭后, 新号建不了(已存在的账号不受影响)
    monkeypatch.setenv("SIGMAFLOW_SELF_REGISTER", "0")
    r = c.post(
        "/api/auth/register", json={"username": "mallory", "password": "Str0ng!pass"}
    )
    assert r.status_code == 403, r.text
    assert "mallory" not in science_auth._user_names()


def test_register_does_not_reveal_existing_usernames(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("SIGMAFLOW_SELF_REGISTER", "1")
    c = _auth_client()
    assert (
        c.post(
            "/api/auth/register", json={"username": "alice", "password": "Str0ng!pass"}
        ).status_code
        == 200
    )
    c.cookies.clear()
    # 同名再注册: 与成功同形(不再 409), 但既不下发会话也不覆盖账号
    r = c.post(
        "/api/auth/register", json={"username": "alice", "password": "Other!pass1"}
    )
    assert r.status_code == 200, r.text
    assert r.json()["created"] is False
    assert c.cookies.get(_SESSION_COOKIE) is None
    # 原密码仍然有效, 说明没有被覆盖
    assert (
        c.post(
            "/api/auth/login", json={"username": "alice", "password": "Str0ng!pass"}
        ).status_code
        == 200
    )


def test_weak_passwords_are_rejected(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("SIGMAFLOW_SELF_REGISTER", "1")
    c = _auth_client()
    for pw in ("123456", "short1", "aaaaaaaaa", "password", "1qaz2wsx"):
        r = c.post("/api/auth/register", json={"username": "weak", "password": pw})
        assert r.status_code == 400, (pw, r.text)
    r = c.post("/api/auth/register", json={"username": "weak", "password": "x" * 200})
    assert r.status_code == 400
    assert (
        c.post(
            "/api/auth/register", json={"username": "weak", "password": "Str0ng!pass"}
        ).status_code
        == 200
    )


# ------------------------------------------------------------------ M3 锁定


def test_login_locks_after_repeated_failures(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("SIGMAFLOW_SELF_REGISTER", "1")
    c = _auth_client()
    assert (
        c.post(
            "/api/auth/register", json={"username": "bob", "password": "Str0ng!pass"}
        ).status_code
        == 200
    )
    c.cookies.clear()
    for _ in range(science_auth._LOGIN_MAX_USER):
        r = c.post(
            "/api/auth/login", json={"username": "bob", "password": "wrong!pass"}
        )
        assert r.status_code == 401
    # 锁定期间即使密码正确也拒绝
    r = c.post("/api/auth/login", json={"username": "bob", "password": "Str0ng!pass"})
    assert r.status_code == 429, r.text


def test_unknown_user_still_costs_a_password_hash(monkeypatch, tmp_path):
    """用户不存在也做一次等价 PBKDF2 —— 否则响应时间就是用户名枚举侧信道(M5)。"""
    _isolate(monkeypatch, tmp_path)
    calls = []
    real = science_auth._weak_hash_placeholder

    def counting(password):
        calls.append(password)
        return real(password)

    # 路由模块在导入时按名字绑定了这个函数, 所以要打在 science 上
    from sigmaflow.server import science as science_mod

    monkeypatch.setattr(science_mod, "_weak_hash_placeholder", counting)
    c = _auth_client()
    r = c.post("/api/auth/login", json={"username": "ghost", "password": "whatever"})
    assert r.status_code == 401
    assert calls, "不存在的用户没有走哈希运算"


# ------------------------------------------------------------------ M4 会话


def test_logout_invalidates_the_cookie_server_side(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("SIGMAFLOW_SELF_REGISTER", "1")
    c = _auth_client()
    assert (
        c.post(
            "/api/auth/register", json={"username": "carol", "password": "Str0ng!pass"}
        ).status_code
        == 200
    )
    stolen = c.cookies.get(_SESSION_COOKIE)
    assert stolen
    assert c.post("/api/auth/logout").status_code == 200
    # 拿着旧 cookie 重放: 服务端必须已经不认它
    replay = TestClient(c.app, raise_server_exceptions=False)
    r = replay.get("/api/probe", headers={"Cookie": f"{_SESSION_COOKIE}={stolen}"})
    assert r.status_code == 401
    r = replay.get("/api/auth/me", headers={"Cookie": f"{_SESSION_COOKIE}={stolen}"})
    assert r.json()["user"] is None


def test_password_change_invalidates_other_devices(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("SIGMAFLOW_SELF_REGISTER", "1")
    c = _auth_client()
    assert (
        c.post(
            "/api/auth/register", json={"username": "dave", "password": "Str0ng!pass"}
        ).status_code
        == 200
    )
    old = c.cookies.get(_SESSION_COOKIE)
    r = c.post(
        "/api/auth/change-password",
        json={"oldPassword": "Str0ng!pass", "newPassword": "Str0ng!pass2"},
    )
    assert r.status_code == 200, r.text
    # 当前浏览器拿到的是新令牌
    assert c.cookies.get(_SESSION_COOKIE) != old
    replay = TestClient(c.app, raise_server_exceptions=False)
    r = replay.get("/api/probe", headers={"Cookie": f"{_SESSION_COOKIE}={old}"})
    assert r.status_code == 401


# ------------------------------------------------------------------ C2 管理面


def test_cookie_cannot_impersonate_admin_on_write_endpoints(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    c = _admin_client(tmp_path)
    c.cookies.update(_cookie("alice"))
    r = c.post(
        "/admin/api/create-user",
        json={"email": "minted@x", "password": "Passw0rd!123", "role": "ADMIN"},
    )
    assert r.status_code == 403, r.text
    r = c.post("/admin/api/api-keys", json={"name": "k", "expiresIn": "never"})
    assert r.status_code == 403, r.text
    users = tmp_path / "admin" / "users.json"
    assert not users.exists() or json.loads(users.read_text()) == []


# ------------------------------------------------------------------ H4 出站


def _deploy_with(tmp_path: Path, monkeypatch, payload: dict) -> None:
    cfg = tmp_path / "deploy.json"
    cfg.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(dep, "_DEPLOY", dep.Deployment(str(cfg)))


def test_outbound_url_rejects_private_and_metadata_hosts(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    check = science_admin._check_outbound_url
    for bad in (
        "http://10.1.2.3:8000/v1",
        "http://192.168.1.9/v1",
        "http://169.254.169.254/latest",
        "http://metadata.google.internal/computeMetadata/v1",
        "http://[fe80::1]/",
    ):
        with pytest.raises(HTTPException) as err:
            check(bad, label="地址")
        assert err.value.status_code == 400, bad
    # 本机回环放行(内置 MCP / magpie / 本机 vLLM 都走它), 公网放行
    assert check("http://127.0.0.1:3425/v1", label="地址")
    assert check("https://api.openai.com/v1", label="地址")


def test_deployment_whitelist_opens_specific_internal_targets(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    _deploy_with(
        tmp_path,
        monkeypatch,
        {"files": {"egressAllow": ["10.20.0.0/16", "llm.corp.example"]}},
    )
    check = science_admin._check_outbound_url
    assert check("http://10.20.7.8:8000/v1", label="地址")
    assert science_admin._egress_allowed("llm.corp.example", "10.0.0.5")
    with pytest.raises(HTTPException):
        check("http://10.21.7.8:8000/v1", label="地址")


def test_guarded_session_blocks_a_public_name_that_resolves_internal(
    monkeypatch, tmp_path
):
    """DNS rebinding: 域名看着是公网, 解析到内网也必须拒。"""
    _isolate(monkeypatch, tmp_path)

    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(2, 1, 6, "", ("10.0.0.7", port or 80))]

    # 解析走 ssf_netaddr(统一解析: 各种 IP 编码写法都在那里判), 所以要 patch 它
    from sigmaflow.server import ssf_netaddr

    monkeypatch.setattr(ssf_netaddr.socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(Exception) as err:
        science_admin._guarded_get("http://innocent.example/v1", timeout=1)
    assert "出站目标" in str(err.value)


# ------------------------------------------------------------------ C4 预览


def test_home_dotfiles_are_not_previewable(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    home = str(tmp_path / "home")
    (tmp_path / "home" / ".bash_history").write_text("tailscale up --auth-key=x\n")
    from sigmaflow.server.science_fs import _fs_resolve_abs

    for target in (
        f"{home}/.bash_history",
        f"{home}/.config/secret.json",
        f"{home}/.ssh/id_rsa",
    ):
        with pytest.raises(HTTPException) as err:
            _fs_resolve_abs(target, "alice")
        assert err.value.status_code == 403, target
    # 普通文件仍然可预览
    (tmp_path / "home" / "report.md").write_text("ok\n")
    assert _fs_resolve_abs(f"{home}/report.md", "alice").endswith("report.md")


# ------------------------------------------------------------------ C6 mkdir


def test_mkdir_outside_allowed_root_is_refused(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    api = object.__new__(ScienceAPI)
    router = APIRouter(prefix="/api")
    ScienceAPI._register_fs_routes(api, router)
    app = FastAPI()
    app.include_router(router)
    c = TestClient(app, raise_server_exceptions=False)
    c.cookies.update(_cookie("alice"))
    r = c.post("/api/fs/mkdir", json={"path": "/tmp", "name": "zz_probe_dir"})
    assert r.status_code == 403, r.text
    assert not os.path.exists("/tmp/zz_probe_dir")


# ------------------------------------------------------------------ L4 定价


def test_model_meta_hides_prices_from_non_admin(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    api = object.__new__(ScienceAPI)
    router = APIRouter(prefix="/api")
    ScienceAPI._register_system_routes(api, router)
    app = FastAPI()
    app.include_router(router)
    c = TestClient(app, raise_server_exceptions=False)

    monkeypatch.setattr(
        "sigmaflow.server.science._litellm_lookup",
        lambda name: {"_litellm_key": "vertex_ai/claude", "max_input_tokens": 1000},
    )
    # 路由按 per-token 取价再换算成"每百万 token", 所以这里给 15e-6
    monkeypatch.setattr(
        "sigmaflow.server.science._model_pricing", lambda entry: (15e-6, 75e-6)
    )
    from sigmaflow.server import science_admin_api

    monkeypatch.setattr(science_admin_api, "_is_admin", lambda user: False)
    c.cookies.update(_cookie("alice"))
    body = c.get("/api/model-meta?model=claude").json()
    assert body["contextWindow"] == 1000
    assert body["priceInUsdPerM"] is None and body["priceOutUsdPerM"] is None
    assert body["litellmKey"] is None

    c.cookies.clear()
    c.cookies.update(_cookie("boss"))
    monkeypatch.setattr(science_admin_api, "_is_admin", lambda user: True)
    body = c.get("/api/model-meta?model=claude").json()
    assert body["priceInUsdPerM"] == 15.0 and body["litellmKey"] == "vertex_ai/claude"


# ------------------------------------------------------------------ H5 主机信息


def test_system_stats_redacted_for_non_admin(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    from sigmaflow.server import science as science_mod

    raw = {
        "os": "Ubuntu 24.04",
        "cpu": {"model": "Xeon", "cores": 128, "usage": 3.0},
        "memory": {"used_gb": 1.0, "total_gb": 1000.0, "percent": 1.0},
        "disk": {"used_gb": 1.0, "total_gb": 2.0, "percent": 50.0, "path": "/data"},
        "disks": [{"used_gb": 1.0, "total_gb": 2.0, "percent": 50.0, "path": "/data"}],
        "gpus": [
            {
                "name": "NVIDIA A100-SXM4-80GB",
                "usage": 1.0,
                "mem_used_gb": 1.0,
                "mem_total_gb": 80.0,
            }
        ],
        "net": {"up_bps": 0.0, "down_bps": 0.0},
    }
    from sigmaflow.server import science_admin_api

    monkeypatch.setattr(science_mod, "_current_user", lambda: "alice")
    monkeypatch.setattr(science_admin_api, "_is_admin", lambda user: False)
    out = science_mod._redact_system_stats(raw)
    assert "model" not in out["cpu"]
    assert "path" not in out["disk"] and all("path" not in d for d in out["disks"])
    assert out["gpus"] == [{"usage": 1.0, "mem_used_gb": 1.0, "mem_total_gb": 80.0}]
    # 原始数据不被改写(全局缓存共用)
    assert raw["cpu"]["model"] == "Xeon" and raw["gpus"][0]["name"].startswith("NVIDIA")

    monkeypatch.setattr(science_admin_api, "_is_admin", lambda user: True)
    assert science_mod._redact_system_stats(raw)["cpu"]["model"] == "Xeon"


# ------------------------------------------------------------------ M2 堆栈


def test_legacy_pipeline_errors_do_not_echo_tracebacks():
    from sigmaflow.server import api as api_mod

    assert "Traceback" not in api_mod._SERVER_ERROR_TEXT
    src = (Path(api_mod.__file__)).read_text(encoding="utf-8")
    assert "detail=traceback.format_exc()" not in src


# ------------------------------------------------------------------ H4 错误回显


def test_provider_test_error_does_not_echo_remote_banner():
    """连不上时的错误文案只说原因类别, 不把远端返回的首行原样带回来."""
    from sigmaflow.server.science import _provider_error_text

    banner = "BadStatusLine('SSH-2.0-OpenSSH_9.6p1 Ubuntu-3ubuntu13.5\\r\\n')"
    text = _provider_error_text(Exception(banner))
    assert "SSH" not in text and "OpenSSH" not in text
    assert _provider_error_text(
        OSError("出站目标不在允许范围内(内网/回环/元数据地址)")
    ).startswith("目标地址不允许访问")
    assert (
        _provider_error_text(Exception("[Errno 111] Connection refused"))
        == "连接被拒绝"
    )


# ------------------------------------------------------------------ C5 目录枚举


def test_dir_listing_hides_dirs_the_account_cannot_enter(monkeypatch, tmp_path):
    """多用户部署: /home 只应列出当前账号能进入的目录, 不能成账号清单(渗透测试 C5)。"""
    import os as _os
    import pwd as _pwd

    _isolate(monkeypatch, tmp_path)
    from sigmaflow.server import science_fs as fs_mod

    me = _pwd.getpwuid(_os.getuid())
    root = tmp_path / "home"
    mine = root / me.pw_name
    other = root / "someone-else"
    other.mkdir()
    mine.mkdir()
    # 别人的家目录 750 且组也不同: 当前账号进不去
    _os.chmod(other, 0o750)
    _os.chmod(mine, 0o755)

    dirs, err = fs_mod._fs_scan_dirs(
        str(root), include_hidden=False, readable_by=_os.getuid()
    )
    names = {d["name"] for d in dirs}
    assert me.pw_name in names
    if _os.stat(other).st_gid not in fs_mod._groups_of(_os.getuid()):
        assert "someone-else" not in names, names
    assert err == ""

    # 不给 uid 时保持老行为(单用户模式没有租户边界)
    dirs_all, _ = fs_mod._fs_scan_dirs(str(root), include_hidden=False)
    assert "someone-else" in {d["name"] for d in dirs_all}


# ------------------------------------------------- C4' 项目目录指向数据根


def test_project_pointing_at_data_root_cannot_read_secrets(monkeypatch, tmp_path):
    """项目目录可以由用户指定, 但不能指向服务数据根 —— 否则"项目内相对路径"
    就能读到 session_secret 与 users.json(比绝对路径那条路更隐蔽)。"""
    _isolate(monkeypatch, tmp_path)
    from sigmaflow.server import science_fs as fs_mod

    data_root = str(tmp_path / "science")
    (tmp_path / "science" / "session_secret").write_text("topsecret\n")
    project = {"id": "pr-1", "name": "p", "dir": data_root}

    scoped = fs_mod.scoped_project(project, "alice")
    assert scoped.get("dirBlocked") is True
    assert scoped.get("dir") == ""

    for fn in (
        lambda: fs_mod._fs_tree_payload(scoped, ""),
        lambda: fs_mod._fs_file_payload(scoped, "session_secret"),
    ):
        with pytest.raises(HTTPException) as err:
            fn()
        assert err.value.status_code == 403

    # 同一道判据也挡绝对路径(两条路统一)
    with pytest.raises(HTTPException) as err:
        fs_mod._fs_resolve_abs(str(tmp_path / "science" / "session_secret"), "alice")
    assert err.value.status_code == 403

    # 正常项目不受影响
    good = tmp_path / "proj"
    good.mkdir()
    (good / "notes.md").write_text("hi\n")
    ok_proj = fs_mod.scoped_project(
        {"id": "pr-2", "name": "q", "dir": str(good)}, "alice"
    )
    assert not ok_proj.get("dirBlocked")
    body = fs_mod._fs_file_payload(ok_proj, "notes.md")
    assert "hi" in body.get("content", "")


# ------------------------------------------------------------------ 服务端日志


def test_server_logs_are_admin_only(monkeypatch, tmp_path):
    """日志里有所有用户的路径与异常栈: 多用户下普通账号不该读到。"""
    _isolate(monkeypatch, tmp_path)
    log = tmp_path / "science" / "web.log"
    log.write_text("alice 的项目路径 /home/alice/secret\n", encoding="utf-8")
    monkeypatch.setenv("SIGMAFLOW_LOG_FILE", str(log))

    api = object.__new__(ScienceAPI)
    router = APIRouter(prefix="/api")
    ScienceAPI._register_system_routes(api, router)
    app = FastAPI()
    app.include_router(router)
    c = TestClient(app, raise_server_exceptions=False)
    c.cookies.update(_cookie("alice"))

    body = c.get("/api/logs?tail=10").json()
    assert body["lines"] == [] and body["hint"], body
    assert "alice" not in str(body), body


def test_own_upload_is_previewable_but_others_secrets_are_not(monkeypatch, tmp_path):
    """自己的上传暂存目录要能预览; 数据根里的密钥/账号表仍然 403。

    数据根本身通常在 ~/.sigmaflow 下, 所以"家目录点文件一律拒绝"这条规则必须给
    已放行的暂存目录留豁免 —— 否则刚上传的附件自己都打不开(实测 403)。
    """
    _isolate(monkeypatch, tmp_path)
    from sigmaflow.server import science_fs as fs_mod

    root = tmp_path / "science"
    up = root / "users" / "alice" / "uploads"
    up.mkdir(parents=True)
    mine = up / "note.txt"
    mine.write_text("hello\n", encoding="utf-8")
    (root / "session_secret").write_text("topsecret\n", encoding="utf-8")

    resolved = fs_mod._fs_resolve_abs(str(mine), "alice")
    assert resolved.endswith("note.txt")

    with pytest.raises(HTTPException) as err:
        fs_mod._fs_resolve_abs(str(root / "session_secret"), "alice")
    assert err.value.status_code == 403

    # 别人的暂存目录也不行
    other = root / "users" / "bob" / "uploads"
    other.mkdir(parents=True)
    (other / "x.txt").write_text("bob\n", encoding="utf-8")
    with pytest.raises(HTTPException) as err:
        fs_mod._fs_resolve_abs(str(other / "x.txt"), "alice")
    assert err.value.status_code == 403


def test_session_secret_never_rotated_when_unreadable(tmp_path, monkeypatch):
    """密钥存在但读不出来时**绝不生成新密钥** —— 那会当场作废所有人的会话。

    这条路径真的发生过: 宿主账号跑运维脚本读 0600 的 session_secret 得到 EACCES,
    旧实现把"读不出来"当成"没有密钥", 在锁里生成一把新的 os.replace 覆盖,
    线上一瞬间全部 Cookie 验签失败。H1 降权后服务不再以宿主账号运行, 所以
    "身份不对"是常态而不是异常, 必须硬失败。
    """
    import os
    import stat

    from sigmaflow.server import science_auth as auth

    root = tmp_path / "science"
    root.mkdir()
    secret = root / "session_secret"
    secret.write_text("x" * 64, encoding="utf-8")
    os.chmod(secret, 0o600)
    monkeypatch.setenv("SIGMAFLOW_SCIENCE_DIR", str(root))
    monkeypatch.setattr(auth, "_SECRET_PERMS_FIXED", False, raising=False)

    # 没有读权限就相当于别的账号在读(不是 root 的测试进程)
    real_open = os.open
    target = str(secret.resolve())

    def deny_open(path, flags, *a, **kw):
        if str(path).startswith(target) and not (flags & (os.O_WRONLY | os.O_RDWR)):
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(path, flags, *a, **kw)

    monkeypatch.setattr(os, "open", deny_open)
    try:
        raised = None
        try:
            auth._session_secret()
        except RuntimeError as exc:
            raised = str(exc)
        # 关键断言: 文件内容没被动过, 一个字节都没改
        assert secret.read_text(encoding="utf-8") == "x" * 64
        assert raised and "读不出来" in raised
    finally:
        monkeypatch.setattr(os, "open", real_open)

    # 读得出来时照常返回同一把密钥(没有副作用)
    monkeypatch.setattr(auth, "_SECRET_PERMS_FIXED", False, raising=False)
    assert auth._session_secret() == b"x" * 64
    assert secret.read_text(encoding="utf-8") == "x" * 64
    assert stat.S_IMODE(os.stat(secret).st_mode) == 0o600


def test_session_secret_created_once_when_missing(tmp_path, monkeypatch):
    """文件确实不存在时才生成, 且落盘 0600; 再调一次读到同一把。"""
    import os
    import stat

    from sigmaflow.server import science_auth as auth

    root = tmp_path / "science"
    root.mkdir()
    monkeypatch.setenv("SIGMAFLOW_SCIENCE_DIR", str(root))
    monkeypatch.setattr(auth, "_SECRET_PERMS_FIXED", False, raising=False)

    first = auth._session_secret()
    secret = root / "session_secret"
    assert secret.exists() and len(first) == 64
    assert stat.S_IMODE(os.stat(secret).st_mode) == 0o600
    assert auth._session_secret() == first


def _system_client() -> TestClient:
    """只挂 /api/system 一条路由(轻量, 不装配整个 ScienceAPI)。"""
    from fastapi import APIRouter, FastAPI

    from sigmaflow.server.science import ScienceAPI

    api = object.__new__(ScienceAPI)
    router = APIRouter(prefix="/api")
    ScienceAPI._register_system_routes(api, router)
    app = FastAPI()
    app.include_router(router)
    return TestClient(app, raise_server_exceptions=False)


def test_system_endpoint_hidden_when_hardware_bar_disabled(tmp_path, monkeypatch):
    """features.hardwareBar=false → /api/system 直接 404, 不再返回资源画像。

    这条是用户点出来的: 界面上的硬件条关掉之后, 接口还照常能取到宿主机信息
    (核数/内存/磁盘占用/几张 GPU)。没有消费方的部署不该继续提供这份画像 ——
    而且没人渲染它, 泄露不会被任何界面注意到。默认(true)时行为不变。
    """
    from sigmaflow.server import science_deployment as dep

    cfg = tmp_path / "dep.json"
    cfg.write_text(json.dumps({"features": {"hardwareBar": False}}), encoding="utf-8")
    monkeypatch.setenv("SIGMAFLOW_DEPLOYMENT", str(cfg))
    dep.load(str(cfg))
    try:
        r = _system_client().get("/api/system")
        assert r.status_code == 404
        assert "未启用" in r.json()["detail"]
    finally:
        dep.load(None)
        monkeypatch.delenv("SIGMAFLOW_DEPLOYMENT", raising=False)

    # 关掉开关的部署不该再暴露这些字段(确认 404 不是碰巧)
    dep.load(None)
    r = _system_client().get("/api/system")
    assert r.status_code == 200
    body = r.json()
    assert "cpu" in body and "gpus" in body


# ------------------------------------------------ 同类漏洞复核(按维度补充)


def test_read_arxiv_rejects_shell_injection():
    """read_arxiv 的 paper_id 会拼进 shell 命令 —— 必须白名单 + 走沙箱。

    这条路径此前既没过危险命令过滤, 也没走沙箱(前台 run_bash 与后台任务都走),
    一个 `;` 就能以服务进程身份执行任意命令(渗透测试 H1 的同类变体)。
    """
    from sigmaflow.agent import tools

    for bad in (
        "2101.00001; touch /tmp/pwned",
        "2101.00001 && whoami",
        "$(id)",
        "`id`",
        "2101.00001 | cat /etc/passwd",
        "2101.00001\nwhoami",
    ):
        assert tools.read_arxiv(bad).startswith("Error: invalid arXiv id"), bad


def test_mod_download_uses_egress_guard():
    """mod 安装的 zip 下载必须经统一出站守卫(H4 同类, 否则能打内网/云元数据)."""
    import inspect

    from sigmaflow.server import mods

    src = inspect.getsource(mods)
    marker = "requests.get(src, timeout=60, stream=True)"
    assert marker not in src, "mod 下载又绕过了出站守卫"
    assert "_guarded_session" in src
