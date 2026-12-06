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
    assert public["features"] == {"terminal": True, "fileUpload": True, "admin": True}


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
    assert d.public()["files"] == {"publicHome": None}


def test_public_home_requires_absolute_path(tmp_path, monkeypatch):
    monkeypatch.delenv("SIGMAFLOW_DEPLOYMENT", raising=False)
    d = dep.load(_cfg(tmp_path, {"files": {"publicHome": "relative/dir"}}))
    assert d.public_home is None
    d2 = dep.load(_cfg(tmp_path, {"files": {"publicHome": "/srv/users/"}}))
    assert d2.public_home == "/srv/users"
    assert d2.public()["files"] == {"publicHome": "/srv/users"}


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
