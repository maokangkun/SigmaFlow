"""部署配置(serve --config)的行为契约.

配置只做"收窄": 关功能、隐页面、改文案与默认值; 不指定时行为与历史默认完全一致。
"""

import json


from sigmaflow.server import science_deployment as dep


def _cfg(tmp_path, payload):
    path = tmp_path / "dep.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return str(path)


def test_defaults_when_no_config(monkeypatch):
    monkeypatch.delenv("SIGMAFLOW_DEPLOYMENT", raising=False)
    d = dep.load(None)
    assert d.title == "SigmaFlow Science"
    assert d.api_base == "/sigmaflow/api"
    assert d.defaults() == {}
    assert d.hidden_nav() == []
    assert d.feature("terminal") is True
    assert d.admin_enabled() is True
    assert d.system_prompt() == "" and d.system_first_line() == ""
    public = d.public()
    assert public["configured"] is False
    assert public["features"] == {
        "terminal": True,
        "fileUpload": True,
        "admin": True,
        # 自助注册默认开启(管理端旁路已单独收口, 注册放开后新人只是普通用户);
        # 要"只留登录"的部署用 features.selfRegister: false
        "selfRegister": True,
        # 账号密码登录默认开启, 可关(短信验证码为主登录方式)
        "passwordLogin": True,
        # 硬件信息条默认开启; 不需要展示主机资源的部署可关掉
        "hardwareBar": True,
        # 工作机器选择器默认开启(92d12a0); 只在本机跑的部署(如 PathoSeer)写
        # features.machineSelector: false 收掉机器按钮
        "machineSelector": True,
    }


def test_sandbox_is_a_config_gate_off_by_default(tmp_path, monkeypatch):
    """命令沙箱是配置关口: 不写就**关闭**, 写了 sandbox.enabled 才打开。"""
    monkeypatch.delenv("SIGMAFLOW_DEPLOYMENT", raising=False)
    monkeypatch.delenv("SIGMAFLOW_SANDBOX", raising=False)
    assert dep.load(None).sandbox_enabled() is False

    off = dep.load(_cfg(tmp_path, {"sandbox": {"enabled": False}}))
    assert off.sandbox_enabled() is False
    on = dep.load(_cfg(tmp_path, {"sandbox": {"enabled": True}}))
    assert on.sandbox_enabled() is True
    # 形态不对(字符串/列表)按"未配置"处理 —— 拼错的配置不会把服务弄坏
    assert (
        dep.load(_cfg(tmp_path, {"sandbox": {"enabled": "yes"}})).sandbox_enabled()
        is False
    )


def test_sandbox_read_only_roots_are_absolute_and_deduped(tmp_path, monkeypatch):
    """sandbox.readOnly: 只收绝对路径, 去重保序(它们进启动器的 --ro)。"""
    monkeypatch.delenv("SIGMAFLOW_DEPLOYMENT", raising=False)
    assert dep.load(None).sandbox_roots() == []
    cfg = {
        "sandbox": {
            "enabled": True,
            "readOnly": [
                "/data/mkk/dataset/bio/",
                "/data/mkk/miniconda3",
                "relative/x",
                42,
                "/data/mkk/dataset/bio",
            ],
        }
    }
    assert dep.load(_cfg(tmp_path, cfg)).sandbox_roots() == [
        "/data/mkk/dataset/bio",
        "/data/mkk/miniconda3",
    ]


def test_full_config(tmp_path, monkeypatch):
    monkeypatch.delenv("SIGMAFLOW_DEPLOYMENT", raising=False)
    d = dep.load(
        _cfg(
            tmp_path,
            {
                "brand": {"title": "PathoSeer Agent", "short": "PathoSeer"},
                "apiBase": "/pathoseer/api",
                "defaults": {"theme": "duanyan", "reducedMotion": True},
                "pages": {
                    "hiddenNav": ["cell", "patient", "plague", "fly"],
                    "admin": False,
                },
                "features": {"terminal": False, "fileUpload": True},
                "systemPrompt": {"firstLine": "You are a pathogen expert."},
            },
        )
    )
    assert d.title == "PathoSeer Agent" and d.short_title == "PathoSeer"
    assert d.api_base == "/pathoseer/api"
    assert d.defaults() == {"theme": "duanyan", "reducedMotion": True}
    assert d.hidden_nav() == ["cell", "patient", "plague", "fly"]
    assert d.feature("terminal") is False and d.feature("fileUpload") is True
    # 未显式配置时硬件信息条仍按默认开启下发, 显式 false 才关
    assert d.feature("hardwareBar") is True
    assert d.feature("passwordLogin") is True
    assert d.feature("selfRegister") is True
    assert d.admin_enabled() is False
    assert d.system_first_line() == "You are a pathogen expert."


