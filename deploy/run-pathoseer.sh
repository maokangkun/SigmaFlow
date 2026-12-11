#!/bin/bash
# 启动 PathoSeer 容器(--network none), 并接入两条 unix socket 桥。
#
# 隔离分两层:
#   容器: 独立 mount/pid/uts/net 命名空间 + **无网络栈** —— 容器里 who/last/ip route/
#         getent passwd/hostname 都只反映容器自己(实测: 路由表为空、只有 lo、
#         宿主 84 个账号变 19 个系统账号、主机名是容器名)。
#   sf-sandbox: 容器内仍有逐用户边界 —— 命令以 <名>-sf 身份在一次性命名空间里跑,
#        看不到服务自己的文件, 也碰不到彼此。
# 因此容器需要 5 个 capability: SYS_ADMIN/SYS_CHROOT(建 mount+pid+net 命名空间)、
# SETUID/SETGID(切到 <名>-sf)、DAC_OVERRIDE(启动器准备挂载点)。容器内 root 只多一条
# 窄 sudo 规则通往 sf-sandbox/sf-account, 与宿主同口径。
#
# apparmor=unconfined: 实测 docker-default 的 AppArmor 策略**禁止 mount**, 即使有
# SYS_ADMIN 也会 "mount: none already mounted or mount point busy"(实测 rc=32)。
# 容器内做命名空间隔离必须能 mount, 所以只能放开。代价与收益:
#   放开的是"容器内 root 能挂载" —— 它只能在**自己的 mount 命名空间**里挂, 容器没有
#   网络、没有 docker socket、也不持有宿主 CAP_SYS_ADMIN; 越不出容器。
#   换来的是逐用户隔离(<名>-sf 各自的一次性命名空间)在容器内继续成立。
set -euo pipefail

NAME=pathoseer
IMAGE=${IMAGE:-pathoseer:latest}
SCI=${SCI:-/home/maokangkun/.sigmaflow/pathoseer}
HOME_ROOT=${HOME_ROOT:-/home/maokangkun/pathoseer-home}
CONFIG=${CONFIG:-/home/maokangkun/pathoseer/pathoseer.json}
PORT=${PORT:-4199}
CPUS=${CPUS:-16}
MEM=${MEM:-64g}
# 与容器化前的线上一致(原 unit 里就是 --workers 16): 分片代理按会话 cookie 把同一
# 用户钉在一个 worker, 进程内状态(在飞 chat/journal/store 缓存)因此不会被并发写坏。
WORKERS=${WORKERS:-16}
# 源码挂载: 镜像里装的是构建那一刻的源码快照, 改代码就得重建镜像(约 5 分钟)。
# 这里把仓库 src 只读挂进来, 用 PYTHONPATH 盖掉已安装的旧副本 —— 于是"改代码"只需
# 重启容器(秒级)。依赖/系统包变了才需要重建镜像。
SRC=${SRC:-/data/mkk/github/SigmaFlow/src}
# 数据集只读挂载: 部署配置 files.dataRoots 与 home.cards[].data 里的路径都指向
# 它; 服务在容器里跑, 不挂的话部署配置的存在性校验(路径必须是容器内真实存在的
# 绝对路径)会把数据集整条静默过滤 —— 表现为首页示例卡的"文件附件"消失、数据页
# 目录为空。容器内路径与宿主一致, 配置不用改写。
DATA_ROOT=${DATA_ROOT:-/data/mkk/dataset/OpenPathogen}

docker rm -f "$NAME" >/dev/null 2>&1 || true

# SSO 换票要访问 sso*.openxlab.org.cn:443: 容器没有网络栈, 唯一通道是容器内
# 127.0.0.1:18743 -- 由 sf-gw-bridge 桥到宿主 sf-egress-proxy(只放行那两个域名)。
# no_proxy 覆盖回环, 让模型网关等其它通道照旧直连自己的 unix socket 桥。
#
# SIGMAFLOW_MAGPIE_URL: 这条桥把容器内 127.0.0.1:3425 转到宿主同端口(见
# gw-bridge.py): 容器里看到的地址与宿主一致, 服务配置不用改。但服务发现网关有两条
# 来源 —— 该环境变量, 或 ~/.config/magpie/gateway.json; 容器 HOME=/var/lib/sigmaflow
# 下没有那个文件, 宿主那份也挂不进来。缺了它就会退化成"未找到 magpie 网关",
# 模型目录探测失败 -> 新用户自动导入不执行 -> 模型列表为空(输入框只剩占位模型,
# 上下文用量环因 models.length===0 整个不渲染)。
docker run -d --name "$NAME" \
  --network none \
  --restart unless-stopped \
  --stop-timeout 30 \
  --cap-add SYS_ADMIN --cap-add SYS_CHROOT \
  --cap-add SETUID --cap-add SETGID --cap-add DAC_OVERRIDE \
  --security-opt apparmor=unconfined \
  --cpus "$CPUS" --memory "$MEM" \
  --gpus all \
  -v "$SCI:/data/sci:rw" \
  -v "$HOME_ROOT:/home/u:rw" \
  -v "$CONFIG:/data/config.json:ro" \
  -v /var/run/sf-bridge:/run/sf-bridge:rw \
  -v "$SRC:/mnt/src:ro" \
  -v "$DATA_ROOT:/data/mkk/dataset/OpenPathogen:ro" \
  -e SIGMAFLOW_SCIENCE_DIR=/data/sci \
  -e SIGMAFLOW_MULTI_USER=1 \
  -e SIGMAFLOW_DEPLOYMENT=/data/config.json \
  -e PYTHONPATH=/mnt/src \
  -e SIGMAFLOW_MAGPIE_URL=http://127.0.0.1:3425 \
  -e https_proxy=http://127.0.0.1:18743 \
  -e HTTPS_PROXY=http://127.0.0.1:18743 \
  -e no_proxy=127.0.0.1,localhost,::1 \
  -e NO_PROXY=127.0.0.1,localhost,::1 \
  "$IMAGE" --port "$PORT" --config /data/config.json --workers "$WORKERS"

echo "started $NAME (network=none, port $PORT, gpus=all)"
