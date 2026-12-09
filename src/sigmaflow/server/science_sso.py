"""认证域: 实验室统一认证(OpenXLab SSO)登录.

协议出自《外部应用接入实验室SSO指南》(上海人工智能实验室用户认证体系): 前端
整页跳到 SSO 的 /authentication 页, 登录后回跳本站、查询串带 code; 后端用
clientId/clientSecret(经 SSO 下发的 RSA 公钥 PKCS#1v1.5 加密并附时间戳)换取
JWT, 再以 JWT 取用户信息, 按 ssoUid 映射到本地账号(首次自动创建)并签发本站会话。

本站会话仍是无状态 HMAC cookie(见 science_auth); SSO 的 JWT 只留在另一个
HttpOnly cookie 里, 供"退出登录"时通知 SSO。配置为数据根目录下的 sso.json
(SIGMAFLOW_SSO_CONFIG 可改路径), 凭据齐全即启用, 未配置时入口隐藏。
由 science.py 的 _register_auth_routes 调用。
"""

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from typing import Any, Dict, Optional, Tuple

from .science_auth import (
    _users_registry_guard,
    append_user_record,
    _load_users,
    _request_base_url,
)
from .science_common import _clip, _multi_user, _science_data_root


_LOG = logging.getLogger("sigmaflow.sso")

# 官方 demo 配置里的四个网关路径; 测试/正式环境只是 Address 不同
_GET_PUBLIC_KEY_PATH = "/gw/uaa-be/api/v1/cipher/getPubKey"
_GET_JWT_PATH = "/gw/uaa-be/api/v1/internal/getJwt"
_GET_USER_INFO_PATH = "/gw/uaa-be/api/v1/internal/getUserInfo"
_LOGOUT_PATH = "/gw/uaa-be/api/v1/logout/all"
# 官方前端 LoginUrlType.login 的取值就是 authentication(文档伪代码写的是 login)
_LOGIN_PAGE_PATH = "/authentication"

# SSO 回跳是在 redirect 后直接拼 "?code="/"&code=", 不另发 state 参数; 所以
# 防登录 CSRF 的一次性 state 只能放进 redirect 自身的查询串里随 code 一起回来。
# 服务端的 state 只能防重放; 真正防"把别人引到带 code 的链接上"靠的是把它绑到
# 发起登录的浏览器(science_auth._bind_oauth_state / _oauth_state_bound, cookie
# 名后缀 _SSO_STATE_KIND)。
_STATE_PARAM = "sso_state"
_SSO_STATE_KIND = "sso"
_SSO_STATE_TTL = 600.0
_STATE_LOCK = threading.Lock()
_STATES: Dict[str, float] = {}

# SSO 的 JWT: 只在退出登录时回传给 SSO, JS 不可读
_SSO_JWT_COOKIE = "sigmaflow_sso"

_LOCAL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{2,31}")


class _SsoError(Exception):
    """SSO 上游调用失败; 文案面向最终用户, 路由层原样放进 detail。"""


# ----------------------------------------------------------------- 配置


def _sso_config_path() -> str:
    return os.environ.get("SIGMAFLOW_SSO_CONFIG") or os.path.join(
        _science_data_root(), "sso.json"
    )


