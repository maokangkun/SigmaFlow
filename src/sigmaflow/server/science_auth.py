"""认证域: 用户注册表+会话令牌+微信扫码登录.

由 science.py 路由层调用; _ensure_user_data 因跨界 seed skills 保留在 science.py。"""

import fcntl
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from contextlib import contextmanager
import urllib.parse
import urllib.request

from typing import Any, Dict


from .science_common import (
    _SESSION_COOKIE,  # noqa: F401 —— 再导出: 调用方与测试从本模块取会话 cookie 名
    _session_cookie_name,
    _SESSION_TTL,
    _current_user,
    _multi_user,
    _science_data_root,
)

# users.json 的读改写要同时防两把锁: 进程内多线程用 threading.Lock,
# 跨进程(多 worker 分片时同机共享一个数据目录)用 fcntl.flock 锁文件。
# 只有线程锁时, 两个 worker 各自"读全表→改一行→写全表"会互相吞掉对方新建的账号。
_USER_REGISTRY_LOCK = threading.Lock()
_REGISTRY_LOCK_SUFFIX = ".lock"


@contextmanager
def _users_registry_guard():
    """跨进程 + 跨线程地独占 users.json 的读改写段。

    拿不到锁文件时降级为纯线程锁(与改造前一致), 不因锁本身而失败。
    """
    with _USER_REGISTRY_LOCK:
        lock_path = _users_registry_path() + _REGISTRY_LOCK_SUFFIX
        try:
            os.makedirs(os.path.dirname(lock_path), exist_ok=True)
            fh = open(lock_path, "a+")
        except OSError:
            yield
            return
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            finally:
                fh.close()


def _users_registry_path() -> str:
    return os.path.join(_science_data_root(), "users.json")


