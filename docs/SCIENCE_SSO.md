# Science 多用户模式：实验室统一认证（SSO）登录

SigmaFlow Science 在多用户模式（`SIGMAFLOW_MULTI_USER=1`）下，除账号密码与
微信扫码外，可以接入上海人工智能实验室的统一认证（OpenXLab SSO）。用户点
「实验室统一认证登录」后跳到 SSO 页面，登录成功回跳 Science 即进入自己的工作
空间；首次登录按 SSO 身份自动创建本地账号。

协议依据：飞书文档《外部应用接入实验室SSO指南》及其附带的 `sso_integ_demo`
后端示例（`internal/logic/users`）。

## 开启步骤

1. **向 SSO 管理员登记应用，拿到 ClientId / ClientSecret**（线下联系文档里
   指定的人），需提交平台名称、平台域名、logo URL。域名必须是用户实际打开
   Science 的那个地址（SSO 只允许回跳到登记过的域名）。
2. **写配置文件** `~/.sigmaflow/science/sso.json`（数据根目录，可用环境变量
   `SIGMAFLOW_SSO_CONFIG` 改路径），并收紧权限：

   ```json
   {
     "address": "https://sso.openxlab.org.cn",
     "client_id": "<登记得到的 ClientId>",
     "client_secret": "<登记得到的 ClientSecret>",
     "redirect_base": "https://<登记的域名>/sigmaflow/science"
   }
   ```

   `address`：测试环境 `https://sso.staging.openxlab.org.cn`，正式环境
   `https://sso.openxlab.org.cn`。

   `redirect_base`（可选）：Science 页面的对外地址，与 `wechat.json` 同义。
   不填则按请求推导（反代透传的协议 + 浏览器看到的 Host + `/sigmaflow`）。
   经由多个地址访问（内网 IP、Tailscale、域名）而只登记了其中一个域名时必须
   填，否则回跳会落到未登记的地址上被 SSO 拒绝。

   `logout`（可选，默认 `true`）：退出登录时是否同时通知 SSO 登出。官方做法
   调用 `/logout/all`，会结束该用户在 SSO 的**全部**会话（其他接入 SSO 的
   系统也要重新登录）。不想连累其他系统就设为 `false`。

   `enabled`（可选）：设为 `false` 可临时关闭入口而不删凭据。

   ```bash
   chmod 600 ~/.sigmaflow/science/sso.json
   systemctl --user restart sigmaflow-web.service
   ```

   凭据齐全即启用，无需重启以外的操作；登录页会多出 SSO 按钮。

## 行为说明

- **账号映射**：按 SSO 的 `ssoUid` 对应本地账号。首次登录自动创建：账号名取
  SSO 用户名（只保留字母、数字、`-`、`_`；不合规则退回 `sso_<hash8>`），与
  既有账号重名时加序号（`name_2`），**不会并入同名账号**——本地注册是开放
  的，按名字自动并入会让先占名的人拿到后来者的数据。想让 SSO 登录沿用已有
  账号（例如把单用户时期的数据带过来），在该账号的 `users.json` 记录里手工
  加上 `"sso": {"uid": "<ssoUid>"}` 即可，之后 SSO 登录会落到这个账号。
- **会话**：本站会话仍是 7 天的 HttpOnly cookie，与密码登录一致；SSO 签发的
  JWT 只存在另一个 HttpOnly cookie（`sigmaflow_sso`）里，仅供退出登录时通知
  SSO，不会出现在任何响应体或账号表里。
- **回跳安全**：SSO 协议本身没有 `state` 参数，Science 把一次性、10 分钟有
  效的随机值放进回跳地址的查询串（`?sso_state=`），换会话时校验，用来防重放
  和「把别人引到带 code 的链接上」的登录 CSRF。
- **密码**：SSO 账号初始没有本地密码（与微信扫码账号相同），可在设置页补设，
  之后也能用账号密码登录。
- **依赖**：换票需要 RSA 加密，依赖 `cryptography`（`pip install
  cryptography`，属 `sigmaflow[mods-sign]` extra）。缺失时点击登录会提示。

## 排错

| 现象 | 原因与处理 |
| --- | --- |
| 登录页没有 SSO 按钮 | `sso.json` 缺字段 / 非法 / `enabled: false`，或不是多用户模式。`GET /api/auth/me` 的 `sso.enabled` 应为 `true`。 |
| SSO 页面报 redirect 不合法 | 回跳域名没登记。核对 `redirect_base`（或实际访问地址）与登记的域名一致。 |
| 提示「登录会话已失效」 | 回跳超过 10 分钟，或同一链接被重复打开。回到登录页重新点一次。 |
| 提示「统一认证登录未完成：…（traceId: …）」 | SSO 侧拒绝，带 traceId 找 SSO 管理员；常见是 ClientId/Secret 不匹配或服务器时钟偏差过大。 |
| 提示「无法连接统一认证服务」 | 服务器到 `address` 的网络不通。 |

## 相关接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/auth/me` | 身份探测；未登录时附带 `sso.enabled`，登录页据此显示按钮 |
| GET | `/api/auth/sso/start` | 返回 `{"url": ...}`：SSO 登录页地址，回跳地址内嵌一次性 state |
| POST | `/api/auth/sso/exchange` | `{code, state}` → 换取本站会话，按 `ssoUid` 映射/创建账号 |
| POST | `/api/auth/logout` | 清除本站会话；SSO 会话同时通知 SSO 登出（后台进行） |

契约测试：`tests/test_science_sso.py`（进程内 SSO 替身，校验加密 proof、
cookie 提取、账号映射、state 一次性、登出通知）。
