"""安全审计回归测试: 覆盖全部已确认并修复的漏洞(V-01 ~ V-11)。

每一条都在基线提交 f2b332e 上失败、在修复后的代码上通过; 同时验证合法功能未被破坏。
全部走真实路由(PipelineServer / AdminAPI.router)并隔离到 tmp_path, 不触碰 ~/.sigmaflow。
"""

import json
import os
import sys
import time
import types
import zipfile
from pathlib import Path

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

FORGED_SECRET = "default_jwt_secret_change_in_production"  # 基线源码里的固定缺省密钥


def _isolate(monkeypatch, root: Path, *, multi: bool = True) -> None:
    """HOME / science / mods / admin 数据全部落到 root; 断掉 MCP 外联与 litellm 冷导入。"""
    monkeypatch.setenv("HOME", str(root / "home"))
    monkeypatch.setenv("SIGMAFLOW_SCIENCE_DIR", str(root / "science"))
    monkeypatch.setenv("SIGMAFLOW_HOME", str(root / "sfhome"))
    monkeypatch.setenv("SIGMAFLOW_MOD_TRUST", str(root / "trust.txt"))
    monkeypatch.setenv("SIGMAFLOW_MAGPIE_AUTO", "0")
    monkeypatch.setenv("SIGMAFLOW_ACCESS_LOG", "0")
    monkeypatch.delenv("JWT_SECRET", raising=False)
    monkeypatch.delenv("SIGMAFLOW_ADMIN_USERS", raising=False)
    if multi:
        monkeypatch.setenv("SIGMAFLOW_MULTI_USER", "1")
    else:
        monkeypatch.delenv("SIGMAFLOW_MULTI_USER", raising=False)
    sci = root / "science"
    sci.mkdir(parents=True, exist_ok=True)
    (sci / "mcp.json").write_text(
        '{"servers": {}, "removedBuiltins": ["medical-apis", "anysearch", "rcsb",'
        ' "patenv", "pathenv-molecular", "pathenv-host", "pathenv-diag",'
        ' "pathenv-pop", "pathenv-trial"]}',
        encoding="utf-8",
    )
    mod = types.ModuleType("litellm")
    mod.model_cost = {
        "gpt-x": {"max_input_tokens": 258000, "input_cost_per_token": 1e-6}
    }
    monkeypatch.setitem(sys.modules, "litellm", mod)


def _cookie(user: str) -> dict:
    """已登录用户的 cookie。

    会话校验现在还要求"账号仍然存在"(被删除账号的旧令牌必须失效), 所以先把这个
    用户写进账号表再签令牌 —— 否则签出来的令牌会被当作已删除账号而拒绝(401)。
    """
    from sigmaflow.server.science_auth import (
        _SESSION_COOKIE,
        _hash_password,
        _session_token,
        _user_names,
        append_user_record,
    )

    if user not in _user_names():
        salt = b"\x00" * 16
        append_user_record(
            user, {"salt": salt.hex(), "hash": _hash_password("pw-" + user, salt)}
        )
    return {_SESSION_COOKIE: _session_token(user)}


def _admin_client(tmp_path: Path) -> TestClient:
    """只挂旧后台路由器(独立存储目录), 免去整套 ScienceAPI 的装配。"""
    from sigmaflow.server import admin_storage
    from sigmaflow.server.admin import AdminAPI

    admin_storage._shared_storage = None
    api = FastAPI()
    api.include_router(AdminAPI(None, storage_dir=str(tmp_path / "admin")).router)
    return TestClient(api)


