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


# 账号变更走追加日志: users.json 是"底座快照", users.json.log 是其后追加的
# (name, record) 覆盖记录(record=None 表示删除)。读 = 底座 + 重放日志。
#
# 为什么不用"整表重写": 实测 1159 个账号(214 KB)一次读改写 6.18 ms, 1000 人并发
# 注册时这段要持跨进程锁, 累计串行 6.2 s —— 相当于把多 worker 的线性度从
# 100% 压到 82%。append 单行只需几十微秒, 锁区间随之从毫秒降到微秒。
#
# 单次 os.write 配 O_APPEND 在 Linux 上对普通文件是原子的(POSIX 要求定位与写
# 为一个原子步骤), 因此"追加"本身不需要锁; 锁只用来串行化"查重 + 追加"。
_USERS_LOG_SUFFIX = ".log"
_LOG_REPLAY = {"sig": None, "offset": 0, "entries": []}


def _users_log_path() -> str:
    return _users_registry_path() + _USERS_LOG_SUFFIX


_BASE_CACHE = {"sig": None, "users": {}}


def _read_users_base() -> dict:
    """底座快照(带 stat 缓存)。

    改追加日志之后 users.json 只在 compaction 时变, 所以按 (ino,size,mtime)
    缓存解析结果: 否则每次注册都要解析 214 KB JSON —— 1000 次注册白烧 2~3 秒 CPU。
    """
    path = _users_registry_path()
    try:
        st = os.stat(path)
    except OSError:
        return {}
    sig = (st.st_ino, st.st_size, st.st_mtime_ns)
    cached = _BASE_CACHE.get("sig")
    if cached == sig:
        return _BASE_CACHE["users"]
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    users = data if isinstance(data, dict) else {}
    _BASE_CACHE.update({"sig": sig, "users": users})
    return users


def _log_stat_sig() -> tuple:
    """日志文件的缓存签名 (ino, size), 读不到时返回空元组。

    账号表的关键前提: **任何进程**追加都会改变它。名字集合与记录重放都用它
    判定失效 —— 只用进程内的 _REGISTRY_VERSION 会把别的 worker 刚写的账号
    当成不存在(多 worker 共享数据目录时实测可复现)。

    压缩用原子替换(新 inode), 所以"清空后又被别的进程写回来"不会让签名
    撞上旧值; 原地截断则可能(precision: ino 不变 + size 长回原值)。
    """
    try:
        st = os.stat(_users_log_path())
    except OSError:
        return ()
    return (st.st_ino, st.st_size)


def _reset_users_log() -> None:
    """原子清空追加日志(临时文件 + os.replace, 必然换 inode)。

    不能原地截断: 别的 worker 记着旧日志的 (ino, offset), 截断后再长回来会
    让它们按旧偏移接着读, 跳过新日志的开头 —— 那些账号就此从它们眼里消失。
    调用方需持有跨进程写锁。
    """
    path = _users_log_path()
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8"):
        pass
    os.replace(tmp, path)


def _log_entries() -> list:
    """增量重放日志: 只读上次偏移之后新增的完整行。

    用 (ino, size) 判定: size 变大且 inode 不变 → 接着读; 否则(被 compaction
    重写过)整体重放。半行(另一进程正写到一半)留到下次。
    """
    path = _users_log_path()
    try:
        st = os.stat(path)
    except OSError:
        _LOG_REPLAY.update({"sig": None, "offset": 0, "entries": []})
        return []
    sig = (st.st_ino, st.st_size)
    if _LOG_REPLAY["sig"] == sig:
        return _LOG_REPLAY["entries"]
    reuse = (
        _LOG_REPLAY["sig"] is not None
        and _LOG_REPLAY["sig"][0] == st.st_ino
        and st.st_size >= _LOG_REPLAY["offset"]
    )
    entries = _LOG_REPLAY["entries"] if reuse else []
    offset = _LOG_REPLAY["offset"] if reuse else 0
    try:
        with open(path, "rb") as fh:
            fh.seek(offset)
            tail = fh.read()
    except OSError:
        return entries
    cut = tail.rfind(b"\n")
    if cut < 0:
        # 还没有完整的一行: 保持原状, 不推进偏移
        _LOG_REPLAY.update({"sig": sig, "offset": offset, "entries": entries})
        return entries
    consumed = tail[: cut + 1]
    for line in consumed.splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and "n" in item:
            entries.append((str(item["n"]), item.get("r")))
    _LOG_REPLAY.update(
        {
            "sig": (st.st_ino, offset + len(consumed)),
            "offset": offset + len(consumed),
            "entries": entries,
        }
    )
    return entries


