"""实验室统一认证(SSO)登录的行为契约。

对应《外部应用接入实验室SSO指南》: 跳转地址 → 带 code 回跳 → 后端换 JWT
(公钥加密 clientId||secret||时间戳) → 取用户信息 → 按 ssoUid 映射/创建本地账号
→ 签发本站会话; 退出登录时通知 SSO。上游 SSO 用一个进程内替身代替。
"""

import base64
import email.message
import hashlib
import json
import time
import urllib.error
import urllib.parse

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import APIRouter, FastAPI, Request
from fastapi.testclient import TestClient

from sigmaflow.server import science_sso
from sigmaflow.server.science import ScienceAPI
from sigmaflow.server.science_auth import _SESSION_COOKIE, _request_base_url
from sigmaflow.server.science_sso import _SSO_JWT_COOKIE, _STATE_PARAM

GET_PUBKEY = "/gw/uaa-be/api/v1/cipher/getPubKey"
GET_JWT = "/gw/uaa-be/api/v1/internal/getJwt"
GET_USERINFO = "/gw/uaa-be/api/v1/internal/getUserInfo"
LOGOUT = "/gw/uaa-be/api/v1/logout/all"


class _Reply:
    def __init__(self, payload, cookies=()):
        self._raw = json.dumps(payload).encode("utf-8")
        self.headers = email.message.Message()
        for cookie in cookies:
            self.headers.add_header("Set-Cookie", cookie)

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeSSO:
    """进程内 SSO 替身: 校验 d 能用私钥解开且时间戳新鲜, 记录每次调用。"""

    address = "https://sso.test"
    client_id = "cli_test"
    client_secret = "sec_test"

    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.pub_key = base64.b64encode(
            self.key.public_key().public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
        ).decode("ascii")
        self.profiles = {
            "U1": {
                "ssoUid": "U1",
                "username": "zhangsan",
                "nickname": "张三",
                "avatar": "https://cdn.test/a.png",
                "email": "zs@test",
            }
        }
        self.codes = {"good-code": "U1"}
        self.calls = []  # (path, body, authorization)
        self.failures = {}  # path → 失败响应体
        self.tokens = {}
        self._n = 0

    def __call__(self, req, timeout=None):
        url = urllib.parse.urlparse(req.full_url)
        body = json.loads(req.data or b"{}")
        self.calls.append((url.path, body, req.get_header("Authorization")))
        if url.path in self.failures:
            return _Reply(self.failures[url.path])
        if url.path == GET_PUBKEY:
            assert body == {
                "type": "auth",
                "from": "platform",
                "clientId": self.client_id,
            }
            return _Reply({"success": True, "data": {"pubKey": self.pub_key}})
        if url.path == LOGOUT:
            assert body == {}
            return _Reply({"success": True, "data": {}})
        # 其余两个接口都要带 d: 解开必须是 clientId||secret||unix 秒, 且时间新鲜
        plain = self.key.decrypt(
            base64.b64decode(body["d"]), padding.PKCS1v15()
        ).decode("utf-8")
        client, secret, ts = plain.split("||")
        assert (client, secret) == (self.client_id, self.client_secret), plain
        assert abs(int(ts) - time.time()) < 120, plain
        assert body["clientId"] == self.client_id
        if url.path == GET_JWT:
            uid = self.codes.get(body["code"])
            if not uid:
                return _Reply(
                    {"success": False, "msg": "无效的 code", "traceId": "tr-1"}
                )
            self._n += 1
            token = f"jwt-{uid}-{self._n}"
            self.tokens[token] = uid
            return _Reply(
                {"success": True, "data": {}},
                cookies=[
                    f"token={token}; Path=/; Domain=.sso.test; HttpOnly",
                    f"ssouid={uid}; Path=/",
                ],
            )
        assert url.path == GET_USERINFO, url.path
        uid = self.tokens.get(body["token"])
        if not uid:
            return _Reply({"success": False, "msg": "token 无效"})
        return _Reply({"success": True, "data": self.profiles[uid]})

    def paths(self):
        return [path for path, _body, _auth in self.calls]


