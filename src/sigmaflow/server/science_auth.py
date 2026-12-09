"""认证域: 用户注册表+会话令牌+微信扫码登录.

由 science.py 路由层调用; _ensure_user_data 因跨界 seed skills 保留在 science.py。"""

import errno
import fcntl
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import uuid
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
# 进程内缓存(底座快照/日志重放/名字集合)的读改写锁. 令牌校验(_user_from_token)现在
# 也要查名字集合, 而它会被线程池里的同步依赖(admin 路由的 _AdminGate 是 def)调用,
# 与事件循环线程并发: 没有锁时 _LOG_REPLAY["sig"] 可能在一行代码之间被另一线程置空.
# 只护内存里的缓存更新与紧随其后的增量读, 从不跨进程锁等待.
_CACHE_LOCK = threading.RLock()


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
    with _CACHE_LOCK:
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
    # 账号表文件只给服务账号自己读(0o600; umask 再收紧也只会更严)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.close(fd)
    os.replace(tmp, path)


def _log_entries() -> list:
    """增量重放日志: 只读上次偏移之后新增的完整行。

    用 (ino, size) 判定: size 变大且 inode 不变 → 接着读; 否则(被 compaction
    重写过)整体重放。半行(另一进程正写到一半)留到下次。
    """
    with _CACHE_LOCK:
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
    # 0o600: 账号表(含密码哈希)与日志只给服务账号自己读
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)
    global _REGISTRY_VERSION
    _REGISTRY_VERSION += 1
    with _CACHE_LOCK:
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
        with _CACHE_LOCK:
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
    with _CACHE_LOCK:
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
    with _CACHE_LOCK:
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
        with _CACHE_LOCK:
            _LOG_REPLAY.update({"sig": None, "offset": 0, "entries": []})
        return len(users)


