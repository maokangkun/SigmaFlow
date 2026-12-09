# 命令沙箱：让每个账号都能用 bash，但只碰得到自己的东西

> 对应渗透测试 H1。设计取舍见文末「为什么不是白名单 / 不是容器」。

## 结构

```
浏览器 ──► sigmaflow(Web 服务, 系统账号 sigmaflow)
              │
              ├─ 普通请求：以 sigmaflow 身份直接处理
              │
              └─ 执行命令：sudo -n /usr/local/sbin/sf-sandbox
                              │  (sudoers 里只有这一条)
                              ├─ 起一次性 mount/pid 命名空间
                              ├─ tmpfs 遮蔽 /home 与 /data，再 bind 回放行清单
                              └─ 降到 <账号>-sf 身份 + --no-new-privs，跑 bash
                                    ▲
                                    └─ nft：按 <账号>-sf 的 uid 丢内网/链路本地
```

三处执行入口都走同一个启动器：

| 入口 | 代码位置 |
|---|---|
| Agent 的 `bash` 工具 | `agent/tools.py` → `science_sandbox.sandbox_argv` |
| 网页终端（PTY） | `server/science_fs.py::_PtySession` → `_pty_argv` |
| `POST /fs/exec` | `server/science_fs.py::_fs_exec_payload` |

## 沙箱里看得见什么

| 类别 | 路径 | 权限 |
|---|---|---|
| 会话工作目录 | `<个人目录>/<项目名>` | 读写 |
| 共享数据 | `files.dataRoots`（如 OpenPathogen） | 只读 |
| 工具链 | `/usr`、`/opt`、`/etc`、`/var` | 只读 |
| 代码库 | `/opt/sigmaflow-lib` ← 真实 `<repo>/src` | 只读 |
| 虚拟环境 | `/opt/sf-venv` ← 真实 `<repo>/.venv` | 只读 |
| 其余 | `/home/**`、`/data/**` 未列出的部分 | **不可见** |

服务数据根（`/data/mkk/home/.sigmaflow`：会话签名密钥、账号表、他人配置）与源码
（`/data/mkk/github`，含 `.env` 与各项目的 key）都在"其余"里 —— 沙箱里 `ls` 都看不到。
代码库与 venv 不按原路径放行：它们被挂到 `/opt/sigmaflow-lib` 与 `/opt/sf-venv`
两个中性路径（`PYTHONPATH` / `PATH` 指过去），所以沙箱里连仓库目录名都看不到。

## 网络

沙箱账号 `<名>-sf` 有独立的 nft 规则（按 uid 匹配）：丢 RFC1918 / 链路本地（含云元数据）/
CGNAT，保留回环与公网，**唯一放行的内网目标是部署自己的 DNS**（本机 `/etc/resolv.conf`
里的 nameserver，仅 53 端口）—— 没有这条，`pip install` 会因为解析不了域名而全挂。

- 内网数据源（内网模型网关、内部 API）在沙箱里不可达；
- 公网照常可用，`pip install`、`conda`、下载公开数据不受影响；
- 规则装在宿主、按 uid 匹配，沙箱里看不到也改不了。

## 降权后的服务账号

| 项 | 值 |
|---|---|
| 服务账号 | `sigmaflow`（系统账号，家目录 `/var/lib/sigmaflow`，`/usr/sbin/nologin`） |
| sudo 权限 | 只有 `sf-sandbox` 与 `sf-account` 两条，无通配、无 shell |
| 沙箱账号 | 每个登录账号一个 `<名>-sf`，家目录指到 `<publicHome>/<账号>` |
| 文件属主 | 数据根与个人目录 `sigmaflow:sf-runner`，组可读写（服务读写用户文件） |

## 上线步骤（会短暂停机）

```bash
# 1) 装账号、helper、sudoers、nft 规则、目录属主（幂等，可反复跑）
sudo bash scripts/sandbox/setup-sandbox.sh

# 2) 停旧单元、装新单元、切到系统单元
systemctl --user disable --now sigmaflow-web pathoseer-web
sudo cp scripts/sandbox/sigmaflow-web.service /etc/systemd/system/
sudo cp scripts/sandbox/pathoseer-web.service  /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now sigmaflow-web pathoseer-web

# 3) 验证
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:4110/api/health
sudo -u sigmaflow sudo -n -l | grep -c sf-sandbox     # 应为 2
```

回滚：把新单元换回 `~/.config/systemd/user/` 下的旧文件（备份在
`/etc/systemd/system/*.bak-*` 与 `~/.config/systemd/user/*.bak-*`），`daemon-reload`
后重启即可；sudoers 与 nft 规则可直接删除。

## 账号绑定与线程边界（踩过的坑）

沙箱账号是"每请求"绑定的（`contextvars`：HTTP 依赖与 WebSocket 握手各绑一次）。
**线程不继承 `ContextVar`** —— 后台任务线程、工具超时包装线程、线程池都拿不到，
`sf-sandbox` 在参数解析阶段就要求 `--user`，于是拼出的 argv 会被拒掉：
`sf-sandbox: --user required`，连 `true` 都跑不了（上线实测过一次，智能体的 bash
整条通道不可用）。现在三道一起上：

