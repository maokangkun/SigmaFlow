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
                       "prompt": "<完整系统提示词, 优先于 firstLine>"},
      "files":   {"publicHome": "/srv/pathoseer-home"},
      "sandbox": {"enabled": true,
                  "readOnly": ["/data/miniconda3", "/data/dataset/bio"]},
      "home":    {"cards": [{"title": "病原体识别", "icon": "virus",
                             "prompt": "<内置提示词, 点击卡片即填入输入框, 不自动运行>"}]}
    }

``home.cards`` 换掉首页输入框下面那排示例卡片的前几张(末位"科研工具"恒定保留):
每张卡配一段内置提示词, 副标题取自提示词开头, 点击只填入输入框 —— 不自动运行,
把"何时发送"留给用户。不配置时保持原有的三张演示卡。
``cards[].subtitle2`` 是副标题第二行 —— 卡片副标题恒占两行高度, 只写一行的那张
与其余保持等高; 两段都不配置时按提示词开头自动截取第一行。
``home.toolsCard`` 覆盖末位那张"科研工具"入口卡的 title/subtitle/subtitle2 ——
它是功能入口而不是示例, 恒定存在, 不配置时文案照旧。

``files.dataRoots`` 声明给 Agent 的只读参考数据根(绝对路径列表): 这些路径会
写进系统提示词的目录段, 说明"可以读、不要改"。适合放公共测试集/参考库 —— 它们不必
落在每个用户的个人目录里, 也不参与文件树与终端的越界判定(那条边界保持不变)。

``home.cards[].data`` / ``files.dataSets`` 把这些真实文件挂进"数据集"页面与输入框的
数据集按钮: 记录来源仍算"示例数据", 但预览打开真实文件(只读), 选中后随消息以绝对
路径交给 Agent。两处均可写, 顺序为 dataSets 在前、卡片自带的次之。

``files`` 面向对外部署: 指定后每个用户只能看到自己的个人目录
``<publicHome>/<user>`` —— 项目默认在里面建同名文件夹(目录选项不再提供),
非项目会话的工作目录也限制在该个人目录内。不配置时行为不变(仍可在 ~ 下选目录)。

``sandbox`` 是命令沙箱的**配置关口, 默认关闭**: 不写时三处执行入口(bash 工具 /
PTY 终端 / /fs/exec)都跑原生 bash, 与改造前逐字一致; 需要隔离的部署显式打开。
打开后 ``sandbox.readOnly`` 列的目录会一并放行成只读(数据集、conda 安装、模型缓存),
与 ``files.dataRoots`` 合并进启动器的 ``--ro``。环境变量 ``SIGMAFLOW_SANDBOX``
(1/0)是部署期应急开关, 优先级高于配置。详见 docs/SECURITY_SANDBOX.md。