def _save_users(users: dict) -> None:
    path = _users_registry_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # tmp 名带 pid: 多 worker 共用 users.json.tmp 会让两路写互相截断
    tmp = f"{path}.{os.getpid()}.tmp"
    # 0o600: 账号表(含密码哈希)只给服务账号自己读
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(users, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _hash_password(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000).hex()


def _weak_hash_placeholder(password: str) -> str:
    """账号不存在时也跑一遍等价的 PBKDF2, 抹平登录响应的时间差(用户名枚举侧信道).

    返回值没人用, 只为了让"用户不存在"和"密码错误"花一样的时间。单独成函数是为了
    测试能盯住它: 直接调 _hash_password 会被别处的调用掩盖。
    """
    return _hash_password(str(password or ""), b"\x00" * 16)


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


_SECRET_PERMS_FIXED = False


def _session_secret() -> bytes:
    """Stable HMAC secret persisted in the shared data root.

    首次生成必须在排他锁里做: 多 worker 同时启动时, 若各自生成一份再 rename,
    后写者会覆盖先写者 —— 于是先拿到 cookie 的 worker 签出的令牌, 在另一个
    worker 上验签失败, 表现为"登录成功, 下一个请求 401", 且只有一部分概率。

    文件权限 0o600: 拿到这把密钥就能给任意账号(含管理员)签会话 —— 它等同于
    服务账号的全部权限, 不能让同机其他系统用户可读(数据根目录默认 0755)。
    """
    path = os.path.join(_science_data_root(), "session_secret")
    global _SECRET_PERMS_FIXED
    state, value = _probe_session_secret(path)
    if state == "unreadable":
        # 绝不在这里生成新密钥: 覆盖它会当场作废所有人的会话(实测过一次 ——
        # 宿主账号跑运维脚本时读到 EACCES, 旧实现在锁里又写了一把新的)。
        raise RuntimeError(
            "会话签名密钥存在但当前进程读不出来(%s: %s)。"
            "请以服务账号运行, 或把密钥属主改成运行身份"
            "(sudo chown <运行账号> %s); 不要用别的账号覆盖它。" % (path, value, path)
        )
    if state == "empty":
        raise RuntimeError(
            "会话签名密钥文件为空(%s)。删除它可让服务重新生成, "
            "但那会让现有会话全部失效。" % path
        )
    if value:
        if not _SECRET_PERMS_FIXED:
            # 旧部署落盘的是 0644: 每个进程首次读到时收一次口(一次 chmod, 不进热路径)
            _SECRET_PERMS_FIXED = True
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        return value.encode("utf-8")
    try:
        os.makedirs(_science_data_root(), exist_ok=True)
        fd = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return secrets.token_hex(32).encode("utf-8")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        # 拿到锁后重读: 另一个进程可能刚写好了。这里同样只在"确实不存在"时往下走,
        # 读得到但读不出来一律按上面处理(否则锁里又会生成一把新密钥)
        state, value = _probe_session_secret(path)
        if state == "unreadable":
            raise RuntimeError(
                "会话签名密钥存在但当前进程读不出来(%s: %s)。"
                "请以服务账号运行, 或把密钥属主改成运行身份"
                "(sudo chown <运行账号> %s); 不要用别的账号覆盖它。"
                % (path, value, path)
            )
        if value:
            return value.encode("utf-8")
        value = secrets.token_hex(32)
        try:
            tmp = f"{path}.{os.getpid()}.tmp"
            # O_CREAT 带 0o600: 不能用 open("w") —— 那样落盘是 0644(umask 022)
            sfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(sfd, "w", encoding="utf-8") as fh:
                fh.write(value)
            os.replace(tmp, path)
            _SECRET_PERMS_FIXED = True
        except OSError:
            pass
        return value.encode("utf-8")
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _probe_session_secret(path: str) -> tuple:
    """读密钥并**区分"不存在"与"存在但读不出来"**。

    返回 ``(state, value)``, state ∈ {"ok", "missing", "unreadable", "empty"}。

    这个区分是安全属性, 不是为了报错好看: 旧实现把"读不出来"和"没有文件"混为
    一谈, 于是下面这条路径真的发生过 ——

      宿主账号跑运维/测试脚本 → 进程没有读权限(EACCES, 数据根 0775 但密钥 0600
      且属主是服务账号) → 旧实现认为"没有密钥" → 在排他锁里生成一把新的并
      os.replace 覆盖 → 线上一瞬间所有人的 Cookie 验签失败, 全部掉线。

    降权(H1)之后这个混用一定会被踩到, 所以"存在却读不出来"必须是硬错误。
    """
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return "missing", ""
    except OSError as exc:  # EACCES/EPERM/ELOOP/...
        return "unreadable", errno.errorcode.get(exc.errno, str(exc))
    try:
        data = os.read(fd, 4096)
    except OSError as exc:
        return "unreadable", errno.errorcode.get(exc.errno, str(exc))
    finally:
        os.close(fd)
    text = data.decode("utf-8", "replace").strip()
    return ("ok", text) if text else ("empty", "")


def _read_session_secret(path: str) -> str:
    """读会话签名密钥。

    这个函数在每次令牌校验(每个带登录态的请求)里都被调用, 所以写法要紧: 用
    os.open/os.read 直接读字节, 比文本模式的 open() 快一半以上(实测 17.6 ->
    8.3 us), 省下的时间用来抵掉 _user_from_token 里"账号仍存在"检查的开销。

    **不做缓存**是有意的: 这台机器的文件系统时间戳粒度是秒级以内但粗糙的,
    同长度原地改写后 (ino, size, mtime) 可以完全不变(实测连续 5 次改写只得到
    1 个 mtime 值), 按 stat 签名缓存会把改写后的新密钥挡在缓存之外。密钥
    必须每次都从磁盘读 —— 轮换要立刻生效, 这比几微秒重要。
    """
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return ""
    try:
        data = os.read(fd, 4096)
    except OSError:
        return ""
    finally:
        os.close(fd)
    return data.decode("utf-8", "replace").strip()


# ------------------------------------------------- 会话版本号(登出/改密即失效)
#
# 会话令牌是无状态 HMAC, 签名一旦发出就没法收回 —— 渗透测试里"登出只清浏览器
# cookie, 服务端会话仍然有效"正是这个原因。这里给每个用户记一个会话版本号:
# 令牌里带签发时的版本, 登出/改密时自增, 旧令牌随即作废(所有设备一起失效)。
#
# 落盘只在自增时发生(读路径默认 0, 文件不存在也不写), 按文件 mtime+大小缓存。
# 多 worker 共享同一份文件: 自增在跨进程锁内做"读-加一-原子替换", 版本号只增不减。
_SESSION_VER_TTL = 2.0
# 缓存按"文件路径 + mtime + 大小"作键: 只按 mtime/大小会在换了数据根(测试、
# 多套部署共进程)后认错文件 —— 两个不同文件撞上同一签名时, 读到的是别人的版本号,
# 已签发的会话会被误判为"已登出"。
_session_ver_cache = {"path": "", "sig": None, "data": {}, "at": 0.0}
_session_ver_lock = threading.Lock()


def _session_versions_path() -> str:
    return os.path.join(_science_data_root(), "session-epochs.json")


def _session_epochs() -> dict:
    """{用户: 版本号}; 文件不存在/损坏按空表(全部为 0)。"""
    path = _session_versions_path()
    try:
        st = os.stat(path)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    now = time.time()
    cached = _session_ver_cache
    if (
        cached["path"] == path
        and cached["sig"] == sig
        and now - cached["at"] < _SESSION_VER_TTL
    ):
        return cached["data"]
    data: dict = {}
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict):
            for k, v in raw.items():
                try:
                    data[str(k)] = max(0, int(v))
                except (TypeError, ValueError):
                    continue
    except Exception:
        data = {}
    cached.update({"path": path, "sig": sig, "data": data, "at": now})
    return data


