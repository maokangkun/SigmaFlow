"""会话令牌与第三方登录 state 的安全契约。

对应安全审计确认的几个问题(每条测试在修复前失败):
  * 管理员删除账号后, 旧会话 cookie 在到期前仍能通过全部鉴权面;
  * 畸形 cookie(非 ASCII 签名段)让鉴权抛 TypeError → 500;
  * 会话签名密钥 / 账号表落盘 0644, 同机其他系统用户可读;
  * SSO / 微信的一次性 state 未绑定发起浏览器, 可把受害者登进攻击者账号(登录 CSRF)。
"""

import json
import os
import stat
import urllib.parse

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient

from sigmaflow.server import science as science_mod
from sigmaflow.server.science import ScienceAPI, _auth_http, _current_user
from sigmaflow.server.science_admin_api import (
    build_admin_open_router,
    build_admin_router,
)
from sigmaflow.server.science_auth import _user_data_dir
from test_science_sso import FakeSSO, _STATE_PARAM


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGMAFLOW_MULTI_USER", "1")
    monkeypatch.setenv("SIGMAFLOW_SCIENCE_DIR", str(tmp_path))
    monkeypatch.setenv("SIGMAFLOW_ADMIN_USERS", "owner")
    # 自助注册默认关闭(安全审计 C3); 本文件用注册来造账号, 显式打开
    monkeypatch.setenv("SIGMAFLOW_SELF_REGISTER", "1")
    monkeypatch.delenv("SIGMAFLOW_SSO_CONFIG", raising=False)
    api = object.__new__(ScienceAPI)
    auth_router = APIRouter(prefix="/api/auth")
    ScienceAPI._register_auth_routes(api, auth_router)
    app = FastAPI()
    # 与生产装配一致: /api 整体挂 router 级依赖 _auth_http
    guarded = APIRouter(prefix="/api", dependencies=[Depends(_auth_http)])

    @guarded.get("/probe")
    async def probe():
        return {"user": _current_user()}

    app.include_router(guarded)
    app.include_router(auth_router)
    app.include_router(build_admin_open_router())
    app.include_router(build_admin_router())
    return app, tmp_path


def _client(app, **kw):
    return TestClient(app, raise_server_exceptions=False, **kw)


def _sso_on(tmp_path, monkeypatch):
    (tmp_path / "sso.json").write_text(
        json.dumps(
            {
                "address": FakeSSO.address,
                "client_id": FakeSSO.client_id,
                "client_secret": FakeSSO.client_secret,
            }
        ),
        encoding="utf-8",
    )
    from sigmaflow.server import science_sso

    fake = FakeSSO()
    monkeypatch.setattr(science_sso.urllib.request, "urlopen", fake)
    science_sso._STATES.clear()
    return fake


def _start_sso(client):
    r = client.get("/api/auth/sso/start")
    assert r.status_code == 200, r.text
    redirect = urllib.parse.parse_qs(urllib.parse.urlparse(r.json()["url"]).query)[
        "redirect"
    ][0]
    return urllib.parse.parse_qs(urllib.parse.urlparse(redirect).query)[_STATE_PARAM][0]


# --------------------------------------------------------------- 会话生命周期


def test_deleted_account_session_is_rejected_everywhere(env):
    """删除账号后, 其已签发的会话不再通过任何鉴权面, 也不会重建其数据目录."""
    app, tmp = env
    owner, carol = _client(app), _client(app)
    assert (
        owner.post(
            "/api/auth/register", json={"username": "owner", "password": "ownerpw1"}
        ).status_code
        == 200
    )
    assert (
        carol.post(
            "/api/auth/register", json={"username": "carol", "password": "carolpw12"}
        ).status_code
        == 200
    )
    assert carol.get("/api/probe").json() == {"user": "carol"}

    r = owner.delete("/api/admin/users/carol")
    assert r.status_code == 200 and r.json() == {"ok": True, "purged": False}
    assert (
        carol.post(
            "/api/auth/login", json={"username": "carol", "password": "carolpw12"}
        ).status_code
        == 401
    )

    # 旧 cookie: 账号已不存在 → 与未登录同样对待
    assert carol.get("/api/auth/me").json()["user"] is None
    r = carol.get("/api/probe")
    assert r.status_code == 401, r.text
    assert carol.get("/api/admin/me").status_code == 401

    # 管理员 purge 后, 被删用户的请求不能把数据目录建回来
    import shutil

    shutil.rmtree(_user_data_dir("carol"), ignore_errors=True)
    assert carol.get("/api/probe").status_code == 401
    assert not os.path.isdir(_user_data_dir("carol"))


