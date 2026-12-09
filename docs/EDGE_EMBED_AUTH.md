# 推理面鉴权（渗透测试 H3）

## 问题

`https://<ip>:8888/v1/embeddings` 不带任何凭据就返回 4096 维向量。原因是 8888 上那层
nginx（容器 `qwen3-embedding-8b-proxy`）按 **SNI** 分流：

| 连接 | 去向 |
|---|---|
| 明文 | 直接 `proxy_pass qwen3-embedding-8b:8000`（vLLM） |
| TLS，无 SNI（裸 IP） | 本容器的 http server（`127.0.0.1:8443`）→ `/v1/` 正则直接转 vLLM |
| TLS，有 SNI | Caddy `:8443`（业务网关） |

也就是说推理面有**两条**免鉴权通路：TLS 裸 IP 的 location 正则，和明文 stream 分支。
而 Caddy 的 `/v1/*` 上游恰好也是那条明文通路。

## 修法

只给推理面加 Bearer，其余路径一个字不改：

1. `map $http_authorization $sf_embed_auth`——比对 `Bearer <token>`；
2. 推理面的 location 里加「预检放行 + 无 token 401」；
3. 给明文分支单独起一个 http server（`127.0.0.1:8081`），复用同一套守卫，
   并把 stream map 的 `""` 目标从 `qwen3-embedding-8b:8000` 改成 `127.0.0.1:8081`。

token 在 `/data/maokangkun/embed-token`（`0600`），配置文件本身也收到 `0600`
（里面有 token）。

## 用法

```bash
T=$(sudo cat /data/maokangkun/embed-token)
curl -H "Authorization: Bearer $T" -H 'Content-Type: application/json' \
     -d '{"model":"Qwen3-Embedding-8B","input":["hello"]}' \
     https://<ip>:8888/v1/embeddings
```

给调用方：把 token 通过安全渠道发给对方，对方加到 `Authorization` 头即可
（OpenAI 兼容客户端直接填 `api_key`，因为走的就是 Bearer）。

## 实测

| 入口 | 无 token | 有 token |
|---|---|---|
| 明文 `http://127.0.0.1:8888/v1/embeddings` | 401 | 200 |
| TLS `https://127.0.0.1:8888/v1/embeddings` | 401 | 200 |
| TLS root-path `/Qwen3-Embedding-8B/v1/embeddings` | 401 | 200 |
| `/docs`、`/openapi.json` | 401 | — |

业务面不受影响：`/sigmaflow` 200、`/pathoseer` 200、`/magpie` 302、`/panel` 200、
`/claude-science` 200，4110/4121 直连 200。

## 运维

```bash
sudo bash scripts/edge/enable-embed-auth.sh              # 幂等，重复跑只 reload
sudo bash scripts/edge/enable-embed-auth.sh --print-token # 取出 token
sudo bash scripts/edge/enable-embed-auth.sh --rollback    # 回到上一份备份
```

改的是 `/data/maokangkun/nginx.conf`（bind 进容器的只读挂载源），`nginx -s reload`
热加载，不断连接。备份为 `nginx.conf.bak-<时间戳>`。

## 注意

- 明文入口现在也要求 token：如果有内部脚本直接 `http://127.0.0.1:8888/v1/...`，
  需要给它加上 `Authorization` 头。
- 该 nginx 同时承担「TLS 有 SNI → Caddy」的分流，所以不能简单地把整个 8888 关掉或
  整体加鉴权，否则所有业务入口一起挂 —— 这也是只改推理面 location 的原因。