设计取舍: 只做"收窄"不做"新增" —— 配置能关掉功能和页面、改文案与默认值,
但不会凭空造出新页面。未知字段直接忽略, 拼错的开关不会把服务弄坏。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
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

    @property
    def description(self) -> str:
        """<meta name="description"> 的文案: brand.description 优先, 其次 tagline。

        与 tagline 分开是因为两者用途不同 —— tagline 是页面内副标题(短),
        description 给搜索引擎/分享卡片(可以更长更像摘要)。只配 tagline 的
        部署行为不变, 仍然复用它。
        """
        brand = self.raw.get("brand") or {}
        return str(brand.get("description") or brand.get("tagline") or "")[:300]

    # ---- 接口前缀
    @property
    def api_base(self) -> str:
        raw = str(self.raw.get("apiBase") or DEFAULT_API_BASE).strip()
        if not raw.startswith("/"):
            raw = "/" + raw
        return raw.rstrip("/") or DEFAULT_API_BASE

    # ---- 公开路径: 部署在代理后面时的对外前缀(/pathoseer).
    # 服务端看不见这个前缀(代理已剥掉), 但会话 cookie 的 path 必须写对，
    # 否则两套系统会互相认为对方的登录状态。
    @property
    def public_path(self) -> str:
        raw = str(self.raw.get("publicPath") or "").strip()
        if not raw or not raw.startswith("/"):
            return ""
        return raw.rstrip("/")[:80]

    @property
    def cookie_path(self) -> str:
        """会话 cookie 的 path: 有 publicPath 时限定在该子路径下。"""
        base = self.public_path
        return (base + "/") if base else "/"

    # ---- 展示页落地: 部署可要求对外根路径直接就是 science 应用
    # (而不是先进一个营销首页再点进去)
    def serve_science_at_root(self) -> bool:
        return bool((self.raw.get("pages") or {}).get("serveEntryAtRoot"))

    # ---- 文件边界(对外部署): 每个用户只能在自己的个人目录里建项目/跑会话。
    # 不配置时返回 None, 一切沿用历史行为(可在 ~ 下自由选目录)。
    @property
    def public_home(self) -> Optional[str]:
        """个人目录的公共根(绝对路径); 未配置时 None。"""
        raw = str((self.raw.get("files") or {}).get("publicHome") or "").strip()
        if not raw or not os.path.isabs(raw):
            return None
        return raw.rstrip("/") or None

    # ---- 只读参考数据根(给 Agent 读, 不参与越界判定)
    def data_roots(self) -> List[str]:
        """公共只读数据根(绝对路径列表); 未配置时空列表。

        只收绝对路径, 去重保序, 尾斜杠归一; 不存在的路径也保留 —— 提示词里
        说明"可能不存在"比静默丢掉更好排查。
        """
        raw = (self.raw.get("files") or {}).get("dataRoots")
        if not isinstance(raw, list):
            return []
        out: List[str] = []
        for item in raw[:16]:
            path = str(item or "").strip()
            if not path or not os.path.isabs(path):
                continue
            path = path.rstrip("/") or "/"
            if path not in out:
                out.append(path)
        return out

    def data_roots_note(self) -> str:
        """写进系统提示词目录段的一句话; 未配置时空串。"""
        roots = self.data_roots()
        if not roots:
            return ""
        listed = "、".join("`%s`" % p for p in roots)
        # 中文提示词里嵌英文句更容易被模型当成"环境事实"而不是"用户要求"
        return (
            "\n\n# Reference data (read-only)\n"
            "Read-only reference datasets are available at %s. "
            "Read them when a task needs that data (they are outside the working "
            "directory on purpose); never create, modify or delete anything there. "
            "Copy anything you need to produce into the working directory instead."
        ) % listed

    # ---- 公共只读数据记录(数据集页面 / 输入框数据集按钮)
    _DATA_KINDS = ("测序数据", "参考序列", "任务口径", "元数据", "其他")

    def _data_record(self, item, idx):
        """收窄一条数据记录; 路径必须是绝对路径且该文件存在。"""
        if not isinstance(item, dict):
            return None
        path = str(item.get("path") or "").strip()
        if not path or not os.path.isabs(path) or not os.path.isfile(path):
            return None
        name = str(item.get("name") or "").strip() or os.path.basename(path)
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        ext = name.rsplit(".", 1)[-1].upper() if "." in name else "FILE"
        kind = str(item.get("kind") or "").strip() or "其他"
        if kind not in self._DATA_KINDS:
            kind = "其他"
        return {
            "id": "ds-deploy-%d" % idx,
            "name": name[:120],
            "path": path,
            "format": (str(item.get("format") or "").strip() or ext)[:12],
            "size": size,
            "kind": kind,
            "description": str(item.get("description") or "").strip()[:160],
        }

    def data_sets(self):
        """数据记录: files.dataSets 在前, home.cards[].data 次之(去重保序)。

        只收真实存在的绝对路径 —— 配置写错时的表现是"这条记录不出现", 而不是
        页面里多一条点开就报错的空记录。
        """
        raw = []
        listed = (self.raw.get("files") or {}).get("dataSets")
        if isinstance(listed, list):
            raw.extend(listed[:32])
        for card in (self.raw.get("home") or {}).get("cards") or []:
            if isinstance(card, dict) and isinstance(card.get("data"), list):
                raw.extend(card["data"][:16])
        out = []
        seen = set()
        for item in raw:
            rec = self._data_record(item, len(out))
            if not rec or rec["path"] in seen:
                continue
            seen.add(rec["path"])
            out.append(rec)
        return out

    # ---- 首页示例卡片
    _HOME_ICONS = (
        "virus",
        "network",
        "shield",
        "spark",
        "bolt",
        "layers",
        "globe",
        "dna",
        "flask",
        "cells",
        "chart",
        "search",
        "book",
        "database",
        "grid",
    )

    def tools_card(self) -> Dict[str, str]:
        """末位"科研工具"入口卡的文案覆盖(空 dict 即用内置文案)。

        这张卡恒定存在、不属于"示例", 所以不放进 home.cards; 单独给出
        title/subtitle/subtitle2 三个可覆盖字段, 收窄规则与示例卡一致。
        """
        raw = (self.raw.get("home") or {}).get("toolsCard")
        if not isinstance(raw, dict):
            return {}
        out: Dict[str, str] = {}
        for key, limit in (("title", 24), ("subtitle", 80), ("subtitle2", 80)):
            val = str(raw.get(key) or "").strip()
            if val:
                out[key] = val[:limit]
        return out

    def home_cards(self, data_sets=None) -> List[Dict[str, Any]]:
        """首页示例卡片: [{title, icon, prompt, subtitle, subtitle2, dataIds}]。

        每张卡带一段内置提示词, 点击填进输入框但不发送 —— 是否运行由用户决定。
        配置里的字段逐个收窄(长度、图标白名单), 拼错不会把首页弄坏。

        ``dataIds`` 指向 data_sets() 里的记录: 点卡片时把这些数据挂成输入框下方的
        附件芯片, 提示词里就不用再写文件路径。data_sets 参数由 public() 传进来,
        保证两边的编号出自同一次构建。
        """
        raw = (self.raw.get("home") or {}).get("cards")
        if not isinstance(raw, list):
            return []
        sets = data_sets if data_sets is not None else self.data_sets()
        by_path = {r["path"]: r["id"] for r in sets}
        cards: List[Dict[str, Any]] = []
        for item in raw[:8]:
            if not isinstance(item, dict):
                continue
            prompt = str(item.get("prompt") or "").strip()
            title = str(item.get("title") or "").strip()
            if not prompt or not title:
                continue
            icon = str(item.get("icon") or "spark").strip()
            if icon not in self._HOME_ICONS:
                icon = "spark"
            subtitle = str(item.get("subtitle") or "").strip() or _clip_text(prompt, 56)
            subtitle2 = str(item.get("subtitle2") or "").strip()
            data_ids = []
            for item_data in item.get("data") or []:
                if isinstance(item_data, dict):
                    p = str(item_data.get("path") or "").strip()
                    if p in by_path and by_path[p] not in data_ids:
                        data_ids.append(by_path[p])
            entry: Dict[str, Any] = {
                "title": title[:24],
                "icon": icon,
                "prompt": prompt[:4000],
                "subtitle": subtitle[:80],
                "subtitle2": subtitle2[:80],
            }
            if data_ids:
                entry["dataIds"] = data_ids
            cards.append(entry)
        return cards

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
        # 部署级默认模型(模型名字符串, 如 "intern/deepseek-v4.1-flash-1017-mineru"):
        # 只在用户没有自己选过默认模型时生效 —— 已有 isDefault 的库不受影响。
        model = str(src.get("model") or "").strip()
        if model:
            out["model"] = model[:200]
        return out

    # ---- 模型白名单(线上收敛可选项)
    def model_allow(self) -> Optional[set]:
        """``models.allow``: 模型名白名单(如 ["pjlab/glm-5.3", ...])。

        配置后: magpie 自动导入只导入名单内的模型, ``/api/models`` 下发的列表
        也只含名单内的(用户库里的存量记录不删, 移除配置即恢复)。未配置时
        返回 None 表示"不过滤"。名单为空数组同样视为不过滤(写错不至于清空
        整个模型列表)。
        """
        raw = (self.raw.get("models") or {}).get("allow")
        if not isinstance(raw, list):
            return None
        allow = {str(x).strip() for x in raw if isinstance(x, str) and str(x).strip()}
        return allow or None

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

    # ---- 命令沙箱(默认关闭的配置关口)
    def sandbox_enabled(self) -> bool:
        """命令沙箱开关(``sandbox.enabled``), **默认关闭**。

        关闭时三处执行入口(bash 工具 / PTY 终端 / /fs/exec)都直接跑原生 bash,
        行为与该改造前完全一致; 打开需要宿主上装好启动器(sf-sandbox)与建号脚本
        (sf-account), 见 docs/SECURITY_SANDBOX.md。

        环境变量 ``SIGMAFLOW_SANDBOX`` 可覆盖(部署期临时开关与测试), 优先级更高
        —— 判定点在 ``science_sandbox.enabled()``。
        """
        raw = self.raw.get("sandbox") or {}
        value = raw.get("enabled") if isinstance(raw, dict) else None
        return value if isinstance(value, bool) else False

    def sandbox_roots(self) -> List[str]:
        """沙箱里放行成**只读**的额外目录(``sandbox.readOnly``)。

        与 ``files.dataRoots`` 合在一起进启动器的 ``--ro``(两者都不进"不可见"区);
        只收绝对路径, 去重保序。
        """
        raw = self.raw.get("sandbox") or {}
        items = raw.get("readOnly") if isinstance(raw, dict) else None
        out: List[str] = []
        for item in items or []:
            text = str(item or "").strip()
            if text and os.path.isabs(text) and text not in out:
                out.append(text.rstrip("/") or "/")
        return out

    # ---- 自助注册
    def self_register(self) -> bool:
        """是否允许匿名自助注册(默认**开启**)。

        历史: 渗透测试(C3)期间这个开关默认关闭 —— 当时它确实是提权链入口
        (开放注册 → 普通账号 → 管理端 cookie 旁路 → 管理员)。管理端旁路后来
        单独收口了(建管理员/签 API key 均需管理员, 普通会话一律 403), 注册放开
        后新人只是普通用户, 所以默认改回开启。

        要关掉注册、只留登录的部署写 ``features.selfRegister: false``; 环境变量
        ``SIGMAFLOW_SELF_REGISTER`` 可覆盖(0/1), 便于临时开关与测试。
        """
        env = str(os.environ.get("SIGMAFLOW_SELF_REGISTER") or "").strip().lower()
        if env in ("1", "true", "yes", "on"):
            return True
        if env in ("0", "false", "no", "off"):
            return False
        return self.feature("selfRegister", True)

    # ---- 会话 cookie 的 Secure 标志(L1)
    def secure_cookies(self) -> bool:
        """是否给会话 cookie 加 Secure(部署只经 HTTPS 访问时打开)。

        默认关闭: 明文入口(http://host:4110 直连)也常见, 带 Secure 的 cookie 在
        http 页面里不会被发回, 等于登不进去。对外只挂 HTTPS 的部署写
        ``session.secureCookies: true``; 环境变量 ``SIGMAFLOW_HTTPS=1`` 同效。
        """
        raw = self.raw.get("session")
        return bool(isinstance(raw, dict) and raw.get("secureCookies") is True)

    # ---- 回环(本机服务)的出站策略
    def loopback_any_port(self) -> bool:
        """是否允许连本机**任意端口**(``files.loopbackAnyPort``), 默认 false。

        默认只放开部署里真实存在的本机服务端口(science_admin._LOOPBACK_PORTS:
        80/443 反代、3425 magpie 网关、4110 自托管 MCP)。其余端口——尤其是
        22(SSH)、6379(Redis)、11211(Memcached)——本该由配置显式放行。

        为什么要按端口: 原来回环一律放行, 于是 ``http://127.0.0.1:22`` 能探到
        SSH banner; 而 requests 会把 ``%31%32%37.0.0.1`` 之类规范化成 127.0.0.1,
        编码绕过在"回环全放行"面前根本不需要。

        确实需要"本机任意端口"(例如模型服务跑在自定义端口)时, 更精确的做法是
        用 ``files.egressAllow: ["127.0.0.1:8000"]`` 只开那一个; 整个放开才用
        这个开关。
        """
        raw = (self.raw.get("files") or {}).get("loopbackAnyPort")
        return raw is True

    def loopsback_extra_ports(self) -> List[int]:
        """``files.loopbackPorts``: 额外放行的本机端口(逗号分隔或列表)。"""
        raw = (self.raw.get("files") or {}).get("loopbackPorts")
        if isinstance(raw, str):
            items = raw.split(",")
        elif isinstance(raw, list):
            items = raw
        else:
            return []
        out: List[int] = []
        for item in items:
            text = str(item or "").strip()
            if text.isdigit() and 0 < int(text) < 65536:
                out.append(int(text))
        return out

    # ---- 服务端主动出站的地址白名单(H4)
    def egress_allow(self) -> List[str]:
        """额外放行的出站目标(主机名或 CIDR); 默认只允许公网。

        地址形如 ``10.20.30.40`` / ``10.20.0.0/16``(按解析后的目标 IP 比对)或
        ``llm.corp.example``(按主机名比对, 域名解析后仍做 IP 校验以挡 DNS rebinding)。
        本机回环不需要在这里列: 内置 MCP 入口、magpie 网关本来就允许。
        """
        raw = (self.raw.get("files") or {}).get("egressAllow")
        if not isinstance(raw, list):
            return []
        out: List[str] = []
        for item in raw[:64]:
            text = str(item or "").strip()
            if text and text not in out:
                out.append(text[:80])
        return out

    # ---- 系统提示词
    def system_prompt(self) -> str:
        return str((self.raw.get("systemPrompt") or {}).get("prompt") or "")

    def system_first_line(self) -> str:
        return str((self.raw.get("systemPrompt") or {}).get("firstLine") or "").strip()

    # ---- 给前端的公开视图(不含提示词正文)
    def public(self) -> Dict[str, Any]:
        # 数据记录与卡片引用要出自同一次构建, 否则 dataIds 可能指向不存在的编号
        sets = self.data_sets()
        return {
            "title": self.title,
            "short": self.short_title,
            "tagline": self.tagline,
            "description": self.description,
            "apiBase": self.api_base,
            "publicPath": self.public_path,
            "serveEntryAtRoot": self.serve_science_at_root(),
            "defaults": self.defaults(),
            "hiddenNav": self.hidden_nav(),
            "features": {
                "terminal": self.feature("terminal", True),
                "fileUpload": self.feature("fileUpload", True),
                "admin": self.admin_enabled(),
                # 自助注册开关要下发给登录页: 关着的时候连注册页签都不显示
                "selfRegister": self.self_register(),
                # 账号密码登录: 短信验证码成为主登录方式后, 这条降为次要手段,
                # 部署可随时用 features.passwordLogin: false 关掉(只剩验证码/SSO)
                "passwordLogin": self.feature("passwordLogin", True),
                # 输入框下方的硬件信息条(CPU/内存/磁盘/GPU/网速)。默认开;
                # 不需要给使用者看主机资源的部署(如 PathoSeer)写
                # ``features.hardwareBar: false`` 即可整条不渲染 —— 后端 /system
                # 仍然可用, 只是前端不再拉取。
                "hardwareBar": self.feature("hardwareBar", True),
                # 工作机器选择器(输入框上方, 项目按钮左边)。默认开;
                # 只在本机跑的部署(如 PathoSeer)写 features.machineSelector: false,
                # 后端 /api/machines 与前端按钮一起关闭。
                "machineSelector": self.feature("machineSelector", True),
            },
            "configured": bool(self.path),
            "path": self.path,
            "error": self.error,
            # 对外部署的文件边界: 前端据此隐藏"项目目录"选择、只显示个人目录内的默认路径
            "files": {
                "publicHome": self.public_home,
                "dataRoots": self.data_roots(),
            },
            # 首页示例卡片: 前端据此替换输入框下方的演示卡(末位"科研工具"恒定保留)
            "homeCards": self.home_cards(sets),
            "toolsCard": self.tools_card(),
            "dataSets": sets,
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


def _clip_text(text: str, limit: int) -> str:
    """压掉换行与多余空白后截断 —— 副标题只留一行长度。"""
    flat = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(flat) <= limit:
        return flat
    return flat[: max(1, limit - 1)].rstrip() + "…"


def _safe_segment(name: str, limit: int = 64, keep_dots: bool = False) -> str:
    """把任意用户输入变成单段安全目录名: 去分隔符/控制字符, 不以点开头。"""
    text = str(name or "").strip()
    # 分隔符与空白一并压成下划线(中文等非 ASCII 字符保留); 首尾的点/下划线去掉,
    # 既避免 "../" 形态, 也避免生成 ".hidden" 这类隐藏目录。
    clean = "".join("_" if ch in "/\\" else ch for ch in text if ch.isprintable())
    clean = re.sub(r"[\s_]+", "_", clean)
    clean = clean.strip("._")
    return clean[:limit]


_USER_DIR_SAFE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


def _user_dir_segment(user: str) -> str:
    """把登录用户名映射到单段、无碰撞的个人目录名。

    注册/SSO/微信用户名均匹配 ``[A-Za-z0-9][A-Za-z0-9_-]{0,63}``, 原样保留
    即可保证无分隔符/无点开头且不同用户名绝不碰撞(此前复用 _safe_segment 会
    压下划线并剥尾下划线, 导致 ``alice_`` 与 ``alice``、``a__b`` 与 ``a_b``
    落进同一个个人目录)。非该字符集的异常值落到 ``_u_<sha256前12位>``:
    以下划线开头, 不可能与合法注册名冲突, 也不含路径分隔符或 ``..``。
    """
    raw = str(user or "")
    if _USER_DIR_SAFE.fullmatch(raw):
        return raw
    digest = hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:12]
    return f"_u_{digest}"


