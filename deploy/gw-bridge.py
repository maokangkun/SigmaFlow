#!/usr/bin/env python3
"""模型网关/内网服务的 Unix socket 桥 —— 让 --network none 的容器仍能用到宿主服务。

为什么需要
----------
容器用 `--network none` 启动: 里面没有网卡、没有路由、没有 DNS, 于是
`ip route`、`/proc/net/*`、`/sys/class/net` 全部只反映容器自己 —— 这正是我们要的
(宿主 46 张网卡、flannel/calico 拓扑、内网段全部不可见)。

但 LLM 网关跑在宿主 127.0.0.1:3425, 断网就连不上。桥的做法:

  宿主侧(本脚本 --mode host):  监听 unix socket, 每来一个连接就拨 TCP 127.0.0.1:<port>
  容器侧(本脚本 --mode container): 监听 127.0.0.1:<port>, 每来一个连接就拨 unix socket

容器里看到的仍是 127.0.0.1:3425, 与宿主端口号一致, 服务配置不用改; 而这条"网络"
实际上是一个挂进来的文件, 容器里**无法**借它去连别的地址(桥只拨固定回环端口)。

用途不止模型: 沙箱/服务要用的内网服务都按这个模式各开一条, 一一对应、显式放行。
"""

import argparse
import os
import select
import socket
import socketserver
import sys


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


class _UnixIn(socketserver.BaseRequestHandler):
    """宿主侧: 来一个 unix 连接, 拨宿主的 TCP 回环端口。"""

    target_port = 0

    def handle(self):
        try:
            up = socket.create_connection(("127.0.0.1", self.target_port), timeout=10)
        except OSError as err:
            sys.stderr.write("[gw-bridge] 拨 %d 失败: %s\n" % (self.target_port, err))
            return
        _pump(self.request, up)


class _TcpIn(socketserver.BaseRequestHandler):
    """容器侧: 来一个 TCP 连接, 拨挂进来的 unix socket。"""

    unix_path = ""

    def handle(self):
        try:
            up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            up.settimeout(10)
            up.connect(self.unix_path)
        except OSError as err:
            sys.stderr.write("[gw-bridge] 拨 socket 失败: %s\n" % err)
            return
        _pump(self.request, up)


class _UnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = False


class _TcpServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("host", "container"), required=True)
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--socket", required=True)
    # socket 的属主: 缺省就是服务账号 sigmaflow(993) 与 sf-runner(984) —— 容器与宿主
    # 共用同一组 id, 桥两侧才都能打开。
    ap.add_argument(
        "--socket-uid", type=int, default=int(os.environ.get("SF_SOCKET_UID") or 993)
    )
    ap.add_argument(
        "--socket-gid", type=int, default=int(os.environ.get("SF_SOCKET_GID") or 984)
    )
    args = ap.parse_args()

    if args.mode == "host":
        try:
            os.unlink(args.socket)
        except FileNotFoundError:
            pass
        except OSError as err:
            sys.stderr.write("[gw-bridge] 清理旧 socket 失败: %s\n" % err)
            return 1
        _UnixIn.target_port = args.port
        server = _UnixServer(args.socket, _UnixIn)
        # socket 会落在**挂载共享**的目录里: 容器侧以 root 创建, 宿主侧桥以服务账号
        # 打开 ---- 不统一属主就是 EACCES(实测)。归属固定到服务账号(993) + sf-runner(984)。
        try:
            os.chmod(args.socket, 0o660)
            if os.geteuid() == 0:
                os.chown(args.socket, args.socket_uid, args.socket_gid)
        except OSError as err:
            sys.stderr.write("[gw-bridge] 设置 socket 属主失败: %s\n" % err)
        sys.stderr.write(
            "[gw-bridge] host: %s -> 127.0.0.1:%d\n" % (args.socket, args.port)
        )
    else:
        _TcpIn.unix_path = args.socket
        server = _TcpServer(("127.0.0.1", args.port), _TcpIn)
        sys.stderr.write(
            "[gw-bridge] container: 127.0.0.1:%d -> %s\n" % (args.port, args.socket)
        )

    sys.stderr.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
        if args.mode == "host":
            try:
                os.unlink(args.socket)
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
