#!/bin/bash
# enable-embed-auth.sh — 给 8888 前那层 nginx 的 vLLM 接口面加 Bearer 鉴权(渗透测试 H3)。
#
#   sudo bash enable-embed-auth.sh [--print-token] [--rollback]
#
# 背景: 8888 是容器 qwen3-embedding-8b-proxy 里的 nginx(配置绑自
# /data/maokangkun/nginx.conf)。它按 SNI 分流: 带域名的 TLS 转 Caddy(8443),
# 裸 IP 的 TLS 与明文直接进它自己的 http server。那个 server 的 location 正则
# ^/(v1/|tokenize|...|Qwen3-Embedding-8B/) 把推理面直接甩给 vLLM —— 同源、无鉴权。
#
# 做法(只动推理面, 其余路径一个字不改):
#   * 生成一个 token 放 /data/maokangkun/embed-token(0600, 只给运维与本机调用方);
#   * http 级加一个 map 比对 Authorization: Bearer <token>;
#   * 推理面的 location 里补两条: 预检放行、无 token 回 401。
# 这样 Caddy 那侧(带域名的入口)继续按它自己的规则走, 不受影响。
set -uo pipefail

CFG=/data/maokangkun/nginx.conf
TOKEN_FILE=/data/maokangkun/embed-token
CONTAINER=qwen3-embedding-8b-proxy
STAMP="$(date +%Y%m%d-%H%M%S)"

[ "$(id -u)" -eq 0 ] || { echo "run as root: sudo bash $0" >&2; exit 1; }
[ -f "$CFG" ] || { echo "missing $CFG" >&2; exit 1; }

if [ "${1:-}" = "--rollback" ]; then
  last="$(ls -1t "$CFG".bak-* 2>/dev/null | head -1)"
  [ -n "$last" ] || { echo "no backup to roll back to" >&2; exit 1; }
  cp -a "$last" "$CFG" && docker exec "$CONTAINER" nginx -t && docker exec "$CONTAINER" nginx -s reload
  echo "rolled back to $last"
  exit 0
fi

# ---- token(已存在就复用, 免得调用方要重新配)
if [ -s "$TOKEN_FILE" ]; then
  TOKEN="$(cat "$TOKEN_FILE")"
  echo "reusing existing token in $TOKEN_FILE"
else
  TOKEN="$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')"
  (umask 077; printf '%s\n' "$TOKEN" > "$TOKEN_FILE")
  chown root:root "$TOKEN_FILE"; chmod 0600 "$TOKEN_FILE"
  echo "generated token -> $TOKEN_FILE"
fi

if [ "${1:-}" = "--print-token" ]; then
  echo "$TOKEN"
  exit 0
fi

# ---- 幂等: 三处改动各自判断, 缺哪补哪(重复执行不会插两遍)
if grep -q 'sf_embed_auth' "$CFG" && grep -q 'map_hash_bucket_size' "$CFG" \
   && grep -q 'sf_plain_guard' "$CFG"; then
  echo "already patched; reloading only"
else
  case "$(grep -c 'sf_embed_auth' "$CFG")" in
    0) cp -a "$CFG" "$CFG.bak-$STAMP"; echo "backup -> $CFG.bak-$STAMP" ;;
    *) echo "note: auth block present, completing remaining steps" ;;
  esac

  TOKEN="$TOKEN" CFG="$CFG" TOKEN_FILE="$TOKEN_FILE" STAMP="$STAMP" python3 <<'PY'
import os, pathlib

cfg = pathlib.Path(os.environ["CFG"])
token = os.environ["TOKEN"]
token_file = os.environ["TOKEN_FILE"]
src = cfg.read_text(encoding="utf-8")
changed = []

# (1) map_hash_bucket_size: 默认 64 装不下 43 字符的 token(需要 ~2 倍长度)
if "map_hash_bucket_size" not in src:
    anchor = "http {\n"
    if src.count(anchor) != 1:
        raise SystemExit("http block not unique, refusing to patch")
    src = src.replace(
        anchor,
        anchor
        + "    # 下面那个带 token 的 map 超过默认桶长(64), 必须放大\n"
        + "    map_hash_bucket_size  128;\n",
        1,
    )
    changed.append("map_hash_bucket_size")

# (2) 带 token 的 map: 锚点带前导换行, 精确到 http 级那条 4 空格的
#     client_max_body_size(server 级那条是 8 空格, 否则会同时匹配到两处)
if "sf_embed_auth" not in src:
    anchor = "\n    client_max_body_size  256m;\n"
    if src.count(anchor) != 1:
        raise SystemExit("anchor not unique, refusing to patch")
    block = (
        "\n"
        "    # ---- 推理面鉴权: vLLM 的 OpenAI 兼容接口不接受匿名调用(渗透测试 H3) ----\n"
        "    # token 在 %s(0600), 调用方带 Authorization: Bearer <token>\n" % token_file
        + "    map $http_authorization $sf_embed_auth {\n"
        '        default                        "";\n'
        '        "Bearer %s"  "ok";\n' % token
        + "    }\n"
    )
    src = src.replace(anchor, anchor + block, 1)
    changed.append("auth map")