def test_missing_or_broken_config_is_reported_not_fatal(tmp_path):
    d = dep.load(str(tmp_path / "nope.json"))
    assert d.error and "不存在" in d.error
    assert d.title == "SigmaFlow Science"  # 仍可用默认值启动

    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    d = dep.load(str(bad))
    assert d.error and "解析失败" in d.error
    assert d.feature("terminal") is True


def test_unknown_values_are_ignored(tmp_path):
    d = dep.load(
        _cfg(
            tmp_path,
            {
                "brand": {"title": "X"},
                "defaults": {"theme": "no-such-theme"},
                "pages": {"hiddenNav": ["cell", 5, None]},
                "features": {"terminal": "no"},
                "nonsense": {"a": 1},
            },
        )
    )
    assert d.defaults() == {}  # 未知主题不生效
    assert d.hidden_nav() == ["cell"]  # 非字符串丢弃
    assert d.feature("terminal") is True  # 非布尔值不生效


def test_env_var_is_honoured(tmp_path, monkeypatch):
    path = _cfg(tmp_path, {"brand": {"title": "FromEnv"}})
    monkeypatch.setenv("SIGMAFLOW_DEPLOYMENT", path)
    assert dep.load(None).title == "FromEnv"


def test_apply_first_line_replaces_only_first_line():
    body = "You are a coding agent.\nSecond line.\nThird."
    out = dep.apply_first_line(body, "You are a pathogen expert.")
    assert out.split("\n")[0] == "You are a pathogen expert."
    assert out.split("\n")[1:] == ["Second line.", "Third."]
    assert dep.apply_first_line(body, "") == body


def test_render_js_is_valid_assignment(tmp_path):
    dep.load(_cfg(tmp_path, {"brand": {"title": "PathoSeer Agent"}}))
    js = dep.render_js()
    assert js.startswith("window.__DEPLOY")
    payload = json.loads(js.split("=", 1)[1].strip().rstrip(";"))
    assert payload["title"] == "PathoSeer Agent"


# ---------------------------------------------------------------- 个人目录(对外部署)


def test_public_home_off_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("SIGMAFLOW_DEPLOYMENT", raising=False)
    d = dep.load(None)
    assert d.public_home is None
    assert d.public()["files"] == {"publicHome": None, "dataRoots": []}


def test_public_home_requires_absolute_path(tmp_path, monkeypatch):
    monkeypatch.delenv("SIGMAFLOW_DEPLOYMENT", raising=False)
    d = dep.load(_cfg(tmp_path, {"files": {"publicHome": "relative/dir"}}))
    assert d.public_home is None
    d2 = dep.load(_cfg(tmp_path, {"files": {"publicHome": "/srv/users/"}}))
    assert d2.public_home == "/srv/users"
    assert d2.public()["files"] == {"publicHome": "/srv/users", "dataRoots": []}


def test_resolve_user_dir_stays_under_public_home(tmp_path):
    root = tmp_path / "home"
    root.mkdir()
    got = dep.resolve_user_dir(str(root), "alice")
    assert got == str((root / "alice").resolve())
    assert (root / "alice").is_dir()
    # 用户名里的分隔符/点号不能越界
    for bad in ("../etc", "a/b", "..", "", ".hidden"):
        got = dep.resolve_user_dir(str(root), bad)
        assert got.startswith(str(root.resolve()) + "/"), bad
        assert ".." not in got.split("/")


def test_safe_project_name():
    assert dep.safe_project_name("my project") == "my_project"
    assert dep.safe_project_name("../../etc/passwd") == "etc_passwd"
    assert dep.safe_project_name("研究 一") == "研究_一"
    assert dep.safe_project_name("") == "project"
    assert "/" not in dep.safe_project_name("a/b")


# ---------------------------------------------------------------- 首页示例卡片


def test_home_cards_off_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("SIGMAFLOW_DEPLOYMENT", raising=False)
    d = dep.load(None)
    assert d.home_cards() == []
    assert d.public()["homeCards"] == []


