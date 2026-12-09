"""手机验证码登录(OTP)的行为契约.

上游是 WorkBuddy 云服务(HTTP), 这里用假网关替代真实短信通道: 断言的是本站这
一侧的协议与防线 —— 归一化、限流、错误文案不泄露注册状态、验码即建号、账号
命名空间隔离。
"""

import json

import pytest

from sigmaflow.server import science_otp as otp


@pytest.fixture(autouse=True)
def _clean():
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


def test_phone_daily_cap(monkeypatch):
    ip = "10.0.0.2"
    phone = "13800138001"
    # 绕过冷却(直接改上次发送时间), 只验每日上限
    for i in range(otp.OTP_PHONE_DAILY):
        otp.note_sent(phone, ip)
        otp._LAST_SEND[phone] = 0
    allowed, reason = otp.check_quota(phone, ip)
    assert allowed is False and "该手机号今日" in reason


def test_ip_daily_cap():
    ip = "10.0.0.3"
    for i in range(otp.OTP_IP_DAILY):
        phone = "13800138%03d" % i
        otp.note_sent(phone, ip)
        otp._LAST_SEND[phone] = 0
    allowed, reason = otp.check_quota("13900139000", ip)
    assert allowed is False and "该网络今日" in reason


def test_site_daily_cap():
    # 每条用不同号码与不同来源, 否则会先撞上单号/单 IP 闸门(那样测的就不是全站闸门)
    for i in range(otp.OTP_SITE_DAILY):
        phone = "1370013%04d" % i
        otp.note_sent(phone, "10.9.%d.%d" % (i // 250, i % 250 + 1))
        otp._LAST_SEND[phone] = 0
    allowed, reason = otp.check_quota("13600136000", "10.99.99.99")
    assert allowed is False and "今日短信额度已用完" in reason


def test_stats_hide_phone_numbers():
    otp.note_sent("13800138000", "10.0.0.5")
    stats = otp.otp_stats()
    assert stats["site_sent"] == 1
    assert stats["distinct_phones"] == 1
    assert "13800138000" not in json.dumps(stats)


# ------------------------------------------------------------------ 账号命名


def test_phone_account_name_roundtrip():
    name = otp.phone_account_name("13800138000")
    assert name == "ph13800138000"
    assert otp.is_phone_account_name(name) is True


@pytest.mark.parametrize(
    "name",
    ["13800138000", "ph1380013800", "ph138001380001", "phx3800138000", "ph", "alice"],
)
def test_not_phone_account_name(name):
    assert otp.is_phone_account_name(name) is False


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
