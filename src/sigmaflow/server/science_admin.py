"""Science 管理配置域: agent 工具开关/token 密钥/技能/系统提示词/压缩配置/MCP servers.

全部为落盘配置的读写与应用逻辑, 由 science.py 路由层调用。"""

import ipaddress
import json
import os
import logging
import threading
import urllib.parse
import uuid

from typing import Any, Dict, Optional

import requests

from fastapi import (
    HTTPException,
)

from .science_common import (
    _CURRENT_USER,
    _current_user,
    _multi_user,
    _science_data_root,
)

from .science_auth import (
    _internal_token,
    _user_science_root,
)

from . import ssf_netaddr


_BLOCKED_METADATA_HOSTS = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
        "instance-data",
    }
)
_BLOCKED_METADATA_IPS = frozenset({"100.100.100.200", "fd00:ec2::254"})


def _url_origin(url: str) -> tuple:
    """规范化的 (scheme, host, port) 三元组; 解析失败返回空三元组。"""
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
    except Exception:
        return ("", "", 0)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    try:
        port = parsed.port
    except ValueError:
        return ("", "", 0)
    if port is None:
        port = 443 if scheme == "https" else (80 if scheme == "http" else 0)
    return (scheme, host, port)


def _is_metadata_host(host: str) -> bool:
    """判定主机名/字面量 IP 是否指向云元数据端点或链路本地地址(169.254/16, fe80::/10 等).

    保留 127.0.0.1 / localhost 与 RFC1918 私网(本机 Ollama / vLLM / magpie / patenv
    都走这些地址), 只拦绝不应作为 LLM/MCP 服务商的链路本地与云元数据目标。
    """
    h = (host or "").strip().lower().rstrip(".")
    if not h:
        return True
    if h in _BLOCKED_METADATA_HOSTS or h.endswith(".metadata.google.internal"):
        return True
    # 用统一解析: 2852039166 / 0xa9fea9fe 这类写法同样是 169.254.169.254
    for ip in ssf_netaddr.resolve(h):
        ip = ssf_netaddr.unmap(ip)
        if ip.is_link_local or ip.is_unspecified or str(ip) in _BLOCKED_METADATA_IPS:
            return True
    return False


def _check_outbound_url(
    url: str, *, label: str = "地址", allow_fragment: bool = True
) -> str:
    """校验服务端将主动发起 HTTP 请求的目标地址: 仅允许 http(s), 拒绝云元数据/链路本地/内网。

    渗透测试里 ``/api/providers/test`` 把 baseUrl 指向 127.0.0.1:22 就拿到了 SSH
    banner —— 服务端成了内网扫描器。字面量主机在这里判, 域名留给真正建连时按解析
    结果判(:func:`_guarded_requests`, 挡 DNS rebinding)。
    """
    text = str(url or "").strip()
    if not text or any(ch.isspace() or ord(ch) < 32 for ch in text):
        raise HTTPException(status_code=400, detail=f"{label}格式不合法")
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise HTTPException(status_code=400, detail=f"{label}需要以 http(s):// 开头")
    try:
        _ = parsed.port
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{label}端口不合法")
    if not allow_fragment and parsed.fragment:
        raise HTTPException(status_code=400, detail=f"{label}不能包含 # 片段")
    # 元数据主机名(metadata.google.internal 之类)没有"内网白名单"可言, 一律拒
    if _is_metadata_host(parsed.hostname):
        raise HTTPException(
            status_code=400, detail=f"{label}不允许指向元数据或链路本地地址"
        )
    # 字面量 IP / localhost 直接判; 写在这儿是为了让表单保存前就拒绝, 不必等一次连接
    try:
        _probe_port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    except ValueError:
        _probe_port = None
    if _host_is_literal(parsed.hostname) and not _egress_allowed(
        parsed.hostname, parsed.hostname, _probe_port
    ):
        raise HTTPException(
            status_code=400,
            detail=f"{label}不允许指向内网、回环或元数据地址",
        )
    return text


def _host_is_literal(host: str) -> bool:
    """True 当主机名是**数字形态**(标准写法 + 十进制/八进制/十六进制/省略写法)。

    以前只认 ``ipaddress`` 能解析的标准写法, 于是 ``2130706433`` / ``0177.0.0.1`` /
    ``0x7f.0.0.1`` / ``127.1`` 都被当成"域名": 表单校验跳过, 运行时走"先解析再判"
    那条分支, 而那条分支对回环无条件放行 —— 直接把内网访问放了过去。数字形态必须
    按 IP 严格判定, 见 :func:`ssf_netaddr.is_numeric_host`。
    """
    return ssf_netaddr.is_numeric_host(host)


def _deploy_egress_allow() -> list:
    """部署配置里的出站白名单(files.egressAllow); 读不到时为空 —— 只允许公网。"""
    try:
        from .science_deployment import current as _deploy

        return list(_deploy().egress_allow())
    except Exception:  # noqa: BLE001 —— 配置坏了不该让出站校验 500
        return []


def _ip_is_internal(ip) -> bool:
    """回环/私网/链路本地/保留地址一律算内网(只放行可路由的公网地址)。"""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


#: 允许当作"本机服务"的回环写法(部署里真实使用的形态)。
_LOOPBACK_FORMS = frozenset({"127.0.0.1", "::1", "0:0:0:0:0:0:0:1", "localhost"})

#: 回环默认放行的端口 —— 只放开部署里真实存在的本机服务, 不给"任意本机端口"。
#:
#: 为什么必须按端口: 原来回环一律放行, 于是 `http://127.0.0.1:22` 能探到 SSH banner
#: (渗透测试 H4 的原始形态), 而 requests 会把 `%31%32%37.0.0.1` 与
#: `127.0.0.1\@evil.com` 都规范化成 127.0.0.1 —— 编码绕过在这里其实无关紧要,
#: **回环全放行**才是洞。
#:
#:  3425  magpie LLM 网关(模型服务)
#:  4110  自托管 MCP 入口(patenhv/patenv, 服务自己的端口; 容器里通常等于自身端口)
#: 80/443 本机反代/静态服务(部署里用 localhost 访问自己的场景)
_LOOPBACK_PORTS = frozenset({80, 443, 3425, 4110})


def _loopback_any_port() -> bool:
    """部署是否显式允许连本机任意端口(files.loopbackAnyPort), 默认 False。"""
    try:
        from .science_deployment import current as _deploy

        return bool(_deploy().loopback_any_port())
    except Exception:  # noqa: BLE001 —— 配置读不到按"不放开"处理
        return False


def _loopback_extra_ports() -> list:
    """部署额外放行的本机端口(files.loopbackPorts), 读不到时为空。"""
    try:
        from .science_deployment import current as _deploy

        return list(_deploy().loopsback_extra_ports())
    except Exception:  # noqa: BLE001
        return []