def test_home_cards_parse_and_trim(tmp_path, monkeypatch):
    monkeypatch.delenv("SIGMAFLOW_DEPLOYMENT", raising=False)
    d = dep.load(
        _cfg(
            tmp_path,
            {
                "home": {
                    "cards": [
                        {
                            "title": "病原体识别",
                            "icon": "virus",
                            "prompt": "a\n\n b   c",
                        },
                        {"title": "", "prompt": "缺标题, 丢弃"},
                        {"title": "无提示词"},  # 缺 prompt, 丢弃
                        "不是对象",  # 非 dict, 丢弃
                        {
                            "title": "候选宿主预测",
                            "icon": "不存在的图标",
                            "prompt": "x" * 30,
                        },
                    ]
                }
            },
        )
    )
    cards = d.home_cards()
    # 只有两条有效: 缺标题与缺 prompt 的都被丢掉
    assert [c["title"] for c in cards] == ["病原体识别", "候选宿主预测"]
    # 副标题缺省时从提示词自动截取, 且压掉换行与多余空白
    assert cards[0]["subtitle"] == "a b c"
    # 未知图标回落 spark, 不把首页弄坏
    assert cards[0]["icon"] == "virus"
    assert cards[1]["icon"] == "spark"
    # public 里同步可见
    assert len(d.public()["homeCards"]) == 2


def test_home_cards_explicit_subtitle_wins(tmp_path, monkeypatch):
    monkeypatch.delenv("SIGMAFLOW_DEPLOYMENT", raising=False)
    d = dep.load(
        _cfg(
            tmp_path,
            {
                "home": {
                    "cards": [
                        {
                            "title": "T",
                            "prompt": "很长的提示词" * 20,
                            "subtitle": "自定副标题",
                        }
                    ]
                }
            },
        )
    )
    assert d.home_cards()[0]["subtitle"] == "自定副标题"


def test_home_cards_subtitle2_second_line(tmp_path, monkeypatch):
    monkeypatch.delenv("SIGMAFLOW_DEPLOYMENT", raising=False)
    d = dep.load(
        _cfg(
            tmp_path,
            {
                "home": {
                    "cards": [
                        {
                            "title": "病原体识别",
                            "prompt": "p1",
                            "subtitle": "第一行",
                            "subtitle2": "第二行",
                        },
                        {"title": "溢出风险分析", "prompt": "p2"},
                    ]
                }
            },
        )
    )
    cards = d.home_cards()
    assert cards[0]["subtitle"] == "第一行"
    assert cards[0]["subtitle2"] == "第二行"
    # 未配置第二行时给空串(前端据此只渲染一行), 第一行仍按提示词自动截取
    assert cards[1]["subtitle2"] == ""
    assert cards[1]["subtitle"] == "p2"


def test_home_tools_card_override(tmp_path, monkeypatch):
    monkeypatch.delenv("SIGMAFLOW_DEPLOYMENT", raising=False)
    # 不配置时留空 dict: 前端用内置文案, 行为与改造前一致
    plain = dep.load(_cfg(tmp_path, {}))
    assert plain.tools_card() == {}
    assert plain.public()["toolsCard"] == {}

    d = dep.load(
        _cfg(
            tmp_path,
            {
                "home": {
                    "toolsCard": {
                        "subtitle": "轻量本地计算与公共科研资源。",
                        "subtitle2": "序列统计、表格预览都在同一处。",
                        "unknownKey": "忽略",
                    }
                }
            },
        )
    )
    got = d.tools_card()
    assert got["subtitle"] == "轻量本地计算与公共科研资源。"
    assert got["subtitle2"] == "序列统计、表格预览都在同一处。"
    assert "unknownKey" not in got
    assert d.public()["toolsCard"] == got
    # 工具卡不进 home.cards
    assert d.home_cards() == []


def test_data_roots_off_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("SIGMAFLOW_DEPLOYMENT", raising=False)
    d = dep.load(None)
    assert d.data_roots() == []
    assert d.data_roots_note() == ""
    assert d.public()["files"] == {"publicHome": None, "dataRoots": []}


def test_data_roots_absolute_only_and_dedup(tmp_path, monkeypatch):
    monkeypatch.delenv("SIGMAFLOW_DEPLOYMENT", raising=False)
    d = dep.load(
        _cfg(
            tmp_path,
            {
                "files": {
                    "publicHome": "/srv/users",
                    "dataRoots": [
                        "/data/mkk/dataset/",
                        "/data/mkk/dataset",  # 归一后重复, 丢掉
                        "relative/path",  # 非绝对路径, 丢掉
                        "",
                        "/srv/ref",
                    ],
                }
            },
        )
    )
    assert d.data_roots() == ["/data/mkk/dataset", "/srv/ref"]
    note = d.data_roots_note()
    # 两个根都要出现在提示词说明里, 并明确"只读"
    assert "`/data/mkk/dataset`" in note
    assert "`/srv/ref`" in note
    assert "read-only" in note.lower()
    assert d.public()["files"]["dataRoots"] == ["/data/mkk/dataset", "/srv/ref"]