1. **绑定时记一份**：`set_sandbox_user()` 除了设置上下文，还更新进程级"最近一次
   绑定"（`_LAST_BOUND`）。取账号走 `current_account()`：先看上下文，再回落。
2. **起线程带上下文**：后台任务（`background_run`）、收养超时进程、工具调用的超时
   包装，都用 `contextvars.copy_context().run(...)` 起线程 —— 与 chat 线程同一口径。
3. **算不出就退回原生 bash**：`sandbox_argv()` 拿不到账号时返回 `bash -c`，并打一条
   限频告警（`[sandbox] 严重: …未经隔离`）。宁可少一层隔离也不能让整条通道挂掉。

启动自检（`_probe_sandbox_chain`）在单用户部署里跑一次 `true` 探针，不通就以
`[sandbox] 严重: 沙箱链路自检失败 (rc=…, user=…): …` 写进日志；多用户部署的账号
按请求绑定，启动阶段不探（日志里会说明跳过原因）。

## 新注册用户的沙箱身份（自动建号）

注册是自助的，新账号第一次进工作空间时系统里并没有 `<名>-sf`。没有它就只能退回
原生 bash —— 新用户拿到一条**无隔离**的 shell，比"命令失败"更糟。所以：

- `_bind_sandbox_user()` 绑定时调 `ensure_account()`：账号已在系统里就只记缓存；
  缺了就用 sudoers 里那条 `sf-account` 窄规则现建一个（`--home <publicHome>/<账号>`，
  2770 属主是它自己），每个进程只试一次，失败只告警、不让请求 500。
- 多用户部署启动时检查 `sf-account` 在位（不在就打印 `[sandbox] 严重: …` 并给出
  修法 `sudo scripts/sandbox/setup-sandbox.sh`），因为自助注册随时会让账号变多。
- 建不出来时命令仍以服务进程身份执行（有 `[sandbox] 严重: …未经隔离` 告警）——
  这是"可用"与"隔离"之间刻意的取舍，日志里能查到。

## 开关：配置关口，默认关闭

沙箱是**部署配置的关口**（`sandbox` 段），默认关闭：

```json
{
  "sandbox": {
    "enabled": true,
    "readOnly": ["/data/mkk/miniconda3", "/data/mkk/dataset/bio"]
  }
}
```

| 项 | 作用 |
|---|---|
| `sandbox.enabled` | 打开三处入口（bash 工具 / PTY / `/fs/exec`）的沙箱。不写＝关闭，行为与改造前逐字一致 |
| `sandbox.readOnly` | 额外放行成**只读**的目录（数据集、conda 安装、模型缓存）。绝对路径、去重保序；与 `files.dataRoots` 合并进启动器的 `--ro` |

优先级：环境变量 `SIGMAFLOW_SANDBOX`（1/0）> 配置 `sandbox.enabled` > 关闭。
环境变量是部署期应急开关，改配置重启即生效（每次判定都读进程内的部署对象，无 IO）。

**即使打开，机器上没装启动器（sf-sandbox）时仍按关闭处理** —— 不会因为缺 helper
而让所有命令失败。

### 工作目录必须在被遮蔽的根之下

启动器把 `/home`、`/data` 整体换成 tmpfs，只把放行清单 bind 回来。工作目录若落在
这两个根之外（例如 `/srv`、`/mnt`），沙箱里它**根本不存在**，所以 `_sandbox_argv`
会退回原生执行。要放行这类外面的目录，先把它挪进 `/home` 或 `/data`，再写进
`sandbox.readOnly`。

### 为什么 PathoSeer 打开、其它部署默认关

科研工具链（conda 环境、数据库、模型权重）都装在 `/data/mkk` 下，多用户共享一台
8 卡机 —— 隔离身份与文件边界比"省事"重要；而普通 pip 安装、容器部署既没有 helper
也常常只有一个用户，默认关闭可以避免"装完发现每条命令都失败"。

## 为什么不是白名单 / 不是容器

- **白名单（只有管理员能用 bash）**：你要的是每个用户都能用，排除。
- **每账号一个普通 Linux 账号（不做挂载隔离）**：仓库 775、模型权重 755、别人项目
  都在可读范围内，等于把 H1 从"root 级"降到"同组用户级"，渗透测试仍判高危。
- **每会话一个容器**：隔离最好，但本机 docker socket 对服务账号不可用，GPU 需
  `--gpus` 直通，冷启动成本高；更适合以后做"重任务执行器"，不适合替换交互式 bash。
- **用户命名空间（bwrap 默认）**：实测 GPU 不可见
  （`Failed to initialize NVML: GPU access blocked by the operating system`），
  科研代码用不了 GPU —— 这是选 root 命名空间 + 单条 sudoer 的唯一原因。

## 已知边界

- 8 张 GPU 是共享的：沙箱隔离身份与文件，**不隔离 GPU 配额**，抢卡仍需排队。
- 沙箱内不能装系统包、不能 `docker`、不能改系统配置 —— 这些本来就不该由普通账号做。
- 沙箱账号按登录名派生（`alice` → `alice-sf`）：账号改名会生成新沙箱身份，旧身份
  的家目录不再可达（由部署脚本清理）。