def _load_sso_config() -> dict:
    try:
        with open(_sso_config_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except OSError:
        return {}
    except Exception:
        _LOG.warning("sso.json 不是合法 JSON, SSO 登录保持关闭")
        return {}
    return data if isinstance(data, dict) else {}


def _sso_settings() -> dict:
    """生效的 SSO 配置; 未配置/凭据不全/显式关闭/非多用户模式时为空 dict。"""
    if not _multi_user():
        return {}
    cfg = _load_sso_config()
    if cfg.get("enabled") is False:
        return {}
    address = str(cfg.get("address") or "").strip().rstrip("/")
    client_id = str(cfg.get("client_id") or "").strip()
    client_secret = str(cfg.get("client_secret") or "").strip()
    parsed = urllib.parse.urlparse(address)
    if not (
        client_id
        and client_secret
        and parsed.scheme in ("http", "https")
        and parsed.netloc
    ):
        return {}
    redirect_base = str(cfg.get("redirect_base") or "").strip().rstrip("/")
    if redirect_base:
        base = urllib.parse.urlparse(redirect_base)
        if (
            base.scheme not in ("http", "https")
            or not base.netloc
            or base.query
            or base.fragment
        ):
            _LOG.warning(
                "sso.json 的 redirect_base 非法(须为不含查询串/片段的 http(s) 地址), SSO 登录保持关闭"
            )
            return {}
    return {
        "address": address,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_base": redirect_base,
        # 退出登录时是否通知 SSO(官方做法是 /logout/all, 会结束该用户在 SSO 的
        # 全部会话); 不希望连累其他系统的登录时设 logout: false
        "logout": cfg.get("logout") is not False,
    }


def _sso_enabled() -> bool:
    return bool(_sso_settings())


# --------------------------------------------------------- 跳转地址与 state


def _sso_redirect_uri(request: Any, settings: dict) -> str:
    """SSO 登录完成后的回跳地址(Science 页面入口): redirect_base 优先, 否则按请求推导.

    redirect_base 与 wechat.json 同义: Science 页面对外地址, 如
    https://science.example.org/sigmaflow/science. SSO 回跳是在该地址后直接
    拼 ?code=, 所以它不能带 '#'(code 会落进 fragment) 或查询串。
    """
    base = settings["redirect_base"]
    if base:
        return base + "/"
    return _request_base_url(request) + "/science/"


def _sso_issue_state() -> str:
    state = secrets.token_urlsafe(16)
    now = time.time()
    with _STATE_LOCK:
        for key in [k for k, exp in _STATES.items() if exp < now]:
            _STATES.pop(key, None)
        _STATES[state] = now + _SSO_STATE_TTL
    return state


def _sso_consume_state(state: str) -> bool:
    """Accept a pending state exactly once within its TTL."""
    with _STATE_LOCK:
        expiry = _STATES.pop(state or "", None)
    return bool(expiry and expiry >= time.time())


def _sso_login_url(request: Any, settings: dict) -> Tuple[str, str]:
    """SSO 登录页地址; 回跳地址里带一次性 state, 换会话时校验.

    返回 (url, state): 调用方把 state 绑到发起浏览器的 cookie 上.
    """
    state = _sso_issue_state()
    redirect = (
        _sso_redirect_uri(request, settings)
        + "?"
        + urllib.parse.urlencode({_STATE_PARAM: state})
    )
    # redirect 原样拼接、不做整体编码: 与官方前端一致(SSO 两种解析方式都兼容)
    client = urllib.parse.quote(settings["client_id"], safe="")
    url = (
        f"{settings['address']}{_LOGIN_PAGE_PATH}?redirect={redirect}&clientId={client}"
    )
    return url, state


# ------------------------------------------------------------ 上游调用


def _sso_post_json(
    url: str,
    body: dict,
    headers: Optional[dict] = None,
    timeout: float = 10.0,
) -> Tuple[dict, list]:
    """POST JSON; 返回 (解析后的响应体, 全部 Set-Cookie 头)."""
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "SigmaFlow-Science",
            **(headers or {}),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            cookies = list(resp.headers.get_all("Set-Cookie") or [])
    except urllib.error.HTTPError as exc:
        raise _SsoError(f"统一认证服务返回 HTTP {exc.code}") from exc
    except Exception as exc:  # URLError / timeout 等一律视为连不上
        raise _SsoError("无法连接统一认证服务") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise _SsoError("统一认证服务返回了无法解析的内容") from exc
    if not isinstance(data, dict):
        raise _SsoError("统一认证服务返回了无法解析的内容")
    return data, cookies


def _sso_failure(data: dict, what: str) -> _SsoError:
    msg = str(data.get("msg") or data.get("msgCode") or "未知错误")
    trace = str(data.get("traceId") or "")
    return _SsoError(f"{what}：{msg}" + (f"（traceId: {trace}）" if trace else ""))


def _sso_public_key(settings: dict) -> str:
    data, _ = _sso_post_json(
        settings["address"] + _GET_PUBLIC_KEY_PATH,
        {"type": "auth", "from": "platform", "clientId": settings["client_id"]},
    )
    if not data.get("success"):
        raise _sso_failure(data, "获取统一认证公钥失败")
    key = str((data.get("data") or {}).get("pubKey") or "")
    if not key:
        raise _SsoError("统一认证服务未返回公钥")
    return key


def _sso_proof(settings: dict, pub_key: str) -> str:
    """clientId||clientSecret||unix秒, 用 SSO 公钥 RSA PKCS#1 v1.5 加密后 base64.

    与官方 demo 的 RsaEncode 完全一致; 服务端校验时间戳的新鲜度。
    """
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
    except ImportError as exc:
        raise _SsoError("服务端缺少 cryptography 库, 无法完成 SSO 登录") from exc
    plain = f"{settings['client_id']}||{settings['client_secret']}||{int(time.time())}"
    try:
        key = serialization.load_der_public_key(base64.b64decode(pub_key))
        sealed = key.encrypt(plain.encode("utf-8"), asym_padding.PKCS1v15())
    except Exception as exc:
        raise _SsoError("统一认证公钥无效") from exc
    return base64.b64encode(sealed).decode("ascii")


def _cookie_values(cookie_headers: list) -> Dict[str, str]:
    """从 Set-Cookie 头里取 name=value(JWT 在 SSO 响应的 cookie 里, 不在响应体)。"""
    out: Dict[str, str] = {}
    for header in cookie_headers:
        first = str(header).split(";", 1)[0].strip()
        name, sep, value = first.partition("=")
        if not sep:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1]
        out[name.strip()] = value
    return out


