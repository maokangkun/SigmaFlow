"""跨进程共享的限流计数(数据根下一个 JSON + flock).

为什么需要它: 线上是 ``--workers 16`` 的分片部署(见 science_workers.py), 请求按
**会话 cookie 里的用户名**哈希粘到固定 worker。但登录、注册、发验证码这三件事都
发生在**建立会话之前** —— 请求被轮询摊到 16 个 worker, 于是任何"进程内字典"实现的
限流, 实际阈值都是配置值 × 16:

  * M3 账号锁定 5 次 → 实测可试 80 次
  * C3 注册限流 10 次/时 → 可造 160 个号
  * 短信验证码 单号 10 / 单 IP 20 / 全站 300 → 分别放大到 160 / 320 / 4800
    (最后一条直接决定账单上限)

这里把计数放进数据根下的一个 JSON, 每次操作 flock 独占 → 读 → 改 → 原子替换 →
解锁。认证类接口的 QPS 是个位数, 这点 I/O 远小于一次 PBKDF2(实测 66 ms)。

接口刻意做小, 三种用法覆盖现有全部场景:

    hit(scope, key, limit, window, lock_for)  # 计数 +1, 返回 (允许, 还要等几秒)
    blocked(scope, key)                       # 只查是否在锁定期内, 不计数
    clear(scope, key)                         # 登录成功后清掉失败计数

窗口是滑动语义的近似: 条目记录"首次计数时间 at", 超过 window 就重置。这足以挡住
撞库/刷短信, 不需要精确的滑动窗口。
"""

import errno
import fcntl
import hashlib
import json
import os
import time
import uuid

from typing import Any, Dict, Tuple

from .science_common import _science_data_root

# 单次持久化里保留的最大条目数: 超过就整体清一次过期项, 仍超则丢弃最旧的。
_MAX_ENTRIES = 20000
_STATE_FILE = "ratelimit.json"


def _paths() -> Tuple[str, str]:
    root = _science_data_root()
    return (
        os.path.join(root, _STATE_FILE),
        os.path.join(root, _STATE_FILE + ".lock"),
    )


def _load(path: str) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        # 文件损坏按空表处理: 限流宁可短暂失效, 也不能把登录整个挡死
        pass
    return {}


def _save(path: str, data: Dict[str, Any]) -> None:
    """原子写, 且**显式 0o600**。

    用 open("w") 会按 umask(022) 落成 0644 —— 数据根是 0775, 于是同机任何账号都能
    读到计数表里的 key。而 OTP 的 key 就是手机号, 那不是"计数器"而是个人信息。
    同理 key 本身在落盘前先做 sha256(见 _key), 即便权限将来被改错也不落明文。
    """
    tmp = "%s.%d.%s.tmp" % (path, os.getpid(), uuid.uuid4().hex[:8])
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


