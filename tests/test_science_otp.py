"""手机验证码登录(OTP)的行为契约.

上游是 WorkBuddy 云服务(HTTP), 这里用假网关替代真实短信通道: 断言的是本站这
一侧的协议与防线 —— 归一化、限流、错误文案不泄露注册状态、验码即建号、账号
命名空间隔离。
"""

import json

import pytest

from sigmaflow.server import science_otp as otp


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    # 限流计数落在数据根下的共享文件里 —— 指到 tmp, 别污染真实部署的数据根
    monkeypatch.setenv("SIGMAFLOW_SCIENCE_DIR", str(tmp_path / "science"))
    otp.reset_state()
    yield
    otp.reset_state()


def _settings(monkeypatch, tmp_path, **extra):
    """把配置塞进环境变量(优先级高于 otp.json), 避免碰数据根。"""
    monkeypatch.setenv("SIGMAFLOW_OTP_ENDPOINT", "https://wb.example.test")
    monkeypatch.setenv("SIGMAFLOW_OTP_KEY", "pk_test_123")
    for k, v in extra.items():
        monkeypatch.setenv(k, v)


# ------------------------------------------------------------------ 归一化


@pytest.mark.parametrize(
    "raw,expect",
    [
        ("13800138000", "13800138000"),
        ("+8613800138000", "13800138000"),
        ("8613800138000", "13800138000"),
        (" 13800138000 ", "13800138000"),
        ("1380013800", ""),  # 10 位
        ("138001380001", ""),  # 12 位
        ("23800138000", ""),  # 不以 1 开头
        ("1380013800a", ""),  # 非数字
        ("", ""),
        (None, ""),
    ],
)
def test_normalize_phone(raw, expect):
    assert otp.normalize_phone(raw) == expect


# ------------------------------------------------------------------ 启停


def test_disabled_without_config(monkeypatch, tmp_path):
    for k in ("SIGMAFLOW_OTP_ENDPOINT", "SIGMAFLOW_OTP_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SIGMAFLOW_OTP_CONFIG", str(tmp_path / "none.json"))
    assert otp.otp_enabled() is False
    assert otp.otp_public() == {"enabled": False}


def test_enabled_with_config(monkeypatch, tmp_path):
    _settings(monkeypatch, tmp_path)
    assert otp.otp_enabled() is True
    assert otp.otp_public() == {"enabled": True}


# ------------------------------------------------------------------ 限流


def test_same_phone_cooldown():
    phone, ip = "13800138000", "10.0.0.1"
    assert otp.check_quota(phone, ip)[0] is True
    otp.note_sent(phone, ip)
    allowed, reason = otp.check_quota(phone, ip)
    assert allowed is False and "秒后再试" in reason


def test_phone_daily_cap():
    """单号每日上限: 冷却过后仍受每日配额约束。"""
    phone = "13800138001"
    for i in range(otp.OTP_PHONE_DAILY):
        otp.note_sent(phone, "10.9.0.%d" % (i + 1))
    from sigmaflow.server import science_ratelimit as rl

    rl.clear("otp_phone_cooldown", phone)  # 只放过冷却, 让每日配额来拦
    allowed, reason = otp.check_quota(phone, "10.9.0.99")
    assert allowed is False and "该手机号今日" in reason


def test_ip_daily_cap():
    ip = "10.0.0.3"
    for i in range(otp.OTP_IP_DAILY):
        otp.note_sent("13800138%03d" % i, ip)
    allowed, reason = otp.check_quota("13900139000", ip)
    assert allowed is False and "该网络今日" in reason