def resolve_user_dir(public_home: str, user: str, *, create: bool = True) -> str:
    """<publicHome>/<user> 的真实路径(create=True 时按需创建)。

    只做一级: 用户名按单段白名单映射, 防止越界或不同用户名碰撞到同一目录。
    """
    seg = _user_dir_segment(user)
    root = os.path.realpath(public_home)
    candidate = os.path.join(root, seg)
    path = os.path.realpath(candidate)
    if path == root or not path.startswith(root + os.sep):
        # <publicHome>/<seg> 若是越出 root 的符号链接, 不能直接返回它(会落到外部目录)
        raise ValueError("User directory escapes publicHome")
    if create:
        try:
            os.makedirs(path, exist_ok=True)
        except OSError:
            pass
    return path


def safe_project_name(name: str) -> str:
    """项目名 -> 同名文件夹名。"""
    return _safe_segment(name, 60, keep_dots=True) or "project"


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


# ---------------------------------------------------------------- 提示词渲染

_FILE_CACHE: Dict[str, tuple] = {}  # path -> (mtime, text)
_PLACEHOLDER = re.compile(r"\{\{\s*file:([^}]+?)\s*\}\}")
_MAX_FRAGMENT_BYTES = 512 * 1024


def _read_text(path: str) -> str:
    """读一个提示词片段文件, 按 mtime 缓存.

    缓存 key 带 mtime, 所以文件被改写后下一次读取自动取新内容 —— 这就是
    "文档更新后提示词跟着更新" 的实现方式, 不需要重启服务.
    """
    try:
        st = os.stat(path)
    except OSError as err:
        return "[提示词片段未能读取: %s (%s)]" % (path, err.strerror or err)
    hit = _FILE_CACHE.get(path)
    if hit and hit[0] == st.st_mtime:
        return hit[1]
    if st.st_size > _MAX_FRAGMENT_BYTES:
        return "[提示词片段过大, 已跳过: %s]" % path
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as err:
        return "[提示词片段未能读取: %s (%s)]" % (path, err.strerror or err)
    _FILE_CACHE[path] = (st.st_mtime, text)
    return text


