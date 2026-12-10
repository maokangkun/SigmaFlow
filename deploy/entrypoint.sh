#!/bin/sh
# 容器入口: 先把两个方向的 Unix socket 桥拉起来, 再 exec 真正的服务进程。
#
# 容器用 --network none 运行(没有网卡/路由/DNS), 所以沙箱里 who / ip route /
# ip addr / last / getent passwd / hostname 都只反映容器自己 —— 看不到宿主的
# 46 张网卡、flannel/calico 拓扑、真实内网段与宿主用户表。
#
# 代价是容器既进不来也出不去, 于是要两条桥(都是"挂进来的 socket 文件"):
#
#   出口 /run/sf-bridge/gw-<port>.sock   客户端端口 -> 宿主 127.0.0.1:<port>
#        容器内起 TCP 监听, 拨 unix。服务连模型网关(3425)走这条。
#   入口 /run/sf-bridge/svc-<port>.sock  宿主 <port> -> 容器内 127.0.0.1:<svc_port>
#        容器内起 unix 监听, 拨 TCP。外部用户访问服务走这条。
set -e

# 出口: 只用容器内监听, 不碰宿主
start_egress() {
  port="$1"
  sock="/run/sf-bridge/gw-${port}.sock"
  if [ -S "$sock" ]; then
    /usr/local/bin/sf-gw-bridge --mode container --port "$port" --socket "$sock" &
  else
    echo "[entrypoint] 未挂载 $sock —— 到宿主 127.0.0.1:$port 的通道不可用" >&2
  fi
}

# 入口: 容器内监听 unix, 拨本地服务端口
#
# 注意这里**不检查** socket 是否已存在 —— 它正是本桥要创建的。宿主侧那个
# 反向桥每来一个连接才拨一次, 所以只要文件出现就能通。
start_ingress() {
  name="$1"
  target_port="$2"
  sock="/run/sf-bridge/svc-${name}.sock"
  if [ -d "$(dirname "$sock")" ]; then
    rm -f "$sock" 2>/dev/null || true
    /usr/local/bin/sf-gw-bridge --mode host --port "$target_port" --socket "$sock" &
  else
    echo "[entrypoint] 未挂载 $(dirname "$sock") —— 外部无法访问容器服务" >&2
  fi
}

start_egress 3425
start_egress 18743   # SSO 换票: 宿主侧的 sf-egress-proxy 只放行 sso*.openxlab.org.cn:443
start_ingress 4199 4199

# --network none 下没有 DNS, sudo 每次都会尝试解析自己的主机名并告警
# ("unable to resolve host ...")。补一条静态映射即可, 与宿主的 /etc/hosts 无关。
if ! grep -q "$(hostname)" /etc/hosts 2>/dev/null; then
  echo "127.0.0.1 $(hostname) localhost" >> /etc/hosts 2>/dev/null || true
fi

# 切到服务账号再起服务: 容器内 root 只用于建桥与准备, 服务本身仍是非特权账号
# (它要能用 sudo 那条窄规则, 所以这里不能加 --no-new-privs)
exec setpriv --reuid 993 --regid 983 --groups 983,984 -- "$@"
