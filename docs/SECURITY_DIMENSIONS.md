# 渗透测试漏洞的维度归类与同类审计

本文件回答两件事：

1. 报告里的 21 项各自属于哪个安全维度；
2. 沿每个维度回查代码，是否还有**同类型**的问题。

审计日期 2026-12-09，对象是当时线上唯一在跑的 PathoSeer 部署。复核脚本
`scripts/security/verify-all.sh` 在该部署上 37/37 通过（21 项全部闭合）。

## 一、维度划分

同一维度里的漏洞经常换一个入口就复现 —— 这正是本次审计的价值所在。

| 维度 | 覆盖的报告项 | 本质 |
|---|---|---|
| **A 身份与会话** | C3、M3、M4、M5、L1、L2 | 谁能登录、登录后凭什么被识别、失败尝试能否被无限重试 |
| **B 授权与越权** | C1、C2、C6、H2、M6 | 已登录 ≠ 有权做这件事；权限检查是否覆盖**每一个**入口 |
| **C 文件与路径边界** | C4、C5 | 用户给的一个路径，能不能读到/写到租户边界之外 |
| **D 命令执行与注入** | H1、M2 | 用户可控字符串是否进入了 shell / eval / 子进程 |
| **E 出站请求（SSRF）** | H4、H3 | 服务端被要求去连一个用户指定的地址 |
| **F 信息暴露** | H5、L4、M1 | 接口回给客户端的字段是否超出了"客户端需要的" |
| **G 防御性响应头与传输** | L3、L1 | 浏览器侧的保护与 cookie 传输约束 |
| **H 并发与共享状态** | C2、M3、M6（跨进程面） | 进程内状态在多 worker 部署里会失效/被放大 |

## 二、逐维度同类审计结果

### A 身份与会话

**已修**：注册默认开启但可关、登录锁定、会话版本号（登出/改密即失效）、
同名注册不回 409、弱口令策略、Secure cookie 开关。

**本次发现并修复 —— 限流全部是进程内字典，多 worker 下失效**（归入 H，见下）。

**复核结论**：会话令牌的签名、过期、账号存在性、会话版本四项校验都在
`_user_from_token` 里一次做完，`except Exception: return ""` 保证任何异常都
按未登录处理（fail-closed）。无反例。

### B 授权与越权

**本次实测复核**（脚本化，非阅读推断）：

| 探测 | 结果 |
|---|---|
| bob 读 alice 的会话内容 | 404 |
| bob 删 alice 的会话 | 404 |
| bob 压缩 alice 的会话 | 404 |
| bob 列出会话 | 空列表 |
| bob 改 alice 的会话标题 | 200 但 `ok:false`，内容未变 |
| 普通会话建管理员 / 签 API key | 403 |
| 匿名建首个管理员 | 401 |

按用户分库（`_scoped_store` → `<数据根>/users/<账号>/projects.json`）使 IDOR
在结构上不成立：查不到就是查不到，没有"同一个库里靠 owner 字段过滤"的环节。

**发现一处纵深防御缺口并补上**：`_reject_blocked_dir`（拒绝"项目目录指向服务
数据根"）原先只在读入口（tree/file）调用，写入口 upload/op 没调。实测写入口被
`scoped_project` 清空 `dir` 间接挡住了（返回 404，数据根未受影响），但守卫读写
不一致本身就是隐患 —— 已在 upload/op 补上同一道检查。

### C 文件与路径边界

**已修**：绝对路径黑名单 + 家目录隐藏项一律拒绝 + 服务数据根拒绝（仅放行自己的
上传暂存目录）+ publicHome 跨用户隔离 + 目录枚举按可达性过滤。

**复核结论**：`_fs_resolve`（项目内相对路径）与 `_fs_resolve_abs`（绝对路径）
是仅有的两条解析通路，五个 fs 入口（tree/file/exec/upload/op）全部经过其一，
且都从 `scoped_project` 取项目。无反例。

### D 命令执行与注入

**本次发现并修复两处**：

1. **`read_arxiv` 的 paper_id 拼进 shell 命令**（严重）
   ```python
   command = f"arxiv2md {paper_id} --remove-refs --remove-toc -o -"
   ```
   这条路径既没过 `run_bash` 的危险命令过滤，也没走沙箱，一个 `;` 就能以服务
   进程身份执行任意命令。修法：arXiv 编号形态白名单（`_ARXIV_ID_RE`）+ 走
   `_sandbox_argv` + 参数用 `--` 隔断。实测 `2101.00001; touch /tmp/x` 与
   `$(id)` 均返回 `Error: invalid arXiv id`，未创建任何文件。

2. **后台任务执行不走沙箱**（H1 的同类缺口）
   前台 `run_bash` 走沙箱，后台 `_execute` 走 `_shell_argv`（原生 shell）。同一个
   会话换个入口就绕过了 H1 的整个隔离。已统一为 `_sandbox_argv`。

**复核结论**：其余 shell 调用点（7z/rar 解包、git、grep 工具、nvidia-smi）都是
**argv 列表**且用户输入作为独立参数（7z 还加了 `--` 与条目名白名单、git 加了
`--literal-pathspecs`）。`pipeline/graph.py` 与 `nodes/node_code.py` 里的 `eval/exec`
只处理**管理员**通过 `/api/update` 写入的管道定义（H2 已把该路由收口到管理员），
普通用户不可达。

