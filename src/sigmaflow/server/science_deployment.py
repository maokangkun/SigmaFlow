"""部署配置: 一份 JSON 指定品牌、开放的功能/页面、默认值与默认系统提示词.

通过 ``sigmaflow serve --config <path>`` 或环境变量 ``SIGMAFLOW_DEPLOYMENT`` 指定;
不指定时一切保持原有默认(即"SigmaFlow Science"), 与历史行为逐字节一致。

字段(全部可选):

    {
      "brand":   {"title": "PathoSeer Agent", "short": "PathoSeer", "tagline": "..."},
      "apiBase": "/pathoseer/api",
      "defaults": {"theme": "duanyan", "reducedMotion": false, "projectId": null},
      "pages":   {"hiddenNav": ["cell","patient","plague","fly"],
                  "enabledRoutes": ["home","chat",...], "admin": false},
      "features": {"terminal": false, "fileUpload": true},
      "systemPrompt": {"firstLine": "You are a pathogen expert.",
                       "prompt": "<完整系统提示词, 优先于 firstLine>"}
    }

设计取舍: 只做"收窄"不做"新增" —— 配置能关掉功能和页面、改文案与默认值,
但不会凭空造出新页面。未知字段直接忽略, 拼错的开关不会把服务弄坏。
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

DEFAULT_TITLE = "SigmaFlow Science"
DEFAULT_API_BASE = "/sigmaflow/api"

_KNOWN_THEMES = ("neumorph", "flat", "dark", "paper", "duanyan")


class Deployment:
    """进程级部署配置(只读)."""

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = path or ""
        self.raw: Dict[str, Any] = {}
        self.error = ""
        if self.path:
            try:
                with open(self.path, encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict):
                    self.raw = data
                else:
                    self.error = "配置文件顶层必须是对象"
            except FileNotFoundError:
                self.error = f"配置文件不存在: {self.path}"
            except Exception as err:  # noqa: BLE001
                self.error = f"配置文件解析失败: {err}"

    # ---- 品牌
    @property
    def title(self) -> str:
        return str((self.raw.get("brand") or {}).get("title") or DEFAULT_TITLE)[:80]

    @property
    def short_title(self) -> str:
        brand = self.raw.get("brand") or {}
        return str(brand.get("short") or self.title)[:40]

    @property
    def tagline(self) -> str:
        return str((self.raw.get("brand") or {}).get("tagline") or "")[:200]

    # ---- 接口前缀
    @property
    def api_base(self) -> str:
        raw = str(self.raw.get("apiBase") or DEFAULT_API_BASE).strip()
        if not raw.startswith("/"):
            raw = "/" + raw
        return raw.rstrip("/") or DEFAULT_API_BASE

    # ---- 默认值
    def defaults(self) -> Dict[str, Any]:
        src = self.raw.get("defaults") or {}
        out: Dict[str, Any] = {}
        theme = str(src.get("theme") or "").strip()
        if theme in _KNOWN_THEMES:
            out["theme"] = theme
        if isinstance(src.get("reducedMotion"), bool):
            out["reducedMotion"] = src["reducedMotion"]
        if "projectId" in src:
            out["projectId"] = src.get("projectId") or None
        return out

    # ---- 页面与导航
    def hidden_nav(self) -> List[str]:
        pages = self.raw.get("pages") or {}
        items = pages.get("hiddenNav") or []
        return [str(x) for x in items if isinstance(x, str)]

    def admin_enabled(self) -> bool:
        pages = self.raw.get("pages") or {}
        return pages.get("admin") is not False

    # ---- 功能开关
    def feature(self, name: str, default: bool = True) -> bool:
        feats = self.raw.get("features") or {}
        value = feats.get(name)
        return default if not isinstance(value, bool) else value

    # ---- 系统提示词
    def system_prompt(self) -> str:
        return str((self.raw.get("systemPrompt") or {}).get("prompt") or "")

    def system_first_line(self) -> str:
        return str((self.raw.get("systemPrompt") or {}).get("firstLine") or "").strip()

    # ---- 给前端的公开视图(不含提示词正文)
    def public(self) -> Dict[str, Any]:
        return {
            "title": self.title,
            "short": self.short_title,
            "tagline": self.tagline,
            "apiBase": self.api_base,
            "defaults": self.defaults(),
            "hiddenNav": self.hidden_nav(),
            "features": {
                "terminal": self.feature("terminal", True),
                "fileUpload": self.feature("fileUpload", True),
                "admin": self.admin_enabled(),
            },
            "configured": bool(self.path),
            "path": self.path,
            "error": self.error,
        }


_DEPLOY: Optional[Deployment] = None


def load(path: Optional[str] = None) -> Deployment:
    """(重新)装载部署配置; 无路径时读 SIGMAFLOW_DEPLOYMENT。"""
    global _DEPLOY
    chosen = path or os.environ.get("SIGMAFLOW_DEPLOYMENT") or ""
    _DEPLOY = Deployment(chosen or None)
    return _DEPLOY


def current() -> Deployment:
    global _DEPLOY
    if _DEPLOY is None:
        _DEPLOY = load()
    return _DEPLOY


def apply_first_line(text: str, first_line: str) -> str:
    """把一段提示词的第一行换掉, 其余原样保留."""
    if not first_line:
        return text
    lines = text.split("\n")
    if not lines:
        return first_line
    return "\n".join([first_line] + lines[1:])


def render_js() -> str:
    """给前端早期同步加载的最小脚本(避免主题/标题闪一下默认值)."""
    payload = json.dumps(current().public(), ensure_ascii=False)
    return "window.__DEPLOY = %s;\n" % payload