class Env:
    def __init__(self, tmp_path, fake, client):
        self.tmp = tmp_path
        self.fake = fake
        self.client = client
        self.users_path = tmp_path / "users.json"

    def config(self, **overrides):
        cfg = {
            "address": FakeSSO.address,
            "client_id": FakeSSO.client_id,
            "client_secret": FakeSSO.client_secret,
        }
        cfg.update(overrides)
        (self.tmp / "sso.json").write_text(json.dumps(cfg), encoding="utf-8")

    def users(self):
        """有效账号集: users.json 底座 + users.json.log 追加记录。

        账号变更走追加日志(见 science_auth.append_user_record), 只读底座会漏掉
        运行期新建/改动的账号, 因此这里按服务端的语义重放一遍。
        """
        try:
            users = json.loads(self.users_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            users = {}
        log_path = str(self.users_path) + ".log"
        try:
            lines = open(log_path, encoding="utf-8").read().splitlines()
        except OSError:
            lines = []
        for line in lines:
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if not isinstance(item, dict) or "n" not in item:
                continue
            if item.get("r") is None:
                users.pop(str(item["n"]), None)
            else:
                users[str(item["n"])] = item["r"]
        return users

    def start(self):
        """模拟前端: 取跳转地址, 从中抽出 state。"""
        r = self.client.get("/api/auth/sso/start")
        assert r.status_code == 200, r.text
        query = urllib.parse.urlparse(r.json()["url"]).query
        redirect = urllib.parse.parse_qs(query)["redirect"][0]
        return (
            r.json()["url"],
            redirect,
            urllib.parse.parse_qs(urllib.parse.urlparse(redirect).query)[_STATE_PARAM][
                0
            ],
        )


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGMAFLOW_MULTI_USER", "1")
    monkeypatch.setenv("SIGMAFLOW_SCIENCE_DIR", str(tmp_path))
    # 自助注册默认关闭(安全审计 C3); 本文件用注册来造本地账号, 显式打开
    monkeypatch.setenv("SIGMAFLOW_SELF_REGISTER", "1")
    monkeypatch.delenv("SIGMAFLOW_SSO_CONFIG", raising=False)
    api = object.__new__(ScienceAPI)
    auth_router = APIRouter(prefix="/api/auth")
    ScienceAPI._register_auth_routes(api, auth_router)
    app = FastAPI()
    app.include_router(auth_router)
    fake = FakeSSO()
    monkeypatch.setattr(science_sso.urllib.request, "urlopen", fake)
    science_sso._STATES.clear()
    return Env(tmp_path, fake, TestClient(app, base_url="https://science.test:8888"))


def _wait_for(fake, path):
    """登出通知走线程池, 轮询等它落地。"""
    for _ in range(100):
        if path in fake.paths():
            return
        time.sleep(0.02)
    raise AssertionError(f"SSO 未收到 {path} 请求: {fake.paths()}")


# ------------------------------------------------------------------ 未配置


def test_sso_stays_hidden_without_config(env, monkeypatch):
    # /auth/me 的注册开关与 adminUrl 取自部署配置; 本文件其余用例都开了自助注册,
    # 这一条断言的是**默认配置**(关闭)下的返回形状, 所以显式去掉覆盖。
    monkeypatch.delenv("SIGMAFLOW_SELF_REGISTER", raising=False)
    assert env.client.get("/api/auth/me").json() == {
        "mode": "multi",
        "user": None,
        "sso": {"enabled": False},
        # 未配置短信通道时验证码入口隐藏(客户端按 otp.enabled 决定是否显示)
        "otp": {"enabled": False},
        # 账号密码是可关闭的次要手段, 默认开着
        "passwordLogin": {"enabled": True},
        # 自助注册默认开启(见 test_self_registration_defaults_on_and_can_be_closed);
        # 注册开着时不再提示"去后台建号", 所以 adminUrl 为 None
        "register": {"enabled": True},
        "adminUrl": None,
    }
    assert env.client.get("/api/auth/sso/start").status_code == 503
    assert env.client.post("/api/auth/sso/exchange", json={}).status_code == 503


@pytest.mark.parametrize(
    "overrides",
    [
        {"client_secret": ""},
        {"address": "ftp://sso.test"},
        {"enabled": False},
        {"redirect_base": "https://science.test/sigmaflow/science?x=1"},
        {"redirect_base": "https://science.test/sigmaflow/science#frag"},
    ],
)
def test_incomplete_or_disabled_config_keeps_sso_off(env, overrides):
    env.config(**overrides)
    assert env.client.get("/api/auth/me").json()["sso"]["enabled"] is False


# ------------------------------------------------------------------ 主流程


def test_sso_login_round_trip(env):
    env.config()
    url, redirect, state = env.start()
    # 跳转地址: 官方前端 LoginUrlType.login = authentication; redirect 原样拼接,
    # 是 Science 页面入口(按反代透传的协议/Host + 网关前缀推导), 不带 '#'
    assert url.startswith(FakeSSO.address + "/authentication?redirect=")
    assert url.endswith("&clientId=" + FakeSSO.client_id)
    assert redirect == f"https://science.test:8888/sigmaflow/science/?sso_state={state}"

    # 回跳后前端拿 code + state 换会话
    r = env.client.post(
        "/api/auth/sso/exchange", json={"code": "good-code", "state": state}
    )
    assert r.status_code == 200, r.text
    assert r.json() == {
        "mode": "multi",
        "user": {"name": "zhangsan", "hasPassword": False, "displayName": "张三"},
    }
    set_cookie = r.headers["set-cookie"].lower()
    assert f"{_SESSION_COOKIE}=" in set_cookie and f"{_SSO_JWT_COOKIE}=" in set_cookie
    assert set_cookie.count("httponly") == 2

    me = env.client.get("/api/auth/me").json()
    assert me["user"] == {
        "name": "zhangsan",
        "hasPassword": False,
        "displayName": "张三",
    }
    assert me["sso"] == {"enabled": True}

    record = env.users()["zhangsan"]
    assert record["salt"] == "" and record["hash"] == ""  # 无本地密码
    assert record["sso"]["uid"] == "U1"
    assert record["sso"]["nickname"] == "张三"
    assert "email" not in record["sso"]  # 用不到的个人字段不落盘

    # 上游调用顺序与官方 demo 一致; JWT 来自 SSO 响应的 Set-Cookie
    assert env.fake.paths() == [GET_PUBKEY, GET_JWT, GET_USERINFO]
    assert env.fake.calls[1][1]["code"] == "good-code"
    assert env.fake.calls[2][1]["token"].startswith("jwt-U1-")

    # 本站会话 cookie 与 SSO JWT cookie 同时下发
    jar = env.client.cookies
    assert jar.get(_SESSION_COOKIE) and jar.get(_SSO_JWT_COOKIE).startswith("jwt-U1-")


def test_same_sso_uid_reuses_account_and_refreshes_profile(env):
    env.config()
    _url, _redirect, state = env.start()
    first = env.client.post(
        "/api/auth/sso/exchange", json={"code": "good-code", "state": state}
    ).json()["user"]["name"]
    env.fake.profiles["U1"]["nickname"] = "张三丰"
    env.fake.codes["good-code"] = "U1"
    _url, _redirect, state = env.start()
    second = env.client.post(
        "/api/auth/sso/exchange", json={"code": "good-code", "state": state}
    ).json()["user"]
    assert first == second["name"] == "zhangsan"
    assert second["displayName"] == "张三丰"
    assert list(env.users()) == ["zhangsan"]


def test_account_name_derivation(env):
    """用户名可用则沿用, 否则退回哈希名; 与既有账号撞名加序号而不并入。"""
    env.config()
    env.users_path.write_text(
        json.dumps({"alice": {"salt": "s", "hash": "h"}}), encoding="utf-8"
    )
    env.fake.profiles.update(
        {
            "U2": {"ssoUid": "U2", "username": "alice", "nickname": "爱丽丝"},
            "U3": {"ssoUid": "U3", "username": "毛康昆", "nickname": ""},
        }
    )
    names = {}
    for uid in ("U1", "U2", "U3"):
        env.fake.codes["good-code"] = uid
        _url, _redirect, state = env.start()
        r = env.client.post(
            "/api/auth/sso/exchange", json={"code": "good-code", "state": state}
        )
        assert r.status_code == 200, r.text
        names[uid] = r.json()["user"]
    assert names["U1"]["name"] == "zhangsan"
    assert names["U2"]["name"] == "alice_2"  # 本地已有 alice, 不并入
    assert names["U2"]["displayName"] == "爱丽丝"
    # 中文用户名不能当本地账号名 → sso_<hash8>; 展示名退回用户名
    assert names["U3"]["name"] == "sso_" + hashlib.sha256(b"U3").hexdigest()[:8]
    assert names["U3"]["displayName"] == "毛康昆"
    assert set(env.users()) == {"alice", "zhangsan", "alice_2", names["U3"]["name"]}
    assert env.users()["alice"] == {"salt": "s", "hash": "h"}


# ------------------------------------------------------------------ state


def test_state_is_required_one_shot_and_expiring(env):
    env.config()

    def exchange(**body):
        return env.client.post("/api/auth/sso/exchange", json=body)

    # 没有 state / 不知道的 state: 不碰上游
    assert exchange(code="good-code").status_code == 400
    assert exchange(code="good-code", state="forged").status_code == 400
    assert env.fake.calls == []

    _url, _redirect, state = env.start()
    # 过期: 把它的截止时间拨到过去
    science_sso._STATES[state] = time.time() - 1
    assert exchange(code="good-code", state=state).status_code == 400
    assert env.fake.calls == []

    _url, _redirect, state = env.start()
    assert exchange(code="good-code", state=state).status_code == 200
    # 重放同一 state: 拒绝, 且不再打到上游
    before = len(env.fake.calls)
    assert exchange(code="good-code", state=state).status_code == 400
    assert len(env.fake.calls) == before


def test_exchange_rejects_cross_origin_writes(env):
    env.config()
    _url, _redirect, state = env.start()
    r = env.client.post(
        "/api/auth/sso/exchange",
        json={"code": "good-code", "state": state},
        headers={"origin": "https://evil.test"},
    )
    assert r.status_code == 403


# ------------------------------------------------------------- 上游失败


def test_upstream_rejections_surface_as_502_without_creating_account(env):
    env.config()
    env.fake.failures[GET_JWT] = {
        "success": False,
        "msg": "无效的 code",
        "traceId": "tr-9",
    }
    _url, _redirect, state = env.start()
    r = env.client.post(
        "/api/auth/sso/exchange", json={"code": "good-code", "state": state}
    )
    assert r.status_code == 502
    assert "统一认证登录未完成" in r.json()["detail"]
    assert "无效的 code" in r.json()["detail"] and "tr-9" in r.json()["detail"]
    assert not env.users_path.exists()
    assert env.client.cookies.get(_SESSION_COOKIE) is None


def test_unreachable_sso_is_reported_cleanly(env, monkeypatch):
    env.config()

    def boom(req, timeout=None):
        raise urllib.error.URLError("dns failure")

    monkeypatch.setattr(science_sso.urllib.request, "urlopen", boom)
    _url, _redirect, state = env.start()
    r = env.client.post(
        "/api/auth/sso/exchange", json={"code": "good-code", "state": state}
    )
    assert r.status_code == 502
    assert "无法连接统一认证服务" in r.json()["detail"]


# ------------------------------------------------------------ 回跳地址


def test_redirect_base_override(env):
    env.config(redirect_base="https://science.example.org/prefix/science/")
    _url, redirect, _state = env.start()
    assert redirect.startswith("https://science.example.org/prefix/science/?sso_state=")


def test_request_base_url_follows_proxy_headers():
    def request(headers, scheme="http"):
        raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        return Request(
            {
                "type": "http",
                "method": "GET",
                "scheme": scheme,
                "path": "/",
                "headers": raw,
                "query_string": b"",
            }
        )

    # Caddy → 前缀代理: 协议取 X-Forwarded-Proto, Host 是浏览器看到的
    assert (
        _request_base_url(
            request({"host": "10.0.0.1:8888", "x-forwarded-proto": "https"})
        )
        == "https://10.0.0.1:8888/sigmaflow"
    )
    assert (
        _request_base_url(
            request(
                {
                    "host": "science.test",
                    "x-forwarded-proto": "https, http",
                    "x-forwarded-prefix": "/other",
                }
            )
        )
        == "https://science.test/other"
    )
    # 没有 Host 头的古老请求: 退回 localhost, 协议不会拼成空串
    assert _request_base_url(request({}, scheme="http")) == "http://localhost/sigmaflow"
    assert (
        _request_base_url(request({"host": "plain.test"}, scheme="https"))
        == "https://plain.test/sigmaflow"
    )


# ------------------------------------------------------------------ 登出


def test_logout_notifies_sso_and_clears_both_cookies(env):
    env.config()
    _url, _redirect, state = env.start()
    env.client.post(
        "/api/auth/sso/exchange", json={"code": "good-code", "state": state}
    )
    token = env.client.cookies.get(_SSO_JWT_COOKIE)

    r = env.client.post("/api/auth/logout")
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert env.client.cookies.get(_SESSION_COOKIE) is None
    assert env.client.cookies.get(_SSO_JWT_COOKIE) is None
    _wait_for(env.fake, LOGOUT)
    path, _body, auth = env.fake.calls[-1]
    assert (path, auth) == (LOGOUT, "Bearer " + token)
    assert env.client.get("/api/auth/me").json()["user"] is None


def test_logout_can_skip_sso_and_password_sessions_never_call_sso(env):
    env.config(logout=False)
    _url, _redirect, state = env.start()
    env.client.post(
        "/api/auth/sso/exchange", json={"code": "good-code", "state": state}
    )
    env.client.post("/api/auth/logout")
    time.sleep(0.2)
    assert LOGOUT not in env.fake.paths()

    # 本地密码账号登出: 从不碰 SSO
    env.fake.calls.clear()
    env.client.post(
        "/api/auth/register", json={"username": "bob", "password": "secret11"}
    )
    env.client.post("/api/auth/logout")
    time.sleep(0.2)
    assert env.fake.calls == []


def test_password_login_still_works_with_sso_enabled(env):
    """SSO 只是多一个入口: 账号密码登录/注册不受影响。"""
    env.config()
    r = env.client.post(
        "/api/auth/register", json={"username": "carol", "password": "secret11"}
    )
    assert r.status_code == 200, r.text
    me = env.client.get("/api/auth/me").json()
    assert me["user"] == {"name": "carol", "hasPassword": True, "displayName": ""}
    assert me["sso"] == {"enabled": True}
    assert env.client.cookies.get(_SSO_JWT_COOKIE) is None


def test_session_from_other_identity_cannot_read_sso_cookie_value(env):
    """SSO JWT 对 JS 不可读: 只以 HttpOnly cookie 存在, 不进任何响应体。"""
    env.config()
    _url, _redirect, state = env.start()
    r = env.client.post(
        "/api/auth/sso/exchange", json={"code": "good-code", "state": state}
    )
    assert "jwt-" not in r.text
    assert "jwt-" not in env.client.get("/api/auth/me").text
    # 本地账号表里也不留 JWT(账号表 = users.json 底座 + users.json.log 追加记录)
    assert "jwt-" not in json.dumps(env.users(), ensure_ascii=False)
