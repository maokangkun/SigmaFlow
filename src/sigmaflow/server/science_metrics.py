"""Science 运行指标: 访问日志(IP/UA/状态)、审计日志、主机健康快照。

为什么需要在服务端采集: 页面上的"IP 分布"没有现成数据源 —— 进程此前从不记录
客户端地址。这里用一层 HTTP 中间件按天聚合写入 ``<science_dir>/access.json``:

* 只保留最近 30 天, 每天最多 1000 个 IP(其余计入 other), 所以文件大小有上限;
* 内存里聚合、定时落盘(默认 20s)+ 停机落盘, 不为每个请求付磁盘 IO;
* 写盘失败绝不影响请求; 可用 ``SIGMAFLOW_ACCESS_LOG=0`` 整体关闭。

IP 取自 ``request.client.host``; 若直连对端是本机(反代场景, 如 Caddy/nginx),
则信任 ``X-Forwarded-For`` 的第一跳。不做地理定位: 那需要外部服务, 会把访问者
IP 发给第三方, 与"数据留在本机"的设定冲突。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

RETENTION_DAYS = 30
MAX_IPS_PER_DAY = 1000
FLUSH_INTERVAL = 20.0
_STARTED_AT = time.time()


# ---------------------------------------------------------------- 工具


def _data_root() -> str:
    from .science_common import _science_data_root

    return _science_data_root()


def _enabled() -> bool:
    return str(os.environ.get("SIGMAFLOW_ACCESS_LOG", "1")).strip().lower() not in (
        "0",
        "false",
        "no",
    )


def _day(ts: Optional[float] = None) -> str:
    return time.strftime(
        "%Y-%m-%d", time.localtime(ts if ts is not None else time.time())
    )


_IP_CHARS = re.compile(r"[^0-9A-Fa-f:.]")


def _trusted_peer(peer: str) -> bool:
    """反代可信对端: 回环或 RFC1918 私网(10/8、172.16/12、192.168/16).

    原先按 "172.2"/"172.3" 前缀匹配私网段, 把公网的 172.20-172.63 也算了进去 ——
    这些地址的直连客户端伪造 X-Forwarded-For 就能改写访问统计里的来源 IP。
    IPv4 映射地址(::ffff:a.b.c.d)按内嵌的 IPv4 判定。
    """
    if peer.startswith("::ffff:") and "." in peer:
        peer = peer[7:]
    if peer in ("127.0.0.1", "::1", "localhost"):
        return True
    if peer.startswith(("10.", "192.168.")):
        return True
    if peer.startswith("172."):
        parts = peer.split(".")
        if len(parts) == 4 and parts[1].isdigit():
            return 16 <= int(parts[1]) <= 31
    return False


def client_ip(request) -> str:
    """客户端地址: 直连对端, 或反代场景下 XFF 的第一跳。"""
    peer = ""
    try:
        peer = (request.client.host if request.client else "") or ""
    except Exception:
        peer = ""
    peer = peer.split("%")[0]  # 去掉链路本地的 scope id
    xff = ""
    try:
        xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    except Exception:
        xff = ""
    ip = (xff if (xff and _trusted_peer(peer)) else peer) or "-"
    if ip.startswith("::ffff:"):
        ip = ip[7:]
    # 只留 IP 字符集: XFF 的值是对端给的字符串, 原样落盘会在管理页的 IP 列表里回显
    ip = _IP_CHARS.sub("", ip)[:64]
    return ip or "-"


def _geo_dir() -> str:
    return os.path.join(_data_root(), "geo")


def _geo_db_path() -> str:
    """优先 SIGMAFLOW_GEOIP_DB, 其次 <science_dir>/geo/*.mmdb。"""
    explicit = os.environ.get("SIGMAFLOW_GEOIP_DB") or ""
    if explicit and os.path.isfile(explicit):
        return explicit
    folder = _geo_dir()
    try:
        for name in sorted(os.listdir(folder)):
            if name.endswith(".mmdb"):
                return os.path.join(folder, name)
    except OSError:
        pass
    return ""


_GEO_LOCK = threading.Lock()
_GEO_READER = None
_GEO_FAILED = False
_GEO_CACHE: Dict[str, dict] = {}
_GEO_CACHE_MAX = 5000


def geo_available() -> bool:
    return bool(_geo_db_path()) and not _GEO_FAILED


def _geo_reader():
    global _GEO_READER, _GEO_FAILED
    if _GEO_READER is not None or _GEO_FAILED:
        return _GEO_READER
    path = _geo_db_path()
    if not path:
        return None
    with _GEO_LOCK:
        if _GEO_READER is not None or _GEO_FAILED:
            return _GEO_READER
        try:
            import maxminddb

            _GEO_READER = maxminddb.open_database(path)
        except Exception:
            _GEO_FAILED = True
            _GEO_READER = None
    return _GEO_READER


def geo_lookup(ip: str) -> dict:
    """离线库查询: 返回 {country, countryName, region, city}; 查不到返回 {}。

    本机/内网地址直接跳过(库里本来也没有), 结果按 IP 缓存, 失败永久降级。
    """
    if not ip or ip == "-" or ip_kind(ip) != "public":
        return {}
    cached = _GEO_CACHE.get(ip)
    if cached is not None:
        return cached
    reader = _geo_reader()
    if reader is None:
        return {}
    out: dict = {}
    try:
        rec = reader.get(ip) or {}
        country = (rec.get("country") or {}).get("iso_code") or ""
        names = (rec.get("country") or {}).get("names") or {}
        city_names = (rec.get("city") or {}).get("names") or {}
        subs = rec.get("subdivisions") or []
        region = ""
        if subs:
            rn = subs[0].get("names") or {}
            region = rn.get("zh-CN") or rn.get("en") or ""
        if country:
            out = {
                "country": country,
                "countryName": names.get("zh-CN") or names.get("en") or country,
                "region": region,
                "city": city_names.get("zh-CN") or city_names.get("en") or "",
            }
    except Exception:
        out = {}
    if len(_GEO_CACHE) < _GEO_CACHE_MAX:
        _GEO_CACHE[ip] = out
    return out


def geo_status() -> dict:
    path = _geo_db_path()
    meta = {}
    reader = _geo_reader()
    if reader is not None:
        try:
            m = reader.metadata()
            meta = {"type": m.database_type, "built": int(m.build_epoch)}
        except Exception:
            meta = {}
    return {
        "available": reader is not None,
        "path": path,
        "bytes": (os.path.getsize(path) if path and os.path.isfile(path) else 0),
        "cached": len(_GEO_CACHE),
        **meta,
    }


def _file_sizes() -> Dict[str, int]:
    """统计导出文件与日志的磁盘占用, 用于判断是否需要清理."""
    out: Dict[str, int] = {}
    root = _data_root()
    for name in ("access.json", "audit.jsonl", "users.json"):
        try:
            out[name] = os.path.getsize(os.path.join(root, name))
        except Exception:
            out[name] = 0
    return out


def ip_kind(ip: str) -> str:
    """粗分类(替代地理定位): 本机 / 局域网 / 公网 / 未知。"""
    if ip in ("127.0.0.1", "::1", "-"):
        return "loopback"
    if ip.startswith(("10.", "192.168.", "127.")):
        return "lan"
    if ip.startswith("172."):
        try:
            second = int(ip.split(".")[1])
            if 16 <= second <= 31:
                return "lan"
        except Exception:
            pass
    if ":" in ip:
        return "lan" if ip.lower().startswith(("fe80", "fd", "fc")) else "public"
    return "public"


def ua_family(ua: str) -> str:
    s = (ua or "").lower()
    if not s:
        return "未知"
    for needle, label in (
        ("edg/", "Edge"),
        ("chrome/", "Chrome"),
        ("firefox/", "Firefox"),
        ("safari/", "Safari"),
        ("curl/", "curl"),
        ("python", "Python"),
        ("node", "Node"),
        ("bot", "Bot"),
        ("spider", "Bot"),
    ):
        if needle in s:
            return label
    return "其它"


def _category(path: str) -> str:
    if path.startswith("/api/") or "/api/" in path:
        return "api"
    if "/a/" in path or path.startswith("/science/a/"):
        return "static"
    return "page"


def _status_bucket(code: int) -> str:
    if code >= 500:
        return "5xx"
    if code >= 400:
        return "4xx"
    if code >= 300:
        return "3xx"
    return "2xx"


# ---------------------------------------------------------------- 访问聚合


class AccessLog:
    """按天聚合的访问统计(进程内 + 定时落盘)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._days: Dict[str, dict] = {}
        self._dirty = False
        self._last_flush = 0.0
        self._loaded = False

    # ---- 持久化
    def _path(self) -> str:
        return os.path.join(_data_root(), "access.json")

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            with open(self._path(), encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and isinstance(data.get("days"), dict):
                self._days = data["days"]
        except Exception:
            self._days = {}
        self._prune()

    def _prune(self) -> None:
        keys = sorted(self._days.keys())
        for key in keys[:-RETENTION_DAYS]:
            self._days.pop(key, None)

    def flush(self, force: bool = False) -> None:
        if not _enabled():
            return
        now = time.time()
        with self._lock:
            if not self._dirty and not force:
                return
            if not force and now - self._last_flush < FLUSH_INTERVAL:
                return
            self._last_flush = now
            self._dirty = False
            self._prune()
            # 多 worker 分片时每个进程只看到自己那部分请求: 落盘前先把磁盘上
            # 已有的计数**并入**本次快照, 否则后写的会把别人的统计整段抹掉。
            on_disk = self._read_named(self._path())
            if on_disk:
                self._merge_days(on_disk)
            payload = {"v": 1, "updated": int(now * 1000), "days": self._days}
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        # 序列化在锁内完成避免并发 record() 改写 _days; 临时文件名带 pid+随机串防同进程多线程互踩
        tmp = f"{self._path()}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            os.makedirs(os.path.dirname(tmp), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(raw)
            os.replace(tmp, self._path())
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            pass  # 统计失败不影响请求

    # ---- 多进程合并
    def _read_named(self, path: str) -> dict:
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            return {}
        days = data.get("days") if isinstance(data, dict) else None
        return days if isinstance(days, dict) else {}

    def _merge_days(self, other: dict) -> None:
        """把另一份按天聚合计数并入自身(只增不减, 幂等)。"""
        for day, ob in (other or {}).items():
            if not isinstance(ob, dict):
                continue
            mine = self._days.setdefault(
                day,
                {
                    "hits": 0,
                    "ips": {},
                    "ipsOther": 0,
                    "users": {},
                    "status": {"2xx": 0, "3xx": 0, "4xx": 0, "5xx": 0},
                    "kinds": {"page": 0, "api": 0, "static": 0},
                    "hours": [0] * 24,
                    "ua": {},
                    "errors": {},
                },
            )
            mine["hits"] = max(int(mine.get("hits") or 0), int(ob.get("hits") or 0))
            mine["ipsOther"] = max(
                int(mine.get("ipsOther") or 0), int(ob.get("ipsOther") or 0)
            )
            for key in ("ips", "users", "ua", "errors"):
                src = ob.get(key) or {}
                if not isinstance(src, dict):
                    continue
                dst = mine.setdefault(key, {})
                for k, v in src.items():
                    try:
                        dst[k] = max(int(dst.get(k) or 0), int(v or 0))
                    except (TypeError, ValueError):
                        dst.setdefault(k, v)
            for key in ("status", "kinds"):
                src = ob.get(key) or {}
                if not isinstance(src, dict):
                    continue
                dst = mine.setdefault(key, {})
                for k, v in src.items():
                    try:
                        dst[k] = max(int(dst.get(k) or 0), int(v or 0))
                    except (TypeError, ValueError):
                        pass
            src_hours = ob.get("hours") or []
            if isinstance(src_hours, list):
                dst_hours = mine.setdefault("hours", [0] * 24)
                for i, v in enumerate(src_hours[:24]):
                    try:
                        dst_hours[i] = max(int(dst_hours[i] or 0), int(v or 0))
                    except (TypeError, ValueError):
                        pass

    # ---- 记录
    def record(
        self, ip: str, path: str, status: int, user: str = "", ua: str = ""
    ) -> None:
        if not _enabled():
            return
        self._load()
        now = time.time()
        day = _day(now)
        with self._lock:
            bucket = self._days.get(day)
            if bucket is None:
                bucket = {
                    "hits": 0,
                    "ips": {},
                    "ipsOther": 0,
                    "users": {},
                    "status": {"2xx": 0, "3xx": 0, "4xx": 0, "5xx": 0},
                    "kinds": {"page": 0, "api": 0, "static": 0},
                    "hours": [0] * 24,
                    "ua": {},
                    "errors": {},
                }
                self._days[day] = bucket
            bucket["hits"] += 1
            bucket["status"][_status_bucket(status)] += 1
            bucket["kinds"][_category(path)] += 1
            bucket["hours"][int(time.localtime(now).tm_hour)] += 1
            if user:
                bucket["users"][user] = bucket["users"].get(user, 0) + 1
            fam = ua_family(ua)
            bucket["ua"][fam] = bucket["ua"].get(fam, 0) + 1
            entry = bucket["ips"].get(ip)
            if entry is None and len(bucket["ips"]) >= MAX_IPS_PER_DAY:
                bucket["ipsOther"] += 1
            else:
                if entry is None:
                    entry = {
                        "hits": 0,
                        "first": int(now * 1000),
                        "last": 0,
                        "users": {},
                        "ua": {},
                        "errs": 0,
                    }
                    # 首次看到这个 IP: 顺手查一次离线库(结果按 IP 缓存)
                    geo = geo_lookup(ip)
                    if geo:
                        entry["geo"] = geo
                    bucket["ips"][ip] = entry
                entry["hits"] += 1
                entry["last"] = int(now * 1000)
                if status >= 400:
                    entry["errs"] += 1
                    # 旧档里的日桶没有 errors 键(该字段后加)，用 setdefault 兼容
                    errs = bucket.setdefault("errors", {})
                    if len(errs) < 60:
                        ekey = "%d %s" % (status, path[:80])
                        errs[ekey] = errs.get(ekey, 0) + 1
                if user:
                    entry["users"][user] = entry["users"].get(user, 0) + 1
                entry["ua"][fam] = entry["ua"].get(fam, 0) + 1
            self._dirty = True
        self.flush()

    # ---- 查询
    def summary(self, days: int = 30) -> Dict[str, Any]:
        self._load()
        self.flush(force=True)
        with self._lock:
            keys = sorted(self._days.keys())[-days:]
            series: List[dict] = []
            ips_all: Dict[str, dict] = {}
            ua_all: Dict[str, int] = {}
            kinds = {"page": 0, "api": 0, "static": 0}
            status = {"2xx": 0, "3xx": 0, "4xx": 0, "5xx": 0}
            hits = 0
            users: Dict[str, int] = {}
            hours = [0] * 24
            other = 0
            for key in keys:
                b = self._days[key]
                hits += b["hits"]
                other += b.get("ipsOther", 0)
                for k in kinds:
                    kinds[k] += b["kinds"].get(k, 0)
                for k in status:
                    status[k] += b["status"].get(k, 0)
                for i, v in enumerate(b.get("hours") or []):
                    hours[i] += v
                for fam, cnt in (b.get("ua") or {}).items():
                    ua_all[fam] = ua_all.get(fam, 0) + cnt
                for name, cnt in (b.get("users") or {}).items():
                    users[name] = users.get(name, 0) + cnt
                for ip, e in (b.get("ips") or {}).items():
                    agg = ips_all.get(ip)
                    if agg is None:
                        agg = {
                            "ip": ip,
                            "hits": 0,
                            "errs": 0,
                            "first": e.get("first") or 0,
                            "last": 0,
                            "users": {},
                            "ua": {},
                            # 地理信息存在首次见到该 IP 的日桶里,
                            # 汇总时必须带上, 否则上层拿不到
                            "geo": e.get("geo") or {},
                        }
                        ips_all[ip] = agg
                    agg["hits"] += e.get("hits", 0)
                    agg["errs"] += e.get("errs", 0)
                    agg["last"] = max(agg["last"], e.get("last") or 0)
                    if e.get("first"):
                        agg["first"] = min(agg["first"] or e["first"], e["first"])
                    for name, cnt in (e.get("users") or {}).items():
                        agg["users"][name] = agg["users"].get(name, 0) + cnt
                    for fam, cnt in (e.get("ua") or {}).items():
                        agg["ua"][fam] = agg["ua"].get(fam, 0) + cnt
                    if not agg.get("geo") and e.get("geo"):
                        agg["geo"] = e["geo"]
                series.append(
                    {
                        "date": key,
                        "hits": b["hits"],
                        "uv": len(b.get("ips") or {}) + (1 if b.get("ipsOther") else 0),
                        "errors": b["status"].get("4xx", 0) + b["status"].get("5xx", 0),
                    }
                )
            top_ip = []
            for agg in ips_all.values():
                agg["kind"] = ip_kind(agg["ip"])
                agg["uaTop"] = sorted(
                    agg["ua"].items(), key=lambda x: x[1], reverse=True
                )[:1]
                agg["ua"] = dict(
                    sorted(agg["ua"].items(), key=lambda x: x[1], reverse=True)[:4]
                )
                top_ip.append(agg)
            top_ip.sort(key=lambda x: x["hits"], reverse=True)
            err_paths: Dict[str, int] = {}
            countries: Dict[str, int] = {}
            cities: Dict[str, int] = {}
            geo_ips = 0
            for agg in ips_all.values():
                geo = agg.get("geo") or {}
                if not geo:
                    continue
                geo_ips += 1
                cname = geo.get("countryName") or geo.get("country") or "?"
                countries[cname] = countries.get(cname, 0) + agg["hits"]
                city = geo.get("city") or ""
                if city:
                    label = (
                        city
                        if not geo.get("region")
                        else "%s·%s" % (geo.get("region"), city)
                    )
                    cities[label] = cities.get(label, 0) + agg["hits"]
            for key in keys:
                for k, v in (self._days[key].get("errors") or {}).items():
                    err_paths[k] = err_paths.get(k, 0) + v
            total_err = status["4xx"] + status["5xx"]
            return {
                "enabled": _enabled(),
                "totals": {
                    "hits": hits,
                    "ips": len(ips_all) + (1 if other else 0),
                    "ipsOther": other,
                    "errorRate": round(total_err / hits * 100, 2) if hits else 0.0,
                    "days": len(keys),
                },
                "status": status,
                "kinds": kinds,
                "ua": sorted(
                    ({"family": k, "hits": v} for k, v in ua_all.items()),
                    key=lambda x: x["hits"],
                    reverse=True,
                ),
                "hours": hours,
                "series": series,
                "topIps": top_ip[:40],
                "activeUsers": sorted(
                    ({"user": k, "hits": v} for k, v in users.items()),
                    key=lambda x: x["hits"],
                    reverse=True,
                )[:20],
                "topErrors": sorted(
                    ({"path": k, "hits": v} for k, v in err_paths.items()),
                    key=lambda x: x["hits"],
                    reverse=True,
                )[:20],
                "storage": _file_sizes(),
                "countries": sorted(
                    ({"name": k, "hits": v} for k, v in countries.items()),
                    key=lambda x: x["hits"],
                    reverse=True,
                )[:15],
                "cities": sorted(
                    ({"name": k, "hits": v} for k, v in cities.items()),
                    key=lambda x: x["hits"],
                    reverse=True,
                )[:15],
                "geo": {**geo_status(), "located": geo_ips},
            }


ACCESS = AccessLog()


# ---------------------------------------------------------------- 审计

AUDIT_MAX_LINES = 2000


def audit_path() -> str:
    return os.path.join(_data_root(), "audit.jsonl")


def audit(event: str, actor: str = "", target: str = "", detail: str = "") -> None:
    """记一条管理操作. 只追加, 超过上限时截半保留最新."""
    # target 含 URL 路径参数(如 project_id), actor/target/event 都按字段截断再落盘
    record = {
        "at": int(time.time() * 1000),
        "event": str(event or "")[:64],
        "actor": str(actor or "")[:64],
        "target": str(target or "")[:200],
        "detail": str(detail or "")[:500],
    }
    path = audit_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        # 截断: 文件过大时只留最新一半, 避免长期运行无限增长
        try:
            if os.path.getsize(path) > 512 * 1024:
                with open(path, encoding="utf-8") as fh:
                    lines = fh.readlines()[-AUDIT_MAX_LINES // 2 :]
                tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.writelines(lines)
                os.replace(tmp, path)
        except Exception:
            pass
    except Exception:
        pass


def audit_read(limit: int = 200) -> List[dict]:
    try:
        with open(audit_path(), encoding="utf-8") as fh:
            lines = fh.readlines()[-max(1, min(limit, AUDIT_MAX_LINES)) :]
    except Exception:
        return []
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    out.reverse()
    return out


# ---------------------------------------------------------------- 主机健康


def health() -> Dict[str, Any]:
    """进程与主机快照: 内存/线程/负载/磁盘/运行时长."""
    info: Dict[str, Any] = {
        "uptimeSeconds": int(time.time() - _STARTED_AT),
        "pid": os.getpid(),
    }
    try:
        with open("/proc/self/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    info["rssBytes"] = int(line.split()[1]) * 1024
                elif line.startswith("Threads:"):
                    info["threads"] = int(line.split()[1])
    except Exception:
        pass
    try:
        load1, load5, load15 = os.getloadavg()
        info["load"] = [round(load1, 2), round(load5, 2), round(load15, 2)]
        info["cores"] = os.cpu_count() or 0
    except Exception:
        pass
    try:
        total, used, free = shutil.disk_usage(_data_root())
        info["disk"] = {"total": total, "used": used, "free": free}
    except Exception:
        pass
    try:
        with open("/proc/uptime", encoding="utf-8") as fh:
            info["hostUptimeSeconds"] = int(float(fh.read().split()[0]))
    except Exception:
        pass
    import platform

    info["python"] = platform.python_version()
    info["platform"] = platform.platform(terse=True)
    try:
        from . import __version__ as _v  # type: ignore

        info["version"] = str(_v)
    except Exception:
        info["version"] = ""
    # 前端构建号: 从 dist 入口页读 <meta name="build">
    try:
        index = os.path.join(os.path.dirname(__file__), "science", "dist", "index.html")
        with open(index, encoding="utf-8") as fh:
            for line in fh:
                if 'name="build"' in line:
                    info["frontendBuild"] = line.split('content="', 1)[1].split('"', 1)[
                        0
                    ]
                    break
    except Exception:
        pass
    return info
