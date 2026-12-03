# E2E 测试套件

playwright-core + 本机 chromium 的常驻回归套件。

## 运行

- 连远程部署: `npm test`(默认 `SIGMAFLOW_E2E_BASE`, 见 helpers.mjs)
- 本地一键(免真实模型): `tests/e2e/run-local.sh` — 自动起 mock OpenAI
  网关(慢速长流 + bash 工具调用 + 引导应答路由)与本地服务, 注入 mock
  模型配置, 全部六套真跑(含需模型的 reload/session/steering/mutex)。

## 启动流 DOM 回归(`boot_flow.e2e.mjs` · 免浏览器 · 免服务)

用 jsdom 加载**本仓库磁盘上的 science dist**(真实 `index.html` + 按序执行的产物
脚本), 对 fetch 做路由桩, 逐 8ms 采样页面状态, 断言多用户模式的鉴权待定启动流:

- 未登录直达: 首帧必须是启动层而不是主应用(不闪 home), 登录前不请求 UI mod
  注册表; 登录(页内切换)后进入主界面并重新拉取注册表。
- 已登录直达: 启动层 → 主界面, 不经登录页。
- `/auth/me` 挂起: 2.5s 超时兜底放行, 不卡在启动层。

运行: `make science-boot-flow`(先构建再测) / `node tests/e2e/boot_flow.e2e.mjs`
(测当前磁盘产物); `make science-regression` 与 `make e2e` 会一并执行。
未装 jsdom、未构建 dist 或 node < 18 时 SKIP。

边界: jsdom 只验证逻辑与 DOM 状态序列, 不验证 CSS 绘制; 注册表桩返回空
mod 列表 —— mod 入口不在 dist 内, 且 vm 内动态 `import()` 在 node 18 上会
原生崩溃(实测)。

## 浏览器解析顺序(helpers.chromiumPath)

1. `~/.cache/ms-playwright`(playwright 官方安装)
2. `SIGMAFLOW_E2E_CHROMIUM` 环境变量指定的二进制
3. PATH 上的 chromium/chrome

无浏览器时套件按"环境缺失不挂红"哲学整体 SKIP。

