#!/bin/bash
# check-service-secrets.sh — 降权部署的"服务账号能否读到自己的密钥/配置"自检。
#
# 为什么需要它: H1 把服务从宿主账号降到了专用账号(sigmaflow), 而数据根里早期
# 落下的文件属主仍是宿主账号。session_secret 是 0600 —— 服务读不出来时登录会
# 直接失败(science_auth 里是 hard error, 故意不自动轮换, 见该处注释)。2026-12-09
# 就踩过一次: pathoseer 的密钥 own=maokangkun, 重启后无法登录约 2.5 分钟。
#
# 用法:
#   sudo bash check-service-secrets.sh                 # 只检查(默认两个部署)
#   sudo bash check-service-secrets.sh --fix           # 把读不到的改成属主=运行账号
#   sudo bash check-service-secrets.sh --root <dir> --user <acct>
#
# 只动属主/权限, **不动内容** —— 不会让任何人掉线。退出码: 0 全部可读, 1 有读不到的。
set -uo pipefail

FIX=0
ROOTS=("/data/mkk/home/.sigmaflow/science" "/home/maokangkun/.sigmaflow/pathoseer")
ACCT_DEFAULT="sigmaflow"

while [ $# -gt 0 ]; do
  case "$1" in
    --fix)  FIX=1; shift ;;
    --root) ROOTS=("${2:-}"); shift 2 ;;
    --user) ACCT_DEFAULT="${2:-}"; shift 2 ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    *) echo "未知参数: $1" >&2; exit 64 ;;
  esac
done

[ "$(id -u)" = "0" ] || { echo "需要 root(检查别人属主的 0600 文件)" >&2; exit 64; }
id "$ACCT_DEFAULT" >/dev/null 2>&1 || { echo "账号不存在: $ACCT_DEFAULT" >&2; exit 64; }

bad=0
for R in "${ROOTS[@]}"; do
  [ -d "$R" ] || { echo "跳过(不存在): $R"; continue; }
  echo "=== $R (运行账号 $ACCT_DEFAULT)"
  # 只挑服务真正要写的/读的 0600 文件; 逐个以目标账号身份试读
  while IFS= read -r f; do
    [ -e "$f" ] || continue
    if sudo -u "$ACCT_DEFAULT" test -r "$f"; then
      printf '  OK       %s\n' "$f"
    else
      bad=$((bad+1))
      printf '  UNREADABLE %s (属主 %s)\n' "$f" "$(stat -c '%U:%G %a' "$f")"
      if [ "$FIX" = "1" ]; then
        chown "$ACCT_DEFAULT:$ACCT_DEFAULT" "$f" && chmod 600 "$f" \
          && echo "    -> 已改属主为 $ACCT_DEFAULT(内容未动, 会话不受影响)"
      else
        echo "    -> 修法: sudo chown $ACCT_DEFAULT:$ACCT_DEFAULT '$f'   (或 --fix)"
      fi
    fi
  done < <(find "$R" -maxdepth 2 -type f -perm 600 2>/dev/null)
done

if [ "$bad" -gt 0 ] && [ "$FIX" = "0" ]; then
  echo
  echo "有 $bad 个文件服务账号读不到 —— 这些路径上的功能(登录/会话)会失败。"
  exit 1
fi
echo
echo "全部可读。"
