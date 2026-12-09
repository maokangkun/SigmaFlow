#!/bin/bash
# setup-sandbox.sh — 在宿主上装 H1 沙箱(可反复执行, 幂等)。
#
#   sudo bash setup-sandbox.sh
#
# 做的事:
#   1. 建服务账号 sigmaflow + 沙箱账号模板用的组;
#   2. 把 sf-sandbox / sf-account 装到 /usr/local/sbin(root 所有, 0755);
#   3. sudoers 只放两条 NOPASSWD: 各一个脚本, 不给通配;
#   4. 数据根与个人目录迁到 sigmaflow 名下, 服务账号(sf-runner)获得读写组权限;
#   5. 把现有账号逐个补出 `<名>-sf` 沙箱身份(家目录指到 publicHome 下同名目录);
#   6. 打印自检结果(不重启服务 —— 那一步单独做)。
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"

[ "$(id -u)" -eq 0 ] || { echo "run as root: sudo bash $0" >&2; exit 1; }

SERVICE=sigmaflow        # Web 服务跑在这个账号上
RUNNER_GROUP=sf-runner   # 服务账号 + 沙箱账号共有组: 让服务能读用户项目文件
SCIENCE_ROOT=/data/mkk/home/.sigmaflow
PUBLIC_HOME=/home/maokangkun/pathoseer-home
SANDBOX_USERS=""         # 逗号分隔的额外沙箱账号(留空 = 每个 SF 账号一个)
SANDBOX_RO=""            # 额外的只读放行目录(冒号分隔)

echo "== 1/6 服务账号与组"
getent group "$RUNNER_GROUP" >/dev/null || groupadd --system "$RUNNER_GROUP"
if id "$SERVICE" >/dev/null 2>&1; then
  echo "  $SERVICE 已存在 (uid $(id -u "$SERVICE"))"
else
  useradd --system --create-home --home-dir /var/lib/sigmaflow \
          --shell /usr/sbin/nologin --comment "SigmaFlow service" "$SERVICE"
  echo "  $SERVICE 已创建 (uid $(id -u "$SERVICE"))"
fi
usermod -aG "$RUNNER_GROUP" "$SERVICE"

echo "== 2/6 安装 helper"
install -o root -g root -m 0755 "$HERE/sf-sandbox" /usr/local/sbin/sf-sandbox
install -o root -g root -m 0755 "$HERE/sf-account" /usr/local/sbin/sf-account
ls -l /usr/local/sbin/sf-sandbox /usr/local/sbin/sf-account

echo "== 3/6 sudoers"
cat > /etc/sudoers.d/sigmaflow-sandbox <<EOF
# SigmaFlow 命令沙箱: 服务账号只能调这两个脚本, 不给通配、不给 shell
Defaults:$SERVICE !requiretty
$SERVICE ALL=(root) NOPASSWD: /usr/local/sbin/sf-sandbox
$SERVICE ALL=(root) NOPASSWD: /usr/local/sbin/sf-account
EOF
chmod 0440 /etc/sudoers.d/sigmaflow-sandbox
visudo -cf /etc/sudoers.d/sigmaflow-sandbox

echo "== 3c/6 父目录可穿越"
# 降权后的服务账号(以及沙箱账号)不在宿主管理员组里, 要能"穿过" /home/<宿主账号>
# 才能到达 publicHome 与数据根。只加 x(穿越), 不加 r(列表): 看得见已知路径,
# 列不出这个目录里还有什么。
# 数据盘根: /data/mkk 原本是 0700(只有宿主管理员能进), 降权后的服务账号连
# venv 与源码都 exec 不了。只加 o+x(穿越), 不加 o+r(仍列不出这个目录里有什么)。
for parent in "$(dirname "$(readlink -f "$SCIENCE_ROOT")")" \
              "$(dirname "$(dirname "$(readlink -f "$SCIENCE_ROOT")")")"; do
  [ -d "$parent" ] || continue
  mode="$(stat -c %a "$parent")"
  case "$mode" in
    *1|*3|*5|*7) : ;;  # 已可穿越
    *) chmod o+x "$parent" && echo "  $parent -> $(stat -c %a "$parent")" ;;
  esac
done

echo "== 3d/6 日志与工作目录"
mkdir -p /var/log/sigmaflow
chown "$SERVICE:$SERVICE" /var/log/sigmaflow
chmod 750 /var/log/sigmaflow
# 服务进程的新家目录(配置与缓存落在里面, 不再用宿主管理员的家)
install -d -o "$SERVICE" -g "$SERVICE" -m 0750 /var/lib/sigmaflow

echo "== 4/6 数据根与个人目录属主"
if [ -d "$SCIENCE_ROOT" ]; then
  chgrp -R "$RUNNER_GROUP" "$SCIENCE_ROOT"
  chmod -R g+rwX "$SCIENCE_ROOT"
  chmod g+s "$SCIENCE_ROOT"
fi
if [ -d "$PUBLIC_HOME" ]; then
  chgrp -R "$RUNNER_GROUP" "$PUBLIC_HOME"
  chmod -R g+rwX "$PUBLIC_HOME"
  chmod g+s "$PUBLIC_HOME"
fi
ls -ld "$SCIENCE_ROOT" "$PUBLIC_HOME"

