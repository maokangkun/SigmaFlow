"""认证域: 手机号短信验证码(OTP)登录 —— WorkBuddy 云服务 Phone OTP.

协议来自《手机号短信验证码登录接入指南》(2026-12-09 实测)与
``@tencent-ai/workbuddy-cloud-sdk@0.1.4`` 的实现: 云服务是 BaaS 网关, auth 面挂在
``<endpoint>/.cloud/auth``, 每个请求带 ``x-wb-webapp-access-key: <publishableKey>``
头。三步:

  1. ``POST /v1/verification``          {phone_number, target:"ANY"} → verification_id, is_user
  2. ``POST /v1/verification/verify``   {verification_id, verification_code} → verification_token
  3. 老用户 ``POST /v1/signin`` {username:<手机号>, verification_token}
     新用户 ``POST /v1/signup`` {phone_number, verification_token}
     两者都返回 access_token/refresh_token —— 那是**WorkBuddy 自己的**会话。

我们**不**用 WorkBuddy 的会话当登录态: 本站会话仍是无状态 HMAC cookie(见
science_auth), 由 science.py 的 /auth/otp/* 路由在拿到手机号后签发。云服务的
令牌只用来确认"这个手机号确实通过了验证"。

为什么要写 Python 直连而不是用官方 SDK: 官方只发 JS 包, 而本服务是 Python 进程
(且要求非阻塞)。路径与请求体都从 SDK 源码逐字核对过(见上)。

防刷(指南第四节, 平台侧不拦重复下发, 费用直接产生账单)全部由这里实现:
同号 60s 冷却 / 单号每日 10 次 / 单 IP 每日 20 次 / 全站每日 300 条。
"""

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from typing import Any, Dict, Optional, Tuple

from .science_common import _science_data_root


# 限流阈值(指南第四节建议值)
OTP_PHONE_COOLDOWN = 60.0
OTP_PHONE_DAILY = 10
OTP_IP_DAILY = 20
OTP_SITE_DAILY = 300