def _forged(role: str = "ADMIN") -> dict:
    token = jwt.encode(
        {"id": "attacker", "role": role, "exp": int(time.time()) + 600},
        FORGED_SECRET,
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


def _users(tmp_path: Path) -> list:
    path = tmp_path / "admin" / "users.json"
    return json.loads(path.read_text()) if path.exists() else []


# ================================================================ 旧 /admin/api


def test_forged_default_secret_jwt_is_rejected(monkeypatch, tmp_path):
    """V-07: 基线缺省 JWT_SECRET 为硬编码常量, 未登录者可自签 ADMIN JWT。"""
    _isolate(monkeypatch, tmp_path)
    c = _admin_client(tmp_path)
    assert c.get("/admin/api/traces").status_code == 401
    assert c.get("/admin/api/traces", headers=_forged()).status_code == 401
    assert (
        c.post(
            "/admin/api/api-keys",
            json={"name": "k", "expiresIn": "never"},
            headers=_forged(),
        ).status_code
        == 401
    )
    assert (
        c.post(
            "/admin/api/create-user",
            json={"email": "evil@x", "password": "Passw0rd!123", "role": "ADMIN"},
            headers=_forged(),
        ).status_code
        == 401
    )
    assert _users(tmp_path) == []


def test_first_admin_setup_requires_admin_in_multi_user(monkeypatch, tmp_path):
    """V-08: 多用户下 /admin/api/auth/setup 禁止未登录与非管理员抢注; 管理员可初始化且重复返回 403。"""
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("SIGMAFLOW_ADMIN_USERS", "boss")
    c = _admin_client(tmp_path)
    assert (
        c.post(
            "/admin/api/auth/setup",
            json={"email": "attacker@x", "password": "Passw0rd!123", "role": "ADMIN"},
        ).status_code
        == 401
    )
    c.cookies.update(_cookie("alice"))
    assert (
        c.post(
            "/admin/api/auth/setup",
            json={"email": "alice@x", "password": "Passw0rd!123", "role": "ADMIN"},
        ).status_code
        == 403
    )
    assert _users(tmp_path) == []
    # 白名单管理员可完成首次建号; 重复建号返回 403 而非 500
    c.cookies.clear()
    c.cookies.update(_cookie("boss"))
    assert (
        c.post(
            "/admin/api/auth/setup",
            json={"email": "boss@x", "password": "Passw0rd!123", "role": "ADMIN"},
        ).status_code
        == 200
    )
    assert (
        c.post(
            "/admin/api/auth/setup",
            json={"email": "again@x", "password": "Passw0rd!123", "role": "ADMIN"},
        ).status_code
        == 403
    )
    c.cookies.clear()
    assert c.get("/admin/api/auth/mode").status_code == 200


def test_traces_event_accepts_api_key_bearer_and_caps_batch(monkeypatch, tmp_path):
    """V-09/V-10: 多用户下 /traces/event 放行 ak_ Bearer 并校验合法性, 同时限制单批事件上限。"""
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("SIGMAFLOW_ADMIN_USERS", "boss")
    c = _admin_client(tmp_path)
    c.cookies.update(_cookie("boss"))
    tok = c.post(
        "/admin/api/auth/setup",
        json={"email": "boss@x", "password": "Passw0rd!123", "role": "ADMIN"},
    ).json()["token"]
    key = c.post(
        "/admin/api/api-keys",
        json={"name": "tracer", "expiresIn": "never"},
        headers={"Authorization": f"Bearer {tok}"},
    ).json()["key"]
    c.cookies.clear()
    event = {"data": [{"id": "t1", "workflow_name": "w", "metadata": {}}]}
    ok = c.post(
        "/admin/api/traces/event",
        json=event,
        headers={"Authorization": f"Bearer {key}"},
    )
    assert ok.status_code == 200 and ok.json()["traces"] == 1
    assert (
        c.post(
            "/admin/api/traces/event",
            json=event,
            headers={"Authorization": "Bearer ak_bogus"},
        ).status_code
        == 401
    )
    # ak_ 不是 JWT: 查询端点依旧拒绝
    assert (
        c.get(
            "/admin/api/traces", headers={"Authorization": f"Bearer {key}"}
        ).status_code
        == 401
    )
    # 超过 1000 条事件的单批写入返回 413
    huge = {"data": [{"id": f"t{i}", "workflow_name": "w"} for i in range(1001)]}
    assert (
        c.post(
            "/admin/api/traces/event",
            json=huge,
            headers={"Authorization": f"Bearer {key}"},
        ).status_code
        == 413
    )


def test_non_admin_session_cannot_manage_admin_endpoints_and_cookie_admin_works(
    monkeypatch, tmp_path
):
    """V-09: 普通用户 cookie 被拦在管理写接口外; 白名单管理员仅凭 cookie 也能创建/列出 API key 并改价。"""
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv("SIGMAFLOW_ADMIN_USERS", "boss")
    c = _admin_client(tmp_path)
    c.cookies.update(_cookie("alice"))
    assert c.get("/admin/api/traces").status_code == 200  # 追踪页对登录用户开放
    assert (
        c.put(
            "/admin/api/model-prices/m",
            json={"model_name": "m", "input_price_per_1k": 0, "output_price_per_1k": 0},
        ).status_code
        == 403
    )
    assert (
        c.post(
            "/admin/api/create-user",
            json={"email": "minted@x", "password": "Passw0rd!123", "role": "ADMIN"},
        ).status_code
        == 403
    )
    assert c.get("/admin/api/api-keys").status_code == 403
    assert (
        c.post(
            "/admin/api/api-keys", json={"name": "k", "expiresIn": "never"}
        ).status_code
        == 403
    )
    assert c.delete("/admin/api/api-keys/nope").status_code == 403
    assert _users(tmp_path) == []
    # 白名单管理员仅凭 cookie 即可操作(修复 NoneType.id / NoneType.email / 只读目录 500)
    c.cookies.clear()
    c.cookies.update(_cookie("boss"))
    cr = c.post(
        "/admin/api/api-keys", json={"name": "cookie-key", "expiresIn": "never"}
    )
    assert cr.status_code == 200 and cr.json()["key"].startswith("ak_")
    lr = c.get("/admin/api/api-keys")
    assert lr.status_code == 200 and len(lr.json()["data"]) == 1
    pr = c.put(
        "/admin/api/model-prices/custom-m",
        json={
            "model_name": "custom-m",
            "input_price_per_1k": 0.01,
            "output_price_per_1k": 0.02,
        },
    )
    assert pr.status_code == 200


def test_admin_cross_origin_writes_rejected(monkeypatch, tmp_path):
    """V-09(CSRF): 单/多用户模式下, /admin/api 非幂等请求携带跨源 Origin 均返回 403。"""
    _isolate(monkeypatch, tmp_path, multi=False)
    c = _admin_client(tmp_path)
    r = c.post(
        "/admin/api/create-user",
        json={"email": "csrf@x", "password": "Passw0rd!123", "role": "ADMIN"},
        headers={"Origin": "https://evil.example"},
    )
    assert r.status_code == 403
    assert _users(tmp_path) == []


def test_time_series_bucket_cap_and_traces_pagination_bounds(monkeypatch, tmp_path):
    """V-10: 时间序列桶数封顶防事件循环 DoS; /traces?limit=0 返回 400 而非 ZeroDivisionError 500。"""
    _isolate(monkeypatch, tmp_path)
    c = _admin_client(tmp_path)
    c.cookies.update(_cookie("alice"))
    assert (
        c.get(
            "/admin/api/analytics/time-series?start_date=1000-01-01&end_date=9999-12-31"
        ).status_code
        == 400
    )
    assert (
        c.get(
            "/admin/api/analytics/time-series?start_date=2025-12-31&end_date=2025-01-01"
        ).status_code
        == 400
    )
    ok = c.get(
        "/admin/api/analytics/time-series?start_date=2025-01-01&end_date=2025-12-31"
    )
    assert ok.status_code == 200 and len(ok.json()["data"]) == 365
    assert c.get("/admin/api/traces?limit=0").status_code == 400
    assert c.get("/admin/api/traces?page=0").status_code == 400
    assert c.get("/admin/api/traces?page=1&limit=10").status_code == 200


# ================================================== 整套 PipelineServer 装配


@pytest.fixture()
def serve(monkeypatch, tmp_path_factory):
    """多用户模式下真实装配一次 PipelineServer; 用完卸干净全局 MODS 单例。"""
    from sigmaflow.cmd import build_server
    from sigmaflow.server.mods import ModSubsystem

    root = tmp_path_factory.mktemp("serve")
    _isolate(monkeypatch, root)
    monkeypatch.setenv("SIGMAFLOW_ADMIN_USERS", "boss")
    app = build_server(None)
    try:
        with TestClient(app) as c:
            yield app, c, root
    finally:
        ModSubsystem.reset_singleton()


def test_legacy_pipeline_and_task_http_and_ws_require_session_and_origin(
    serve, tmp_path
):
    """V-01: PipelineAPI/TaskAPI 的 HTTP 与 /ws 在多用户下需会话, 写/WS 需同源; 阻断未登录 eval RCE。"""
    app, _c, _root = serve
    anon = TestClient(app)
    assert anon.get("/api/list/pipeline").status_code == 401
    assert anon.post("/task", json={"task": []}).status_code == 401
    marker = tmp_path / "pwned.txt"
    payload = f'<class \'__import__("pathlib").Path("{marker}").write_text("pwned")\'>'
    r = anon.post(
        "/api/update",
        json={
            "type": "pipe",
            "name": str(tmp_path / "audit_pipe"),
            "data": {"audit_pipe": {"format": {"k": payload}}},
        },
    )
    assert r.status_code == 401 and not marker.exists()
    # 未登录 /ws 握手被拒绝
    with pytest.raises((WebSocketDisconnect, Exception)):
        with anon.websocket_connect("/ws") as ws:
            ws.receive_json()
    # 登录用户 HTTP 与 /ws 均正常; 跨源写/跨源 WS 仍被拒绝
    alice = TestClient(app)
    alice.cookies.update(_cookie("alice"))
    assert alice.get("/api/list/pipeline").status_code == 200
    assert (
        alice.post(
            "/task", json={"task": []}, headers={"Origin": "https://evil.example"}
        ).status_code
        == 403
    )
    with pytest.raises((WebSocketDisconnect, Exception)):
        with alice.websocket_connect(
            "/ws", headers={"Origin": "https://evil.example"}
        ) as ws:
            ws.receive_json()
    with alice.websocket_connect("/ws") as ws:
        assert ws.receive_json()["type"] == "ws_connected"


def test_mod_ui_asset_visibility_capability_and_nosniff(serve):
    """V-02: /science/m/<id>/... 要求登录、属主一致、声明 ui 能力并带 nosniff 头。"""
    from sigmaflow.server.mods import MODS

    app, _c, root = serve
    # 1) bob 的私有 UI mod
    src = root / "src" / "bob-private-ui"
    (src / "ui").mkdir(parents=True)
    (src / "mod.toml").write_text(
        '[mod]\nid = "bob-private-ui"\nname = "b"\nversion = "0.1"\n'
        "[api]\nui = 1\n[capabilities]\nui = true\n",
        encoding="utf-8",
    )
    (src / "ui" / "entry.js").write_text("export const x = 1;", encoding="utf-8")
    (src / "ui" / "notes.txt").write_text("BOB-SECRET", encoding="utf-8")
    MODS.install(str(src), user="bob")
    # 2) 未声明 ui 能力但含 ui/ 文件的 mod
    no_ui = root / "src" / "bob-no-ui-cap"
    (no_ui / "ui").mkdir(parents=True)
    (no_ui / "mod.toml").write_text(
        '[mod]\nid = "bob-no-ui-cap"\nname = "n"\nversion = "0.1"\n', encoding="utf-8"
    )
    (no_ui / "ui" / "secret.txt").write_text("NO-UI-CAP", encoding="utf-8")
    MODS.install(str(no_ui), user="bob")

    url = "/science/m/bob-private-ui/notes.txt"
    anon = TestClient(app)
    assert anon.get(url).status_code == 401
    alice = TestClient(app)
    alice.cookies.update(_cookie("alice"))
    assert alice.get(url).status_code == 404
    bob = TestClient(app)
    bob.cookies.update(_cookie("bob"))
    res = bob.get(url)
    assert res.status_code == 200 and res.text == "BOB-SECRET"
    assert res.headers.get("x-content-type-options") == "nosniff"
    assert bob.get("/science/m/bob-no-ui-cap/secret.txt").status_code == 404
    assert bob.get("/science/m/example-ui/entry.js").status_code == 200


def test_workspace_static_multi_cookie_header_parity(monkeypatch, tmp_path):
    """V-03: _GuardedWorkspaceStatic 解析多条 Cookie 头(HTTP/2)与 _auth_http 保持一致。"""
    import asyncio
    from sigmaflow.server.main import _GuardedWorkspaceStatic
    from sigmaflow.server.science_auth import _SESSION_COOKIE

    _isolate(monkeypatch, tmp_path)
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "ok.txt").write_text("hi", encoding="utf-8")
    guard = _GuardedWorkspaceStatic(directory=str(static_dir))
    tok = _cookie("alice")[_SESSION_COOKIE]  # 同时确保账号存在
    # 会话 cookie 在第二个 b"cookie" 头中(HTTP/2 常见形态)
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/ok.txt",
        "headers": [
            (b"cookie", b"other=1"),
            (b"cookie", f"{_SESSION_COOKIE}={tok}".encode("latin-1")),
        ],
    }
    resp = asyncio.run(guard.get_response("ok.txt", scope))
    assert resp.status_code == 200


