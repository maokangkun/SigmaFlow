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
未装 jsdom、未构建 dist 或 node < 18 时 SKIP(退出码 77, 见下)。

边界: jsdom 只验证逻辑与 DOM 状态序列, 不验证 CSS 绘制; 注册表桩返回空
mod 列表 —— mod 入口不在 dist 内, 且 vm 内动态 `import()` 在 node 18 上会
原生崩溃(实测)。

## 浏览器解析顺序(helpers.chromiumPath)

1. `~/.cache/ms-playwright` 的完整版 chromium(`chromium-<rev>`)
2. `~/.cache/ms-playwright` 的 headless shell(`chromium_headless_shell-<rev>`;
   playwright 自 1.49 起为无头模式单独下载的精简版。对 DOM/交互类套件与完整版
   等价; 机器迁移/清理后常只剩它, 不兜底会让浏览器回归整体退化成 SKIP)。
3. `SIGMAFLOW_E2E_CHROMIUM` 环境变量指定的二进制
4. PATH 上的 chromium/chrome

**WebGL 套件**(如 patho3d)向 `launch({ webgl: true })` 声明。无 GPU 的无头
环境下浏览器默认不给 WebGL 上下文(实测 headless shell 即如此, 与装不装完整版
chromium 无关), 所以 `launch` 只为这类套件加 `--enable-unsafe-swiftshader`
放行软件渲染(ANGLE/SwiftShader), 再实测上下文, 仍拿不到才如实 SKIP。

该开关让软件 GL 实现对页面可见, 只用在一次性的测试浏览器上 —— 它只加载本机
测试服务的自有页面, 且本就带 `--no-sandbox`; 其余套件的启动参数不受影响。
软件渲染下通过说明的是"场景能建、能出画布、能干净关闭", 不代表 GPU 下的
渲染表现。

## 跳过是三态里的一态, 不是通过

套件因环境缺失跳过时以 **77** 退出(`helpers.skip()`), 与通过(0)/失败(1)
区分。`run.mjs` 据此汇总 `通过 / 失败 / 跳过`, 并把跳过分两类:

- "无可用模型"是可选依赖(冒烟用空模型库, 属预期) —— 只列入明细;
- 其余(缺 chromium / jsdom / 服务不可达)意味着该层回归**此刻根本没跑**,
  汇总后另起一段 `⚠ 注意` 逐条点名。

跳过不挂红(门禁哲学不变: 环境缺失不该阻断无关改动), 但绝不再被计成通过。
`make science-regression` / `make science-boot-flow` 直接调用 `boot_flow`,
同样把 77 如实报成 SKIP 行。新增套件请一律经 `helpers.skip()` 退出,
不要裸写 `process.exit(0)`。

