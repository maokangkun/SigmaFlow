"""本机 magpie 网关发现: 找到 magpie 的 OpenAI 兼容网关并取其模型目录.

magpie("one place to pick every agent's model")在本机以 web 模式常驻时顺带提供
一个 OpenAI 兼容网关(/v1/models、/v1/chat/completions …), 聚合了用户在 magpie
里配置的各家服务商与路由组。Science 据此自动导入一个"magpie"服务商及其全部
对话模型(见 ScienceModelStore.sync_magpie); 用户在 设置 → 模型服务商 里可以
关掉自动导入。

发现方式: 环境变量 SIGMAFLOW_MAGPIE_URL 显式指定网关地址; 否则读 magpie 自己
落在 ~/.config/magpie/gateway.json 的 addr(它启动时写、带 pid)。gateway.json
可能是上一个进程留下的, 所以还要向网关根路径确认 name == "magpie"。
SIGMAFLOW_MAGPIE_AUTO=0 可在服务端整体关闭自动导入。
"""

import ipaddress
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request

from typing import Optional

URL_ENV = "SIGMAFLOW_MAGPIE_URL"
AUTO_ENV = "SIGMAFLOW_MAGPIE_AUTO"

# 网关目录的进程内缓存: 每个用户的模型列表加载都会触发一次同步检查, 不缓存
# 会让每次刷新页面都去敲网关; 15s 兼顾"magpie 里新加了服务商"的跟进速度。
CATALOG_TTL = 15.0
_LOCK = threading.Lock()
_CACHE: dict = {"at": 0.0, "result": None}


def auto_enabled_by_env() -> bool:
    """服务端总开关(环境变量), 默认开。"""
    return os.environ.get(AUTO_ENV, "").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


_MAX_JSON_BYTES = 4 * 1024 * 1024
_BLOCKED_METADATA_HOSTS = frozenset(
    {"metadata.google.internal", "metadata.goog", "metadata", "instance-data"}
)
_BLOCKED_METADATA_IPS = frozenset({"100.100.100.200", "fd00:ec2::254"})