def test_deleted_then_recreated_account_keeps_fresh_sessions_valid(env):
    """存在性检查按名字: 删除后同名重建, 新签发的会话照常有效(合法路径不受影响)."""
    app, tmp = env
    owner, user = _client(app), _client(app)
    assert (
        owner.post(
            "/api/auth/register", json={"username": "owner", "password": "ownerpw1"}
        ).status_code
        == 200
    )
    assert (
        user.post(
            "/api/auth/register", json={"username": "dave", "password": "davepw123"}
        ).status_code
        == 200
    )
    assert owner.delete("/api/admin/users/dave").status_code == 200
    assert user.get("/api/probe").status_code == 401
    assert (
        user.post(
            "/api/auth/register", json={"username": "dave", "password": "davepw456"}
        ).status_code
        == 200
    )
    assert user.get("/api/probe").json() == {"user": "dave"}
    assert user.get("/api/auth/me").json()["user"]["name"] == "dave"


def test_non_ascii_cookie_signature_is_unauthenticated_not_500(env):
    app, _ = env
    c = _client(app)
    raw = "sigmaflow_session=alice.999.\xe9"
    r = c.get("/api/probe", headers=[(b"cookie", raw.encode("latin-1"))])
    assert r.status_code == 401, r.text
    r = c.get("/api/auth/me", headers=[(b"cookie", raw.encode("latin-1"))])
    assert r.status_code == 200 and r.json()["user"] is None


def test_session_secret_and_registry_files_are_owner_only(monkeypatch, tmp_path):
    """签名密钥等同于服务账号的全部权限(可给任意账号签会话), 账号表含密码哈希:
    两者都不能让同机其他系统用户可读(数据根目录默认 0755)."""
    old_umask = os.umask(0o022)
    try:
        monkeypatch.setenv("SIGMAFLOW_MULTI_USER", "1")
        monkeypatch.setenv("SIGMAFLOW_SCIENCE_DIR", str(tmp_path / "science"))
        from sigmaflow.server import science_auth as auth

        auth._session_secret()
        auth.append_user_record("alice", {"salt": "00", "hash": "ee"})
        for name in ("session_secret", "users.json.log"):
            assert (
                stat.S_IMODE(
                    os.stat(os.path.join(str(tmp_path / "science"), name)).st_mode
                )
                == 0o600
            ), name
        auth.compact_users_registry()
        assert (
            stat.S_IMODE(
                os.stat(os.path.join(str(tmp_path / "science"), "users.json")).st_mode
            )
            == 0o600
        )

        # 旧部署留下的 0644 密钥: 读到时收口为 0600, 密钥值不变
        secret_path = os.path.join(str(tmp_path / "science"), "session_secret")
        value = open(secret_path, encoding="utf-8").read()
        os.chmod(secret_path, 0o644)
        auth._SECRET_PERMS_FIXED = False
        assert auth._session_secret().decode() == value
        assert stat.S_IMODE(os.stat(secret_path).st_mode) == 0o600
    finally:
        os.umask(old_umask)


# ------------------------------------------------------ 第三方登录 state 绑定


def _binding_cookie(response, state):
    """响应 Set-Cookie 里值等于 state 的那条 (name, attributes) —— 没有则 None."""
    for raw in response.headers.get_list("set-cookie"):
        first, _, attrs = raw.partition(";")
        name, _, value = first.partition("=")
        if value.strip() == state:
            return name.strip(), attrs.lower()
    return None


def test_sso_start_binds_state_to_initiating_browser(env, monkeypatch):
    """/sso/start 的响应带 HttpOnly 绑定 cookie, 值即 state; 发起浏览器自己换票照常成功."""
    app, tmp = env
    _sso_on(tmp, monkeypatch)
    c = _client(app, base_url="https://science.test")
    r = c.get("/api/auth/sso/start")
    assert r.status_code == 200, r.text
    redirect = urllib.parse.parse_qs(urllib.parse.urlparse(r.json()["url"]).query)[
        "redirect"
    ][0]
    state = urllib.parse.parse_qs(urllib.parse.urlparse(redirect).query)[_STATE_PARAM][
        0
    ]
    bound = _binding_cookie(r, state)
    assert bound is not None, "/sso/start 未把 state 绑到发起浏览器的 cookie 上"
    assert "httponly" in bound[1] and "samesite=lax" in bound[1], bound
    # 绑定 cookie 不进 JSON(JS 不可读, 也不需要)
    assert bound[0] not in r.text
    r = c.post("/api/auth/sso/exchange", json={"code": "good-code", "state": state})
    assert r.status_code == 200, r.text
    assert r.json()["user"]["name"] == "zhangsan"