def _session_ver(user: str) -> int:
    return int(_session_epochs().get(user) or 0)


def _bump_session_ver(user: str) -> int:
    """把某用户的会话版本号加一(登出/改密): 已签发的旧令牌立刻失效。"""
    if not user:
        return 0
    path = _session_versions_path()
    with _users_registry_guard():
        data = dict(_session_epochs())
        ver = int(data.get(user) or 0) + 1
        data[user] = ver
        # 只留最近 5000 个账号, 防止文件无限长(账号表本身也没这么大)
        if len(data) > 5000:
            keep = sorted(data.items(), key=lambda kv: kv[1], reverse=True)[:5000]
            data = dict(keep)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            os.replace(tmp, path)
        except OSError:
            pass
        _session_ver_cache.update(
            {"path": path, "sig": None, "data": data, "at": time.time()}
        )
    return ver


def _session_cookie_path() -> str:
    """会话 cookie 的 path: 部署声明了 publicPath 时限定在该子路径下.

    定义在 science.py(它按部署配置算), 这里按需转发一次 —— 认证域内签发 cookie
    的几处(登录/改密/注册/第三方)都走 :func:`_refresh_session_cookie`, 都得用同一个
    path, 否则两套部署会互相认为对方的登录态有效。
    """
    from .science import _session_cookie_path as _impl

    return _impl()


def _refresh_session_cookie(response, user: str) -> None:
    """签发当前版本的新会话 cookie(登录/改密/换发时用)。"""
    response.set_cookie(
        _session_cookie_name(),
        _session_token(user),
        max_age=_SESSION_TTL,
        httponly=True,
        samesite="lax",
        # HTTPS 下加 Secure(渗透测试 L1); 纯 HTTP 部署保持可用, 见 _session_cookie_secure
        secure=_session_cookie_secure(),
        path=_session_cookie_path(),
    )


