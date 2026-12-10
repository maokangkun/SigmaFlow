"""地址解析: 把"看起来像 IP 的主机名"统一折算成真正的 IP, 供出站校验判定。

为什么单独一个模块
------------------
出站白名单(SSRF 面)必须按**真正要连的地址**判定。只看 ``ipaddress.ip_address``
会漏掉一大批 libc 认识的写法 —— 它们在 ``getaddrinfo`` 里都是 127.0.0.1:

    2130706433        十进制整数
    0177.0.0.1        八进制
    0x7f.0.0.1        十六进制
    127.1             省略形式的 IPv4(等价 127.0.0.1)
    0x7f000001        单段十六进制
    017700000001      单段八进制
    ::ffff:127.0.0.1  IPv4-mapped IPv6
    127.0.0.1.        带尾点的绝对域名形式(部分解析器会当 IP)

旧实现拿 ipaddress 判"是不是字面量 IP", 上面这些全部被判成"域名", 于是走"先解析
再判"的分支 —— 而判解析结果的那一步又对回环无条件放行, 于是直接绕过。实测确认
(见 tests/test_science_ssrf.py)。

本模块只做一件事: 给一个主机名, 说明它到底指向哪些 IP、以及它是否属于"数字形态"
(数字形态必须走严格的白名单, 不允许再拿域名规则去比)。
"""

import ipaddress
import re
import socket
from typing import List, Optional, Tuple

# libc 的 inet_aton 接受的形式: 1~4 段, 每段可是 十进制 / 0x十六进制 / 0八进制,
# 整体还可以是一个十进制整数。这里覆盖"整串是数字形态"的判定, 不负责求值。
_NUM_PART = r"(?:0[xX][0-9a-fA-F]+|0[0-7]*|[0-9]+)"
_NUMERIC_RE = re.compile(r"^%s(?:\.%s){0,3}\.?$" % (_NUM_PART, _NUM_PART))
_BARE_INT_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)$")


def _ip(text: str) -> Optional[ipaddress._BaseAddress]:
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def unmap(ip):
    """IPv4-mapped IPv6 → 它映射的 IPv4(其余原样返回)。"""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def parse_numeric(host: str) -> Optional[ipaddress.IPv4Address]:
    """把 inet_aton 认识的数字形态折算成 IPv4; 不是数字形态返回 None。

    严格按 glibc 的规则求值:
      * 四段: a.b.c.d, 每段 < 256
      * 三段: a.b.c    → a.b.(c>>16).(c&0xffff)   c < 2^24
      * 两段: a.b      → a.(b>>24).(b>>16).(b&0xffff)  b < 2^32 ... 见下
      * 一段: a        → 32 位整数
    段可以是十进制、0x 十六进制、0 开头的八进制。
    """
    text = str(host or "").strip().rstrip(".")
    if not text:
        return None
    if not _NUMERIC_RE.match(text):
        return None
    parts = [p for p in text.split(".") if p != ""]
    if not parts:
        return None
    try:
        vals = [_part_value(p) for p in parts]
    except ValueError:
        return None
    if len(vals) > 4:
        return None
    # 除最后一段外都必须 < 256; 最后一段占剩余位数
    for v in vals[:-1]:
        if v > 0xFF:
            return None
    last = vals[-1]
    if len(vals) == 1:
        value = last
        limit = 1 << 32
    elif len(vals) == 2:
        value = (vals[0] << 24) | last
        limit = 1 << 32
    elif len(vals) == 3:
        value = (vals[0] << 24) | (vals[1] << 16) | last
        limit = 1 << 24
    else:
        value = (vals[0] << 24) | (vals[1] << 16) | (vals[2] << 8) | last
        limit = 1 << 8
    if last >= limit:
        return None
    if value > 0xFFFFFFFF:
        return None
    return ipaddress.IPv4Address(value)


def _part_value(part: str) -> int:
    if part[:2].lower() == "0x":
        return int(part, 16)
    if len(part) > 1 and part[0] == "0":
        return int(part, 8)
    return int(part, 10)


def is_numeric_host(host: str) -> bool:
    """主机名是否为"数字形态"(含各种进制/省略写法), 即必须按 IP 严格判定。

    这是关键判定: 数字形态**不允许**走域名那条路(白名单按名字比、回环放行都
    不该对它们生效)。
    """
    text = str(host or "").strip()
    if not text:
        return False
    if _ip(text) is not None:
        return True
    if _BARE_INT_RE.match(text.rstrip(".")):
        return True
    return parse_numeric(text) is not None


def resolve(host: str) -> List[ipaddress._BaseAddress]:
    """主机名 → 地址列表(数字形态自己求值, 不走 DNS); 解析失败返回 []。

    **不要**用这个函数做"是否安全"的判断 —— 调用方要拿结果去比白名单。
    """
    text = str(host or "").strip()
    if not text:
        return []
    direct = _ip(text.rstrip("."))
    if direct is not None:
        return [unmap(direct)]
    numeric = parse_numeric(text)
    if numeric is not None:
        return [numeric]
    out: List[ipaddress._BaseAddress] = []
    try:
        infos = socket.getaddrinfo(text, None, proto=socket.IPPROTO_TCP)
    except OSError:
        return []
    for info in infos:
        if not info or not info[4]:
            continue
        addr = _ip(str(info[4][0]))
        if addr is not None:
            mapped = unmap(addr)
            if mapped not in out:
                out.append(mapped)
    return out


def classify(host: str) -> Tuple[str, List[ipaddress._BaseAddress]]:
    """返回 (形态, 地址列表): 形态为 ``literal`` / ``numeric`` / ``name``。"""
    text = str(host or "").strip()
    if _ip(text.rstrip(".")) is not None:
        return "literal", resolve(text)
    if parse_numeric(text) is not None or _BARE_INT_RE.match(text.rstrip(".")):
        return "numeric", resolve(text)
    return "name", resolve(text)
