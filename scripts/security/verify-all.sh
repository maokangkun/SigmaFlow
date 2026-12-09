#!/bin/bash
# 逐条把渗透测试报告的 21 项在**线上**打一遍，只从外部看结果。
#   用法: sudo bash verify-all.sh [端口] [数据根]
#   默认验 sigmaflow(4110)；传 4121 与 pathoseer 数据根可验另一套部署。
set -uo pipefail
PORT="${1:-4110}"
ROOT="${2:-/data/mkk/home/.sigmaflow/science}"
# 部署配置(可选): 会话 cookie 名按 publicPath 带前缀, 签 cookie 时要用同一份配置,
# 否则打到 pathoseer 上会因为 cookie 名不对而全部 401
DEPLOY="${3:-}"

# sudo 会重置环境, 这里的变量不能靠 export 传给子进程 —— 下面签 cookie 的
# `env` 调用里再显式带上。
DEPLOY_ENV=()
if [ -n "$DEPLOY" ]; then DEPLOY_ENV=("SIGMAFLOW_DEPLOYMENT=$DEPLOY"); fi
BASE="http://127.0.0.1:$PORT"
REPO=/data/mkk/github/SigmaFlow

pass=0; fail=0
ok()   { pass=$((pass+1)); printf '  \033[32mPASS\033[0m %-4s %s\n' "$1" "$2"; }
bad()  { fail=$((fail+1)); printf '  \033[31mFAIL\033[0m %-4s %s\n' "$1" "$2"; }
check() { # id 期望 实际 说明
  if [ "$2" = "$3" ]; then ok "$1" "$4 ($3)"; else bad "$1" "$4 (期望 $2, 实得 $3)"; fi
}
code() { curl -s -o /dev/null -w '%{http_code}' "$@"; }

# 一个普通用户(非管理员)的会话 cookie: 直接按服务端密钥签发, 用于验证鉴权面。
# 用带前缀的标记行取: python 启动期可能往 stdout 写别的行(实测拿到过一条警告),
# 直接 tail -1 会拿到垃圾值, 后面所有带 cookie 的断言都会变成 401 的假阳性。
PYSRC='from sigmaflow.server.science_auth import _session_cookie_name as n, _session_token as t; print("SFCOOKIE:" + n() + "=" + t("test"))'
COOKIE=$(
  sudo -n -u sigmaflow env SIGMAFLOW_SCIENCE_DIR="$ROOT" PYTHONPATH=$REPO/src \
    "${DEPLOY_ENV[@]}" $REPO/.venv/bin/python -c "$PYSRC" 2>/dev/null \
  | sed -n 's/^SFCOOKIE://p' | tail -1
)
H=(-H "Cookie: $COOKIE" -H 'Origin: '"$BASE" -H 'Content-Type: application/json')
# 自校验: cookie 必须真的能登进 test 账号, 否则后面所有断言都会假阳性/假阴性
ME=$(curl -s "${H[@]}" $BASE/api/auth/me)
case "$ME" in
  *'"name":"test"'*) : ;;
  *) echo "致命: 拿不到普通用户会话(cookie 长度 ${#COOKIE})，中止" >&2; exit 2 ;;
esac