def _session_cookie_secure() -> bool:
    """是否给会话 cookie 加 Secure: 有 HTTPS 入口(代理/部署声明)时才加.

    直接加 Secure 会让纯 HTTP 部署(如 :4110 直连)登录后拿不到 cookie, 所以由
    网关终结 TLS 时后端看到的是 http, 只能靠部署方声明: ``SIGMAFLOW_HTTPS=1``
    或部署配置 ``session.secureCookies: true``。**只在没有明文入口时才开** ——
    带上 Secure 的 cookie 在 http 页面里不会被发送, 明文入口会整个登不进去。
    """
    if str(os.environ.get("SIGMAFLOW_HTTPS") or "").strip() in ("1", "true", "yes"):
        return True
    try:
        from .science_deployment import current as _deploy

        return bool(_deploy().secure_cookies())
    except Exception:  # noqa: BLE001
        return False


# ------------------------------------------------- 登录失败锁定(M3)
#
# 无状态的最简实现: 每个 "账号" 与 "IP" 各记一条 (失败数, 首次失败时间, 锁定到)。
# 阈值内指数退避不必做到 —— 只需挡住无上限撞库: 账号维度 5 次/10 分钟, IP 维度
# 20 次/10 分钟, 触发后锁 5 分钟(期间正确密码也拒绝, 免得"猜对了就进")。
_LOGIN_MAX_USER = 5
# 来源地址维度只挡"一台机器横扫一堆账号"; 阈值不能太低 —— 反代没带
# X-Forwarded-For 时全站共用一个来源地址, 20 次就会把所有人挡在门外
_LOGIN_MAX_IP = 50
_LOGIN_WINDOW = 600.0
_LOGIN_LOCK = 300.0
_login_fails: dict = {}
_login_lock = threading.Lock()


def _login_key(kind: str, key: str) -> tuple:
    return (kind, str(key or "")[:80])


def _login_blocked(user: str, ip: str) -> float:
    """还要等几秒才能再试(0 = 未锁定)。"""
    now = time.time()
    with _login_lock:
        for kind, key in (
            ("u", user),
            ("i", ip),
        ):
            item = _login_fails.get(_login_key(kind, key))
            if item and item.get("until", 0) > now:
                return item["until"] - now
    return 0.0


def _note_failed_login(user: str, ip: str) -> None:
    now = time.time()
    with _login_lock:
        for kind, key, limit in (
            ("u", user, _LOGIN_MAX_USER),
            ("i", ip, _LOGIN_MAX_IP),
        ):
            k = _login_key(kind, key)
            item = _login_fails.get(k)
            if not item or now - item.get("at", 0) > _LOGIN_WINDOW:
                item = {"n": 0, "at": now, "until": 0.0}
            item["n"] = int(item.get("n", 0)) + 1
            if item["n"] >= limit:
                item["until"] = now + _LOGIN_LOCK
                item["n"] = 0
                item["at"] = now
            _login_fails[k] = item
        # 表过大时清掉早就过期的条目
        if len(_login_fails) > 20000:
            for k, v in list(_login_fails.items()):
                if now - v.get("at", 0) > _LOGIN_WINDOW and not v.get("until"):
                    _login_fails.pop(k, None)


def _clear_failed_logins(user: str, ip: str) -> None:
    with _login_lock:
        _login_fails.pop(_login_key("u", user), None)
        _login_fails.pop(_login_key("i", ip), None)


# ------------------------------------------------- 注册频率限制(C3)
#
# 公开注册默认关闭(见 Deployment.self_register); 开放时按 IP 限流, 免得一台机器
# 批量造号。窗口计数足够: 管理员审批/邀请制才是真正的入口控制。
_REGISTER_MAX_PER_HOUR = 10
_register_hits: dict = {}
_register_lock = threading.Lock()


def _register_rate_limited(ip: str) -> bool:
    now = time.time()
    key = str(ip or "")[:80]
    with _register_lock:
        item = _register_hits.get(key)
        if not item or now - item.get("at", 0) > 3600:
            return False
        return int(item.get("n", 0)) >= _REGISTER_MAX_PER_HOUR


def _note_register(ip: str) -> None:
    now = time.time()
    key = str(ip or "")[:80]
    with _register_lock:
        item = _register_hits.get(key)
        if not item or now - item.get("at", 0) > 3600:
            item = {"n": 0, "at": now}
        item["n"] = int(item.get("n", 0)) + 1
        _register_hits[key] = item
        if len(_register_hits) > 20000:
            for k, v in list(_register_hits.items()):
                if now - v.get("at", 0) > 3600:
                    _register_hits.pop(k, None)