def expand_placeholders(text: str) -> str:
    """展开 {{file:/abs/path}}: 把文件内容原样嵌入.

    只接受绝对路径; 读不到时留一句明确的占位说明, 而不是静默丢弃 ——
    提示词缺段很难被发现。
    """
    if not text or "{{" not in text:
        return text

    def repl(match):
        path = match.group(1).strip()
        if not os.path.isabs(path):
            return "[提示词片段需要绝对路径: %s]" % path
        return _read_text(path).rstrip("\n")

    return _PLACEHOLDER.sub(repl, text)


def append_blocks(dep: "Deployment" = None) -> List[str]:
    """systemPrompt.append / appendFiles 里的末尾追加段."""
    src = (dep or current()).raw.get("systemPrompt") or {}
    blocks: List[str] = []
    for item in src.get("append") or []:
        if isinstance(item, str) and item.strip():
            blocks.append(expand_placeholders(item).strip("\n"))
    for path in src.get("appendFiles") or []:
        if isinstance(path, str) and path.strip():
            p = path.strip()
            if not os.path.isabs(p):
                blocks.append("[提示词文件需要绝对路径: %s]" % p)
            else:
                blocks.append(_read_text(p).strip("\n"))
    return [b for b in blocks if b]


def augment_system_prompt(system: str) -> str:
    """把部署配置的末尾追加段拼到系统提示词末尾."""
    blocks = append_blocks()
    if not blocks:
        return system
    return system.rstrip() + "\n\n" + "\n\n".join(blocks) + "\n"