def test_site_daily_cap():
    """全站每日上限 —— 决定账单上限的那道兜底闸门。"""
    for i in range(otp.OTP_SITE_DAILY):
        otp.note_sent("1370013%04d" % i, "10.8.%d.%d" % (i // 250, i % 250 + 1))
    allowed, reason = otp.check_quota("13600136000", "10.99.99.99")
    assert allowed is False and "今日短信额度已用完" in reason


def test_limits_are_cross_process(tmp_path, monkeypatch):
    """限流必须跨进程: 线上是 16 worker, 进程内字典会把阈值放大 16 倍。

    另起一个解释器(独立进程)记一次发码, 主进程必须立刻被冷却拦下 —— 证明计数
    落在数据根下的共享文件里, 而不是各自内存。
    """
    import os
    import subprocess
    import sys

    root = str(tmp_path / "science")
    monkeypatch.setenv("SIGMAFLOW_SCIENCE_DIR", root)
    monkeypatch.setenv("SIGMAFLOW_OTP_ENDPOINT", "http://127.0.0.1:1")
    monkeypatch.setenv("SIGMAFLOW_OTP_KEY", "k")
    monkeypatch.setenv("SIGMAFLOW_OTP_CONFIG", str(tmp_path / "none.json"))

    code = (
        "from sigmaflow.server import science_otp as o;"
        "o.note_sent('13800138000','10.0.0.1');"
        "print('done')"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.abspath("src")
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
    )
    assert out.returncode == 0, out.stderr[-800:]
    allowed, reason = otp.check_quota("13800138000", "10.0.0.2")
    assert allowed is False and "秒后再试" in reason
    assert os.path.exists(os.path.join(root, "ratelimit.json"))


def test_stats_hide_phone_numbers():
    otp.note_sent("13800138000", "10.0.0.5")
    stats = otp.otp_stats()
    assert stats["site_sent"] == 1
    assert "13800138000" not in json.dumps(stats)


# ------------------------------------------------------------------ 账号命名


def test_phone_account_name_is_the_number():
    """账号名就是 11 位号码本身(产品要求不加前缀)。"""
    assert otp.phone_account_name("13800138000") == "13800138000"


@pytest.mark.parametrize(
    "name,expect",
    [
        ("13800138000", True),
        ("19900199000", True),
        ("1380013800", False),  # 10 位
        ("138001380001", False),  # 12 位
        ("ph13800138000", False),  # 早期前缀形态, 已不再产生
        ("23800138000", False),  # 不以 1 开头
        ("alice", False),
    ],
)
def test_is_phone_account_name(name, expect):
    assert otp.is_phone_account_name(name) is expect


@pytest.mark.parametrize(
    "name,expect",
    [
        ("13800138000", True),
        ("23800138000", True),  # 保留整个 11 位数字空间
        ("00000000000", True),
        ("1380013800", False),
        ("alice", False),
        ("1380013800a", False),
    ],
)
def test_is_reserved_name(name, expect):
    """注册/后台建号要拒绝的名字(11 位纯数字)。"""
    assert otp.is_reserved_name(name) is expect


@pytest.mark.parametrize(
    "record,expect",
    [
        ({}, True),  # 空记录: 可以接管
        ({"salt": "", "hash": "", "phone": "13800138000"}, True),  # 验证码建的号
        ({"hash": "x", "phone": "13800138000"}, True),  # 已绑手机号的密码号
        ({"hash": "x"}, False),  # 有密码、没绑号 = 抢注
    ],
)
def test_record_owned_by_phone(record, expect):
    """带密码又没绑手机号的同名账号不许被验证码接管(防抢注)。"""
    assert otp.record_owned_by_phone(record) is expect


# ------------------------------------------------------------------ 上游失败文案


def test_send_otp_requires_config(monkeypatch, tmp_path):
    for k in ("SIGMAFLOW_OTP_ENDPOINT", "SIGMAFLOW_OTP_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SIGMAFLOW_OTP_CONFIG", str(tmp_path / "none.json"))
    with pytest.raises(otp._OtpError) as exc:
        otp.send_otp("13800138000")
    assert exc.value.code == "disabled"


def test_upstream_network_error_is_generic(monkeypatch, tmp_path):
    """上游不可达时不把内网地址/异常原文透给用户。"""
    _settings(monkeypatch, tmp_path)
    monkeypatch.setattr(
        otp.urllib.request,
        "urlopen",
        lambda *a, **k: (_ for _ in ()).throw(
            OSError("connection refused to 10.1.2.3:443")
        ),
    )
    with pytest.raises(otp._OtpError) as exc:
        otp.send_otp("13800138000")
    assert exc.value.code == "network"
    assert "10.1.2.3" not in exc.value.message


# ------------------------------------------------------------------ 验码次数


def test_verify_attempts_limited():
    vid = "v-1"
    for _ in range(otp.VERIFY_MAX_ATTEMPTS):
        assert otp.check_verify_attempt(vid) is True
    assert otp.check_verify_attempt(vid) is False
    # 另一个 verification_id 不受影响
    assert otp.check_verify_attempt("v-2") is True


def test_ratelimit_file_is_private_and_hashed(tmp_path, monkeypatch):
    """计数表落盘必须是 0600, 且不含明文 key(OTP 的 key 就是手机号)。

    数据根是 0775, 用 open("w") 会按 umask 落成 0644 —— 同机任何账号都能读到
    计数表。手机号属于个人信息, 不能以明文躺在那里。
    """
    import json
    import os
    import stat

    root = str(tmp_path / "science")
    monkeypatch.setenv("SIGMAFLOW_SCIENCE_DIR", root)
    otp.note_sent("13800138000", "10.0.0.7")

    path = os.path.join(root, "ratelimit.json")
    assert os.path.exists(path)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600

    raw = open(path, encoding="utf-8").read()
    assert "13800138000" not in raw, "手机号以明文落在计数表里"
    # 计数本身仍然生效(哈希不改变语义)
    allowed, reason = otp.check_quota("13800138000", "10.0.0.8")
    assert allowed is False and "秒后再试" in reason
    # 文件里能查到 otp_* 分组(证明确实记了, 不是根本没写)
    assert "otp_phone_cooldown" in json.loads(raw)


def test_wire_phone_uses_e164_with_country_code():
    """上游要求 "+86 13800138000"(国家码 + 空格), 裸号码会被 400 拒。

    实测: 不带国家码的 11 位号码 -> 400 "does not match regex pattern";
    带国家码的写法 -> 通过(进入业务校验, 如每日限额)。
    之前注释写的"SDK 会自动补 +86"只对官方 JS SDK 成立, 我们直连 HTTP。
    """
    from sigmaflow.server.science_otp import wire_phone

    assert wire_phone("13800138000") == "+86 13800138000"
    assert wire_phone("+86 13800138000") == "+86 13800138000"
    assert wire_phone("8613800138000") == "+86 13800138000"
    # 非法号码原样透传(由调用方的 normalize_phone 先拒)
    assert wire_phone("") == ""
    assert wire_phone("abc") == "abc"


def test_verification_id_is_not_clipped_to_a_damaging_length():
    """verificationId 是 622 字符的 JWT, 截到 200 等于把 ID 弄坏。

    线上实证: 同一个码 + 同一个 verificationId 直连上游返回 200(拿到
    verification_token), 走本站 /auth/otp/verify 却报"验证码不正确或已过期"
    —— 因为路由里 _clip(..., 200) 把它截短了。
    """
    import re
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "src/sigmaflow/server/science.py"
    text = src.read_text(encoding="utf-8")
    m = re.search(r'getattr\(payload, "verificationId", ""\)', text)
    assert m, "找不到 verificationId 的读取点"
    window = text[max(0, m.start() - 400) : m.start() + 400]
    assert not re.search(r"_clip\([^)]*verificationId[^)]*,\s*200\s*\)", window), (
        "verificationId 又被 _clip 截到 200 —— 622 字符的 JWT 会被截坏"
    )
    assert "2048" in window, "缺少上限保护(应只挡超长, 不截内容)"
