# Science 模型服务商：自动导入本机 magpie 网关

magpie（“one place to pick every agent's model”）在本机以
`magpie web` 常驻时顺带提供一个 OpenAI 兼容网关（`/v1/models`、
`/v1/chat/completions` 等），聚合了你在 magpie 里配置的各家服务商与路由组。
SigmaFlow Science 会自动发现这个网关，把它导入为一个服务商「magpie（本机网关）」
并挂上全部对话模型，省去逐个手工录入。

## 行为

- **何时导入**：每次加载模型列表（打开页面、进设置页）顺带检查一次，每个用户
  按分钟节流；magpie 里新加的模型会自动跟进。
- **导入什么**：`/v1/models` 里 `type` 为模型、输入模态含文本的条目（向量、重排、
  纯图像/视频模型不进对话模型列表）。模型名即网关的 `provider/model` 标识，
  上下文窗口、最大输出、单价（按 OpenRouter 口径视为 USD/token）、显示名来自
  网关目录，优先于 LiteLLM 价格库。
- **默认模型**：不会动已有的默认模型；只有在你一个模型都没有时，才把目录里
  第一个设为默认。
- **手动改过的不会被覆盖**：同步只给旧记录补缺失的元数据；**手动删掉的模型不会再
  加回**；删掉整个「magpie」服务商等于关闭自动导入（设置页的开关会随之变灰），
  想要时重新打开即可。
- **密钥**：本机网关不需要密钥（`127.0.0.1` 直连），服务商记录里 `apiKey` 为空。

## 开关

设置 → 模型服务商 → 「自动导入本机 magpie 网关」，默认开启。开关按用户保存
（`models.json` 的 `autoImportMagpie`）。开启且检测到网关时另有「立即同步」按钮。

服务端环境变量：

| 变量 | 作用 |
| --- | --- |
| `SIGMAFLOW_MAGPIE_AUTO=0` | 整体关闭自动导入（开关在设置页变灰） |
| `SIGMAFLOW_MAGPIE_URL=http://host:port` | 显式指定网关地址（默认读 `~/.config/magpie/gateway.json` 的 `addr`；远程网关也可） |
| `MAGPIE_HOME` / `XDG_CONFIG_HOME` | magpie 配置目录不在默认位置时指定 |

## 排错

| 现象 | 原因与处理 |
| --- | --- |
| 设置页显示「未检测到 magpie 网关」 | magpie 没在跑，或网关没开（`magpie web` 默认带网关；`gateway.json` 里 `addr` 为空）。启动 magpie 后点「立即同步」。 |
| 显示「xx 不是 magpie 网关」 | `gateway.json` 是上一个进程留下的、端口被别的服务占了。重启 magpie 会重写该文件。 |
| 模型在列表里但对话报错 | 看 magpie 自己的日志：网关背后对应服务商的密钥/额度问题不归 Science 管。 |

相关接口：`GET /api/providers/magpie`（状态）、`POST /api/providers/magpie`
（`{enabled?, sync?}`），WS 动作 `provider.magpie` 同义。契约测试：
`tests/test_science_magpie.py`，接口层回归在 `science/tests/test_backend.py`。