def _egress_allowed(host: str, ip_text: str, port: Optional[int] = None) -> bool:
    """出站目标是否放行: 公网 IP 放行; 内网/回环只有显式白名单(或本机服务)放行。

    白名单条目可以是 CIDR(按 IP 比)、主机名(按域名比)或 ``:port`` 后缀(按端口限定)。
    本机回环默认放行: 内置 MCP 入口(self-pathenv)、magpie/vLLM 网关都跑在 127.0.0.1,
    而模型供应商本就可以指向本机服务。
    """
    name = (host or "").strip().lower().rstrip(".")
    raw_ip = str(ip_text or "").strip().split("%", 1)[0]
    addrs = ssf_netaddr.resolve(raw_ip)
    if not addrs:
        return False
    ip = ssf_netaddr.unmap(addrs[0])
    # 回环放行**只认规范写法**(见 _LOOPBACK_FORMS): 内置 MCP 入口、magpie/vLLM
    # 网关在部署里写的就是 127.0.0.1 / localhost。
    # 编码写法一律不享受这条 —— 2130706433 / 0177.0.0.1 / 0x7f.0.0.1 / 127.1 /
    # ::ffff:127.0.0.1 这些没有任何正当部署会用, 唯一用途就是绕过滤器。
    if ip.is_loopback and name in _LOOPBACK_FORMS:
        # 端口粒度: 默认只放本机服务实际监听的端口。没传端口时按"不允许"处理 ——
        # 调用方必须明确说明要连哪个端口, 免得漏判(默认拒绝比默认放行安全)。
        if port is None:
            return False
        if int(port) in _LOOPBACK_PORTS or int(port) in _loopback_extra_ports():
            return True
        # 部署若显式声明"本机任意端口"(files.loopbackAnyPort: true)才整体放开
        return _loopback_any_port()
    if _is_metadata_host(raw_ip):
        # 云元数据/链路本地: 白名单也不能开 —— 那是凭据通道, 不是内网服务
        return False
    if not _ip_is_internal(ip):
        return True
    for entry in _deploy_egress_allow():
        cand = str(entry or "").strip().lower().rstrip(".")
        if not cand:
            continue
        # 条目可带端口限定: "10.20.30.40:8080" / "10.20.0.0/16:443" / "llm.corp:8000"
        want_port = None
        entry_host = cand
        if ":" in cand and not cand.count(":") > 1:  # 排除裸 IPv6
            head, _, tail = cand.rpartition(":")
            if tail.isdigit():
                entry_host, want_port = head, int(tail)
        if want_port is not None and (port is None or int(port) != int(want_port)):
            continue
        if "/" in entry_host:
            try:
                if ip in ipaddress.ip_network(entry_host, strict=False):
                    return True
            except ValueError:
                continue
        elif entry_host == name or (name and entry_host == name.split(":", 1)[0]):
            return True
    return False


class _GuardedAdapter:
    """requests 的传输层包装: 建连前按**实际要连的 IP** 判出站白名单。

    只在 URL 字符串上判内网是不够的 —— ``http://evil.example`` 解析到 127.0.0.1
    就绕过了(DNS rebinding)。这里取本次请求的目标主机(重定向的每一跳都会经这里),
    自己解析一次域名再判, 与 urllib3 真正建连时的地址一致。
    """

    def __init__(self, inner) -> None:
        self._inner = inner

    def send(self, request, **kwargs):
        url = str(getattr(request, "url", "") or "")
        parsed = urllib.parse.urlsplit(url)
        host = str(parsed.hostname or "")
        try:
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError:
            raise OSError("出站目标端口不合法")
        form, literal_addrs = ssf_netaddr.classify(host)
        if form != "name":
            # 字面量/数字形态: 按解析出的真实 IP 判, 不再走域名白名单。
            # 2130706433 / 0177.0.0.1 / 0x7f.0.0.1 / 127.1 以前落到 else 分支,
            # 而 else 分支对回环无条件放行 → 内网直连。
            if not literal_addrs:
                raise OSError(f"出站目标无法解析: {host}")
            if any(not _egress_allowed(host, str(a), port) for a in literal_addrs):
                raise OSError("出站目标不在允许范围内(内网/回环/元数据地址)")
        else:
            try:
                resolved = [str(a) for a in ssf_netaddr.resolve(host)]
            except OSError as err:
                raise OSError(f"出站目标无法解析: {host}") from err
            # 任一解析结果落在内网就拒绝(比"任一放行即可"更保守, 挡多 A 记录混投)
            if not resolved or any(
                not _egress_allowed(host, addr, port) for addr in resolved
            ):
                raise OSError("出站目标不在允许范围内(解析到内网/回环地址)")
        return self._inner.send(request, **kwargs)

    def close(self):
        return self._inner.close()


def _guarded_session(session=None):
    """给 requests 会话套上出站白名单(逐跳生效, 含重定向)。"""
    sess = session or requests.Session()
    try:
        for scheme in ("http://", "https://"):
            sess.mount(scheme, _GuardedAdapter(sess.get_adapter(scheme)))
    except Exception:  # noqa: BLE001 —— 套不上时保持原样(调用方仍会做 URL 层校验)
        return sess
    return sess


def _guarded_get(url: str, **kwargs):
    """带出站白名单的 GET。"""
    return _guarded_session().get(url, **kwargs)


def _atomic_write_json(path: str, payload: Any) -> None:
    """落盘配置的原子写: 写临时文件再 os.replace, 磁盘上任意时刻只有完整旧文件或完整新文件.

    临时文件名带 pid 与随机串: 只带 pid 时同进程两路并发写(两个请求同时保存同一
    设置)会共用一个 tmp, 后开的 open("w") 把前一路截断, 各自 replace 后落盘的
    可能是半截 JSON —— 读取侧按损坏处理, 设置整体回落默认。失败时清掉 tmp 残骸.
    """
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        # 0o600: 这些配置里有凭据 —— mcp.json 的 Authorization 头、models.json 的
        # API key、settings.json 的键值。以前用普通 open() 写(0666 & umask), 在
        # umask 0007 的机器上落成 664: 同机其他账号能直接读走密钥。
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        # os.replace 保留目标文件原有权限, 只靠 open 的 mode 纠不回历史宽权限
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _agent_tools_module():
    """Load sigmaflow.agent.tools with the same sys.path fallback as _run_agent_chat;
    publish the current MCP server config first so import-time wiring sees it."""
    _sync_mcp_env()
    try:
        from sigmaflow.agent import tools
    except ModuleNotFoundError:
        import sys as _sys

        _src_root = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        if _src_root not in _sys.path:
            _sys.path.insert(0, _src_root)
        from sigmaflow.agent import tools
    _apply_sciverse_key()
    return tools


_TOOLS_LOCK = threading.Lock()
_TOOL_ALIASES: Dict[str, str] = {}


def _tool_config_path() -> str:
    return os.path.join(_user_science_root(), "tools.json")