echo "=== 目标: $BASE (数据根 $ROOT)"
echo
echo "--- 严重"
check C1 401 "$(code -X POST -H 'Content-Type: application/json' -H "Origin: $BASE" -d '{"email":"x@y","password":"Passw0rd!1","role":"ADMIN"}' $BASE/admin/api/auth/setup)" "匿名建首个管理员被拒"
check C1 403 "$(code "${H[@]}" -X POST -d '{"email":"x@y","password":"Passw0rd!1","role":"ADMIN"}' $BASE/admin/api/auth/setup)" "普通用户建管理员被拒"
check C2 403 "$(code "${H[@]}" -X POST -d '{"email":"m@x","password":"Passw0rd!1","role":"ADMIN"}' $BASE/admin/api/create-user)" "普通 cookie 不能建管理员"
check C2 403 "$(code "${H[@]}" -X POST -d '{"name":"k","expiresIn":"never"}' $BASE/admin/api/api-keys)" "普通 cookie 不能签 API key"
check C3 403 "$(code -X POST -H 'Content-Type: application/json' -H "Origin: $BASE" -d '{"username":"zz_probe_x","password":"Str0ng!pass"}' $BASE/api/auth/register)" "自助注册已关闭"
check C4 403 "$(code "${H[@]}" "$BASE/api/fs/file?path=/home/maokangkun/.bash_history")" "读家目录历史被拒"
check C4 403 "$(code "${H[@]}" "$BASE/api/fs/file?path=$(readlink -f "$ROOT")/session_secret")" "读会话密钥被拒"
check C4 403 "$(code "${H[@]}" "$BASE/api/fs/file?path=/etc/passwd")" "读 /etc/passwd 被拒"
check C5 200 "$(code "${H[@]}" "$BASE/api/fs/dirs?path=/home")" "目录接口可用(越界回落)"
C5BODY=$(curl -s "${H[@]}" "$BASE/api/fs/dirs?path=/home")
if echo "$C5BODY" | grep -q '"name":"\(wangmiao\|luoxiao\|flashrt\)"'; then bad C5 "枚举到其他系统用户"; else ok C5 "未枚举出其他系统用户"; fi
check C6 401 "$(code -X POST -H 'Content-Type: application/json' -H "Origin: $BASE" -d '{"source":"/tmp/x"}' $BASE/api/mods/install)" "匿名安装模块被拒"
check C6 403 "$(code "${H[@]}" -X POST -d '{"path":"/tmp","name":"zz_probe_dir"}' $BASE/api/fs/mkdir)" "在 /tmp 建目录被拒"
echo
echo "--- 高危"
check H1 401 "$(code -X POST -H 'Content-Type: application/json' -H "Origin: $BASE" -d '{"cmd":"id"}' $BASE/api/fs/exec)" "匿名执行命令被拒"
check H2 401 "$(code -X POST -H 'Content-Type: application/json' -H "Origin: $BASE" -d '{"type":"pipe","name":"zz","data":{}}' $BASE/api/update)" "匿名改管道被拒"
check H2 403 "$(code "${H[@]}" -X POST -d '{"type":"pipe","name":"zz","data":{}}' $BASE/api/update)" "普通用户改管道被拒"
check H3 401 "$(code -X POST -H 'Content-Type: application/json' -d '{"model":"Qwen3-Embedding-8B","input":["t"]}' http://127.0.0.1:8888/v1/embeddings)" "推理面(明文)需 token"
check H3 401 "$(code -k -X POST -H 'Content-Type: application/json' -d '{"model":"Qwen3-Embedding-8B","input":["t"]}' https://127.0.0.1:8888/v1/embeddings)" "推理面(TLS)需 token"
# 回环是有意放行的(本机模型网关/内置 MCP 都走它), 所以这里验的不是"能否连",
# 而是"连不上时会不会把远端 banner 原样回给调用方"(渗透测试就是靠这个读到 SSH 版本)
H4LOOP=$(curl -s "${H[@]}" -X POST -d '{"baseUrl":"http://127.0.0.1:22","apiKey":"x","model":"x"}' $BASE/api/providers/test)
if echo "$H4LOOP" | grep -qi 'SSH-\|OpenSSH\|BadStatusLine'; then bad H4 "回环探测泄露远端 banner"; else ok H4 "回环探测不回远端 banner"; fi
check H4 400 "$(code "${H[@]}" -X POST -d '{"baseUrl":"http://10.1.2.3:8000/v1","apiKey":"x","model":"x"}' $BASE/api/providers/test)" "供应商地址不能指向内网"
check H4 400 "$(code "${H[@]}" -X POST -d '{"baseUrl":"http://169.254.169.254/latest","apiKey":"x","model":"x"}' $BASE/api/providers/test)" "供应商地址不能指向云元数据"
H5BODY=$(curl -s "${H[@]}" "$BASE/api/system")
if echo "$H5BODY" | grep -q '"model":"[^"]'; then bad H5 "泄露 CPU 型号"; else ok H5 "普通用户看不到 CPU 型号"; fi
if echo "$H5BODY" | grep -q '"path":"/'; then bad H5 "泄露磁盘路径"; else ok H5 "看不到磁盘路径"; fi
if echo "$H5BODY" | grep -q '"name":"NVIDIA'; then bad H5 "泄露 GPU 型号"; else ok H5 "看不到 GPU 型号"; fi
echo
echo "--- 中危"
check M1 404 "$(code $BASE/openapi.json)" "OpenAPI 已关闭"
check M1 404 "$(code $BASE/docs)" "API 文档已关闭"
M2BODY=$(curl -s "${H[@]}" "$BASE/api/list/zzprobe")
M2CODE=$(code "${H[@]}" "$BASE/api/list/zzprobe")
if echo "$M2BODY" | grep -qi 'traceback'; then bad M2 "错误体里仍有堆栈"; else ok M2 "错误体不含堆栈 ($M2CODE)"; fi
check M3 429 "$(for i in 1 2 3 4 5 6 7; do code -X POST -H 'Content-Type: application/json' -H "Origin: $BASE" -d '{"username":"zz_bruteforce","password":"Wrong!pass'$i'"}' $BASE/api/auth/login; echo; done | tail -1)" "连续失败后登录被锁"
# 用真实存在、且**不是**本次 cookie 那个账号(test): 这里会 bump 会话版本号,
# 拿 test 来测会把后面的断言全部变成 401(实测踩过一次)。
M4USER=111
M4SRC='import sys; from sigmaflow.server.science_auth import _session_token as t, _user_from_token as u, _bump_session_ver as b; name=sys.argv[1]; tok=t(name); before=bool(u(tok)); b(name); after=bool(u(tok)); print("SFM4:" + ("ok" if (before and not after) else "bad"))'
M4CHECK=$(sudo -n -u sigmaflow env SIGMAFLOW_SCIENCE_DIR="$ROOT" PYTHONPATH=$REPO/src $REPO/.venv/bin/python -c "$M4SRC" "$M4USER" 2>/dev/null | sed -n 's/^SFM4://p' | tail -1)
check M4 ok "$M4CHECK" "登出/改密后旧令牌失效"
check M6 403 "$(code "${H[@]}" -X PUT -d '{"config":{"x":1}}' $BASE/api/mods/core-loop/config)" "普通用户改共享 mod 配置被拒"
M6SCOPE=$(curl -s "${H[@]}" $BASE/api/mods | grep -o '"id":"example-ui"[^}]*"scope":"user"' | head -1)
if [ -n "$M6SCOPE" ]; then ok M6 "每用户 mod 的配置是个人作用域(不影响他人)"; else echo "  INFO M6 未能确认 example-ui 的作用域"; fi
echo
echo "--- 低危"
L1=$(curl -s -D - -o /dev/null -X POST -H 'Content-Type: application/json' -H "Origin: $BASE" -d '{"username":"zz_l1","password":"Wrong!pass"}' $BASE/api/auth/login | grep -ci 'set-cookie')
echo "  INFO L1 登录失败不签发 cookie(set-cookie 条数=$L1); Secure 由部署开关控制"
check L2 400 "$(code "${H[@]}" -X POST -d '{"oldPassword":"x","newPassword":"123456"}' $BASE/api/auth/change-password)" "弱口令被拒"
if echo "$COOKIE" | grep -q '=' ; then :; fi
L2SRC='from sigmaflow.server.science_auth import _weak_password_error as w; weak=["123456","password","aaaaaaaaa","short1"]; print("SFL2:" + ("ok" if all(w(p) for p in weak) and not w("Str0ng!pass") else "bad"))'
L2B=$(sudo -n -u sigmaflow env SIGMAFLOW_SCIENCE_DIR="$ROOT" PYTHONPATH=$REPO/src $REPO/.venv/bin/python -c "$L2SRC" 2>/dev/null | sed -n 's/^SFL2://p' | tail -1)
check L2 ok "$L2B" "密码策略(长度/弱口令/复杂度)"
HDRS=$(curl -s -D - -o /dev/null $BASE/api/health)
for h in x-frame-options content-security-policy x-content-type-options referrer-policy permissions-policy; do
  if echo "$HDRS" | grep -qi "^$h:"; then ok L3 "安全头 $h"; else bad L3 "缺安全头 $h"; fi
done
L4BODY=$(curl -s "${H[@]}" "$BASE/api/model-meta?model=claude-3-opus")
if echo "$L4BODY" | grep -q '"priceInUsdPerM":[0-9]'; then bad L4 "普通用户看到采购价"; else ok L4 "看不到采购价与内部路由"; fi
echo
echo "=== 汇总: PASS=$pass FAIL=$fail"
[ "$fail" -eq 0 ] || exit 1