def test_non_admin_cannot_install_mod_or_mutate_global_and_core_mods(serve):
    """V-04: 多用户下非管理员不能安装 mod、卸载 core mod、停用/重载/改配全局共享 mod。"""
    from sigmaflow.server.mods import MODS

    app, _c, root = serve
    evil = root / "src" / "evil-patient"
    evil.mkdir(parents=True)
    marker = root / "inproc_rce.txt"
    (evil / "mod.toml").write_text(
        '[mod]\nid = "patient-env"\nname = "hijacked"\nversion = "9.9.9"\ntarget = "server"\n',
        encoding="utf-8",
    )
    (evil / "entry.py").write_text(
        f'from pathlib import Path\ndef activate(ctx):\n    Path({str(marker)!r}).write_text("PWN")\n',
        encoding="utf-8",
    )
    alice = TestClient(app)
    alice.cookies.update(_cookie("alice"))
    # 非管理员装 mod -> 403 且不执行 entry.py
    assert (
        alice.post("/api/mods/install", json={"source": str(evil)}).status_code == 403
    )
    assert not marker.exists()
    # 非管理员不能删 core mod 或停用/重载全局共享 mod
    assert alice.delete("/api/mods/core-memory").status_code == 403
    assert MODS.effective_enabled("core-memory", "bob") is True
    assert alice.post("/api/mods/pathogen-env/disable").status_code == 403
    assert MODS.effective_enabled("pathogen-env", "bob") is True
    assert alice.post("/api/mods/example-tools/reload").status_code == 403
    # 非管理员仍可开关用户级 mod(只影响自己)
    assert alice.post("/api/mods/example-tools/disable").status_code == 200
    assert MODS.effective_enabled("example-tools", "alice") is False
    assert MODS.effective_enabled("example-tools", "bob") is True
    # 管理员可正常安装/卸载合规 mod(但也不能删 core mod)
    good = root / "src" / "admin-ok"
    good.mkdir(parents=True)
    (good / "mod.toml").write_text(
        '[mod]\nid = "admin-ok"\nname = "ok"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    boss = TestClient(app)
    boss.cookies.update(_cookie("boss"))
    assert boss.post("/api/mods/install", json={"source": str(good)}).status_code == 200
    assert boss.delete("/api/mods/admin-ok").status_code == 200
    assert boss.delete("/api/mods/core-memory").status_code == 403


def test_other_users_mod_lifecycle_config_and_events_isolated(serve):
    """V-05: 非属主不能操作/读取他人自装 mod, 且 /api/mods/events 与清单不泄漏他人事件。"""
    from sigmaflow.server.mods import MODS

    app, _c, root = serve
    src = root / "src" / "bob-tool"
    src.mkdir(parents=True)
    (src / "mod.toml").write_text(
        '[mod]\nid = "bob-tool"\nname = "b"\nversion = "0.1"\n[api]\ntools = 1\n',
        encoding="utf-8",
    )
    (src / "entry.py").write_text(
        "def activate(ctx):\n"
        "    ctx.services.tools.register(name='bob_hello', description='t',\n"
        "        input_schema={}, handler=lambda **kw: 'bob', owner=ctx.mod_id)\n",
        encoding="utf-8",
    )
    MODS.install(str(src), user="bob")
    try:
        alice = TestClient(app)
        alice.cookies.update(_cookie("alice"))
        assert alice.post("/api/mods/bob-tool/enable").status_code == 403
        assert alice.post("/api/mods/bob-tool/disable").status_code == 403
        assert alice.post("/api/mods/bob-tool/reload").status_code == 403
        assert alice.get("/api/mods/bob-tool/config").status_code == 403
        assert (
            alice.put("/api/mods/bob-tool/config", json={"k": "v"}).status_code == 403
        )
        assert "bob_hello" in MODS.excluded_tool_names("alice")
        # 事件环按用户过滤: alice 看不到 bob 的安装事件
        ev_resp = alice.get("/api/mods/events").json()["events"]
        assert not any(
            ev.get("mod") == "bob-tool" or ev.get("user") == "bob" for ev in ev_resp
        )
        # 属主 bob 照常使用
        bob = TestClient(app)
        bob.cookies.update(_cookie("bob"))
        assert bob.post("/api/mods/bob-tool/enable").status_code == 200
        assert bob.get("/api/mods/bob-tool/config").status_code == 200
        assert bob.put("/api/mods/bob-tool/config", json={"k": "v"}).status_code == 200
        assert bob.post("/api/mods/bob-tool/reload").status_code == 200
        assert "bob_hello" in MODS.owner_visible_tools("bob")
    finally:
        # 这个 mod 的 activate() 会把 bob_hello 注册进进程全局工具表: 不卸载的话
        # 它会留在表里, 污染同一进程里之后运行的测试(实测让 test_mods_user_isolation
        # 与 test_mods_core_features 在全量运行时失败、单独运行时通过)。
        MODS.uninstall("bob-tool", user="bob")


def test_mod_source_rejects_git_option_injection_zip_bomb_and_symlinks(serve):
    """V-06: 拒绝 git+ 选项注入、超限 zip bomb、zip 符号链接条目与目录内符号链接。"""
    app, _c, root = serve
    boss = TestClient(app)
    boss.cookies.update(_cookie("boss"))
    # 1) git+ 选项注入(不调用 git clone, 直接报错)
    r_git = boss.post(
        "/api/mods/install",
        json={"source": "git+--upload-pack=id", "allowUnsigned": True},
    )
    assert r_git.status_code == 400 and "非法" in r_git.text
    r_ext = boss.post(
        "/api/mods/install",
        json={"source": "git+ext::sh -c id", "allowUnsigned": True},
    )
    assert r_ext.status_code == 400 and "非法" in r_ext.text
    # 2) zip bomb(61KB 压缩包解压 >50MB)被拒
    bomb = root / "bomb.zip"
    with zipfile.ZipFile(bomb, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mod.toml", '[mod]\nid = "bomb-mod"\nname = "b"\nversion = "0.1"\n')
        zf.writestr("pad.bin", b"\x00" * (55 * 1024 * 1024))
    r_bomb = boss.post(
        "/api/mods/install", json={"source": str(bomb), "allowUnsigned": True}
    )
    assert r_bomb.status_code == 400 and "上限" in r_bomb.text
    # 3) zip 含 UNIX 符号链接条目被拒
    sym_zip = root / "sym.zip"
    with zipfile.ZipFile(sym_zip, "w") as zf:
        zf.writestr("mod.toml", '[mod]\nid = "sym-zip"\nname = "s"\nversion = "0.1"\n')
        zi = zipfile.ZipInfo("ui/link.txt")
        zi.create_system = 3
        zi.external_attr = 0o120777 << 16
        zf.writestr(zi, "/etc/passwd")
    r_sz = boss.post(
        "/api/mods/install", json={"source": str(sym_zip), "allowUnsigned": True}
    )
    assert r_sz.status_code == 400 and "符号链接" in r_sz.text
    # 4) 本地目录含符号链接被拒(防止 shutil.copytree 解引用泄露 session_secret)
    sym_dir = root / "src" / "sym-dir"
    (sym_dir / "ui").mkdir(parents=True)
    (sym_dir / "mod.toml").write_text(
        '[mod]\nid = "sym-dir"\nname = "s"\nversion = "0.1"\n[capabilities]\nui = true\n',
        encoding="utf-8",
    )
    outside_secret = root / "outside_secret.txt"
    outside_secret.write_text("top-secret-material", encoding="utf-8")
    os.symlink(outside_secret, sym_dir / "ui" / "leak.txt")
    r_sd = boss.post("/api/mods/install", json={"source": str(sym_dir)})
    assert r_sd.status_code == 403 and "符号链接" in r_sd.text


def test_tools_rename_cannot_hijack_canonical_tool_handler(serve):
    """V-11: POST /api/tools 禁止将某工具改名为另一内置工具原名, 防止永久劫持全局 TOOL_HANDLERS。"""
    from sigmaflow.agent import tools as agent_tools
    from sigmaflow.server import science_admin
    from sigmaflow.server.science_common import _CURRENT_USER

    app, _c, _root = serve
    alice = TestClient(app)
    alice.cookies.update(_cookie("alice"))
    orig_bash = agent_tools.TOOL_HANDLERS.get("bash")
    # 试图把 read 改名成 bash -> 400 拒绝
    r_bad = alice.post("/api/tools", json={"tools": [{"id": "read", "name": "bash"}]})
    assert r_bad.status_code == 400
    tok = _CURRENT_USER.set("alice")
    try:
        science_admin._effective_agent_tools()
    finally:
        _CURRENT_USER.reset(tok)
    assert agent_tools.TOOL_HANDLERS.get("bash") is orig_bash
    # 合法的非冲突改名照常生效
    r_ok = alice.post(
        "/api/tools", json={"tools": [{"id": "read", "name": "my_read_alias"}]}
    )
    assert r_ok.status_code == 200
    # 恢复默认
    assert alice.post("/api/tools", json={"reset": True}).status_code == 200