def _tokens_config_path() -> str:
    return os.path.join(_user_science_root(), "tokens.json")


def _sciverse_key_file() -> str:
    """Sciverse API key saved through the settings page, if any."""
    try:
        with open(_tokens_config_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return ""
    tokens = data.get("tokens") if isinstance(data, dict) else None
    return str((tokens or {}).get("sciverse") or "") if isinstance(tokens, dict) else ""


def _sciverse_key() -> str:
    """Effective Sciverse API key: the settings-page token first, then the agent config default."""
    saved = _sciverse_key_file().strip()
    if saved:
        return saved
    # 回退只查已加载的 tools 模块绑定, 不经过 _agent_tools_module(): 该函数每次调用都会
    # 再走 _apply_sciverse_key(), 与这里构成无基准情形的相互递归——未保存密钥时每次
    # 请求都烧穿递归栈, 靠内层吞 RecursionError 才得到正确结果。
    import sys as _sys

    tools_mod = _sys.modules.get("sigmaflow.agent.tools")
    try:
        return (
            str(getattr(tools_mod, "Sciverse_API_KEY", "") or "")
            if tools_mod is not None
            else ""
        )
    except Exception:
        return ""


def _anysearch_key() -> str:
    """Effective Anysearch API key: the settings-page token first, then the environment."""
    try:
        with open(_tokens_config_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        tokens = data.get("tokens") if isinstance(data, dict) else None
    except Exception:
        tokens = {}
    saved = str((tokens or {}).get("anysearch") or "").strip()
    if saved:
        return saved
    return os.getenv("ANYSEARCH_API_KEY", "").strip()


def _apply_sciverse_key() -> None:
    """Push the effective key into the sciverse client module;
    SciverseAPI reads the module global at request time, so cached clients pick it up.

    多用户模式下 sciverse_api.Sciverse_API_KEY 是整进程共享的模块全局变量:
    把甲保存在个人 tokens.json 里的密钥写进去会让乙的请求带上甲的密钥(或被乙清空)。
    多用户下只同步服务端环境变量基线, 个人密钥不跨租户泄露。
    """
    try:
        from sigmaflow.agent import sciverse_api

        if hasattr(sciverse_api, "Sciverse_API_KEY"):
            if _multi_user():
                sciverse_api.Sciverse_API_KEY = os.getenv(
                    "Sciverse_API_KEY", ""
                ).strip()
            else:
                sciverse_api.Sciverse_API_KEY = _sciverse_key()
    except Exception:
        pass


def _load_tool_overrides() -> Dict[str, dict]:
    try:
        with open(_tool_config_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    overrides = data.get("overrides") if isinstance(data, dict) else None
    if not isinstance(overrides, dict):
        return {}
    return {str(k): dict(v) for k, v in overrides.items() if isinstance(v, dict)}


def _save_tool_overrides(overrides: Dict[str, dict]) -> None:
    _atomic_write_json(_tool_config_path(), {"overrides": overrides})


def _mask_key(key: str) -> str:
    """密钥回显: 不足 12 位的一律只给星号, 否则首尾各 4 位.

    原先 <= 8 位整串原样返回、9-11 位首尾各 4 位等于露出大半 —— 短密钥(网关自签
    token 常见)在列表接口里就是明文, 与"secrets only appear masked"的契约不符。
    """
    text = str(key or "")
    if not text:
        return ""
    if len(text) < 12:
        return "****"
    return f"{text[:4]}****{text[-4:]}"


def _token_listing() -> list:
    """Settings-page view of configured third-party API tokens; secrets only appear masked."""
    try:
        with open(_tokens_config_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        tokens = (
            data.get("tokens")
            if isinstance(data, dict) and isinstance(data.get("tokens"), dict)
            else {}
        )
    except Exception:
        tokens = {}
    tokens = tokens if isinstance(tokens, dict) else {}

    def _row(token_id: str, label: str, saved: str, env: str) -> dict:
        saved = str(saved or "").strip()
        env = str(env or "").strip()
        effective = saved or env
        return {
            "id": token_id,
            "label": label,
            "configured": bool(effective),
            "saved": bool(saved),
            "fromEnv": not saved and bool(env),
            "keyHint": _mask_key(effective) if effective else "",
        }

    try:
        env_sciverse = str(getattr(_agent_tools_module(), "Sciverse_API_KEY", "") or "")
    except Exception:
        env_sciverse = ""
    return [
        _row(
            "sciverse", "Sciverse API", str(tokens.get("sciverse") or ""), env_sciverse
        ),
        _row(
            "anysearch",
            "Anysearch API",
            str(tokens.get("anysearch") or ""),
            os.getenv("ANYSEARCH_API_KEY", ""),
        ),
    ]


def _apply_token_updates(updates: dict) -> None:
    """Persist submitted tokens, refresh the Sciverse client, and auto-sync
    dependent enablement: sciverse tools in tools.json and the anysearch MCP
    server (joins/leaves the active set through its token template)."""
    path = _tokens_config_path()
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        tokens = (
            data.get("tokens")
            if isinstance(data, dict) and isinstance(data.get("tokens"), dict)
            else {}
        )
    except Exception:
        tokens = {}
    tokens = dict(tokens) if isinstance(tokens, dict) else {}
    for key, value in (updates or {}).items():
        if key not in _TOKEN_IDS:
            raise HTTPException(status_code=400, detail=f"Unknown token: {key}")
        text = str(value or "").strip()
        if text:
            tokens[key] = text
        else:
            tokens.pop(key, None)
    _atomic_write_json(path, {"tokens": tokens})
    _apply_sciverse_key()
    # 同步 Sciverse 工具: 无密钥 → 覆盖里显式 enabled=False; 有密钥 → 移除 enabled 覆盖恢复默认开启
    overrides = _load_tool_overrides()
    on = bool(_sciverse_key())
    changed = False
    for t in _tool_defaults():
        name = str(t.get("name") or "")
        if not name.startswith("sciverse_"):
            continue
        entry = dict(overrides.get(name) or {})
        if on:
            entry.pop("enabled", None)
        else:
            entry["enabled"] = False
        if entry != (overrides.get(name) or {}):
            if entry:
                overrides[name] = entry
            else:
                overrides.pop(name, None)
            changed = True
    if changed:
        _save_tool_overrides(overrides)
    # anysearch 密钥变化后重建 MCP 客户端: 仅单用户模式同步全局客户端;
    # 多用户模式下 MCPClient 与 os.environ["MCP_ENDPOINT"] 是进程级共享的, 不能把
    # 单个用户的个人密钥推给全体用户或写入进程环境。
    if "anysearch" in (updates or {}) and not _multi_user():
        try:
            _rebuild_agent_mcp()
        except Exception:
            pass


def _tool_defaults() -> list:
    """Copy of sigmaflow.agent.tools.TOOLS; empty list when the agent package is unavailable."""
    try:
        return [dict(t) for t in _agent_tools_module().TOOLS]
    except Exception:
        return []


def _effective_agent_tools() -> list:
    """Compose the active tool list: drop disabled tools, apply name/description
    overrides, and register TOOL_HANDLERS aliases so renamed tools still execute."""
    defaults = _tool_defaults()
    if not defaults:
        return []
    handlers = _agent_tools_module().TOOL_HANDLERS
    overrides = _load_tool_overrides()
    with _TOOLS_LOCK:
        original = {t["name"] for t in defaults}
        for alias in list(_TOOL_ALIASES):
            if alias not in original:
                handlers.pop(alias, None)
            del _TOOL_ALIASES[alias]
        tools = []
        for t in defaults:
            override = overrides.get(t["name"]) or {}
            if override.get("enabled") is False:
                continue
            # 未配置 Sciverse API 时 Sciverse 工具不进入会话 payload, 也不注册别名
            if t["name"].startswith("sciverse_") and not _sciverse_key():
                continue
            entry = dict(t)
            display = str(override.get("name") or "").strip()
            # 别名只在不与任何原始工具名重合时注册: handlers 是进程级共享表, 覆盖
            # 原始名称等于让所有人的该工具静默换成另一个处理器(清理循环也不会回滚它)
            if display and display != t["name"] and display not in original:
                entry["name"] = display
                handlers[display] = handlers.get(t["name"])
                _TOOL_ALIASES[display] = t["name"]
            description = str(override.get("description") or "").strip()
            if description:
                entry["description"] = description
            schema = override.get("schema")
            if isinstance(schema, dict) and schema:
                entry["input_schema"] = schema
            tools.append(entry)
    return tools


def _tool_origin(name: str) -> str:
    """Origin of a tool for the settings grouping: MCP server name for tools exposed
    by the active MCP client, otherwise one of the builtin taxonomy buckets
    (sciverse / arxiv / generic builtin)."""
    try:
        tool = _agent_tools_module().MCP.tools.get(name)
        if tool:
            return tool.server_name
    except Exception:
        pass
    if name.startswith("sciverse_"):
        return "sciverse"
    if name in _ARXIV_TOOLS:
        return "arxiv"
    return "builtin"


def _tool_listing(defaults: list, overrides: Dict[str, dict]) -> list:
    """Settings-page view of the tool set: original id plus effective name/description/schema/enabled."""
    sciverse_locked = not _sciverse_key()
    out = []
    for t in defaults:
        override = overrides.get(t["name"]) or {}
        schema = (
            override.get("schema")
            if isinstance(override.get("schema"), dict)
            else (t.get("input_schema") or {})
        )
        enabled = override.get("enabled") is not False
        # 未配置 Sciverse API 时 Sciverse 工具固定关闭, 忽略历史覆盖
        if t["name"].startswith("sciverse_") and sciverse_locked:
            enabled = False
        out.append(
            {
                "id": t["name"],
                "name": str(override.get("name") or "").strip() or t["name"],
                "description": str(override.get("description") or "").strip()
                or t.get("description")
                or "",
                "enabled": enabled,
                "schema": json.dumps(schema, ensure_ascii=False, separators=(",", ":")),
                "modified": bool(override),
                "origin": _tool_origin(t["name"]),
            }
        )
    return out


def _build_tool_overrides(items: list, known: Dict[str, dict]) -> Dict[str, dict]:
    """Validate the submitted tool settings and compress them into overrides;
    unchanged tools are not persisted."""
    overrides: Dict[str, dict] = {}
    seen: Dict[str, str] = {}
    for item in items or []:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="Invalid tools payload")
        tool_id = str(item.get("id") or "")
        if tool_id not in known:
            raise HTTPException(status_code=400, detail=f"Unknown tool: {tool_id}")
        display = str(item.get("name") or "").strip()[:64]
        if not display:
            display = tool_id
        if display in seen:
            raise HTTPException(status_code=400, detail=f"工具名称重复: {display}")
        if display != tool_id and display in known:
            # 别名落在别的工具的原始名称上: TOOL_HANDLERS 是进程级共享表, 注册别名
            # 会覆盖那个工具的处理器, 所有用户的会话里它都执行到另一个处理器。
            raise HTTPException(
                status_code=400, detail=f"工具名称与其他工具的原始名称冲突: {display}"
            )
        seen[display] = tool_id
        description = str(item.get("description") or "").strip()[:2000]
        entry: Dict[str, Any] = {}
        if display != tool_id:
            entry["name"] = display
        if description and description != (known[tool_id].get("description") or ""):
            entry["description"] = description
        if item.get("enabled") is False:
            entry["enabled"] = False
        schema_text = str(item.get("schema") or "").strip()
        if schema_text:
            try:
                schema = json.loads(schema_text)
            except Exception:
                raise HTTPException(
                    status_code=400, detail=f"工具 {tool_id} 参数 schema 不是合法 JSON"
                )
            if not isinstance(schema, dict):
                raise HTTPException(
                    status_code=400,
                    detail=f"工具 {tool_id} 参数 schema 必须是 JSON 对象",
                )
            # 长度按解析结果的紧凑形式计算, 允许前端提交带缩进的格式化文本
            if (
                len(json.dumps(schema, ensure_ascii=False, separators=(",", ":")))
                > 8000
            ):
                raise HTTPException(
                    status_code=400, detail=f"工具 {tool_id} 参数 schema 过长"
                )
            if schema != (known[tool_id].get("input_schema") or {}):
                entry["schema"] = schema
        if entry:
            overrides[tool_id] = entry
    return overrides


_TOKEN_IDS = ("sciverse", "anysearch")
_ARXIV_TOOLS = ("arxiv_search", "read_arxiv")
_SKILLS_INSTALL_LOCK = threading.Lock()
_SKILL_BLOCK_BASE: Optional[Dict[str, str]] = None


def _skills_data_dir() -> str:
    return os.path.join(_user_science_root(), "skills")


def _skill_config_path() -> str:
    return os.path.join(_user_science_root(), "skills.json")


def _builtin_skills_src() -> str:
    """Packaged built-in skill assets live under the science web app directory."""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "science", "skills")


def _seed_builtin_skills() -> None:
    """Copy packaged built-in skills into the science skills dir; never overwrite user edits."""
    src_root = _builtin_skills_src()
    try:
        entries = sorted(os.listdir(src_root))
    except OSError:
        return
    for name in entries:
        src = os.path.join(src_root, name, "SKILL.md")
        if not os.path.isfile(src):
            continue
        dst = os.path.join(_skills_data_dir(), name, "SKILL.md")
        if os.path.exists(dst):
            continue
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(src, encoding="utf-8") as fh:
                text = fh.read()
            with open(dst, "w", encoding="utf-8") as fh:
                fh.write(text)
        except OSError:
            pass


def _ensure_skills_installed() -> None:
    """Install the override-aware skill loader into the agent tools module (idempotent).
    Importing sigmaflow.agent.tools runs the package __init__, which builds the agent
    module's default system prompts from the original loader, so the original listing
    text is recorded here and swapped out later by _effective_system_prompts."""
    global _SKILL_BLOCK_BASE
    with _SKILLS_INSTALL_LOCK:
        tools_mod = _agent_tools_module()
        if isinstance(tools_mod.skill_loader, _ScienceSkillView):
            return
        try:
            original_block = tools_mod.skill_loader.get_descriptions()
        except Exception:
            original_block = ""
        tools_mod.skill_loader = _ScienceSkillView()
        import sigmaflow.agent.agent as agent_module

        if original_block and original_block in agent_module.SYSTEM:
            _SKILL_BLOCK_BASE = {"system": original_block, "sub": original_block}
        else:
            _SKILL_BLOCK_BASE = {"system": "", "sub": ""}


def _load_skill_overrides() -> Dict[str, dict]:
    try:
        with open(_skill_config_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    overrides = data.get("overrides") if isinstance(data, dict) else None
    if not isinstance(overrides, dict):
        return {}
    return {str(k): dict(v) for k, v in overrides.items() if isinstance(v, dict)}


def _save_skill_overrides(overrides: Dict[str, dict]) -> None:
    _atomic_write_json(_skill_config_path(), {"overrides": overrides})


def _parse_skill_frontmatter(text: str) -> tuple:
    """Split YAML frontmatter from a SKILL.md body without extra dependencies."""
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end == -1:
        return {}, text
    try:
        import yaml

        meta = yaml.safe_load(text[4:end].strip())
    except Exception:
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    return meta, text[end + 5 :].strip()


def _discover_skills() -> list:
    """Scan skill dirs; frontmatter name wins over dir name as the stable id."""
    _seed_builtin_skills()
    root = _skills_data_dir()
    out = []
    seen = set()
    for dirpath, _dirnames, filenames in os.walk(root):
        if "SKILL.md" not in filenames:
            continue
        path = os.path.join(dirpath, "SKILL.md")
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        except OSError:
            continue
        meta, body = _parse_skill_frontmatter(text)
        skill_id = str(meta.get("name") or "").strip() or os.path.basename(
            dirpath.rstrip("/\\")
        )
        if skill_id in seen:
            continue
        seen.add(skill_id)
        out.append({"id": skill_id, "meta": meta, "body": body, "path": path})
    return out


def _builtin_skill_ids() -> set:
    """Ids of packaged built-in skills (frontmatter names, falling back to dir names)."""
    ids: set[str] = set()
    src_root = _builtin_skills_src()
    try:
        names = os.listdir(src_root)
    except OSError:
        return ids
    for name in names:
        path = os.path.join(src_root, name, "SKILL.md")
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        except OSError:
            continue
        meta, _body = _parse_skill_frontmatter(text)
        ids.add(str(meta.get("name") or "").strip() or name)
    return ids


class _ScienceSkillView:
    """Override-aware replacement for tools.skill_loader (same duck-type interface);
    get_descriptions feeds the system prompt, get_content serves load_skill calls.

    多用户模式下不同用户的技能目录与开关不同: 视图按用户分片缓存, 读取时按当前
    请求用户取对应分片。此前整进程只有一份"最后重建者"的视图 —— 甲保存技能后,
    乙的 system prompt 预览与 load_skill 读到的是甲的技能清单与正文。
    没有请求上下文的线程(并行工具池没有 ContextVar)回落到最后一次重建的分片,
    与改造前行为一致; 有上下文的线程永远拿到自己的分片。
    """

    _MAX_VIEWS = 256

    def __init__(self):
        self._lock = threading.RLock()
        self._views: Dict[str, dict] = {}
        self._last_user = ""
        self.rebuild()

    @staticmethod
    def _request_user() -> str:
        # 只认显式设置过的请求用户: 未设置时为空串, 不去猜 OS 用户(那是回落分片的事)
        return _CURRENT_USER.get(None) or ""

    def _build(self, user: str) -> dict:
        # 显式传 user 时临时切换上下文: _discover_skills/_load_skill_overrides 都按
        # _user_science_root() 取目录, 否则 create_skill 在并行池线程刷新时会把
        # OS 用户的目录与开关混进该用户的视图
        token = _CURRENT_USER.set(user) if user else None
        try:
            if user:
                from .science_auth import _user_data_dir as _udd

                skills_dir = os.path.join(_udd(user), "skills")
            else:
                skills_dir = _user_science_root() + "/skills"
            overrides = _load_skill_overrides()
            skills = {}
            for skill in _discover_skills():
                override = overrides.get(skill["id"]) or {}
                if override.get("enabled") is False:
                    continue
                meta = dict(skill["meta"])
                name = str(override.get("name") or "").strip() or skill["id"]
                meta["name"] = name
                description = str(override.get("description") or "").strip()
                if description:
                    meta["description"] = description
                skills[name] = {
                    "meta": meta,
                    "body": skill["body"],
                    "path": skill["path"],
                }
            return {"user": user, "skills_dir": skills_dir, "skills": skills}
        finally:
            if token is not None:
                _CURRENT_USER.reset(token)

    def rebuild(self, user: str = None):
        # 显式传 user 时以它为准 —— create_skill 在并行池线程落盘后刷新视图,
        # 那里没有 ContextVar; 否则按当前请求用户重建
        key = user or self._request_user()
        entry = self._build(key)
        with self._lock:
            self._views.pop(key, None)
            self._views[key] = entry
            while len(self._views) > self._MAX_VIEWS:
                self._views.pop(next(iter(self._views)))
            self._last_user = key
        return entry

    def _entry(self) -> dict:
        key = self._request_user()
        if key:
            with self._lock:
                hit = self._views.get(key)
            return hit if hit is not None else self.rebuild(key)
        with self._lock:
            return self._views.get(self._last_user) or {
                "user": "",
                "skills_dir": _skills_data_dir(),
                "skills": {},
            }

    @property
    def user(self) -> str:
        return self._entry()["user"]

    @property
    def skills_dir(self) -> str:
        return self._entry()["skills_dir"]

    @property
    def skills(self) -> dict:
        return self._entry()["skills"]

    def get_descriptions(self) -> str:
        # 构造走 agent.tools 的单点函数(与 SkillLoader 同措辞); 多用户模式下
        # 用户切换时 skills_dir 值变化, 预览反替经 skills_dir_from_listing 取到的是当前值
        from sigmaflow.agent.tools import skills_listing_block as _sls_block

        if not self.skills:
            return _sls_block(self.skills_dir, "(no skills available)")
        lines = []
        for name, skill in self.skills.items():
            desc = skill["meta"].get("description", "No description")
            tags = skill["meta"].get("tags", "")
            line = f"  - {name}: {desc}"
            if tags:
                line += f" [{tags}]"
            lines.append(line.strip())
        return _sls_block(self.skills_dir, "\n".join(lines))

    def get_content(self, name: str) -> str:
        skill = self.skills.get(name)
        if not skill:
            return f"Error: Unknown skill '{name}'. Available: {', '.join(self.skills.keys())}"
        return (
            f'<skill name="{name}" path="{skill["path"]}">\n{skill["body"]}\n</skill>'
        )


def _agent_agent_module():
    """Import sigmaflow.agent.agent with the same sys.path fallback as _run_agent_chat."""
    _ensure_skills_installed()
    try:
        import sigmaflow.agent.agent as agent_module
    except ModuleNotFoundError:
        import sys as _sys

        _src_root = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        if _src_root not in _sys.path:
            _sys.path.insert(0, _src_root)
        import sigmaflow.agent.agent as agent_module
    return agent_module


def _default_system_prompts() -> tuple:
    """(system, sub_system) with the current skill listing swapped into the agent
    module's default prompts; Agent captures those defaults at import, so the swap is
    done textually against the original block recorded by _ensure_skills_installed."""
    agent_module = _agent_agent_module()
    global _SKILL_BLOCK_BASE
    if _SKILL_BLOCK_BASE is None:
        _SKILL_BLOCK_BASE = {"system": "", "sub": ""}
    # core-skills 停用(对当前用户)时技能清单段不进 system; 工具面同步剔除
    from .mods import MODS

    # _current_user 用模块顶部那条导入(与 science._current_user 是同一个函数);
    # 这里原先局部再导一次, 把顶部那条变成了未使用导入。
    if MODS.effective_enabled("core-skills", _current_user()):
        listing = _agent_tools_module().skill_loader.get_descriptions()
    else:
        listing = ""
    system = (
        agent_module.SYSTEM.replace(_SKILL_BLOCK_BASE["system"], listing)
        if _SKILL_BLOCK_BASE["system"]
        else agent_module.SYSTEM
    )
    sub_system = (
        agent_module.SUBAGENT_SYSTEM.replace(_SKILL_BLOCK_BASE["sub"], listing)
        if _SKILL_BLOCK_BASE["sub"]
        else agent_module.SUBAGENT_SYSTEM
    )
    # 部署配置: 可整段覆盖, 也可只换首句(如 You are a pathogen expert.)
    from .science_deployment import apply_first_line, augment_system_prompt
    from .science_deployment import current as _deploy

    cfg = _deploy()
    override = cfg.system_prompt()
    if override.strip():
        system = apply_first_line(override, cfg.system_first_line())
    else:
        system = apply_first_line(system, cfg.system_first_line())
    # 部署配置的末尾追加段(systemPrompt.append / appendFiles)：
    # 每次都重算(按 mtime 缓存)，所以引用的文档更新后无需重启
    system = augment_system_prompt(system)
    return system, sub_system


def _appended_text() -> str:
    """部署配置在系统提示词末尾追加的内容(供设置页展示)。"""
    try:
        from .science_deployment import append_blocks

        return "\n\n".join(append_blocks())
    except Exception:
        return ""


def _effective_system_prompts() -> tuple:
    """Effective main-agent system prompt: default with skills swap, optionally
    overridden by the settings-page custom prompt (skills listing re-appended);
    the subagent prompt keeps the built-in text."""
    from .science_deployment import augment_system_prompt

    system, sub_system = _default_system_prompts()
    # _default_system_prompts 已经拼过部署的末尾追加段(systemPrompt.append/appendFiles),
    # 这里**不能再拼一次**: 之前两处都调 augment_system_prompt, 结果每一段都出现两遍
    # (实测 系统安全边界 / 科研环境和工具说明 各 3 次), 系统提示词白涨约 10K 字符。
    # settings 页的自定义提示词覆盖的是"底座", 追加段属于底座的一部分, 所以在覆盖后
    # 重新拼一次 —— 且只在这里拼。
    cfg = _load_system_prompt_config()
    if cfg.get("enabled"):
        custom = str(cfg.get("prompt") or "").strip()
        if custom:
            listing = _agent_tools_module().skill_loader.get_descriptions()
            system = f"{custom}\n\n{listing}"
            # 覆盖后重拼: 追加段在覆盖之后也必须生效; 未覆盖时上面已经拼过, 不重复
            system = augment_system_prompt(system)
    return system, sub_system


def _skill_listing(defaults: list, overrides: Dict[str, dict]) -> list:
    """Settings-page view of the skills: original id plus effective name/description/enabled."""
    builtin = _builtin_skill_ids()
    out = []
    for s in defaults:
        override = overrides.get(s["id"]) or {}
        out.append(
            {
                "id": s["id"],
                "name": str(override.get("name") or "").strip() or s["id"],
                "description": str(override.get("description") or "").strip()
                or str(s["meta"].get("description") or ""),
                "enabled": override.get("enabled") is not False,
                "builtin": s["id"] in builtin,
                "modified": bool(override),
            }
        )
    return out


def _build_skill_overrides(items: list, known: Dict[str, dict]) -> Dict[str, dict]:
    """Validate the submitted skill settings and compress them into overrides;
    unchanged skills are not persisted."""
    overrides: Dict[str, dict] = {}
    seen: Dict[str, str] = {}
    for item in items or []:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="Invalid skills payload")
        skill_id = str(item.get("id") or "")
        if skill_id not in known:
            raise HTTPException(status_code=400, detail=f"Unknown skill: {skill_id}")
        display = str(item.get("name") or "").strip()[:64]
        if not display:
            display = skill_id
        if display in seen:
            raise HTTPException(status_code=400, detail=f"技能名称重复: {display}")
        seen[display] = skill_id
        description = str(item.get("description") or "").strip()[:2000]
        entry: Dict[str, Any] = {}
        if display != skill_id:
            entry["name"] = display
        if (
            description
            and description
            != str(known[skill_id]["meta"].get("description") or "").strip()[:2000]
        ):
            entry["description"] = description
        if item.get("enabled") is False:
            entry["enabled"] = False
        if entry:
            overrides[skill_id] = entry
    return overrides


_MCP_REBUILD_LOCK = threading.Lock()


def _mcp_config_path() -> str:
    return os.path.join(_science_data_root(), "mcp.json")


def _builtin_mcp_servers() -> Dict[str, dict]:
    """Built-in MCP servers shipped as a package asset next to the science app."""
    try:
        with open(
            os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                "science",
                "mcp_servers.json",
            ),
            encoding="utf-8",
        ) as fh:
            data = json.load(fh)
    except Exception:
        return {}
    servers = data.get("servers") if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        return {}
    out = {
        str(k): dict(v)
        for k, v in servers.items()
        if isinstance(v, dict) and v.get("url")
    }
    # 自托管 MCP(虚拟患者环境桥) 的端口取自服务自身: 配置文件里写占位符,
    # 读取时替换成实际监听端口, 换端口部署不用改配置。
    port = (
        os.environ.get("SIGMAFLOW_SELF_PORT")
        or os.environ.get("PORT")
        or os.environ.get("UVICORN_PORT")
        or "4110"
    )
    for cfg in out.values():
        url = cfg.get("url")
        if isinstance(url, str) and "{port}" in url:
            cfg["url"] = url.replace("{port}", str(port))
    return out


def _load_mcp_servers() -> Dict[str, dict]:
    try:
        with open(_mcp_config_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return _builtin_mcp_servers()
    servers = data.get("servers") if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        return _builtin_mcp_servers()
    return {str(k): dict(v) for k, v in servers.items() if isinstance(v, dict)}


def _save_mcp_servers(servers: Dict[str, dict], removed: Optional[list] = None) -> None:
    path = _mcp_config_path()
    if removed is None:
        # 未显式传入时保留文件中已有的移除记录, 避免内置服务器被回填复活
        try:
            with open(path, encoding="utf-8") as fh:
                old = json.load(fh)
            removed = old.get("removedBuiltins") if isinstance(old, dict) else None
        except Exception:
            removed = None
    payload: Dict[str, Any] = {"servers": servers}
    if removed:
        payload["removedBuiltins"] = sorted(str(x) for x in removed)
    _atomic_write_json(path, payload)


def _removed_builtins() -> set:
    """Builtin server names the user explicitly deleted from the MCP settings."""
    try:
        with open(_mcp_config_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        removed = data.get("removedBuiltins") if isinstance(data, dict) else None
    except Exception:
        return set()
    return {str(x) for x in removed} if isinstance(removed, list) else set()


def _seed_mcp_config() -> None:
    """Create the config with builtin servers on first run; later runs backfill
    newly shipped builtin servers unless the user removed them on purpose."""
    servers = _load_mcp_servers()
    skip = _removed_builtins()
    missing = {
        k: v
        for k, v in _builtin_mcp_servers().items()
        if k not in servers and k not in skip
    }
    if missing or not os.path.exists(_mcp_config_path()):
        servers.update(missing)
        _save_mcp_servers(servers)


def _active_mcp_servers() -> Dict[str, dict]:
    """Enabled servers in the wire format MCP_CONF expects (enabled flag stripped);
    ${ANYSEARCH_API_KEY} placeholders in headers are replaced with the saved token,
    and gated servers whose token is missing are dropped entirely."""
    servers = _load_mcp_servers()
    # 多用户模式下 MCP_CONF / os.environ["MCP_ENDPOINT"] 为整进程共享: 只读服务端
    # 环境变量中的 ANYSEARCH_API_KEY, 绝不把某个用户 tokens.json 里的个人密钥写进全局配置
    anysearch_key = (
        os.getenv("ANYSEARCH_API_KEY", "").strip()
        if _multi_user()
        else _anysearch_key()
    )
    active = {}
    for name, cfg in servers.items():
        if cfg.get("enabled") is False or not str(cfg.get("url") or "").strip():
            continue
        if name == "anysearch" and not anysearch_key:
            continue  # 未配置 Anysearch API key 时该服务器等同禁用
        entry = {}
        for k, v in cfg.items():
            if k != "enabled":
                entry[k] = v
        headers = entry.get("headers")
        if isinstance(headers, dict):
            key = anysearch_key
            resolved = {}
            for hk, hv in headers.items():
                if isinstance(hv, str) and "${ANYSEARCH_API_KEY}" in hv:
                    if not key:
                        continue  # 双保险: 无 key 时不发送哨兵头
                    hv = hv.replace("${ANYSEARCH_API_KEY}", key)
                resolved[hk] = hv
            entry["headers"] = resolved
        else:
            entry["headers"] = {}
        # 指向本服务自己的入口(虚拟环境桥)不带会话: 这些入口要求有效会话或
        # 内部令牌, 所以把令牌随配置发给进程内客户端。只给回环 + 本服务监听
        # 端口的地址加 —— 绝不能把内部令牌发给第三方服务器。
        if _is_self_mcp_url(entry.get("url")):
            entry["headers"]["X-SigmaFlow-Internal"] = _internal_token()
        if not entry["headers"]:
            entry.pop("headers", None)
        active[name] = entry
    return active


def _is_self_mcp_url(url: Any) -> bool:
    """URL 是否指向本服务自己的回环入口(http://127.0.0.1:<本服务端口>/...)。"""
    try:
        parts = urllib.parse.urlsplit(str(url or ""))
    except ValueError:
        return False
    if parts.scheme != "http" or parts.hostname not in (
        "127.0.0.1",
        "localhost",
        "::1",
    ):
        return False
    try:
        port = int(
            os.environ.get("SIGMAFLOW_SELF_PORT")
            or os.environ.get("PORT")
            or os.environ.get("UVICORN_PORT")
            or "4110"
        )
    except ValueError:
        return False
    return parts.port == port


def _sync_mcp_env() -> None:
    """Publish enabled MCP servers via MCP_ENDPOINT so the agent tools module picks
    them up at import; also refresh the in-memory conf if already imported."""
    active = _active_mcp_servers()
    os.environ["MCP_ENDPOINT"] = json.dumps(active, ensure_ascii=False)
    try:
        import sigmaflow.agent.conf as agent_conf

        agent_conf.MCP_CONF = {"mcpServers": active}
    except Exception:
        pass


def _rebuild_agent_mcp() -> dict:
    """Re-apply MCP config to an already-imported agent tools module: re-list tools
    over the network, rewire TOOLS/CHILD_TOOLS/TOOL_HANDLERS and return the new client."""
    _sync_mcp_env()
    try:
        import sigmaflow.agent.tools as tools_mod
    except Exception:
        return {}
    with _MCP_REBUILD_LOCK:
        active = _active_mcp_servers()
        # MCP_CONF 在 tools 模块里是独立绑定(from .conf import *), 必须在重建前刷新, 否则新客户端仍用旧配置
        tools_mod.MCP_CONF = {"mcpServers": active}
        old = tools_mod.MCP
        old_names = set(old.tools.keys())
        for name in old_names:
            tools_mod.TOOL_HANDLERS.pop(name, None)
        tools_mod.TOOLS[:] = [
            t for t in tools_mod.TOOLS if t.get("name") not in old_names
        ]
        tools_mod.CHILD_TOOLS[:] = [
            t for t in tools_mod.CHILD_TOOLS if t.get("name") not in old_names
        ]
        protected = {t.get("name") for t in tools_mod.TOOLS if isinstance(t, dict)}
        client = tools_mod.MCPClient()
        tools_mod.MCP = client
        for mcp_tool in client.tools.values():
            # 外部 MCP 服务器返回的工具不能覆盖内置工具(如 bash/read_file)的处理器
            if mcp_tool.name in protected:
                continue
            t = {
                "name": mcp_tool.name,
                "description": mcp_tool.description,
                "input_schema": mcp_tool.input_schema,
            }
            tools_mod.CHILD_TOOLS.append(dict(t))
            tools_mod.TOOLS.append(dict(t))
            tools_mod.TOOL_HANDLERS[mcp_tool.name] = (
                lambda n: lambda **kw: client.call_tool(n, kw)
            )(mcp_tool.name)
    return client.tools


def _mcp_listing() -> list:
    builtin = _builtin_mcp_servers()
    servers = _load_mcp_servers()
    out = []
    for name, cfg in servers.items():
        enabled = cfg.get("enabled") is not False
        locked = name == "anysearch" and not _anysearch_key()
        out.append(
            {
                "id": name,
                "name": name,
                "url": str(cfg.get("url") or ""),
                "enabled": enabled and not locked,
                "builtin": name in builtin,
                "locked": locked,  # 需先在第三方 API Key 中配置密钥, 服务端强制关闭
                "modified": builtin.get(name) != cfg,
            }
        )
    return out


def _build_mcp_servers(items: list, reset: bool) -> Dict[str, dict]:
    """Validate the submitted MCP server list and convert it into the stored config;
    builtin servers keep their packaged headers (e.g. the anysearch token template)."""
    builtin = _builtin_mcp_servers()
    if reset:
        return {k: dict(v) for k, v in builtin.items()}
    servers: Dict[str, dict] = {}
    for item in items or []:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="Invalid mcp payload")
        name = str(item.get("name") or "").strip()[:64]
        if not name:
            raise HTTPException(status_code=400, detail="MCP 服务器名称不能为空")
        url = _check_outbound_url(
            str(item.get("url") or "").strip()[:500], label=f"MCP 地址({name})"
        )
        if name in servers:
            raise HTTPException(status_code=400, detail=f"MCP 服务器名称重复: {name}")
        entry: Dict[str, Any] = {"url": url}
        if name in builtin:
            same_origin = _url_origin(url) == _url_origin(
                str(builtin[name].get("url") or "")
            )
            # 认证头(如 Authorization: Bearer ${ANYSEARCH_API_KEY})只在新地址与内置地址
            # 同源时保留; 改向第三方主机绝不附带内置密钥头, 防止凭据被导向外部地址
            for k, v in builtin[name].items():
                if k == "url":
                    continue
                if k == "headers" and not same_origin:
                    continue
                entry[k] = v
        if item.get("enabled") is False:
            entry["enabled"] = False
        servers[name] = entry
    return servers


def _system_prompt_config_path() -> str:
    # 全站共用(存全局数据根): 所有用户看到同一份, 写操作限管理员(见
    # science.py 的 _require_admin_write)。不按用户隔离 —— 这是维护者的决定。
    return os.path.join(_science_data_root(), "system_prompt.json")


def _load_system_prompt_config() -> dict:
    try:
        with open(_system_prompt_config_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _save_system_prompt_config(cfg: dict) -> None:
    _atomic_write_json(_system_prompt_config_path(), cfg)


def _compaction_config_path() -> str:
    # 全站共用(存全局数据根): 所有用户看到同一份, 写操作限管理员(见
    # science.py 的 _require_admin_write)。不按用户隔离 —— 这是维护者的决定。
    return os.path.join(_science_data_root(), "compaction.json")


def _memory_config_path() -> str:
    # 全站共用(存全局数据根): 所有用户看到同一份, 写操作限管理员(见
    # science.py 的 _require_admin_write)。不按用户隔离 —— 这是维护者的决定。
    return os.path.join(_science_data_root(), "memory.json")


def _load_memory_config() -> dict:
    try:
        with open(_memory_config_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _save_memory_config(cfg: dict) -> None:
    _atomic_write_json(_memory_config_path(), cfg)


def _memory_recall_enabled() -> bool:
    # 跨会话记忆开关: 未配置默认开启; memory.json {"recall": false} 时
    # _bind_main_system 跳过 # Memory 段注入
    return bool(_load_memory_config().get("recall", True))


def _load_compaction_config() -> dict:
    try:
        with open(_compaction_config_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _save_compaction_config(cfg: dict) -> None:
    _atomic_write_json(_compaction_config_path(), cfg)


def _compaction_defaults() -> dict:
    from sigmaflow.agent import conf as agent_conf

    return {
        "enabled": (bool, True, None, None),
        "ratio": (float, float(getattr(agent_conf, "COMPACT_RATIO", 0.85)), 0.3, 0.98),
        "keepRecentTokens": (
            int,
            int(getattr(agent_conf, "COMPACT_KEEP_RECENT_TOKENS", 16000)),
            2000,
            200000,
        ),
        "minDrops": (int, int(getattr(agent_conf, "COMPACT_MIN_DROPS", 4)), 2, 50),
        "summaryTokens": (
            int,
            int(getattr(agent_conf, "COMPACT_TOKENS", 4096)),
            512,
            16384,
        ),
        "resultChars": (
            int,
            int(getattr(agent_conf, "COMPACT_SERIAL_RESULT_CHARS", 2000)),
            200,
            20000,
        ),
        "argChars": (
            int,
            int(getattr(agent_conf, "COMPACT_SERIAL_ARG_CHARS", 200)),
            40,
            4000,
        ),
    }


def _effective_compaction() -> dict:
    # 合并环境默认与设置面板存储的覆盖值, 逐字段做类型与范围钳制
    stored = _load_compaction_config()
    out = {}
    for key, (kind, default_v, lo, hi) in _compaction_defaults().items():
        val = stored.get(key, default_v)
        try:
            val = kind(val) if val is not None else default_v
        except (TypeError, ValueError):
            val = default_v
        if lo is not None and val < lo:
            val = lo
        if hi is not None and val > hi:
            val = hi
        out[key] = val
    out["enabled"] = bool(out["enabled"])
    return out


def _apply_compaction_to(agent) -> None:
    # 把设置面板的压缩参数注入 Agent 内的 Compactor(按 conf 常量名映射)
    try:
        cfg = _effective_compaction()
        compactor = getattr(agent, "compactor", None)
        if compactor is not None:
            compactor.overrides = {
                "COMPACT_ENABLED": bool(cfg["enabled"]),
                "COMPACT_RATIO": float(cfg["ratio"]),
                "COMPACT_KEEP_RECENT_TOKENS": int(cfg["keepRecentTokens"]),
                "COMPACT_MIN_DROPS": int(cfg["minDrops"]),
                "COMPACT_TOKENS": int(cfg["summaryTokens"]),
                "COMPACT_SERIAL_RESULT_CHARS": int(cfg["resultChars"]),
                "COMPACT_SERIAL_ARG_CHARS": int(cfg["argChars"]),
            }
    except Exception as exc:  # 设置注入失败回落 env 默认, 不拦截会话
        logging.getLogger("uvicorn.error").warning(
            "compaction settings apply failed: %s", exc
        )