# 计数全部落在 science_ratelimit 的跨进程表里: 发码与验码都发生在建立会话之前,
# 请求会被摊到所有 worker, 进程内字典会让阈值乘上 worker 数。


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def otp_settings() -> dict:
    """生效的 WorkBuddy 云服务配置; 缺值即视为未启用(入口隐藏)。

    三个值必须来自云服务开通后返回的 publicConfig, 与官方 SDK 的要求一致:
    发布后域名会变, 硬编码会让登录失效。配置来源优先级:
      1. 数据根下的 otp.json
      2. 环境变量 SIGMAFLOW_OTP_ENDPOINT / _OAUTH_RELAY / _KEY
    """
    path = os.environ.get("SIGMAFLOW_OTP_CONFIG") or os.path.join(
        _science_data_root(), "otp.json"
    )
    cfg: Dict[str, Any] = {}
    try:
        with open(path, encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            cfg = loaded
    except OSError:
        cfg = {}
    except ValueError:
        cfg = {}

    def pick(env: str, *keys: str) -> str:
        value = str(os.environ.get(env) or "").strip()
        if value:
            return value
        for k in keys:
            value = str(cfg.get(k) or "").strip()
            if value:
                return value
        return ""

    if cfg.get("enabled") is False:
        return {}
    endpoint = pick("SIGMAFLOW_OTP_ENDPOINT", "endpoint").rstrip("/")
    key = pick("SIGMAFLOW_OTP_KEY", "publishableKey", "publishable_key")
    relay = pick(
        "SIGMAFLOW_OTP_OAUTH_RELAY", "oauthRelayBaseUrl", "oauth_relay_base_url"
    )
    parsed = urllib.parse.urlparse(endpoint)
    if not (key and parsed.scheme in ("http", "https") and parsed.netloc):
        return {}
    return {
        "endpoint": endpoint,
        "publishable_key": key,
        "oauth_relay_base_url": relay,
        "timeout": float(cfg.get("timeout") or 8.0),
    }


def otp_enabled() -> bool:
    return bool(otp_settings())


def otp_public() -> dict:
    """给登录页的公开视图(不含 key)。"""
    return {"enabled": otp_enabled()}


def normalize_phone(raw: Any) -> str:
    """归一成 11 位大陆手机号; 不合法返回空串。

    SDK 会自动补 +86, 所以业务侧只接受裸 11 位数字 —— 不收 +86/空格/横线,
    避免"同一个号出现两种写法"导致限流计数被绕过。
    """
    text = str(raw or "").strip()
    if text.startswith("+86"):
        text = text[3:]
    if text.startswith("86") and len(text) == 13:
        text = text[2:]
    if len(text) != 11 or not text.isdigit() or not text.startswith("1"):
        return ""
    return text


def wire_phone(phone: str) -> str:
    """本站内部号码(11 位) → 上游要求的 E.164 写法 ``+86 13800138000``。

    上游的校验是"国家码 + 空格 + 号码"(形如 +86 13800138000),
    裸 ``13800138000`` 会被拒(实测 HTTP 400 "value does not match regex
    pattern")。之前注释里写的"SDK 会自动补 +86"只对官方 JS SDK 成立: 我们是直连
    HTTP, 得自己补, 否则整条短信链路永远 502。
    """
    text = normalize_phone(phone)
    return f"+86 {text}" if text else str(phone or "")


def check_quota(phone: str, ip: str) -> Tuple[bool, str]:
    """发送前检查四道闸门; 返回 (允许, 拒绝原因给用户看的文案)。

    计数落在跨进程共享的表里(science_ratelimit): 发码发生在建立会话之前, 请求会
    被摊到全部 worker, 进程内字典会让"全站 300 条"这道兜底账单闸门变成 300×N。
    """
    from .science_ratelimit import used, window_left

    # 1) 同号冷却(60s 窗口内只允许一次)
    if used("otp_phone_cooldown", phone, OTP_PHONE_COOLDOWN) >= 1:
        wait = int(window_left("otp_phone_cooldown", phone, OTP_PHONE_COOLDOWN)) + 1
        return False, "操作过于频繁，请 %d 秒后再试" % max(1, wait)
    # 2) 单号每日 / 3) 单 IP 每日 / 4) 全站每日(账单兜底)
    if used("otp_phone_day", phone, 86400.0) >= OTP_PHONE_DAILY:
        return False, "该手机号今日验证码次数已达上限，请明天再试"
    if used("otp_ip_day", str(ip)[:80], 86400.0) >= OTP_IP_DAILY:
        return False, "该网络今日验证码次数已达上限，请明天再试"
    if used("otp_site_day", "site", 86400.0) >= OTP_SITE_DAILY:
        return False, "本服务今日短信额度已用完，请明天再试"
    return True, ""


def note_sent(phone: str, ip: str) -> None:
    """发送成功后记账(冷却 + 三个配额)。"""
    from .science_ratelimit import consume

    consume("otp_phone_cooldown", phone, 1, OTP_PHONE_COOLDOWN)
    consume("otp_phone_day", phone, OTP_PHONE_DAILY, 86400.0)
    consume("otp_ip_day", str(ip)[:80], OTP_IP_DAILY, 86400.0)
    consume("otp_site_day", "site", OTP_SITE_DAILY, 86400.0)


def otp_stats() -> dict:
    """当前计数(运维观察用; 不含任何手机号明文)。"""
    from .science_ratelimit import used

    return {
        "day": _today(),
        "site_sent": used("otp_site_day", "site", 86400.0),
        "site_limit": OTP_SITE_DAILY,
        "phone_daily_limit": OTP_PHONE_DAILY,
        "ip_daily_limit": OTP_IP_DAILY,
        "cooldown_seconds": int(OTP_PHONE_COOLDOWN),
    }


class _OtpError(Exception):
    """上游失败。message 是可以直接给用户看的中文。"""

    def __init__(self, message: str, status: int = 0, code: str = ""):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


def _post(settings: dict, path: str, body: dict) -> dict:
    """POST 一次 auth 请求。同步阻塞 —— 调用方必须放进 to_thread。

    错误文案刻意不区分"手机号不存在"与"验证码不对"(指南: 不暴露注册状态),
    也不回传上游原文(可能含内部信息)。
    """
    url = settings["endpoint"] + "/.cloud/auth" + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            # 官方 SDK 的固定头名(http/fetch.ts)
            "x-wb-webapp-access-key": settings["publishable_key"],
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(
            req, timeout=settings.get("timeout") or 8.0
        ) as resp:
            raw = resp.read(65536)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            payload = json.loads(exc.read(4096).decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            payload = {}
        if isinstance(payload, dict):
            # 上游把 error 有时给成字符串(如 "invalid_argument"), 有时给成对象;
            # error_description / message 才是可读原因。以前只按 dict 取,
            # 遇到字符串就整段丢掉, 于是所有失败都被归成"短信服务暂时不可用"。
            err = payload.get("error")
            if isinstance(err, dict):
                detail = str(err.get("message") or err.get("code") or "")
            elif isinstance(err, str):
                detail = err
            detail = (
                str(payload.get("error_description") or "")
                or str(payload.get("message") or "")
                or detail
            )
        low = detail.lower()
        # 验码失败(码不对/过期): 只有这类才该告诉用户"验证码不正确"
        if exc.code in (400, 401, 422) and (
            "verification code" in low
            or "验证码" in detail
            or "otp" in low
            or "does not match" in low
        ):
            raise _OtpError("验证码不正确或已过期", exc.code, "invalid_code")
        # 账号已存在: signup 对老号回 ALREADY_EXISTS("user +86 ... 已存在")。
        # 这是正常分支(老用户登录), 由 verify_otp 回落 signin, 不该当失败。
        if "already exists" in low or "已存在" in detail:
            raise _OtpError("账号已存在", exc.code, "already_exists")
        # 账号不存在: signin 对新号回 404 —— 这不是"服务不可用", 也不能泄露注册状态,
        # 归类成"该手机号尚未注册", 由调用方决定展示成什么。
        if exc.code == 404 or "not exist" in low or "not found" in low:
            raise _OtpError("该手机号尚未注册", exc.code, "not_registered")
        # 撞限额: 平台侧回 FAILED_PRECONDITION / LimitExceeded, 文案要说人话
        if "limit" in low or "exceeded" in low:
            raise _OtpError(
                "该手机号今日验证码次数已达上限，请明天再试", exc.code, "limit"
            )
        # 其余(含参数错误)保留可诊断的信息, 不再一律说"服务不可用"
        raise _OtpError(
            "登录失败，请稍后再试" + (f"（{detail[:80]}）" if detail else ""),
            exc.code,
            "upstream",
        )
    except Exception:  # noqa: BLE001 —— 网络/DNS/超时
        raise _OtpError("短信服务暂时不可用，请稍后再试", 0, "network")
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        raise _OtpError("短信服务返回格式异常，请稍后再试", 0, "bad_json")
    if not isinstance(payload, dict):
        raise _OtpError("短信服务返回格式异常，请稍后再试", 0, "bad_json")
    return payload


def send_otp(phone: str) -> dict:
    """下发验证码。返回 {verification_id, is_existing_user}。

    注意 service 侧不判断手机号是否注册 —— 上层统一回"验证码已发送"。
    """
    settings = otp_settings()
    if not settings:
        raise _OtpError("本部署未启用短信登录", 0, "disabled")
    payload = _post(
        settings,
        "/v1/verification",
        {"phone_number": wire_phone(phone), "target": "ANY"},
    )
    vid = str(payload.get("verification_id") or "")
    if not vid:
        raise _OtpError("短信下发失败，请稍后再试", 0, "no_verification_id")
    return {"verification_id": vid, "is_existing_user": payload.get("is_user") is True}


def verify_otp(phone: str, verification_id: str, code: str) -> dict:
    """核验验证码并换取 WorkBuddy 侧会话, 返回 {user_id, access_token}。"""
    settings = otp_settings()
    if not settings:
        raise _OtpError("本部署未启用短信登录", 0, "disabled")
    verified = _post(
        settings,
        "/v1/verification/verify",
        {"verification_id": verification_id, "verification_code": code},
    )
    token = str(verified.get("verification_token") or "")
    if not token:
        raise _OtpError("验证码不正确或已过期", 0, "invalid_code")
    # 老用户走 signin, 新用户走 signup; 由上游给的 is_user 决定, 不猜
    is_existing = verified.get("is_user")
    if is_existing is None:
        is_existing = verified.get("isExistingUser")
    session: Optional[dict] = None
    if is_existing is True:
        session = _post(
            settings,
            "/v1/signin",
            {"username": wire_phone(phone), "verification_token": token},
        )
    else:
        # signup 可能因"其实已存在"失败 —— 此时回落 signin 一次(仅此一种兜底,
        # 与 SDK 的"不猜"原则一致: 只有上游明确说新建失败才换路径)
        try:
            session = _post(
                settings,
                "/v1/signup",
                {"phone_number": wire_phone(phone), "verification_token": token},
            )
        except _OtpError as signup_err:
            # 只在"这个号其实已经存在"时回落 signin; 其它失败(signup 参数错、限额等)
            # 直接抛出真实原因 —— 以前无条件回落, 一个格式错误最后会变成
            # signin 的 404, 用户只看到一句"服务不可用", 真正的原因被吞掉。
            # signup 失败只有两种可回落的情况: 号已存在(正常老用户), 或上游把它
            # 归成其它 400("user ... 已存在"这类文案没被关键字命中时)。
            # 不可回落: 限额、网络、参数错误 —— 那些回落成 signin 只会掩盖真因。
            kind = getattr(signup_err, "kind", "")
            msg = str(signup_err)
            if kind not in ("already_exists", "not_registered") and not (
                "已存在" in msg or "already exists" in msg.lower()
            ):
                raise
            session = _post(
                settings,
                "/v1/signin",
                {"username": wire_phone(phone), "verification_token": token},
            )
    access = str(session.get("access_token") or "")
    if not access:
        raise _OtpError("登录失败，请重新获取验证码", 0, "no_session")
    user = session.get("user") if isinstance(session.get("user"), dict) else {}
    return {
        "user_id": str(user.get("id") or session.get("user_id") or ""),
        "access_token": access,
    }


VERIFY_MAX_ATTEMPTS = 5


def check_verify_attempt(verification_id: str) -> bool:
    """同一 verification_id 允许的错误次数(防 6 位码被穷举)。

    上游对错误码回 400, 但是否限制次数不可观测; 平台侧实测不拦重复下发, 所以
    这里自己兜一道: 超过 5 次直接作废, 要求重新获取验证码。计数同样跨进程 ——
    否则 5 次 × worker 数, 6 位码的可试空间被放大。
    """
    from .science_ratelimit import consume

    ok, _ = consume("otp_verify_attempt", verification_id, VERIFY_MAX_ATTEMPTS, 1800.0)
    return ok


def phone_account_name(phone: str) -> str:
    """手机号 → 本站账号名: 就是 11 位号码本身(不加前缀)。

    不加前缀的代价是"手机号账号"与"普通用户名"落在同一个命名空间, 所以必须
    同时守住两件事, 否则任何人抢注一个号码形式的用户名, 就等着真人用验证码
    登录时被绑进自己手里(密码在抢注者那边):

      1. ``is_reserved_name()``: 注册与管理员建号一律拒绝 11 位纯数字;
      2. ``record_owned_by_phone()``: 验证码登录时, 若同名账号**有密码且没有
         绑定手机号**, 说明它是个抢注来的普通账号 —— 拒绝登录, 不往里绑。
         真人也还有账号密码这条路, 由管理员给它绑手机号后才走验证码。

    早期实现用的是 ``ph`` + 号码; 已存在的这类账号由
    ``scripts/migrate_phone_accounts.py`` 改名(同时把目录一起挪)。
    """
    return phone


def is_phone_account_name(name: str) -> bool:
    """账号名是否是"手机号形态"(11 位、以 1 开头)。"""
    text = str(name or "")
    return len(text) == 11 and text.startswith("1") and text.isdigit()


def is_reserved_name(name: str) -> bool:
    """注册/建号要拒绝的名字: 整个 11 位纯数字空间都留给手机号登录。

    比 ``is_phone_account_name`` 宽一位(不要求以 1 开头) —— 大陆号码都是 1 开头,
    但把 11 位数字整体划走可以省掉"号码换了国家/加了位"时的歧义。
    """
    text = str(name or "")
    return len(text) == 11 and text.isdigit()


def record_owned_by_phone(record: Any) -> bool:
    """已有账号能否被手机号验证码接管。

    只有"无密码"或"已绑定手机号"的账号可以 —— 后者是同一个人先用密码注册、
    再由管理员绑号的正常情况; 前者是验证码自动建号的账号。带密码又没绑手机号
    的账号属于抢注, 必须拒绝。
    """
    if not isinstance(record, dict):
        return True
    has_password = bool(record.get("hash"))
    return (not has_password) or bool(record.get("phone"))


def reset_state() -> None:
    """测试用: 清空限流状态(共享表)。"""
    try:
        from .science_ratelimit import clear_all

        clear_all()
    except Exception:  # noqa: BLE001 —— 测试辅助, 失败不影响
        pass