def _load_users() -> dict:
    try:
        with open(_users_registry_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _save_users(users: dict) -> None:
    path = _users_registry_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # tmp 名带 pid: 多 worker 共用 users.json.tmp 会让两路写互相截断
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(users, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _hash_password(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000).hex()


def _verify_password(password: str, salt_hex: str, stored: str) -> bool:
    """校验密码(纯同步, 不碰网络与文件)。

    调用方必须在事件循环外执行 —— 单次 PBKDF2 实测 66 ms, 在 async def 里直接算
    会把整个事件循环(含正在流式输出的会话)冻住: 200 人注册潮实测全站卡 20 秒。
    """
    if not stored:
        return False
    try:
        salt = bytes.fromhex(str(salt_hex or ""))
    except ValueError:
        salt = b""
    return hmac.compare_digest(stored, _hash_password(password, salt))


def _session_secret() -> bytes:
    """Stable HMAC secret persisted in the shared data root.

    首次生成必须在排他锁里做: 多 worker 同时启动时, 若各自生成一份再 rename,
    后写者会覆盖先写者 —— 于是先拿到 cookie 的 worker 签出的令牌, 在另一个
    worker 上验签失败, 表现为"登录成功, 下一个请求 401", 且只有一部分概率。
    """
    path = os.path.join(_science_data_root(), "session_secret")
    value = _read_session_secret(path)
    if value:
        return value.encode("utf-8")
    try:
        os.makedirs(_science_data_root(), exist_ok=True)
        fd = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o644)
    except OSError:
        return secrets.token_hex(32).encode("utf-8")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        # 拿到锁后重读: 另一个进程可能刚写好了
        value = _read_session_secret(path)
        if value:
            return value.encode("utf-8")
        value = secrets.token_hex(32)
        try:
            tmp = f"{path}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(value)
            os.replace(tmp, path)
        except OSError:
            pass
        return value.encode("utf-8")
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read_session_secret(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _session_token(user: str) -> str:
    """Signed and expiring session token, given out as an HttpOnly cookie."""
    payload = f"{user}.{int(time.time()) + _SESSION_TTL}"
    sig = hmac.new(
        _session_secret(), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"{payload}.{sig}"


def _user_from_token(token: str) -> str:
    try:
        user, exp, sig = str(token).rsplit(".", 2)
        payload = f"{user}.{exp}"
        expected = hmac.new(
            _session_secret(), payload.encode("utf-8"), hashlib.sha256
        ).hexdigest()
    except Exception:
        return ""
    if not hmac.compare_digest(sig, expected):
        return ""
    if not exp.isdigit() or int(exp) < time.time():
        return ""
    return user or ""


def _cookie_user(request: Any) -> str:
    """从 Request 或 raw ASGI scope 解析会话用户(两者 cookie 形态不同)。"""
    try:
        raw = request.cookies.get(_session_cookie_name())
    except Exception:
        raw = ""
    if raw:
        return _user_from_token(raw)
    # WS scope / raw dict: 从原始头解析
    scope = getattr(request, "scope", None) or (
        request if isinstance(request, dict) else None
    )
    if scope:
        from http.cookies import SimpleCookie

        jar = SimpleCookie()
        for k, v in scope.get("headers") or []:
            if k == b"cookie":
                try:
                    jar.load(v.decode("latin-1"))
                except Exception:  # noqa: BLE001
                    pass
        m = jar.get(_session_cookie_name(), None)
        raw = m.value if m else ""
    return _user_from_token(raw) if raw else ""


def _user_data_dir(user: str) -> str:
    """Storage root for the given user's configs; common layout when single."""
    if not _multi_user():
        return _science_data_root()
    return os.path.join(_science_data_root(), "users", str(user)[:64])


def _user_science_root() -> str:
    """Per-request storage root for user-scoped config files."""
    return _user_data_dir(_current_user())


_WECHAT_STATE_TTL = 300.0
_WECHAT_STATE_LOCK = threading.Lock()
_WECHAT_STATES: Dict[str, float] = {}


def _wechat_config_path() -> str:
    return os.path.join(_science_data_root(), "wechat.json")


def _load_wechat_config() -> dict:
    """WeChat OAuth app credentials kept server-side; absent file disables it."""
    try:
        with open(_wechat_config_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _wechat_appid() -> str:
    cfg = _load_wechat_config()
    return str(cfg.get("app_id") or "").strip()


def _wechat_enabled() -> bool:
    """Toggle is on when credentials exist; users without them see no button."""
    if not _multi_user():
        return False
    cfg = _load_wechat_config()
    if cfg.get("enabled") is False:
        return False
    return bool(_wechat_appid() and str(cfg.get("app_secret") or "").strip())


def _request_base_url(request: Any) -> str:
    """对外可达的 协议://主机 + 网关前缀(如 https://host:8888/sigmaflow).

    供拼 OAuth 回跳地址: 取反代透传的协议与浏览器看到的 Host, 前缀缺省按
    网关约定 /sigmaflow。
    """
    proto = request.url.scheme or "http"
    forwarded = str(request.headers.get("x-forwarded-proto") or "").split(",")[0]
    forwarded = forwarded.strip().lower()
    if forwarded:
        proto = forwarded
    host = request.headers.get("host") or "localhost"
    prefix = str(request.headers.get("x-forwarded-prefix") or "").strip()
    if not prefix:
        prefix = "/sigmaflow"  # 网关约定路径; 例外场景用 redirect_base 覆盖
    return f"{proto}://{host}{prefix}"


def _wechat_redirect_uri(request: Any) -> str:
    """OAuth return address; redirect_base in wechat.json wins over heuristics."""
    cfg = _load_wechat_config()
    base = str(cfg.get("redirect_base") or "").strip()
    if base:
        return base.rstrip("/") + "/"
    return _request_base_url(request) + "/science/"


def _wechat_qrconnect_url(request: Any) -> str:
    """Build the WeChat QR page URL; issues a one-shot state for CSRF checks."""
    state = secrets.token_urlsafe(16)
    now = time.time()
    with _WECHAT_STATE_LOCK:
        for key in [k for k, exp in _WECHAT_STATES.items() if exp < now]:
            _WECHAT_STATES.pop(key, None)
        _WECHAT_STATES[state] = now + _WECHAT_STATE_TTL
    redirect = _wechat_redirect_uri(request)
    query = urllib.parse.urlencode(
        {
            "appid": _wechat_appid(),
            "redirect_uri": redirect,
            "response_type": "code",
            "scope": "snsapi_login",
            "state": state,
        }
    )
    return "https://open.weixin.qq.com/connect/qrconnect?" + query + "#wechat_redirect"


def _wechat_consume_state(state: str) -> bool:
    """Accept a pending state exactly once within its TTL."""
    with _WECHAT_STATE_LOCK:
        expiry = _WECHAT_STATES.pop(state or "", None)
    return bool(expiry and expiry >= time.time())


def _wechat_fetch_json(url: str) -> dict:
    """Minimal timed GET returning parsed JSON; failures become empty dicts."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "SigmaFlow-Science"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        return {}


def _wechat_account_name(users: dict, key_union: str) -> str:
    """Unique account name derived from the stable WeChat identity key."""
    base = "wx_" + hashlib.sha256(key_union.encode("utf-8")).hexdigest()[:8]
    name = base
    n = 2
    while name in users:
        name = f"{base}_{n}"
        n += 1
    return name
