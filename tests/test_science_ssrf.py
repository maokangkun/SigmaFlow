"""SSRF 出站白名单: 各种 IP 编码写法都必须拦下。

背景(线上实测的绕过): 只拦"内网 IP"不够 —— ``2130706433`` 是 127.0.0.1 的十进制,
``0177.0.0.1`` 八进制, ``0x7f.0.0.1`` 十六进制, ``127.1`` 是省略形式。旧实现用
``ipaddress.ip_address`` 判"是不是字面量", 这些写法全部抛 ValueError 被当成域名;
而域名分支在解析后又对回环无条件放行 —— 于是
``/api/providers/test`` 指向 ``http://2130706433:22`` 就能扫本机。

这里把"必须拒绝"的写法钉死。
"""

import pytest

from sigmaflow.server import science_admin as A


# 全部指向 127.0.0.1 的编码写法
LOOPBACK_ENCODINGS = [
    "2130706433",
    "0x7f000001",
    "017700000001",
    "127.1",
    "127.0.1",
    "0x7f.0.0.1",
    "0177.0.0.1",
    "0177.0000.0000.0001",
    "0x7f.0.0.01",
    "127.0.0.01",
    "::ffff:127.0.0.1",
]

# 指向内网的编码写法
PRIVATE_ENCODINGS = [
    "167772161",  # 10.0.0.1
    "0x0a000001",  # 10.0.0.1
    "012.0.0.1",  # 10.0.0.1
    "3232235777",  # 192.168.1.1
]

# 指向云元数据的编码写法
METADATA_ENCODINGS = [
    "2852039166",  # 169.254.169.254
    "0xa9fea9fe",  # 169.254.169.254
]


@pytest.mark.parametrize(
    "host", LOOPBACK_ENCODINGS + PRIVATE_ENCODINGS + METADATA_ENCODINGS
)
def test_encoded_hosts_are_rejected(host):
    """所有编码写法都必须被拒 —— 不管它解析到哪里。"""
    assert A._host_is_literal(host) is True, f"{host} 应被判为 IP 字面量"
    assert A._egress_allowed(host, host) is False, f"{host} 应被拒绝"


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_canonical_local_service_allowed_only_on_known_ports(host):
    """本机服务按**端口**放行: 部署里真实存在的服务端口可以, 其余一律拒。

    原来回环无条件放行, 于是 http://127.0.0.1:22 能探到 SSH banner; 而 requests
    会把 %31%32%37.0.0.1 之类规范化成 127.0.0.1 —— 回环全放行本身才是洞。
    """
    for port in (80, 443, 3425, 4110):
        assert A._egress_allowed(host, host, port) is True, (host, port)
    for port in (22, 6379, 11211, 19099, 8080):
        assert A._egress_allowed(host, host, port) is False, (host, port)
    # 不传端口 = 不知道要连哪个服务 = 拒绝(默认拒绝比默认放行安全)
    assert A._egress_allowed(host, host) is False


def test_percent_encoded_loopback_is_blocked_at_runtime():
    """requests 会把 %31%32%37.0.0.1 规范化成 127.0.0.1（实测打到内网）。

    这类编码在 URL 层看不出来, 靠的是运行时按**规范化后的主机+端口**判定。
    """
    import requests

    sess = A._guarded_session(requests.Session())
    adapter = sess.get_adapter("http://127.0.0.1/")
    req = requests.Request("GET", "http://%31%32%37.0.0.1:19099/").prepare()
    with pytest.raises(OSError):
        adapter.send(req)


def test_backslash_userinfo_is_blocked_at_runtime():
    """`127.0.0.1\@evil.com`: urllib 把主机当 evil.com, requests 却连 127.0.0.1。"""
    import requests

    sess = A._guarded_session(requests.Session())
    adapter = sess.get_adapter("http://127.0.0.1/")
    req = requests.Request("GET", "http://127.0.0.1\\@evil.com:19099/").prepare()
    with pytest.raises(OSError):
        adapter.send(req)


def test_allowlist_entries_can_pin_a_port(monkeypatch):
    """ "10.20.30.40:8080" 只放该端口; 裸条目不限端口。"""
    monkeypatch.setattr(A, "_deploy_egress_allow", lambda: ["10.20.30.40:8080"])
    assert A._egress_allowed("10.20.30.40", "10.20.30.40", 8080) is True
    assert A._egress_allowed("10.20.30.40", "10.20.30.40", 8081) is False


@pytest.mark.parametrize("host", ["example.com", "pypi.org", "sso.openxlab.org.cn"])
def test_ordinary_hostnames_are_not_literals(host):
    assert A._host_is_literal(host) is False


@pytest.mark.parametrize(
    "url",
    [
        "http://2130706433:22/",
        "http://0177.0.0.1/",
        "http://0x7f.0.0.1/",
        "http://127.1/admin",
        "http://0x7f000001:8080/",
        "http://2852039166/latest/meta-data/",
    ],
)
def test_check_outbound_url_rejects_encodings(url):
    """/api/providers/test、展示台这类入口在保存/请求前就要拒。"""
    with pytest.raises(Exception):
        A._check_outbound_url(url)


def test_check_outbound_url_allows_public():
    assert (
        A._check_outbound_url("https://api.openai.com/v1")
        == "https://api.openai.com/v1"
    )


def test_metadata_encodings_detected():
    for host in METADATA_ENCODINGS:
        assert A._is_metadata_host(host) is True, host


def test_metadata_cannot_be_allowlisted(monkeypatch):
    """元数据地址即使写进部署白名单也不能开 —— 那是凭据通道。"""
    monkeypatch.setattr(
        A, "_deploy_egress_allow", lambda: ["169.254.169.254", "0.0.0.0/0"]
    )
    assert A._egress_allowed("169.254.169.254", "169.254.169.254") is False
    assert A._egress_allowed("2852039166", "169.254.169.254") is False


def test_guarded_adapter_blocks_encoded_loopback():
    """运行时的逐跳判定也必须挡住(这是最后一道)。"""
    import requests

    sess = A._guarded_session(requests.Session())
    adapter = sess.get_adapter("http://2130706433/")
    req = requests.Request("GET", "http://2130706433:22/").prepare()
    with pytest.raises(OSError):
        adapter.send(req)
