"""系统提示词不得重复: 部署的末尾追加段(安全边界 / 环境说明)只能出现一次。

历史: `_default_system_prompts` 与 `_effective_system_prompts` **都**调了
`augment_system_prompt`, 于是每一段都拼了两遍(实测线上 系统安全边界 /
科研环境和工具说明 各 3 次, 系统提示词白涨约 10K 字符)。

用例只替换 `append_blocks`(追加段的来源), 不碰部署单例与其它全局 —— 组合逻辑
是这两个函数之间的事, 隔离地测它才不会把无关状态改成下一次用例的输入。
"""

from sigmaflow.server import science_admin
from sigmaflow.server import science_deployment as dep

_BLOCKS = [
    "## 系统安全边界\n只有一份安全边界。",
    "【科研环境和工具说明】\n只有一份环境说明。",
]


def _default_from(monkeypatch, base: str) -> str:
    """`_default_system_prompts` 的产物 = 底座 + 追加段(它自己拼过一次)。"""
    monkeypatch.setattr(dep, "append_blocks", lambda dep_=None: list(_BLOCKS))
    composed = dep.augment_system_prompt(base)
    monkeypatch.setattr(
        science_admin, "_default_system_prompts", lambda: (composed, "SUB")
    )
    return composed


def test_appended_blocks_appear_exactly_once(monkeypatch):
    _default_from(monkeypatch, "内置底座提示词")
    monkeypatch.setattr(science_admin, "_load_system_prompt_config", lambda: {})

    system, _sub = science_admin._effective_system_prompts()
    assert system.count("系统安全边界") == 1
    assert system.count("科研环境和工具说明") == 1
    assert system.count("只有一份安全边界") == 1
    assert system.count("只有一份环境说明") == 1


def test_settings_override_keeps_blocks_once(monkeypatch):
    """设置页覆盖提示词后, 追加段仍然生效 —— 且仍然只有一份。"""
    _default_from(monkeypatch, "内置底座提示词")
    monkeypatch.setattr(
        science_admin,
        "_load_system_prompt_config",
        lambda: {"enabled": True, "prompt": "自定义底座提示词"},
    )
    monkeypatch.setattr(
        science_admin,
        "_agent_tools_module",
        lambda: type(
            "T",
            (),
            {
                "skill_loader": type(
                    "L", (), {"get_descriptions": staticmethod(lambda: "SKILLS")}
                )()
            },
        ),
    )
    system, _sub = science_admin._effective_system_prompts()
    assert system.startswith("自定义底座提示词")
    assert "SKILLS" in system
    assert system.count("系统安全边界") == 1
    assert system.count("科研环境和工具说明") == 1