echo "== 4b/6 源码可读(降权后的服务账号要 import 自己)"
# 仓库里若有 660/600 的文件(例如手工拷进去的补丁), 服务账号就读不到。这里只给
# 缺 other-read 的那些文件补 ACL(不递归改全仓、不动 git 里的模式位), 只授给服务
# 账号一个主体, 其它本机用户仍然读不到。
SRC_ROOT=/data/mkk/github/SigmaFlow
if [ -d "$SRC_ROOT" ] && command -v setfacl >/dev/null 2>&1; then
  changed=0
  while IFS= read -r f; do
    setfacl -m "u:$SERVICE:r" "$f" 2>/dev/null && changed=$((changed+1))
  done < <(find "$SRC_ROOT/src" "$SRC_ROOT/tests" "$SRC_ROOT/.venv" "$SRC_ROOT/pyproject.toml" \
                -maxdepth 8 -type f ! -perm -o=r 2>/dev/null)
  while IFS= read -r d; do
    setfacl -m "u:$SERVICE:x" "$d" 2>/dev/null || true
  done < <(find "$SRC_ROOT/src" "$SRC_ROOT/tests" "$SRC_ROOT/.venv" \
                -maxdepth 8 -type d ! -perm -o=x 2>/dev/null)
  echo "  补了 $changed 个文件的可读 ACL"
else
  echo "  跳过(没有 setfacl 或源码目录)" >&2
fi

echo "== 5/6 现有账号的沙箱身份"
if [ -d "$PUBLIC_HOME" ]; then
  for d in "$PUBLIC_HOME"/*/; do
    [ -d "$d" ] || continue
    acct="$(basename "$d")"
    sf="${acct}-sf"
    # 安装脚本本身由 root 运行(操作者), 而 sf-account 默认只认服务账号 ——
    # 这里把"调用者"显式声明成当前 sudo 用户, 等价于操作者亲自建号。
    SF_SANDBOX_CALLER="${SUDO_USER:-root}" \
    /usr/local/sbin/sf-account --user "$sf" --home "${d%/}" >/dev/null 2>&1 \
      && echo "  $sf ok" || echo "  $sf FAILED"
    usermod -g "$RUNNER_GROUP" "$sf" 2>/dev/null || true
    chgrp -R "$RUNNER_GROUP" "${d%/}" 2>/dev/null || true
    chmod -R g+rwX "${d%/}" 2>/dev/null || true
    chmod 2770 "${d%/}" 2>/dev/null || true
    chmod g+s "${d%/}" 2>/dev/null || true
  done
fi

echo "== 5b/6 网络策略: 按沙箱账号 uid 丢内网, 公网照常"
# 沙箱进程是各自独立的 `<名>-sf` 账号, 按 uid 精确匹配, 服务进程与其它用户不受影响。
# 丢: RFC1918 / 链路本地(含云元数据) / CGNAT; 留: 回环(本地多进程/并行计算要用)
# 与公网(pip/conda/下载数据)。规则在名空间外, 沙箱里既看不到也改不了。
if command -v nft >/dev/null 2>&1; then
  SBX_UIDS=""
  if [ -d "$PUBLIC_HOME" ]; then
    for d in "$PUBLIC_HOME"/*/; do
      [ -d "$d" ] || continue
      uid="$(id -u -- "$(basename "$d")-sf" 2>/dev/null || true)"
      # nft 的集合元素用逗号分隔(空格是语法错误)
      [ -n "$uid" ] && SBX_UIDS="${SBX_UIDS:+$SBX_UIDS, }$uid"
    done
  fi
  nft list table inet sigmaflow_sandbox >/dev/null 2>&1 && nft delete table inet sigmaflow_sandbox
  # 规则写成临时文件再喂给 nft: 便于看报错、也避免 heredoc 与 if 结构互相干扰
  # 唯一放行的内网目标: 部署自己的 DNS(本机 resolv.conf 里的 nameserver)。
  # 只放 53 端口 —— 能解析公网域名, 但解析不到的东西依然连不上; 不放它的话
  # pip/conda/下载数据全都用不了(实测: 内网 DNS 被丢 -> "Could not resolve host")。
  DNS_IPS="$(awk '/^nameserver/ {print $2}' /etc/resolv.conf | grep -E '^[0-9.]+$' | paste -sd, -)"
  NFT_FILE="$(mktemp)"
  cat > "$NFT_FILE" <<NFT_EOF
table inet sigmaflow_sandbox {
  set sandbox_uids { type uid; flags interval; elements = { ${SBX_UIDS:-65534} } }
  set dns_ips { type ipv4_addr; flags interval; elements = { ${DNS_IPS:-127.0.0.53} } }
  chain out {
    type filter hook output priority 0; policy accept;
    meta skuid @sandbox_uids ip daddr @dns_ips udp dport 53 accept
    meta skuid @sandbox_uids ip daddr @dns_ips tcp dport 53 accept
    meta skuid @sandbox_uids ip  daddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16, 100.64.0.0/10 } drop
    meta skuid @sandbox_uids ip6 daddr { fc00::/7, fe80::/10 } drop
  }
}
NFT_EOF
  if nft -f "$NFT_FILE"; then
    echo "  nft 规则已装(沙箱 uid: ${SBX_UIDS:-无})"
  else
    echo "  nft 规则安装失败 —— 沙箱内网出口未收紧, 请检查上面的报错" >&2
  fi
  rm -f "$NFT_FILE"
else
  echo "  nft 不存在, 跳过网络策略" >&2
fi

echo "== 6/6 自检"
echo -n "  sudo 规则: "; sudo -n -u "$SERVICE" sudo -n -l 2>/dev/null | grep -c sf-sandbox || true
echo -n "  helper 权限: "; stat -c '%U %a %n' /usr/local/sbin/sf-sandbox
echo "  单元文件: $(dirname "$HERE")/.. 下的 sigmaflow-web.service / pathoseer-web.service"
echo "  提醒: 装单元与切服务是单独一步(会短暂停机), 见 docs/SECURITY_SANDBOX.md"