# (3) 推理面 location 里补预检放行与 401
loc = (
    "        location ~ ^/(v1/|tokenize|detokenize|pooling|rerank|score|classify"
    "|health|version|docs|openapi.json|Qwen3-Embedding-8B/) {\n"
)
if "$sf_embed_auth" not in src:
    if src.count(loc) != 1:
        raise SystemExit("vllm location not unique, refusing to patch")
    guard = (
        loc
        + "            default_type application/json;\n"
        "            # 预检放行(浏览器侧客户端带 Authorization 头时才需要)\n"
        "            if ($request_method = OPTIONS) { return 204; }\n"
        '            add_header Access-Control-Allow-Origin  "*" always;\n'
        '            add_header Access-Control-Allow-Headers "Authorization, Content-Type" always;\n'
        '            add_header Access-Control-Allow-Methods "GET, POST, OPTIONS" always;\n'
        "            # 无 token / token 不对: 401, 不再把推理结果回给匿名调用方\n"
        '            if ($sf_embed_auth != "ok") {\n'
        "                return 401 '{\"error\":{\"message\":\"missing or invalid bearer token\","
        "\"type\":\"unauthorized\"}}';\n"
        "            }\n"
    )
    src = src.replace(loc, guard, 1)
    changed.append("location guard")

# (4) 明文入口: stream 块对非 TLS 连接直接转 vLLM, 那条路绕过了上面所有 http 守卫
#     (Caddy 的 /v1/* 上游也正是这条明文)。改成先进本容器的明文 http server, 走同一套。
if "sf_plain_guard" not in src:
    stream_map = '        ""                     qwen3-embedding-8b:8000;\n'
    if src.count(stream_map) != 1:
        raise SystemExit("stream map entry not unique, refusing to patch")
    src = src.replace(
        stream_map,
        "        # 明文连接也进本容器的 http 守卫(否则 8888 明文就是一条免鉴权的后门)\n"
        '        ""                     127.0.0.1:8081;\n',
        1,
    )
    changed.append("stream plaintext -> guarded http")

    plain_server = '''
    # 明文入口(8888 的非 TLS 分支, 以及 Caddy 的 /v1 上游)走同一套守卫。
    server {
        listen 127.0.0.1:8081;
        server_name _;
        client_max_body_size  256m;  # sf_plain_guard

        location ~ ^/(v1/|tokenize|detokenize|pooling|rerank|score|classify|health|version|docs|openapi.json|Qwen3-Embedding-8B/) {
            default_type application/json;
            if ($request_method = OPTIONS) { return 204; }
            add_header Access-Control-Allow-Origin  "*" always;
            add_header Access-Control-Allow-Headers "Authorization, Content-Type" always;
            add_header Access-Control-Allow-Methods "GET, POST, OPTIONS" always;
            if ($sf_embed_auth != "ok") {
                return 401 '{"error":{"message":"missing or invalid bearer token","type":"unauthorized"}}';
            }
            set $vllm http://qwen3-embedding-8b:8000;
            proxy_pass  $vllm;
            proxy_http_version  1.1;
            proxy_set_header Host              $http_host;
            proxy_set_header X-Real-IP         $remote_addr;
            proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
            proxy_set_header Connection        "";
            proxy_buffering        off;
            proxy_read_timeout     600s;
        }

        location / {
            proxy_pass  https://10.140.177.74:8443;
            proxy_ssl_server_name  on;
            proxy_ssl_name  $host;
            proxy_http_version  1.1;
            proxy_set_header Host              $http_host;
            proxy_set_header X-Real-IP         $remote_addr;
            proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
            proxy_set_header Upgrade           $http_upgrade;
            proxy_set_header Connection        $connection_upgrade;
            proxy_buffering        off;
            proxy_request_buffering off;
            proxy_read_timeout     3600s;
            proxy_send_timeout     3600s;
        }
    }
}
'''
    # 追加到 http 块末尾(文件里 http 块是最后一个顶层块)
    marker = "\n}\n"
    if not src.rstrip().endswith("\n}"):
        raise SystemExit("unexpected config tail, refusing to patch")
    idx = src.rstrip().rfind("\n}")
    src = src[:idx] + plain_server
    changed.append("plaintext http server")

cfg.write_text(src, encoding="utf-8")
print("patched:", ", ".join(changed) if changed else "nothing to do")
PY
fi

# ---- 校验并热加载(nginx -s reload 不断连接)
# 配置里现在带着 token: 只有 root 能读(master 以 root 读配置, worker 继承已解析的树)
chmod 0600 "$CFG"
docker exec "$CONTAINER" nginx -t || { echo "nginx -t failed; config NOT applied" >&2; exit 2; }
docker exec "$CONTAINER" nginx -s reload || { echo "reload failed" >&2; exit 3; }
echo "reloaded $CONTAINER"
echo
echo "调用方式:  curl -H \"Authorization: Bearer \$(cat $TOKEN_FILE)\" ..."
echo "回滚:      sudo bash $0 --rollback"