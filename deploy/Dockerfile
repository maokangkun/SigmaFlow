# PathoSeer 服务镜像(容器化部署)。
#
# 与仓库根目录 Dockerfile 的区别: 那个是"从 PyPI 装发布版"的通用镜像; 这个是本机
# 部署用的 —— 打**当前源码**, uid/gid 与宿主服务账号一致(绑定的数据根属主不变),
# 并把命令沙箱那套(窄 sudo 规则 + sf-sandbox + sf-account)**原样搬进容器**。
#
# 为什么容器里还要沙箱: 容器锁住的是"这台机器"(网络/宿主用户表/宿主文件系统),
# 但容器内所有命令如果都以同一个 uid 跑, 用户之间就互相能读写了 —— 那等于把
# 逐用户隔离丢掉。所以两层: 容器 = 系统边界, sf-sandbox = 用户边界。
FROM docker.m.daocloud.io/library/python:3.12-slim

# nodejs: 分片模式的会话粘性代理(science_shard_proxy.js)是一个 node 脚本, 线上
# 就是 `--workers 16` 跑它; 没有 node 时只能退化成单进程, 与线上行为不一致。
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      procps iproute2 ca-certificates tzdata sudo nodejs \
      build-essential util-linux \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml README.md /app/
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1

# 依赖装在 COPY src/ **之前**, 这样改源码不会让这一层失效(每次重建省几分钟)。
# cryptography: SSO 换票要用 RSA(PKCS#1 v1.5)加密 clientId||secret||时间戳。
# 它属于 pyproject 的 mods-sign extra, 默认不装 —— 少了它 SSO 登录会在点击时报
# "服务端缺少 cryptography 库"。
# 用国内镜像源: 官方 PyPI 在这台机器上只有 ~80KB/s, 装一次要十几分钟(实测超时)。
ARG PIP_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple
RUN python -m pip install --no-cache-dir -i "$PIP_INDEX" cryptography
COPY src/ /app/src/

# 服务账号: uid/gid 与宿主一致; 附加组 sf-runner(984) 让服务能读写用户目录
RUN groupadd -g 983 sigmaflow \
 && groupadd -g 984 sf-runner \
 && useradd -u 993 -g 983 -G 984 -M -d /var/lib/sigmaflow -s /usr/sbin/nologin sigmaflow \
 && python -m pip install --no-cache-dir /app \
 && mkdir -p /var/lib/sigmaflow /home/u \
 && chown -R 993:983 /app /var/lib/sigmaflow /home/u

# 命令沙箱启动器(与宿主同一份脚本, 同一套安全约束)
COPY scripts/sandbox/sf-sandbox /usr/local/sbin/sf-sandbox
COPY scripts/sandbox/sf-account /usr/local/sbin/sf-account
RUN chmod 0755 /usr/local/sbin/sf-sandbox /usr/local/sbin/sf-account \
 && printf '%s\n' \
      'Defaults:sigmaflow !requiretty' \
      'sigmaflow ALL=(root) NOPASSWD: /usr/local/sbin/sf-sandbox' \
      'sigmaflow ALL=(root) NOPASSWD: /usr/local/sbin/sf-account' \
      > /etc/sudoers.d/sigmaflow-sandbox \
 && chmod 0440 /etc/sudoers.d/sigmaflow-sandbox \
 && visudo -c -q

# 桥 + 入口(需要在 root 阶段装好并设权限)
COPY deploy/entrypoint.sh /usr/local/bin/sf-container-entrypoint
COPY deploy/gw-bridge.py /usr/local/bin/sf-gw-bridge
RUN chmod 0755 /usr/local/bin/sf-container-entrypoint /usr/local/bin/sf-gw-bridge

ENV HOME=/var/lib/sigmaflow \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

EXPOSE 4199
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:4199/api/health', timeout=4).status==200 else 1)"

# 入口以 root 起: 建桥 -> 切到服务账号 -> 起服务。容器内 root 只有一条窄 sudo 规则
# 通往 sf-sandbox/sf-account, 与宿主部署同一约束。
ENTRYPOINT ["/usr/local/bin/sf-container-entrypoint", "sigmaflow", "serve"]
