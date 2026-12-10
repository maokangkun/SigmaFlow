#!/usr/bin/env python3
"""sf-egress-proxy — 给 `--network none` 的容器开一条**极窄**的出网通道。

为什么需要
----------
容器整体断网(路由表为空、只看得到 lo), 这样沙箱里的 `ip route`/`who`/宿主用户表
全部干净。但 SSO 登录必须由**服务进程**访问 `https://sso.openxlab.org.cn` 换票 ——
服务进程在容器里, 出不去, 登录就不可用。

做法
----
这是一个只做 HTTP `CONNECT` 的代理, 且**只允许白名单里的 host:port**:

  * 请求行必须是 `CONNECT <host>:<port>`; 其它方法(普通 HTTP 代理请求)一律 405;
  * host 必须命中白名单, 端口必须 443; 否则 403 并记一行日志;
  * 命中后转发字节流, 不做 TLS 解密(不 MITM, 不会削弱证书校验)。

容器一侧由 sf-gw-bridge 把它映射成 `127.0.0.1:<port>`; 服务通过
`https_proxy=http://127.0.0.1:<port>` 使用它, 且 `no_proxy` 覆盖回环, 所以模型网关
(纯 HTTP, 127.0.0.1:3425) 等其他通道不受影响。

安全边界: 白名单是**编译进这条命令的常量**(环境变量可覆盖, 但只有部署者能改),
容器里的用户既看不到也改不了这条通道 —— 它只能连 sso.openxlab.org.cn:443。
"""

import argparse
import os
import re
import select
import socket
import socketserver
import sys

# 白名单只在**部署期**改(容器里的用户看不到也改不了这条通道)。当前放行:
#   SSO 登录换票 / 短信验证码(WorkBuddy) / OAuth relay
DEFAULT_ALLOW = (
    "sso.openxlab.org.cn:443,"
    "sso.staging.openxlab.org.cn:443,"
    "user-login-demo-49546.app.workbuddy.host:443,"
    "www.workbuddy.cn:443"
)

_CONNECT_RE = re.compile(r"^CONNECT\s+([A-Za-z0-9._:-]+):(\d+)\s+HTTP/1\.[01]$")

# 与 ssf_netaddr 同一套规则(此脚本独立部署在 /usr/local/sbin, 不 import 应用包):
# inet_aton 认识的 1~4 段数字写法, 每段可为十进制 / 0x 十六进制 / 0 开头八进制。
_NUM_PART = r"(?:0[xX][0-9a-fA-F]+|0[0-7]*|[0-9]+)"
_NUMERIC_RE = re.compile(r"^%s(?:\.%s){0,3}\.?$" % (_NUM_PART, _NUM_PART))


def _is_numeric_host(host: str) -> bool:
    """数字形态(含各种进制与省略写法)一律按 IP 判 —— 不允许用名字规则放行。

    CONNECT 目标本来就必须是白名单里的域名, 但如果不认这些写法, 一个
    `CONNECT 2130706433:443` 会走到"名字不在白名单 → 403", 看似安全; 真正的问题是
    某些部署会把白名单放宽成 CIDR。这里显式判出来, 让数字形态永远走 IP 分支。
    """
    return bool(_NUMERIC_RE.match(str(host or "").strip()))


def _pump(a, b):
    try:
        while True:
            r, _, x = select.select([a, b], [], [a, b], 300)
            if x or not r:
                return
            for src in r:
                dst = b if src is a else a
                try:
                    data = src.recv(65536)
                except OSError:
                    return
                if not data:
                    return
                try:
                    dst.sendall(data)
                except OSError:
                    return
    finally:
        for s in (a, b):
            try:
                s.close()
            except OSError:
                pass


class Handler(socketserver.BaseRequestHandler):
    allow = set()

    def handle(self):
        sock = self.request
        sock.settimeout(15)
        buf = b""
        while b"\r\n\r\n" not in buf and len(buf) < 8192:
            try:
                chunk = sock.recv(2048)
            except OSError:
                return
            if not chunk:
                return
            buf += chunk
        line = buf.split(b"\r\n", 1)[0].decode("latin-1", "replace").strip()
        m = _CONNECT_RE.match(line)
        if not m:
            sock.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
            sys.stderr.write("[sf-egress] 拒绝非 CONNECT 请求: %s\n" % line[:80])
            return
        host, port = m.group(1).lower(), int(m.group(2))
        if _is_numeric_host(host):
            sock.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            sys.stderr.write("[sf-egress] 拒绝数字形态目标 %s:%d\n" % (host, port))
            return
        if "%s:%d" % (host, port) not in self.allow:
            sock.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            sys.stderr.write("[sf-egress] 拒绝目标 %s:%d(不在白名单)\n" % (host, port))
            return
        try:
            up = socket.create_connection((host, port), timeout=15)
        except OSError as err:
            sock.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            sys.stderr.write("[sf-egress] 连接 %s:%d 失败: %s\n" % (host, port, err))
            return
        sock.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        _pump(sock, up)


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bind", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=18443)
    ap.add_argument(
        "--allow", default=os.environ.get("SF_EGRESS_ALLOW") or DEFAULT_ALLOW
    )
    args = ap.parse_args()

    allow = {x.strip().lower() for x in args.allow.split(",") if x.strip()}
    if not allow:
        sys.stderr.write("[sf-egress] 白名单为空, 拒绝启动\n")
        return 2
    Handler.allow = allow
    srv = Server((args.bind, args.port), Handler)
    sys.stderr.write(
        "[sf-egress] 就绪 %s:%d, 白名单=%s\n" % (args.bind, args.port, sorted(allow))
    )
    sys.stderr.flush()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