def test_sso_exchange_rejects_state_issued_to_another_browser(env, monkeypatch):
    """登录 CSRF: 攻击者自己发起并完成 SSO 登录, 把带 code+state 的回跳链接塞给受害者;
    受害者的浏览器没有绑定 cookie, 换票必须被拒(且不打上游)."""
    app, tmp = env
    fake = _sso_on(tmp, monkeypatch)
    attacker, victim = (
        _client(app, base_url="https://science.test"),
        _client(app, base_url="https://science.test"),
    )
    state = _start_sso(attacker)
    r = victim.post(
        "/api/auth/sso/exchange", json={"code": "good-code", "state": state}
    )
    assert r.status_code == 400, r.text
    assert victim.get("/api/auth/me").json()["user"] is None
    assert fake.calls == []
    assert not (tmp / "users.json").exists() and not (tmp / "users.json.log").exists()

    # 受害者自己发起过登录(持有另一个 state 的绑定 cookie)同样不匹配
    _start_sso(victim)
    r = victim.post(
        "/api/auth/sso/exchange", json={"code": "good-code", "state": state}
    )
    assert r.status_code == 400, r.text


def _wechat_on(tmp_path, monkeypatch):
    (tmp_path / "wechat.json").write_text(
        json.dumps({"app_id": "wxappid", "app_secret": "wxsecret"}), encoding="utf-8"
    )

    def fake_fetch(url):
        if "userinfo" in url:
            return {"nickname": "atk"}
        return {"openid": "o-attacker", "access_token": "atk-token"}

    # 路由按名导入: 打到 science 模块的名字上
    monkeypatch.setattr(science_mod, "_wechat_fetch_json", fake_fetch)


def _start_wechat(client):
    r = client.get("/api/auth/wechat/start")
    assert r.status_code == 200, r.text
    return urllib.parse.parse_qs(urllib.parse.urlparse(r.json()["url"]).query)["state"][
        0
    ]


def test_wechat_exchange_rejects_state_issued_to_another_browser(env, monkeypatch):
    app, tmp = env
    _wechat_on(tmp, monkeypatch)
    attacker, victim = (
        _client(app, base_url="https://science.test"),
        _client(app, base_url="https://science.test"),
    )
    state = _start_wechat(attacker)
    r = victim.post(
        "/api/auth/wechat/exchange", json={"code": "wx-code", "state": state}
    )
    assert r.status_code == 400, r.text
    assert victim.get("/api/auth/me").json()["user"] is None
    assert "wx_" not in json.dumps(science_mod._load_users())

    # 发起扫码的浏览器自己换票: 成功
    state = _start_wechat(attacker)
    r = attacker.post(
        "/api/auth/wechat/exchange", json={"code": "wx-code", "state": state}
    )
    assert r.status_code == 200, r.text
    assert r.json()["user"]["name"].startswith("wx_")


# ------------------------------------------------------------------ 登出


def test_logout_rejects_cross_site_post_but_keeps_same_origin(env):
    """登出与其余写接口同策: 跨站表单 POST(带 Origin)被 403 拒绝且不动 cookie;
    页面自己的登出(同源 fetch, 不带 Origin 或带同源 Origin)照常清 cookie."""
    app, _ = env
    c = _client(app)
    assert (
        c.post(
            "/api/auth/register", json={"username": "erin", "password": "erinpw123"}
        ).status_code
        == 200
    )
    r = c.post("/api/auth/logout", headers={"origin": "https://attacker.example"})
    assert r.status_code == 403, r.text
    assert "set-cookie" not in r.headers
    assert c.get("/api/auth/me").json()["user"]["name"] == "erin"
    assert c.post("/api/auth/logout").status_code == 200
    assert c.get("/api/auth/me").json()["user"] is None