def _is_loopback_host(host: str) -> bool:
    h = (host or "").strip().lower().rstrip(".")
    if h == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(h.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def _is_blocked_host(host: str) -> bool:
    h = (host or "").strip().lower().rstrip(".")
    if not h or h in _BLOCKED_METADATA_HOSTS or h.endswith(".metadata.google.internal"):
        return True
    try:
        ip = ipaddress.ip_address(h.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_link_local or ip.is_unspecified or str(ip) in _BLOCKED_METADATA_IPS


def normalize_addr(raw: str, *, local_only: bool = False) -> str:
    """网关基址归一(http://host:port, 无尾斜杠); 非法或越界地址返回空串。

    * 只接受 http(s), 杜绝 urllib 对 file:///ftp:// 等 scheme 的分发;
    * 拒绝云元数据 / 链路本地地址(169.254/16, fe80::/10 等);
    * gateway.json 来自本机磁盘(local_only=True), 仅接受回环地址(127.0.0.1/localhost/::1),
      防止被改写为远端或元数据地址; 显式环境变量 SIGMAFLOW_MAGPIE_URL 允许远端网关。
    """
    text = str(raw or "").strip()
    if not text or any(ch.isspace() or ord(ch) < 32 for ch in text):
        return ""
    if "://" not in text:
        if not re.fullmatch(r"[A-Za-z0-9.\-\[\]:]+", text):
            return ""
        text = "http://" + text
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return ""
    try:
        _ = parsed.port
    except ValueError:
        return ""
    if _is_blocked_host(parsed.hostname):
        return ""
    if local_only and not _is_loopback_host(parsed.hostname):
        return ""
    return text.rstrip("/")


def gateway_addr() -> str:
    """网关基址(http://host:port, 无尾斜杠); 找不到返回空串。"""
    explicit = normalize_addr(os.environ.get(URL_ENV, ""), local_only=False)
    if explicit:
        return explicit
    cfg_dir = os.environ.get("MAGPIE_HOME") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "magpie"
    )
    try:
        with open(os.path.join(cfg_dir, "gateway.json"), encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return ""
    addr = str((data or {}).get("addr") or "").strip() if isinstance(data, dict) else ""
    return normalize_addr(addr, local_only=True)


def _get_json(url: str, timeout: float = 3.0):
    req = urllib.request.Request(url, headers={"User-Agent": "SigmaFlow-Science"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        final_url = getattr(resp, "url", None)
        if isinstance(final_url, str) and final_url and not normalize_addr(final_url):
            raise ValueError("gateway redirected to disallowed address")
        try:
            raw = resp.read(_MAX_JSON_BYTES + 1)
        except TypeError:
            raw = resp.read()
        if len(raw) > _MAX_JSON_BYTES:
            raise ValueError("gateway response too large")
        return json.loads(raw.decode("utf-8", "replace"))


def _positive_int(value) -> Optional[int]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if number > 0 else None


def _usd_per_token(value) -> Optional[float]:
    """OpenRouter 口径的价格字符串(USD/token); 缺失或为 0 视为未知。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def normalize_model(entry: dict) -> Optional[dict]:
    """把网关的一条模型记录压成 Science 需要的字段; 非对话模型返回 None。"""
    if not isinstance(entry, dict):
        return None
    model_id = str(entry.get("id") or "").strip()
    kind = str(entry.get("type") or "").strip().lower()
    if not model_id or kind not in ("", "model"):
        return None  # embedding / rerank / 图像 / 视频等不进对话模型列表
    modalities = (
        entry.get("modalities") if isinstance(entry.get("modalities"), dict) else {}
    )
    inputs = [str(x).lower() for x in (modalities.get("input") or [])]
    if inputs and "text" not in inputs:
        return None  # 只收图像/音频的模型不能当对话模型
    pricing = entry.get("pricing") if isinstance(entry.get("pricing"), dict) else {}
    label = str(entry.get("display_name") or entry.get("magpie_label") or "").strip()
    return {
        "id": model_id,
        "label": label[:64],
        "contextWindow": _positive_int(
            entry.get("max_input_tokens")
            or entry.get("context_length")
            or entry.get("context_window")
        ),
        "maxOutputTokens": _positive_int(entry.get("max_output_tokens")),
        "priceIn": _usd_per_token(pricing.get("prompt")),
        "priceOut": _usd_per_token(pricing.get("completion")),
        "tools": bool(entry.get("tool_call")),
        "reasoning": bool(entry.get("reasoning")),
    }


def catalog(force: bool = False) -> dict:
    """网关模型目录: {"available", "addr", "version", "models", "error"}.

    成功与失败都缓存 CATALOG_TTL 秒(失败往往是 magpie 没在跑, 不必每次都敲);
    force=True 跳过缓存(设置页手动同步)。
    """
    with _LOCK:
        if not force and _CACHE["at"] and time.time() - _CACHE["at"] < CATALOG_TTL:
            return _CACHE["result"]
        result = {
            "available": False,
            "addr": "",
            "version": "",
            "models": [],
            "error": "",
        }
        addr = gateway_addr()
        result["addr"] = addr
        if not addr:
            result["error"] = (
                "未找到 magpie 网关（本机未运行 magpie，或未设置 %s）" % URL_ENV
            )
        else:
            try:
                root = _get_json(addr + "/")
                if not isinstance(root, dict) or root.get("name") != "magpie":
                    result["error"] = f"{addr} 不是 magpie 网关"
                else:
                    result["version"] = str(root.get("version") or "")
                    listing = _get_json(addr + "/v1/models")
                    entries = (
                        listing.get("data") if isinstance(listing, dict) else listing
                    )
                    for entry in entries or []:
                        item = normalize_model(entry)
                        if item:
                            result["models"].append(item)
                    result["available"] = True
            except Exception as exc:  # noqa: BLE001 —— 网关没起来/超时都算未检测到
                result["error"] = f"无法访问 magpie 网关（{addr}）：{str(exc)[:120]}"
        _CACHE["at"] = time.time()
        _CACHE["result"] = result
        return result