# ------------------------------------------------- 密码强度(L2)
_WEAK_PASSWORDS = frozenset(
    {
        "123456",
        "1234567",
        "12345678",
        "123456789",
        "1234567890",
        "password",
        "passw0rd",
        "qwerty",
        "qwertyui",
        "abc123",
        "111111",
        "000000",
        "888888",
        "666666",
        "iloveyou",
        "admin",
        "admin123",
        "root1234",
        "letmein",
        "welcome",
        "monkey",
        "dragon",
        "a1234567",
        "1qaz2wsx",
        "qazwsx",
        "zxcvbnm",
        "asdfgh",
        "654321",
        "666888",
        "woaini",
        "5201314",
    }
)


def _weak_password_error(password: str) -> str:
    """密码策略: 至少 8 位、不超过 128 位、不能全是同一个字符、不在弱口令表里。

    返回中文错误文案; 空串表示合格。旧的"只校验 ≥6 位"实测接受 123456。
    """
    text = str(password or "")
    if len(text) < 8:
        return "密码至少 8 位"
    if len(text) > 128:
        return "密码不能超过 128 位"
    if len(set(text)) < 3:
        return "密码过于简单（字符种类太少）"
    if text.strip().lower() in _WEAK_PASSWORDS:
        return "该密码过于常见，请换一个"
    return ""


