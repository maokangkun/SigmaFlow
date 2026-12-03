# SigmaFlow 测试指南

测试分四层，全部可通过 `make` 驱动：

| 层 | 命令 | 内容 |
|---|---|---|
| 包级单元/集成 | `make tests`（pytest） | agent 循环、管线引擎、压缩器、webview 工具、science 存储耐久、steering 注入与互斥、pyproject↔uv.lock extras 防脱节等 |
| Science 回归 | `make science-regression` | 后端契约（HTTP+SSE+WS）+ 前端语法与纯函数检查（check.mjs）+ 几何助手单测（unittest.mjs）+ science dist 一致性校验 + **website dist 一致性**（`web-dist-check`：vite 重建须与提交一致，连建两次取第二次；无 npm 时 SKIP；admin 前端已下线不再校验） |
| E2E 冒烟 | `make e2e-smoke` | 自起一次性本地服务（空模型库），纯前端套件照跑、需模型套件自跳过 —— 已纳入 `make test-all`（pre-push 门禁） |
| 浏览器 E2E 全套 | `make e2e` | 对常驻服务跑全部套件（见下文） |
| 覆盖率 | `make coverage` | coverage run -m pytest，阈值 95% |

`git commit` 有秒级 ruff format 门禁（`scripts/git-hooks/pre-commit`），
`git push` 走 `make pre-push` 全量门禁 —— 均由 `make hooks` 一次性启用。

## 浏览器 E2E（tests/e2e/）

`make e2e` 跑常驻浏览器端到端套件（playwright-core 复用本机
`~/.cache/ms-playwright` 的 chromium——完整版或 headless shell；无 GPU 的无头
环境下，3D 形态套件经 SwiftShader 软件渲染运行，仍拿不到 WebGL 才如实 SKIP。
首次运行自动 `npm install`，离线时整体 SKIP 不挂红）：

- `patho3d.e2e.mjs` —— 3D 形态视图六大类渲染回归（不依赖模型）
- `session_switch.e2e.mjs` —— 流式中会话切换/不被拽回/零整页重建/
  六连击/点击丢失补发（需模型）
- `steering.e2e.mjs` —— 引导全链路：按钮/插话回显/单回复/并发拒绝/
  模型回应/徽章刷新持久化/互斥自动转（需模型）

服务不可达时整套 SKIP，无模型时仅跳过需要真实生成的场景；
`SIGMAFLOW_E2E_BASE` 可覆盖目标地址。新增套件只需添加 `*.e2e.mjs`，
`run.mjs` 自动纳入（跳过请经 `helpers.skip()` 退出，不要裸写 `process.exit(0)`）。

**跳过不是通过**：汇总行是 `通过 / 失败 / 跳过` 三态；除"无可用模型"（可选
依赖）外的跳过——缺 chromium、jsdom 或服务不可达——会另起一段 `⚠ 注意`
逐条点名，提示这层回归当前没有被覆盖。跳过仍不挂红，但不会被计成通过。

日常开发用 `make e2e-smoke`：它在本机起一次性服务（127.0.0.1 随机端口、
临时 science 目录、空模型库），无需常驻服务与模型 —— patho3d 等纯前端
套件照跑，需模型套件自动跳过。该冒烟已进 `make test-all`（即 pre-push
门禁），重大前端改动的全套 E2E（含模型场景）仍建议手动跑一次 `make e2e`。

## steering 相关测试速查

- `tests/test_agent_steer.py` —— agent 注入助手（排空/异常/空项/注入）
  与存档层（引导行不去重、steerId 白名单保留、排空语义）
- `tests/test_steer_ws.py` —— `_chat_pump` 的 steer 事件分支（形态/seq/
  断线重放去重/容错）与 `_find_active_state` 会话互斥查找（用户隔离/终态）

## 前端单元测试（science/scripts/unittest.mjs）

`make science-regression` 自动执行：vm 沙箱加载 `js/patho/patho3d.js`，
校验 `_geom` 导出的几何助手（斐波那契球面/螺旋管曲线）的数值不变量。

## 快照测试

依赖 inline snapshots 的用例可用 `make snapshots-fix` 更新已有快照、
`make snapshots-create` 创建新快照；更新后再跑一遍 `make tests` 确认。
