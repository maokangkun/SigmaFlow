# 登录方式与开关

一套部署可以同时提供四种登录入口，各自独立开关，全部由服务端下发到登录页
（`GET /api/auth/me`），前端只按开关注释按钮。

| 方式 | 默认 | 开关 | 说明 |
|---|---|---|---|
| 手机验证码 | 配了短信通道即开 | 数据根 `otp.json` | **主登录方式**；未注册的手机号验码后自动建号 |
| 账号密码 | 开 | `features.passwordLogin: false` | 次要手段，可整体关闭（连接口一起拒） |
| 自助注册 | 开 | `features.selfRegister: false` | 关掉即"只保留登录"；验证码登录不受影响 |
| 统一认证(书生端砚 SSO) | 未配置即隐藏 | 数据根 `sso.json` | 需 `client_id` / `client_secret` |

没有配置短信通道的部署仍然以账号密码为主登录方式，登录页不会退化。

## 手机验证码登录

### 配置

数据根下的 `otp.json`（`SIGMAFLOW_OTP_CONFIG` 可改路径），三个值来自 WorkBuddy
云服务开通后返回的 `publicConfig` —— **不要硬编码**，发布后域名会变：

```json
{
  "endpoint": "https://<your-app>.app.workbuddy.host",
  "oauthRelayBaseUrl": "https://www.workbuddy.cn/v2/as/genie-baas/oauth",
  "publishableKey": "wbpk_..."
}
```

`publishableKey` 等同凭据：文件权限保持 `0600`，属主必须是服务运行账号
（`scripts/security/check-service-secrets.sh` 会连它一起检查）。

也可用环境变量覆盖：`SIGMAFLOW_OTP_ENDPOINT` / `SIGMAFLOW_OTP_KEY` /
`SIGMAFLOW_OTP_OAUTH_RELAY`。

### 流程

1. `POST /api/auth/otp/send {phone}` → `{verificationId}`（统一回"验证码已发送"，
   不暴露号码是否已注册）
2. `POST /api/auth/otp/verify {phone, code, verificationId}` → 建会话；
   该手机号没账号就自动创建

本站不保存 WorkBuddy 的 access_token：服务端只拿它确认"手机号确实通过验证"，
登录态仍由本站的 HMAC 会话 cookie 承载。

### 账号命名

手机号账号名**就是 11 位号码本身**（如 `13800138000`），名字同时也是数据目录名
`<数据根>/users/<号码>/`。

裸号码与普通用户名落在同一个命名空间，靠两条守则隔离：

1. **注册与后台建号一律拒绝 11 位纯数字**（`science_otp.is_reserved_name`）；
2. **验证码登录遇到"有密码且没绑手机号"的同名账号直接 409**，不登进去也不往里
   绑（`record_owned_by_phone`）。这种账号只可能是抢注来的；真人也还有账号密码
   这条路，由管理员给它绑一次手机号后即可走验证码。

没有这两条，抢注者只要先注册一个号码形态的账号（密码在自己手里），等真人用
验证码登录时就会被绑进那个已有账号 —— 实际测过：注入一条"有密码、无手机号"的
同名记录后，验证码登录返回 409，不会接管。

早期版本用的是 `ph` + 号码。若库里已有这类账号，用迁移脚本改名（连目录一起挪）：

```bash
sudo -u sigmaflow python3 scripts/migrate_phone_accounts.py --dry-run   # 先看清单
sudo -u sigmaflow python3 scripts/migrate_phone_accounts.py --apply     # 备份后执行
```

手机号账号默认无密码（`salt`/`hash` 为空）。要让它也能用密码登录，在管理后台
给该账号设一次密码即可。

### 防刷

短信按条计费，而平台侧**不拦重复下发**，所以四道闸门全在业务侧：

| 维度 | 阈值 |
|---|---|
| 同号冷却 | 60 秒 |
| 单号每日 | 10 次 |
| 单 IP 每日 | 20 次 |
| 全站每日 | 300 条（防账单失控的兜底闸门） |

另加：同一 `verification_id` 错码 5 次即作废，要求重新获取。

限流状态在进程内存里。多 worker 部署下每个 worker 各记一份，实际阈值会放大到
约 worker 数倍 —— 要精确限流需要换 Redis（见接入指南第四节）。当前按全站 300
条的兜底，最坏情况仍可控。

## 统一认证（书生端砚 SSO）

`GET /api/auth/me` 里 `sso.enabled` 为 true 时登录页显示"实验室统一认证登录"。
配置在数据根 `sso.json`（`SIGMAFLOW_SSO_CONFIG` 可改路径）：

```json
{
  "enabled": true,
  "address": "https://sso.openxlab.org.cn",
  "client_id": "<申请得到的 clientId>",
  "client_secret": "<申请得到的 clientSecret>",
  "redirect_base": "https://<对外域名>",
  "logout": true
}
```

`client_id` / `client_secret` 为空时入口自动隐藏（不会报错）。协议实现见
`science_sso.py`（RSA 公钥加密换 JWT → 取用户信息 → 按 ssoUid 绑本地账号，
首次登录自动建号）。

## 上线检查

1. `otp.json` 的属主是服务运行账号、权限 0600（`check-service-secrets.sh`）
2. 用真实手机号跑一次「发码 → 收短信 → 验码 → 进工作空间」
3. 确认全站每日上限 300 条并观察 `otp_stats()`（`site_sent`）
4. PathoSeer 这类只要登录的部署：`features.selfRegister: false`
5. 要临时全部换成密码登录：删掉/停用 `otp.json` 即可（验证码入口自动隐藏）