class _Locked:
    """持有 flock 的上下文; 拿不到锁时降级为"不计数"(可用性优先)。"""

    def __init__(self) -> None:
        self._data_path, self._lock_path = _paths()
        self._fd = -1
        self.data: Dict[str, Any] = {}
        self.ok = False

    def __enter__(self) -> "_Locked":
        try:
            os.makedirs(os.path.dirname(self._lock_path), exist_ok=True)
            self._fd = os.open(self._lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(self._fd, fcntl.LOCK_EX)
        except OSError:
            return self
        self.ok = True
        self.data = _load(self._data_path)
        return self

    def __exit__(self, *exc: Any) -> None:
        try:
            if self.ok:
                _save(self._data_path, self.data)
        finally:
            if self._fd >= 0:
                try:
                    fcntl.flock(self._fd, fcntl.LOCK_UN)
                finally:
                    os.close(self._fd)
        return None


def _bucket(data: Dict[str, Any], scope: str) -> Dict[str, Any]:
    bucket = data.get(scope)
    if not isinstance(bucket, dict):
        bucket = {}
        data[scope] = bucket
    return bucket


def _prune(bucket: Dict[str, Any], window: float, now: float) -> None:
    stale = [
        k
        for k, v in bucket.items()
        if isinstance(v, dict)
        and now - float(v.get("at", 0)) > window
        and float(v.get("until", 0)) <= now
    ]
    for k in stale:
        bucket.pop(k, None)
    if len(bucket) > _MAX_ENTRIES:
        ordered = sorted(
            bucket.items(), key=lambda kv: float((kv[1] or {}).get("at", 0))
        )
        for k, _ in ordered[: len(bucket) - _MAX_ENTRIES]:
            bucket.pop(k, None)


def _key(key: Any) -> str:
    """计数键 → 落盘键。

    取 sha256 前 24 位而不是原文: OTP 的键是手机号, 而这张表会落盘。哈希之后
    文件里没有任何个人信息, 也省掉了"哪天权限被改错"这种失手。计数是按 key 精确
    聚合的, 哈希不影响语义(不需要可读性, snapshot() 只给条目数)。
    """
    raw = str(key or "").encode("utf-8", "replace")
    return hashlib.sha256(raw).hexdigest()[:24]


def hit(
    scope: str,
    key: Any,
    limit: int,
    window: float,
    lock_for: float = 0.0,
) -> Tuple[bool, float]:
    """在 scope/key 上计数 +1; 返回 (是否允许, 拒绝时还要等几秒)。

    允许时计数已经加上(调用方不需要再记一次)。达到 limit 后:
      * lock_for > 0: 锁到 now+lock_for, 期间一律拒绝(正确密码也拒绝)
      * lock_for == 0: 仅在 window 内拒绝(滑动窗口语义)
    """
    now = time.time()
    k = _key(key)
    with _Locked() as st:
        if not st.ok:
            return True, 0.0  # 拿不到锁: 放行, 不把认证整个挡死
        bucket = _bucket(st.data, scope)
        _prune(bucket, window, now)
        item = bucket.get(k)
        if not isinstance(item, dict) or now - float(item.get("at", 0)) > window:
            item = {"n": 0, "at": now, "until": 0.0}
        until = float(item.get("until", 0))
        if until > now:
            return False, until - now
        item["n"] = int(item.get("n", 0)) + 1
        if int(item["n"]) > limit:
            item["until"] = now + (lock_for if lock_for > 0 else 0.0)
            item["n"] = 0
            item["at"] = now
            bucket[k] = item
            return False, lock_for if lock_for > 0 else max(1.0, window)
        bucket[k] = item
        return True, 0.0


def note_failure(
    scope: str, key: Any, limit: int, window: float, lock_for: float
) -> bool:
    """记一次失败; 第 ``limit`` 次失败时上锁 ``lock_for`` 秒。返回"刚上锁"。

    与 ``hit`` 的区别在边界: 这里是 ``n >= limit`` 就锁 —— 调用方在**验证密码
    之前**查 ``blocked()``, 所以"允许 5 次失败、第 6 次拒绝"正好由
    ``limit=5`` 表达(第 5 次失败时上锁, 第 6 次请求被 blocked 挡下)。
    """
    now = time.time()
    with _Locked() as st:
        if not st.ok:
            return False
        bucket = _bucket(st.data, scope)
        _prune(bucket, window, now)
        item = bucket.get(_key(key))
        if not isinstance(item, dict) or now - float(item.get("at", 0)) > window:
            item = {"n": 0, "at": now, "until": 0.0}
        item["n"] = int(item.get("n", 0)) + 1
        if int(item["n"]) >= limit:
            item["until"] = now + lock_for
            item["n"] = 0
            item["at"] = now
            bucket[_key(key)] = item
            return True
        bucket[_key(key)] = item
        return False


def blocked(scope: str, key: Any) -> float:
    """只查锁定期, 不计数; 返回还要等几秒(0 = 未锁)。"""
    now = time.time()
    with _Locked() as st:
        if not st.ok:
            return 0.0
        item = _bucket(st.data, scope).get(_key(key))
        if isinstance(item, dict):
            until = float(item.get("until", 0))
            if until > now:
                return until - now
    return 0.0


def used(scope: str, key: Any, window: float) -> int:
    """窗口内的计数(不修改状态), 给"每日上限"这类判定用。"""
    now = time.time()
    with _Locked() as st:
        if not st.ok:
            return 0
        item = _bucket(st.data, scope).get(_key(key))
        if not isinstance(item, dict):
            return 0
        if now - float(item.get("at", 0)) > window:
            return 0
        return int(item.get("n", 0))


def window_left(scope: str, key: Any, window: float) -> float:
    """当前窗口还剩几秒(0 = 没有计数或已过期)。用于"请 N 秒后再试"的提示。"""
    now = time.time()
    with _Locked() as st:
        if not st.ok:
            return 0.0
        item = _bucket(st.data, scope).get(_key(key))
        if not isinstance(item, dict):
            return 0.0
        left = float(item.get("at", 0)) + window - now
        return left if left > 0 else 0.0


def consume(scope: str, key: Any, limit: int, window: float) -> Tuple[bool, float]:
    """固定窗口配额: 没超额就 +1 并放行; 超额返回 (False, 距窗口重置的秒数)。

    与 ``hit`` 的区别是不设锁定期、且"第 limit+1 次"才拒绝 —— 适合"每号码每天 10
    条"这类配额。
    """
    now = time.time()
    with _Locked() as st:
        if not st.ok:
            return True, 0.0
        bucket = _bucket(st.data, scope)
        _prune(bucket, window, now)
        item = bucket.get(_key(key))
        if not isinstance(item, dict) or now - float(item.get("at", 0)) > window:
            item = {"n": 0, "at": now, "until": 0.0}
        n = int(item.get("n", 0))
        if n >= limit:
            return False, max(1.0, window - (now - float(item.get("at", 0))))
        item["n"] = n + 1
        bucket[_key(key)] = item
        return True, 0.0


def clear(scope: str, key: Any) -> None:
    with _Locked() as st:
        if not st.ok:
            return
        _bucket(st.data, scope).pop(_key(key), None)


def clear_all() -> None:
    """测试用: 清空共享计数文件。"""
    data_path, lock_path = _paths()
    for path in (data_path, lock_path):
        try:
            os.unlink(path)
        except OSError as exc:
            if exc.errno != errno.ENOENT:
                pass


def snapshot(scopes: Tuple[str, ...] = ()) -> Dict[str, int]:
    """各 scope 的条目数, 运维观察用(不含 key 明文)。"""
    with _Locked() as st:
        if not st.ok:
            return {}
        out: Dict[str, int] = {}
        for name, bucket in st.data.items():
            if scopes and name not in scopes:
                continue
            if isinstance(bucket, dict):
                out[name] = len(bucket)
        return out