def test_home_cards_data_ids_link_to_data_sets(tmp_path, monkeypatch):
    monkeypatch.delenv("SIGMAFLOW_DEPLOYMENT", raising=False)
    a = tmp_path / "reads.fastq.gz"
    a.write_bytes(b"x")
    b = tmp_path / "sample.json"
    b.write_text("{}")
    d = dep.load(
        _cfg(
            tmp_path,
            {
                "home": {
                    "cards": [
                        {
                            "title": "病原体识别",
                            "prompt": "p",
                            "data": [
                                {
                                    "name": "reads.fastq.gz",
                                    "path": str(a),
                                    "kind": "测序数据",
                                },
                                {
                                    "name": "sample.json",
                                    "path": str(b),
                                    "kind": "元数据",
                                },
                                {"name": "缺失文件", "path": str(tmp_path / "nope")},
                            ],
                        },
                        {"title": "无数据卡", "prompt": "q"},
                    ]
                }
            },
        )
    )
    sets = d.data_sets()
    # 只收真实存在的文件, 编号与 data_sets 对齐
    assert [r["path"] for r in sets] == [str(a), str(b)]
    cards = d.home_cards(sets)
    assert cards[0]["dataIds"] == [sets[0]["id"], sets[1]["id"]]
    # 没有数据的卡片不带这个键, 前端据此不动附件
    assert "dataIds" not in cards[1]
    # public() 里两边是同一份编号
    pub = d.public()
    assert pub["homeCards"][0]["dataIds"] == [r["id"] for r in pub["dataSets"]]


def test_resolve_user_dir_keeps_distinct_account_names_apart(tmp_path):
    """合法账号名原样当目录段: alice 与 alice_、foo_bar 与 foo__bar 是不同的账号。

    _safe_segment 会把连续下划线压成一个并去掉尾部下划线, 这些账号此前被压成
    同一段目录 —— 两个用户共用一个项目目录(文件浏览/终端/项目都在同一处)。
    """
    root = tmp_path / "home"
    root.mkdir()
    d1 = dep.resolve_user_dir(str(root), "alice")
    d2 = dep.resolve_user_dir(str(root), "alice_")
    assert d1 != d2 and d2.endswith("/alice_")
    d3 = dep.resolve_user_dir(str(root), "foo_bar")
    d4 = dep.resolve_user_dir(str(root), "foo__bar")
    assert d3 != d4 and d4.endswith("/foo__bar")
    # 非账号名形态仍走安全化(分隔符/点/空白压掉), 不越出 root
    for bad in ("../etc", "a/b", "..", "", ".hidden", "a b", "a" * 200):
        got = dep.resolve_user_dir(str(root), bad)
        assert got.startswith(str(root.resolve()) + "/"), bad
        assert ".." not in got.split("/")


def test_resolve_user_dir_rejects_escaping_symlink(tmp_path):
    """<publicHome>/<user> 是指向外部目录的符号链接时拒绝放行。"""
    import pytest

    root = tmp_path / "home"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "alice").symlink_to(outside)
    with pytest.raises(ValueError):
        dep.resolve_user_dir(str(root), "alice")


def test_hardware_bar_flag(tmp_path, monkeypatch):
    """features.hardwareBar=false → 前端整条不渲染(PathoSeer 用法)."""
    monkeypatch.delenv("SIGMAFLOW_DEPLOYMENT", raising=False)
    d = dep.load(_cfg(tmp_path, {"features": {"hardwareBar": False}}))
    assert d.feature("hardwareBar", True) is False
    assert d.public()["features"]["hardwareBar"] is False


def test_login_method_switches(tmp_path, monkeypatch):
    """只保留登录的部署: 关注册 + 关密码登录, 短信/SSO 不受影响。"""
    monkeypatch.delenv("SIGMAFLOW_DEPLOYMENT", raising=False)
    d = dep.load(
        _cfg(tmp_path, {"features": {"selfRegister": False, "passwordLogin": False}})
    )
    public = d.public()["features"]
    assert public["selfRegister"] is False
    assert public["passwordLogin"] is False
    # 硬件条等其它开关不受牵连(默认值仍在)
    assert public["hardwareBar"] is True
    assert public["fileUpload"] is True