def _sso_get_jwt(settings: dict, code: str, pub_key: str) -> str:
    data, cookie_headers = _sso_post_json(
        settings["address"] + _GET_JWT_PATH,
        {
            "clientId": settings["client_id"],
            "code": code,
            "d": _sso_proof(settings, pub_key),
        },
    )
    if not data.get("success"):
        raise _sso_failure(data, "统一认证登录未完成")
    token = _cookie_values(cookie_headers).get("token") or ""
    if not token:
        raise _SsoError("统一认证服务未返回登录令牌")
    return token


def _sso_user_info(settings: dict, token: str, pub_key: str) -> dict:
    data, _ = _sso_post_json(
        settings["address"] + _GET_USER_INFO_PATH,
        {
            "clientId": settings["client_id"],
            "token": token,
            "d": _sso_proof(settings, pub_key),
        },
    )
    if not data.get("success"):
        raise _sso_failure(data, "获取统一认证用户信息失败")
    info = data.get("data")
    if not isinstance(info, dict) or not str(info.get("ssoUid") or ""):
        raise _SsoError("统一认证服务未返回用户信息")
    return info


def _sso_authenticate(settings: dict, code: str) -> Tuple[str, dict]:
    """code → (SSO JWT, 用户信息). 三次上游调用, 阻塞数秒, 路由层放线程里跑。"""
    pub_key = _sso_public_key(settings)
    token = _sso_get_jwt(settings, code, pub_key)
    return token, _sso_user_info(settings, token, pub_key)


def _sso_logout(token: str) -> None:
    """通知 SSO 登出; 尽力而为, 失败只记日志(本站会话无论如何都会清除)。"""
    settings = _sso_settings()
    if not (settings and settings["logout"] and token):
        return
    try:
        data, _ = _sso_post_json(
            settings["address"] + _LOGOUT_PATH,
            {},
            {"Authorization": "Bearer " + token},
            timeout=5.0,
        )
        if not data.get("success"):
            _LOG.warning("SSO 登出未成功: %s", data.get("msg") or data.get("msgCode"))
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("SSO 登出请求失败: %s", exc)


# ------------------------------------------------------------ 本地账号


def _sso_account_name(users: dict, info: dict) -> str:
    """由 SSO 用户名派生本地账号名; 不可用则退回 sso_<hash8>。

    与既有账号撞名时加序号而不是并入: 本地注册是开放的, 按名字自动并入会让
    先占名的人拿到后来者的数据。
    """
    uid = str(info.get("ssoUid") or "")
    candidate = re.sub(r"[^A-Za-z0-9_-]+", "-", str(info.get("username") or ""))
    candidate = candidate.strip("-_")[:32]
    if not _LOCAL_NAME.fullmatch(candidate):
        candidate = "sso_" + hashlib.sha256(uid.encode("utf-8")).hexdigest()[:8]
    name, n = candidate, 2
    while name in users:
        suffix = f"_{n}"
        name = candidate[: 32 - len(suffix)] + suffix
        n += 1
    return name


def _sso_bind_account(info: dict) -> dict:
    """按 ssoUid 找到既有账号, 没有则创建; 返回 {name, displayName}。"""
    profile = {
        "uid": str(info.get("ssoUid") or ""),
        "username": _clip(info.get("username") or "", 64),
        "nickname": _clip(info.get("nickname") or "", 48),
        "avatar": _clip(info.get("avatar") or "", 512),
    }
    with _users_registry_guard():
        users = _load_users()
        name = ""
        for rec_name, rec in users.items():
            sso = rec.get("sso") if isinstance(rec, dict) else None
            if (
                isinstance(sso, dict)
                and sso.get("uid")
                and sso["uid"] == profile["uid"]
            ):
                name = rec_name
                break
        if not name:
            name = _sso_account_name(users, info)
            created = {
                "salt": "",
                "hash": "",
                "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "sso": profile,
            }
            append_user_record(name, created)
            users[name] = created
        elif users[name].get("sso") != profile:
            # 昵称/头像在 SSO 侧改了, 跟着更新(只追加这一个账号的记录)
            updated = dict(users[name])
            updated["sso"] = profile
            append_user_record(name, updated)
            users[name] = updated
        else:
            return {
                "name": name,
                "displayName": profile["nickname"] or profile["username"],
            }
    return {"name": name, "displayName": profile["nickname"] or profile["username"]}