def append_user_record(name: str, record) -> None:
    """追加一条账号记录(record=None 即删除标记)。原子、无需持锁。"""
    path = _users_log_path()
    line = (
        json.dumps(
            {"n": str(name), "r": record}, ensure_ascii=False, separators=(",", ":")
        )
        + "\n"
    )
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)
    global _REGISTRY_VERSION
    _REGISTRY_VERSION += 1
    _LOG_REPLAY["sig"] = None  # 下次读重新增量(本进程刚写, 让 stat 判定)
    _maybe_compact_users_log()


def _maybe_compact_users_log(threshold: int = 512 * 1024) -> bool:
    """日志超过阈值就合并一次(调用方已持有写锁)。

    不做这件事的后果实测过: 日志涨到 1.46 MB 后, 每次注册都要重放 8000 条记录,
    注册 p50 从 0.26 s 涨到 1.7 s(并发下 27 s) —— 系统自己把自己拖慢。
    """
    try:
        if os.path.getsize(_users_log_path()) < threshold:
            return False
    except OSError:
        return False
    try:
        users = _load_users()
        _save_users(users)
        _reset_users_log()  # 原子替换: 换 inode 让所有 worker 整体重放
        global _REGISTRY_VERSION
        _REGISTRY_VERSION += 1
        _LOG_REPLAY.update({"sig": None, "offset": 0, "entries": []})
        return True
    except OSError:
        return False


_NAME_INDEX: dict = {"sig": None, "names": set()}
# 账号表变更计数: 本进程的 append/compaction 都 +1。注意它只反映**本进程**,
# 所以名字集合的缓存键必须是日志的 stat 签名(_log_stat_sig), 不能用它 ——
# 多 worker 下别的进程写的账号不会经过这里, 用它做键会把新账号当成不存在,
# 于是同名注册能通过查重并重复追加, 而重放是"后者覆盖", 结果改掉已有账号的
# 密码哈希。_REGISTRY_VERSION 保留给调用方做"本进程有变更"的判断。
_REGISTRY_VERSION = 0


def _user_names() -> set:
    """已存在的账号名集合(底座 key + 日志出现过的名字), O(1) 查重。

    注册是"名字是否存在"的问题, 不需要完整记录; 而 _load_users() 要解析底座、
    重放日志、复制上千条记录 —— 1000 并发注册时那是 O(n²)。

    缓存按日志 stat 签名失效(而不是进程内计数): 查重必须看见**任何进程**
    刚追加的账号, 否则锁内二次查重也拦不住跨进程的同名并发。
    """
    _read_users_base()  # 确保底座已解析并写入缓存
    sig = _log_stat_sig()
    if _NAME_INDEX["sig"] == sig:
        return _NAME_INDEX["names"]

    try:
        names = set(_BASE_CACHE["users"].keys())
    except Exception:
        names = set()
    for name, rec in _log_entries():
        if rec is None:
            names.discard(name)
        else:
            names.add(name)
    _NAME_INDEX.update({"sig": sig, "names": names})
    return names


def _load_users() -> dict:
    """底座快照 + 重放追加日志(覆盖语义, 删除标记生效)。"""
    users = dict(_read_users_base())
    for name, rec in _log_entries():
        if rec is None:
            users.pop(name, None)
        else:
            users[name] = rec
    return users


def compact_users_registry() -> int:
    """把追加日志并回 users.json 并清空日志(运维用, 需停机或低峰)。

    返回合并后的账号数。合并期间若有并发 append 会落在新日志里, 不会丢。
    """
    with _users_registry_guard():
        users = _load_users()
        _save_users(users)
        try:
            _reset_users_log()  # 原子替换, 不原地截断(见该函数说明)
        except OSError:
            pass
        global _REGISTRY_VERSION
        _REGISTRY_VERSION += 1
        _LOG_REPLAY.update({"sig": None, "offset": 0, "entries": []})
        return len(users)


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