### E 出站请求（SSRF）

**已修**：供应商地址/MCP 地址/模型列表的保存与测试全部经 `_guarded_session`
（逐跳校验，含重定向；解析后仍验 IP，挡 DNS rebinding）。

**本次发现并修复一处**：mod 安装的 zip 下载用裸 `requests.get(src)` —— 安装虽然
要管理员，但"管理员点了安装"不等于"允许服务端去连任意地址"，未加守卫时能打
内网端口与云元数据。已改为 `_guarded_session().get(...)`。

**复核结论**：仍有三处**请求路径必需**的直接出站，均不接收用户输入的地址：
`science_sso`（配置里的固定 IdP）、`science_auth._wechat_fetch_json`（固定微信域）、
`science_otp`（配置里的固定云服务）。它们的目标来自部署者写的配置文件，不是请求体。

### F 信息暴露

**已修**：`/api/system` 脱敏且随 `features.hardwareBar` 开关整体关闭、模型采购价
仅管理员、OpenAPI/docs 关闭、`/api/logs` 仅管理员。

**复核结论**：错误文案方面，science 侧除 SSO 与贴纸 cookie 两处外均回固定文案
（`_SERVER_ERROR_TEXT`）或受限长度的用户输入校验提示，未发现堆栈外泄。

### G 防御性响应头与传输

**已修**：全站五个安全头、cookie 的 Secure 开关。**无反例**（新增的
`/auth/otp/*` 走同一个中间件）。

### H 并发与共享状态 —— 本次最重要的发现

**问题**：线上是 `--workers 16` 的分片部署，请求按**会话 cookie 里的用户名**哈希
粘到固定 worker。但登录、注册、发验证码这三件事都发生在**建立会话之前**，请求
被轮询摊到 16 个 worker，而这三处限流全是**进程内字典**：

| 限流 | 配置值 | 实际值（16 worker） |
|---|---|---|
| M3 账号锁定 | 5 次 | 最多 80 次 |
| M3 来源地址 | 50 次 | 800 次 |
| C3 注册 | 10 次/时 | 160 个号/时 |
| 短信 单号每日 | 10 次 | 160 次 |
| 短信 单 IP 每日 | 20 次 | 320 次 |
| **短信 全站每日** | **300 条** | **4800 条** |

最后一行直接决定账单上限 —— 这是"计数不共享"从可用性问题升级成资金问题的例子。

**修复**：新增 `science_ratelimit`，把计数放进数据根下一个 JSON，每次操作
`flock` 独占 → 读 → 改 → 原子替换。认证类接口 QPS 是个位数，这点 I/O 远小于
一次 PBKDF2（实测 66 ms）。三处限流全部改用它。

**实证**（不是阅读推断）：
```
进程1 记 5 次失败 → _login_blocked = 300.0
进程2 立刻读到    → _login_blocked = 298.0     ← 跨进程生效
进程1 记 10 次注册 → 进程2 _register_rate_limited = True
单元测试 test_limits_are_cross_process: 子进程记一次发码, 父进程立刻被冷却拦下
```

**修复过程中自己引入、又自己发现的一处**：第一版把计数表用 `open("w")` 写出，
按 umask 落成 **0644**，而数据根是 0775 —— 同机任何账号都能读。内容里 OTP 的
key 是**明文手机号**，这不是"计数器"而是个人信息。两道修法：落盘显式 `0o600`；
key 先做 sha256 再落盘（计数按 key 精确聚合，哈希不影响语义）。线上那份旧的
0644 文件已就地 chmod。回归断言：文件权限 0600 且内容不含手机号明文。

**取舍说明**：仍有两个"进程内"的共享态是**刻意保留**的 ——
`_chat_journals`（断线续播）与 `_active_runs`（在飞会话），它们天然按会话粘性
落在同一个 worker，跨进程共享反而会引入锁竞争。审计时确认了这一点，不是遗漏。

## 三、修复清单

| 编号 | 维度 | 问题 | 位置 |
|---|---|---|---|
| 1 | H | 限流计数进程内，16 worker 下阈值放大 16 倍（含短信账单闸门）| `science_ratelimit.py`（新）+ `science_auth` / `science_otp` |
| 2 | D | `read_arxiv` 参数拼进 shell，且无过滤无沙箱 → 任意命令执行 | `agent/tools.py` |
| 3 | D | 后台任务执行不走沙箱（H1 同类缺口）| `agent/tools.py::_execute` |
| 4 | E | mod 安装 zip 下载绕过出站守卫 | `server/mods.py` |
| 5 | C/B | 项目目录守卫读写不一致（upload/op 未检查）| `server/science_fs.py` |
| 6 | F | 计数表落盘 0644 且含明文手机号 | `science_ratelimit.py` |

## 四、回归

- `tests/test_science_otp.py`：39 项（含跨进程用例）
- `tests/test_science_hardening.py`：新增 `read_arxiv` 注入白名单、mod 出站守卫两条
- 全量 pytest：通过
- 前端 e2e：`boot_flow` 24/24、`frontend_security`、`hardware_bar`、`refresh_chat` 全过