def _session_token(user: str) -> str:
    """Signed and expiring session token, given out as an HttpOnly cookie.

    载荷是 ``user.exp.ver.signature``: ``ver`` 是该用户当前的会话版本号, 登出/改密时
    自增, 于是所有已签发但未到期(7 天)的旧 cookie 当场失效 —— 渗透测试里"登出后用
    旧 Cookie 重放 /auth/me 仍返回 200"就是缺了这一段。改密同理(其他设备上的会话
    一并作废), 这也是改密应有的语义。
    """
    payload = f"{user}.{int(time.time()) + _SESSION_TTL}.{_session_ver(user)}"
    sig = hmac.new(
        _session_secret(), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"{payload}.{sig}"


def _user_from_token(token: str) -> str:
    """校验会话令牌: 签名 + 过期 + **账号仍存在** + **会话版本未作废**.

    令牌是无状态的, 删除账号不会动到已签发的令牌: 原先只验签名与过期, 被删
    用户的 cookie 在到期前(7 天)仍能通过所有鉴权面(router 守卫、WS、管理面、
    workspace 静态资源都在这里验), "删除账号"实际只拦住了重新登录。名字集合
    按日志 stat 签名缓存, 这里的存在性检查是 O(1)(稳态下只有两次 stat)。
    """
    try:
        user, exp, ver, sig = str(token).rsplit(".", 3)
        payload = f"{user}.{exp}.{ver}"
        expected = hmac.new(
            _session_secret(), payload.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        # compare_digest 对含非 ASCII 的 str 抛 TypeError —— 畸形 cookie 要按
        # "未登录"处理, 不能变成 500
        if not hmac.compare_digest(sig, expected):
            return ""
        if not exp.isdigit() or int(exp) < time.time():
            return ""
        if not ver.isdigit() or int(ver) != _session_ver(user):
            # 登出/改密时版本号自增: 旧令牌一律按未登录处理
            return ""
    except Exception:
        return ""
    if user not in _user_names():
        return ""
    return user


# 进程内 MCP 客户端调用本服务自带的回环 MCP 入口时带的内部令牌头。
#
# 这些入口不带 cookie(调用方是服务进程自己), 以前只凭"来源是不是回环地址"放行。
# 但服务跑在反向代理后面, 应用看到的来源地址永远是回环 —— 任何外部请求都满足
# 这个条件, 于是未登录就能调用工具(经本机代理实测: 未登录 initialize 返回 200)。
# 改为: 有效会话, 或带上这个由会话签名密钥派生的内部令牌, 二者其一。
_INTERNAL_TOKEN_HEADER = "X-SigmaFlow-Internal"
_INTERNAL_TOKEN_PURPOSE = b"sigmaflow-internal-mcp"
_INTERNAL_TOKEN_CACHE: Dict[str, str] = {"key": "", "token": ""}


def _internal_token() -> str:
    """进程内部令牌(用于服务自己发起的、不带会话的回环请求)。

    由会话签名密钥按用途派生: 不新增落盘秘密, 多 worker 之间天然一致, 会话
    密钥轮换时它随之失效。按密钥值缓存, 热路径上只是一次字典比较。
    """
    secret = _session_secret()  # bytes
    if _INTERNAL_TOKEN_CACHE["key"] and _INTERNAL_TOKEN_CACHE["key"] == secret:
        return _INTERNAL_TOKEN_CACHE["token"]
    token = hmac.new(secret, _INTERNAL_TOKEN_PURPOSE, hashlib.sha256).hexdigest()
    _INTERNAL_TOKEN_CACHE.update({"key": secret, "token": token})
    return token


def _internal_request(request: Any) -> bool:
    """请求是否带有效的内部令牌(常量时间比较)。"""
    try:
        presented = str(request.headers.get(_INTERNAL_TOKEN_HEADER) or "")
    except Exception:
        return False
    if not presented:
        return False
    return hmac.compare_digest(presented, _internal_token())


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


# ------------------------------------------------- 第三方登录 state 的浏览器绑定
#
# 服务端的一次性 state 只能防重放: 它不绑定发起登录的浏览器. 攻击者自己走一遍
# /start 拿到 state、在 IdP 侧登录拿到 code, 再把回跳链接(...?code=C&state=S)塞给
# 受害者, 受害者页面就会用攻击者的 code 换会话 —— 登录 CSRF, 受害者之后的全部
# 数据都落在攻击者账号里. 绑定办法: /start 下发一个 HttpOnly cookie 记住 state,
# 换票时要求请求同时持有它. cookie 是无状态的, 多 worker 下照样成立.


def _oauth_state_cookie_name(kind: str) -> str:
    """绑定 cookie 名: 随会话 cookie 的前缀规则走(同域多套部署互不串)."""
    return _session_cookie_name() + "_" + kind


def _bind_oauth_state(
    response: Any, kind: str, state: str, ttl: float, path: str
) -> None:
    response.set_cookie(
        _oauth_state_cookie_name(kind),
        state,
        max_age=int(ttl),
        httponly=True,
        samesite="lax",  # IdP 回跳是顶层 GET, Lax cookie 随之发送
        secure=_session_cookie_secure(),
        path=path,
    )


def _oauth_state_bound(request: Any, kind: str, state: str) -> bool:
    """换票请求是否来自发起登录的那个浏览器(其绑定 cookie == 请求里的 state)."""
    try:
        bound = str(request.cookies.get(_oauth_state_cookie_name(kind)) or "")
    except Exception:
        bound = ""
    state = str(state or "")
    if not (bound and state and bound.isascii() and state.isascii()):
        return False
    return hmac.compare_digest(bound, state)


def _user_data_dir(user: str) -> str:
    """Storage root for the given user's configs; common layout when single."""
    if not _multi_user():
        return _science_data_root()
    return os.path.join(_science_data_root(), "users", str(user)[:64])


def _user_science_root() -> str:
    """Per-request storage root for user-scoped config files."""
    return _user_data_dir(_current_user())


_WECHAT_STATE_TTL = 300.0
_WECHAT_STATE_KIND = "wechat"  # state 绑定 cookie 的名字后缀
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


def _wechat_qrconnect_url(request: Any) -> tuple:
    """Build the WeChat QR page URL; returns (url, one-shot state) for CSRF checks."""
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
    return (
        "https://open.weixin.qq.com/connect/qrconnect?" + query + "#wechat_redirect",
        state,
    )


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
