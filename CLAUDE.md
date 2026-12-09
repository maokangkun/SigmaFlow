# SigmaFlow 运维约定

## 测试完成后必须重启线上服务

凡改动 `src/sigmaflow/**` 并完成测试后，**必须重启线上服务**让改动生效
（editable 安装直跑本仓库代码）。

**当前线上只有 PathoSeer 一套**（sigmaflow science 已下线：`sigmaflow-web`
stop + disable，4110 不再监听，`/sigmaflow/*` 在 8888 上是 502）：

```bash
sudo systemctl restart pathoseer-web.service   # PathoSeer, 端口 4121
```

验证：`curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:4121/api/health`
应为 200（实测 7–75s 起来）；入口 `https://<host>:8888/pathoseer/` 同为 200。
**不要再重启 `sigmaflow-web`**（已 disable），也**不要动**用户级 `sigmaflow-proxy`
(4111) / `pathoseer-proxy` (4122) —— 它们是前缀代理，停掉会让对应入口 502。

线上为多用户模式（SIGMAFLOW_MULTI_USER=1），未登录调用受鉴权接口返回 401
属正常；判定新代码是否上线用 `GET /api/mods`（401=新代码在跑, 404=旧代码）。

### 降权后的坑: 服务账号读不到自己的密钥

服务跑在专用账号 `sigmaflow`（系统单元 `User=sigmaflow`），而数据根里早期
落下的 `session_secret` 可能属主仍是宿主账号、权限 0600 —— **服务读不出来时
登录直接失败**（`science_auth._session_secret()` 对此是 hard error，故意不自动
轮换，见该函数注释；2026-12-09 就因此故障过一次）。

重启前后跑一次自检，或直接修：

```bash
sudo bash scripts/security/check-service-secrets.sh          # 只检查
sudo bash scripts/security/check-service-secrets.sh --fix    # 改属主为其运行账号
```

只改属主/权限、**不动内容**，现有会话不受影响。启动日志里出现
`[session] 严重: 会话签名密钥存在但当前进程读不出来` 就是这个问题。

## science dist 提交约定

- 改 `science/js|css` 后**在宿主机构建并同步提交 dist**：直接
  `cd src/sigmaflow/server/science && node scripts/build.mjs` 即可 ——
  build.mjs 自动发现 `/data/mkk/pi-web-deploy/node_modules/.bin/esbuild`
  (0.28.1)，已验证对既有规范产物逐字节可复现，无需设置 ESBUILD_BIN。
  (旧说明里的 ComfyUI_frontend 路径自 11-27 起已不存在。) 沙箱内没有
  esbuild，其构建未压缩、哈希不同，不要从沙箱提交 dist。流程:
  `make science-regression`(测试+check+单测+重建) → `git add dist` → 提交。
  同步 dist 的提交本身过不了 science-regression 的 porcelain 门禁(要求
  运行时 dist 与 HEAD 一致), 按先例用 `--no-verify`(仅此类同步提交);
  提交后再跑一次 `make science-regression`, 确认压缩构建与 HEAD 逐字节一致。
- push 前另有 `scripts/git-hooks/pre-push` 门禁(format/lint/双套测试/
  science-regression/e2e-smoke), `core.hooksPath` 已指向 `scripts/git-hooks`,
  无需安装。急事绕过: `git push --no-verify`。

## 收尾约定：每轮改动完成后必须提交（不推送）

**用户明确要求（2026-12-06）**：每轮功能改动做完后，自行完成格式化、跑全量
回归、并把改动落成提交；**不要 git push**，推送由用户决定。

标准收尾顺序：

```bash
# 1) 格式化 + 静态检查（pre-commit 会跑 ruff，先本地过一遍省一次回滚）
/data/mkk/github/SigmaFlow/.venv/bin/python -m ruff format <changed .py>
/data/mkk/github/SigmaFlow/.venv/bin/python -m ruff check --fix <changed .py>

# 2) 前端语法 + 单测 + 构建 dist（构建必须在宿主机做）
cd src/sigmaflow/server/science && node scripts/check.mjs && node scripts/build.mjs
cd /data/mkk/github/SigmaFlow
make science-regression          # 后端 API + check + 单测 + boot-flow + dist 一致性

# 3) 分两个提交：源码一个、dist 一个（沿用本仓库既有惯例）
git add <源码文件> && git commit -m "..."
git add -A src/sigmaflow/server/science/dist && git commit --no-verify -m "science(dist): 重建产物 (...)"

# 4) 提交后再跑一次，确认 dist 与 HEAD 逐字节一致
make science-regression
```

注意：
- dist 同步提交用 `--no-verify` 是**唯一**允许的绕过场景（见上一节）。
- 提交完汇报 `git log --oneline -2` 与「领先 origin N 个提交」，并明确说明未推送。
- 若某一轮只改了文档/配置（不涉及 dist），只提一个源码提交即可。
