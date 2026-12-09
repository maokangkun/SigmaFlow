"""服务端 mod 子系统(P1): ModHost 单例装配、envs 服务、/api/mods 管理路由。

绞杀者路线(设计 §12): 本模块不改动既有行为, 只把"接线"从 science.py 的
硬编码迁到注册表 — patenv/pathenv 的装配代码从 science.py 移入
``sigmaflow/mods/{patient-env,pathogen-env}``, science 侧改为遍历 envs 注册表。

工具兼容桥(LegacyToolBridge): P1 阶段 conf.TOOLS/CHILD_TOOLS/TOOL_HANDLERS
仍是权威数据源, mod 注册的新工具同时写入注册表与遗留结构, 现有 Agent
零改动即可使用; P2 注册表翻转后本桥转为只写注册表。
"""

from __future__ import annotations

import logging
import os
import threading
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from ..kernel import (
    ModHost,
    ModRegistry,
    ModStore,
    PatchEntry,
    ServiceRegistry,
    ToolSpec,
    UserModState,
)

log = logging.getLogger("uvicorn.error.sfmods")


# ---------------------------------------------------------------- envs 服务
@dataclass
class EnvSpec:
    """一个虚拟环境(env mod)的注册描述 — 与 _register_env_routes 的参数一一对应。"""

    hub: Any
    prefix: str
    page_title: str
    project_id: str
    project_name: str
    project_description: str
    project_tags: List[str]
    project_icon: str
    prompt_fn: Callable[[], str]
    groups: Optional[Dict[str, List[str]]] = None
    owner: str = ""


class EnvRegistry:
    """env mod 注册表: science 启动时遍历它装配路由与侧栏项目。"""

    def __init__(self) -> None:
        self._specs: Dict[str, EnvSpec] = {}
        self._lock = threading.RLock()

    def register(self, spec: EnvSpec, *, replace: bool = False) -> None:
        with self._lock:
            existing = self._specs.get(spec.prefix)
            if existing is not None and not replace:
                raise ValueError(
                    f"env prefix {spec.prefix!r} already registered by "
                    f"{existing.owner or 'core'!r}"
                )
            self._specs[spec.prefix] = spec

    def unregister_owner(self, owner: str) -> List[str]:
        with self._lock:
            gone = [p for p, s in self._specs.items() if s.owner == owner]
            for p in gone:
                self._specs.pop(p, None)
            return gone

    # kernel 卸载约定(与工具桥同款)
    dispose_owner = unregister_owner

    def all(self) -> List[EnvSpec]:
        with self._lock:
            return list(self._specs.values())

    def get(self, prefix: str) -> Optional[EnvSpec]:
        return self._specs.get(prefix)


# ---------------------------------------------------------- 工具兼容桥
class LegacyToolBridge:
    """mod 工具注册 → 遗留结构 + kernel 注册表双写(P1 过渡, 设计 §12)。

    延迟导入 sigmaflow.agent: mods 模块在服务进程早期装配, agent 包按需
    实例化, 不应在 import 期被拖起。
    """

    # 类级属主表: conf.TOOL_HANDLERS 是进程级结构, 多个桥实例(测试/多子系统)
    # 必须共享归属信息, 否则同 owner 重注册会被误判为冲突
    _OWNED: Dict[str, List[str]] = {}
    _OWNED_LOCK = threading.RLock()

    def __init__(self) -> None:
        self._registry = None  # kernel ToolRegistry(有则双写)
        self._lock = threading.RLock()

    def bind_registry(self, registry) -> None:
        self._registry = registry

    def register(
        self,
        *,
        name: str,
        description: str,
        input_schema: Dict[str, Any],
        handler: Callable[..., Any],
        audience: str = "main",  # main | subagent | both
        owner: str = "core",
        overrides: Optional[List[str]] = None,
    ) -> None:
        with self._lock:
            from sigmaflow.agent import conf as agent_conf
            from sigmaflow.agent import tools as agent_tools

            entry = {
                "name": name,
                "description": description,
                "input_schema": input_schema,
            }
            aud = {"main", "subagent"} if audience == "both" else {audience}
            if "main" in aud and not any(
                t.get("name") == name for t in agent_conf.TOOLS
            ):
                agent_conf.TOOLS.append(entry)
            if "subagent" in aud and not any(
                t.get("name") == name for t in agent_conf.CHILD_TOOLS
            ):
                agent_conf.CHILD_TOOLS.append(entry)
            with LegacyToolBridge._OWNED_LOCK:
                same_owner_reregister = name in LegacyToolBridge._OWNED.get(owner, [])
            if (
                name in agent_tools.TOOL_HANDLERS
                and not same_owner_reregister
                and (not overrides or name not in overrides)
            ):
                raise ValueError(
                    f"tool {name!r} already exists; declare overrides to replace"
                )
            agent_tools.TOOL_HANDLERS[name] = handler
            with LegacyToolBridge._OWNED_LOCK:
                owned = LegacyToolBridge._OWNED.setdefault(owner, [])
                if name not in owned:
                    owned.append(name)
            if self._registry is not None:
                self._registry.register(
                    ToolSpec(
                        name=name,
                        description=description,
                        input_schema=input_schema,
                        handler=handler,
                        owner=owner,
                        audience=frozenset(aud),
                    ),
                    overrides=overrides,
                )
            _invalidate_tool_caches()

    def unregister_owner(self, owner: str) -> None:
        with self._lock:
            with LegacyToolBridge._OWNED_LOCK:
                names = list(LegacyToolBridge._OWNED.pop(owner, []))
            if self._registry is not None:
                names.extend(self._registry.unregister_owner(owner))
            if not names:
                return
            from sigmaflow.agent import conf as agent_conf
            from sigmaflow.agent import tools as agent_tools

            gone = set(names)
            agent_conf.TOOLS = [
                t for t in agent_conf.TOOLS if t.get("name") not in gone
            ]
            agent_conf.CHILD_TOOLS = [
                t for t in agent_conf.CHILD_TOOLS if t.get("name") not in gone
            ]
            for name in gone:
                agent_tools.TOOL_HANDLERS.pop(name, None)
            _invalidate_tool_caches()

    def owned_tools(self) -> Dict[str, List[str]]:
        """owner mod -> 其注册的工具名列表(用户隔离的过滤依据)。"""
        with LegacyToolBridge._OWNED_LOCK:
            return {k: list(v) for k, v in LegacyToolBridge._OWNED.items()}

    # kernel 卸载约定: ModHost.unload 对每个服务调 dispose_owner(mod_id)
    dispose_owner = unregister_owner


def _invalidate_tool_caches() -> None:
    """工具集变化后让 /context-info 等缓存重新测量(与 /api/tools 行为一致)。"""
    try:
        from sigmaflow.server import science as _science

        _science._AGENT_CONTEXT_SIZES.clear()
    except Exception:  # noqa: BLE001 — 缓存清理尽力而为
        pass


# ---------------------------------------------------------- 流水线贡献服务
class NodeContribService:
    """``ctx.services.nodes`` — mod 贡献流水线节点类型(P4, 设计 §6.6)。

    节点基类(sigmaflow.nodes.base.Base)经 ``__init_subclass__`` 自动注册,
    因此"贡献"= 导入定义了 Node 子类的模块; 卸载=把该模块引入的类从
    ``Base.registered_nodes`` 摘除并移出 sys.modules。
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._owned: Dict[str, List[Any]] = {}  # mod_id → [node 类]

    def register_module(self, path: Path, owner: str) -> List[str]:
        """导入一个节点模块; 返回由此新增注册的节点类名列表。"""
        import importlib.util

        with self._lock:
            from sigmaflow.nodes.base import Base

            before = set(id(c) for c in Base.registered_nodes)
            name = f"sfmod_nodes_{owner.replace('-', '_')}_{len(self._owned) + 1}"
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            import sys as _sys

            _sys.modules[name] = module
            try:
                spec.loader.exec_module(module)
            except Exception:
                _sys.modules.pop(name, None)
                raise
            added = [c for c in Base.registered_nodes if id(c) not in before]
            self._owned.setdefault(owner, []).extend(added)
            return [c.__name__ for c in added]

    def dispose_owner(self, owner: str) -> List[str]:
        with self._lock:
            gone = self._owned.pop(owner, [])
            if gone:
                from sigmaflow.nodes.base import Base

                Base.registered_nodes[:] = [
                    c
                    for c in Base.registered_nodes
                    if id(c) not in {id(g) for g in gone}
                ]
            return [c.__name__ for c in gone]

    def describe(self) -> List[dict]:
        return [
            {"owner": owner, "nodes": [c.__name__ for c in classes]}
            for owner, classes in self._owned.items()
        ]


# ------------------------------------------------------------ 子系统单例
class ModSubsystem:
    _instance: Optional["ModSubsystem"] = None
    _instance_lock = threading.Lock()

    @classmethod
    def instance(cls) -> "ModSubsystem":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    @classmethod
    def reset_singleton(cls) -> None:
        """卸载全部已加载 mod 并重建单例(测试隔离用; 生产代码勿调)。"""
        with cls._instance_lock:
            inst = cls._instance
            if inst is not None:
                for mod_id in list(inst.host.contexts):
                    inst.host.unload(mod_id)
            if inst is not None:
                inst._user_states.clear()
                inst._user_loaded.clear()
            cls._instance = None

    def __init__(self) -> None:
        from ..agent.loop import LoopService, loop_hooks

        # agent 事件总线从构造起就是进程共享实例: mod 注册的 agent.* 钩子
        # 直达 loop(设计 §6.1), 错误隔离沿用 error_sink
        self.services = ServiceRegistry()
        self.hooks = loop_hooks()
        self.envs = EnvRegistry()
        self.tools = LegacyToolBridge()
        self.loop = LoopService()
        self.nodes = NodeContribService()
        self._events: deque = deque(maxlen=500)
        self.hooks.error_sink = self._push_event
        self.host = ModHost(
            services=self.services,
            hooks=self.hooks,
            event_sink=self._push_event,
        )
        self._bootstrapped = False
        self._broadcaster = None  # WS 广播通道(science 启动时接线)
        self._user_data_resolver = None  # user -> Path(多用户模式由 science 注入)
        self._user_states: Dict[str, UserModState] = {}
        self._user_loaded: set = set()  # 本 epoch 已扫描过 mod 目录的用户
        self._lock = threading.RLock()

    def set_broadcaster(self, fn) -> None:
        """注册 WS 广播函数(science 的全局连接队列投递口)。"""
        self._broadcaster = fn

    def broadcast(self, kind: str, **data: Any) -> None:
        """mod 变更广播(P3): 记入事件环 + 推送到全部在线 WS 客户端。"""
        event = {"kind": kind, **data, "epoch": self.host.registry.epoch}
        self._push_event(event)
        if self._broadcaster is not None:
            try:
                self._broadcaster(event)
            except Exception as exc:  # noqa: BLE001 — 广播失败不影响主流程
                log.warning("mods broadcast failed: %s", exc)

    # ------------------------------------------------------------- 事件
    def _push_event(self, event: dict) -> None:
        import time

        event = dict(event)
        event.setdefault("at", time.time())
        self._events.append(event)
        if len(self._events) > 500:
            self._events.popleft()

    def events(self, limit: int = 100, user: Optional[str] = None) -> List[dict]:
        n = max(1, min(int(limit or 100), 500))
        items = list(self._events)
        if user and self._user_data_resolver is not None:
            filtered: List[dict] = []
            for ev in items:
                ev_user = ev.get("user")
                if ev_user and ev_user != user:
                    continue
                ev_mod = ev.get("mod")
                if ev_mod:
                    rec = self.host.registry.get(ev_mod)
                    if (
                        rec is not None
                        and rec.origin.startswith("user:")
                        and rec.origin != f"user:{user}"
                    ):
                        continue
                filtered.append(ev)
            items = filtered
        return items[-n:]

    # ----------------------------------------------------------- 装配
    def bootstrap(
        self,
        *,
        force: bool = False,
        home: Optional[Path] = None,
        builtin_dirs: Optional[List[Path]] = None,
        user_data_resolver=None,
    ) -> Dict[str, int]:
        """``user_data_resolver``(user -> Path)启用多用户隔离: 用户级启停/
        配置/自装 mod 落各自数据目录; 缺省时为单进程共享行为。"""
        """服务进程装配: 内置 mod 目录 + 用户 ~/.sigmaflow; 幂等。

        ``home``/``builtin_dirs`` 仅供测试注入; 生产路径走默认目录。
        """
        with self._lock:
            if self._bootstrapped and not force:
                return {"loaded": 0, "blocked": 0, "errored": 0, "skipped": 0}
            if user_data_resolver is not None:
                self._user_data_resolver = user_data_resolver
            self.services.provide("envs", self.envs, owner="core")
            self.services.provide("tools", self.tools, owner="core")
            # loop 扩展面(P2): 阶段覆盖/驱动替换/agent.* 钩子
            self.services.provide("loop", self.loop, owner="core")
            # 流水线节点贡献(P4)
            self.services.provide("nodes", self.nodes, owner="core")
            store = ModStore(home or self.home_dir())
            self.host.store = store
            stats = self.host.bootstrap(
                builtin_dirs=builtin_dirs or self.builtin_dirs(),
                target="server",
            )
            for cid, spec in CORE_MODS.items():
                if self.host.registry.get(cid) is None:
                    self.host.registry.add(
                        ModRegistry.core_record(
                            cid,
                            spec["name"],
                            spec["description"],
                            locked=spec["locked"],
                        )
                    )
            self._bootstrapped = True
            log.info(
                "mods bootstrap: %s loaded, %s blocked, %s errored, %s skipped",
                stats.get("loaded"),
                stats.get("blocked"),
                stats.get("errored"),
                stats.get("skipped"),
            )
            return stats

    @staticmethod
    def home_dir() -> Path:
        env = os.environ.get("SIGMAFLOW_HOME")
        return Path(env) if env else Path.home() / ".sigmaflow"

    @staticmethod
    def builtin_dirs() -> List[Path]:
        """内置 mod 目录: 包内 sigmaflow/mods + SIGMAFLOW_MODS 冒号分隔附加。"""
        import sigmaflow

        dirs = [Path(sigmaflow.__file__).parent / "mods"]
        extra = os.environ.get("SIGMAFLOW_MODS", "")
        dirs.extend(Path(p) for p in extra.split(":") if p.strip())
        return dirs

    # ------------------------------------------------------- 用户隔离层
    def scope_of(self, mod_id: str) -> str:
        """user | shared: server 接线类(env/路由)是进程级设施, 只能全局启停;
        其余(工具/loop/UI/数据)每用户独立启停与配置(设计 §10 用户层)。"""
        rec = self.host.registry.get(mod_id)
        if rec is None:
            return "user"
        if rec.origin == "core":
            spec = CORE_MODS.get(mod_id) or {}
            return "shared" if spec.get("locked") else "user"
        return "shared" if rec.manifest.target == "server" else "user"

    def _user_state(self, user: str) -> UserModState:
        with self._lock:
            st = self._user_states.get(user)
            if st is None:
                assert self._user_data_resolver is not None
                st = UserModState(self._user_data_resolver(user) / "modstate.json")
                self._user_states[user] = st
            return st

    def refresh_user_mods(self, user: Optional[str]) -> None:
        """扫描该用户的自装 mod 目录并加载(幂等; 装后/epoch 变化时重扫)。"""
        if not user or self._user_data_resolver is None:
            return
        with self._lock:
            if user in self._user_loaded:
                return
            mods_dir = self._user_data_resolver(user) / "mods"
            if not mods_dir.is_dir():
                self._user_loaded.add(user)
                return
            for child in sorted(mods_dir.iterdir()):
                if not (child / "mod.toml").is_file():
                    continue
                try:
                    rec = ModRegistry.record_from_dir(child, origin=f"user:{user}")
                except Exception as exc:  # noqa: BLE001
                    self._push_event(
                        {"kind": "mod.error", "mod": child.name, "error": str(exc)}
                    )
                    continue
                existing = self.host.registry.get(rec.mod_id)
                if existing is not None and existing.origin.startswith("user:"):
                    continue
                self.host.registry.add(rec)
                if rec.state in ("installed", "skipped"):
                    rec.state = "enabled"
                    self.host.load(rec)
            self._user_loaded.add(user)

    def effective_enabled(self, mod_id: str, user: Optional[str]) -> bool:
        """用户视角的启停: 共享 mod 看全局; 用户 mod 先看用户覆盖再看全局态。"""
        rec = self.host.registry.get(mod_id)
        if rec is None:
            return False
        if self.scope_of(mod_id) == "shared":
            return rec.state == "enabled"
        # 用户自装 mod: 仅属主可见(origin 编码属主: "user:<name>")。属主判定必须先于
        # 用户覆盖查询: 否则别人在自己状态文件里的一条 enabled=true 覆盖就能把该 mod
        # 的工具/钩子拉进自己的会话(非属主改不了它, 但曾经能这样"订阅"它)。
        if rec.origin.startswith("user:") and user != rec.origin.split(":", 1)[1]:
            return False
        if user and self._user_data_resolver is not None:
            override = self._user_state(user).get_enabled(mod_id)
            if override is not None:
                return override
        if rec.origin.startswith("user:"):
            return rec.state == "enabled"
        if rec.origin == "core":
            # core 记录不走 load/unload 状态机: 全局启停以 patch 覆盖为准
            if self.host.store is not None:
                entry = next(
                    (e for e in self.host.store.read_patch() if e.mod == mod_id),
                    None,
                )
                if entry is not None and entry.enabled is not None:
                    return entry.enabled
            return True
        return rec.state == "enabled"

    def excluded_tool_names(self, user: Optional[str]) -> set:
        """该用户不可用的工具名集合(属主 mod/core 功能被停用的)。"""
        names: set = set()
        for owner, tools in self.tools.owned_tools().items():
            if owner != "core" and not self.effective_enabled(owner, user):
                names.update(tools)
        for owner, tools in CORE_OWNER_TOOLS.items():
            if not self.effective_enabled(owner, user):
                names.update(tools)
        return names

    def owner_visible_tools(self, user: Optional[str]) -> set:
        """该用户可用工具名集合(经 mod 归属过滤; 用于 Agent available_tools)。"""
        names: set = set()
        for owner, tools in self.tools.owned_tools().items():
            if owner == "core":
                continue
            if self.effective_enabled(owner, user):
                names.update(tools)
        return names

    # ------------------------------------------------------- 启停/重载
    @staticmethod
    def _require_owner(rec, user: Optional[str]) -> None:
        """用户自装 mod 的生命周期操作(重载/改配置)只许属主: 这些 mod 的代码跑在
        服务进程里, 重载会重新执行 activate() 并重置 mod 内部状态 —— 别的用户不能
        凭 mod id 触发(卸载此前已有同一校验)。"""
        if rec.origin.startswith("user:"):
            owner = rec.origin.split(":", 1)[1]
            if user and user != owner:
                raise PermissionError(f"mod {rec.mod_id!r} 属于用户 {owner!r}")

    def set_enabled(
        self, mod_id: str, enabled: bool, user: Optional[str] = None
    ) -> dict:
        with self._lock:
            rec = self.host.registry.get(mod_id)
            if rec is None:
                raise KeyError(mod_id)
            if rec.origin == "core" and (CORE_MODS.get(mod_id) or {}).get("locked"):
                raise PermissionError(
                    f"core mod {mod_id!r} 是系统骨架, 不可停用(可查看/被替换)"
                )
            self._require_owner(rec, user)
            store = self.host.store
            assert store is not None
            user_scoped = (
                self.scope_of(mod_id) == "user"
                and user
                and self._user_data_resolver is not None
            )
            if user_scoped:
                # 用户层启停: 只写该用户的状态文件; 代码/全局态不动,
                # 生效面(工具/钩子/UI)在装配期按用户过滤
                self._user_state(user).set_enabled(mod_id, enabled)
            else:
                entries = store.read_patch()
                entry = next((e for e in entries if e.mod == mod_id), None)
                if entry is None:
                    entry = PatchEntry(mod=mod_id)
                    entries.append(entry)
                entry.enabled = enabled
                store.write_patch(entries)
                if rec.origin == "core":
                    pass  # core 记录无磁盘代码, 全局层不承载启停
                elif enabled:
                    if not (rec.state == "enabled" and mod_id in self.host.contexts):
                        self.host.load(rec)
                else:
                    self.host.unload(mod_id)
                    rec.state = "disabled"
                    rec.state_reason = "disabled by patch"
                self.host.registry.bump_epoch()
            store.audit(
                "mod.enabled" if enabled else "mod.disabled",
                mod=mod_id,
                user=user or "",
            )
            self.broadcast(
                "mod.enabled" if enabled else "mod.disabled",
                mod=mod_id,
                user=user or "",
            )
            return rec.to_dict()

    def reload_mod(self, mod_id: str, user: Optional[str] = None) -> dict:
        with self._lock:
            rec = self.host.registry.get(mod_id)
            if rec is None:
                raise KeyError(mod_id)
            self._require_owner(rec, user)
            errors = self.host.unload(mod_id)
            ok = self.host.load(rec)
            self.host.registry.bump_epoch()
            if self.host.store is not None:
                self.host.store.audit("mod.reloaded", mod=mod_id, ok=ok, errors=errors)
            self.broadcast("mod.reloaded", mod=mod_id, ok=ok, user=user or "")
            return rec.to_dict()

    def config_view(self, mod_id: str, user: Optional[str] = None) -> dict:
        """叠加求值后的生效配置 + 每键来源层(设置页"为什么是这个值"视图)。

        始终现算而非读 ctx 快照: run-boundary mod 的 ctx.config 在下次重载
        前保持旧值(设计 §8), 但管理界面必须展示"下一次将生效的值"。
        """
        rec = self.host.registry.get(mod_id)
        if rec is None:
            raise KeyError(mod_id)
        self._require_owner(rec, user)
        from ..kernel import resolve_config

        layers: List[List[PatchEntry]] = []
        if self.host.store is not None:
            layers.append(self.host.store.read_patch())
        rc = resolve_config(rec.manifest.config_defaults, *layers, mod_id=mod_id)
        value = dict(rc.value)
        provenance = dict(rc.provenance)
        if user and self._user_data_resolver is not None:
            for key, val in self._user_state(user).get_config(mod_id).items():
                value[key] = val
                provenance[key] = "user"
        return {"config": value, "provenance": provenance}

    def update_config(
        self, mod_id: str, updates: Dict[str, Any], user: Optional[str] = None
    ) -> dict:
        with self._lock:
            rec = self.host.registry.get(mod_id)
            if rec is None:
                raise KeyError(mod_id)
            self._require_owner(rec, user)
            store = self.host.store
            assert store is not None
            entries = store.read_patch()
            entry = next((e for e in entries if e.mod == mod_id), None)
            if entry is None:
                entry = PatchEntry(mod=mod_id)
                entries.append(entry)
            user_scoped = bool(user and self._user_data_resolver is not None)
            if user_scoped:
                self._user_state(user).update_config(mod_id, updates)
            else:
                entry.config.update(updates)
                store.write_patch(entries)
            store.audit("mod.config", mod=mod_id, keys=sorted(updates), user=user or "")
            # 仅改全局配置或用户自装 mod 时热重载; 普通用户改内置/共享 mod 的个人覆盖
            # 不应触发全进程 reload(避免跨租户干扰)。
            if (
                rec.manifest.reload == "instant"
                and rec.state == "enabled"
                and (not user_scoped or rec.origin == f"user:{user}")
            ):
                self.reload_mod(mod_id, user)
            self.broadcast(
                "mod.config", mod=mod_id, keys=sorted(updates), user=user or ""
            )
            return self.config_view(mod_id, user)

    # ------------------------------------------------------- 安装/卸载
    def install(
        self,
        source: str,
        *,
        origin: str = "",
        allow_unsigned: bool = False,
        user: Optional[str] = None,
    ) -> dict:
        """安装 mod: 本地目录 / git+<url> / zip(本地路径或 http(s) URL)。

        信任策略(设计 §9): 本地目录 = 信任; 远程来源(git+/http/zip 文件)
        携带 mod.sig 时必须通过信任库校验, 未签名时须显式 allow_unsigned。
        """
        import shutil

        with self._lock:
            staged: List[Path] = []
            try:
                src, resolved_origin, remote = _resolve_source(source, staged)
                _reject_symlinks(src)
                if remote:
                    from ..kernel.modsign import verify_mod

                    verdict = verify_mod(src)
                    if verdict.signed and not verdict.ok:
                        raise PermissionError(f"签名校验失败: {verdict.reason}")
                    if not verdict.signed and not allow_unsigned:
                        raise PermissionError(
                            "远程来源未签名: 先用 python -m sigmaflow.kernel.modsign "
                            "sign 签名并 trust 入库, 或在请求中显式 allowUnsigned=true"
                        )
                record = ModRegistry.record_from_dir(
                    src, origin=resolved_origin or "local"
                )
                existing = self.host.registry.get(record.mod_id)
                if user and self._user_data_resolver is not None:
                    if existing is not None:
                        if existing.origin in ("builtin", "core"):
                            raise PermissionError(
                                f"不可覆盖内置/核心 mod {record.mod_id!r}"
                            )
                        if (
                            existing.origin.startswith("user:")
                            and existing.origin != f"user:{user}"
                        ):
                            raise PermissionError(
                                f"mod {record.mod_id!r} 属于其他用户, 不可覆盖"
                            )
                is_user_target = (
                    bool(user)
                    and self._user_data_resolver is not None
                    and record.manifest.target != "server"
                    and self.scope_of(record.mod_id) == "user"
                )
                if is_user_target:
                    # 用户自装: 落自己的 mods 目录, origin=user:<name>
                    dest = self._user_data_resolver(user) / "mods" / record.mod_id
                    resolved_origin = f"user:{user}"
                    record = ModRegistry.record_from_dir(src, origin=resolved_origin)
                else:
                    assert self.host.store is not None
                    dest = self.host.store.mods_dir / record.mod_id
                self.host.store.ensure_layout()
                if dest != src:
                    if dest.exists():
                        shutil.rmtree(dest)
                    shutil.copytree(
                        src, dest, ignore=shutil.ignore_patterns("__pycache__")
                    )
                    record = ModRegistry.record_from_dir(
                        dest, origin=resolved_origin or "local"
                    )
                self.host.registry.add(record)
                if resolved_origin.startswith("user:") and user:
                    self._user_loaded.add(user)
                ok = self.host.load(record)
                self.host.registry.bump_epoch()
                self.host.store.audit(
                    "mod.installed",
                    mod=record.mod_id,
                    source=str(source),
                    user=user or "",
                )
                d = record.to_dict()
                d["loaded"] = ok
                self.broadcast(
                    "mod.installed", mod=record.mod_id, loaded=ok, user=user or ""
                )
                return d
            finally:
                for tmp in staged:
                    shutil.rmtree(tmp, ignore_errors=True)

    def uninstall(self, mod_id: str, user: Optional[str] = None) -> dict:
        """卸载: 仅允许非内置/非核心; 停用 → 摘注册 → 删目录 → 清 patch 条目。"""
        import shutil

        with self._lock:
            rec = self.host.registry.get(mod_id)
            if rec is None:
                raise KeyError(mod_id)
            if rec.origin in ("builtin", "core"):
                raise PermissionError(f"{rec.origin} mod {mod_id!r} 不可卸载, 可停用")
            if rec.origin.startswith("user:"):
                owner = rec.origin.split(":", 1)[1]
                if user and user != owner:
                    raise PermissionError(f"mod {mod_id!r} 属于用户 {owner!r}")
            self.host.unload(mod_id)
            self.host.registry.remove(mod_id)
            if rec.origin.startswith("user:") and self._user_data_resolver is not None:
                import shutil as _sh

                owner = rec.origin.split(":", 1)[1]
                target = self._user_data_resolver(owner) / "mods" / mod_id
                if target.is_dir():
                    _sh.rmtree(target)
            if self.host.store is not None:
                entries = [e for e in self.host.store.read_patch() if e.mod != mod_id]
                self.host.store.write_patch(entries)
                target = self.host.store.mods_dir / mod_id
                if target.is_dir():
                    shutil.rmtree(target)
                self.host.store.audit("mod.uninstalled", mod=mod_id, user=user or "")
            self.host.registry.bump_epoch()
            self.broadcast("mod.uninstalled", mod=mod_id, user=user or "")
            return {"id": mod_id, "uninstalled": True}

    def describe(self, user: Optional[str] = None) -> dict:
        mods = self.host.describe()
        # core 记录的 locked/scope 标注不依赖多用户(单用户面板同样需要)
        for row in mods:
            if row.get("origin") == "core":
                row["locked"] = bool((CORE_MODS.get(row["id"]) or {}).get("locked"))
                row["scope"] = self.scope_of(row["id"])
        if user and self._user_data_resolver is not None:
            kept = []
            for row in mods:
                # 他人自装的 mod 不可见(代码已加载但不出现在我的清单/生效面)
                if (
                    row.get("origin", "").startswith("user:")
                    and row.get("origin") != f"user:{user}"
                ):
                    continue
                row["scope"] = self.scope_of(row["id"])
                row["effectiveState"] = (
                    "enabled" if self.effective_enabled(row["id"], user) else "disabled"
                )
                kept.append(row)
            mods = kept
        return {
            "epoch": self.host.registry.epoch,
            "user": user or "",
            "mods": mods,
            "events": self.events(50, user=user),
        }


# ------------------------------------------------------------- core mod
# 系统内置功能以虚拟 mod 呈现(设计 §2 "一切功能皆 mod"): 无磁盘目录,
# 实现就是系统代码本身; 行为类可停用(每用户), 骨架类锁定展示。
CORE_MODS = {
    "core-loop": {
        "name": "Agent 主循环",
        "description": "十阶段 agent loop 管线(steer/压缩/模型调用/工具分发); 可被 loop mod 整体替换",
        "locked": True,
    },
    "core-tools": {
        "name": "基础工具集",
        "description": "bash/read/write/edit/grep/present 等基础工具(逐个开关见『Agent 工具』)",
        "locked": True,
    },
    "core-compaction": {
        "name": "上下文压缩",
        "description": "接近窗口上限时自动摘要压缩历史(手动压缩同受此开关控制)",
        "locked": False,
    },
    "core-memory": {
        "name": "记忆系统",
        "description": "memory_save/read/recall 与请求相关的记忆注入",
        "locked": False,
    },
    "core-skills": {
        "name": "技能系统",
        "description": "load_skill/create_skill 与 system prompt 中的技能清单",
        "locked": False,
    },
    "core-harness": {
        "name": "定时与协作",
        "description": "cron 定时任务 / goal 条件 / teammates 子代理",
        "locked": False,
    },
}

# core 功能名 -> 其工具面(停用时从会话工具面剔除; 与 mod 工具同管道)
CORE_OWNER_TOOLS = {
    "core-memory": ["memory_save", "memory_list", "memory_read", "memory_recall"],
    "core-skills": ["load_skill", "create_skill"],
    "core-harness": [
        "schedule_cron",
        "list_crons",
        "cancel_cron",
        "goal_set",
        "goal_status",
        "goal_clear",
        "spawn_teammate",
        "list_teammates",
    ],
}

MODS = ModSubsystem.instance()


# ------------------------------------------------------------- 来源解析
_MAX_MOD_ARCHIVE_BYTES = 50 * 1024 * 1024  # 50 MiB 下载/本地压缩包上限
_MAX_MOD_UNPACK_BYTES = 50 * 1024 * 1024  # 50 MiB 解压总字节上限(防 zip bomb)
_MAX_MOD_FILES = 2000  # 单 mod 最大文件数
_GIT_CLONE_TIMEOUT = 120  # 秒: 防远端挂起长期占住 ModSubsystem._lock
_ALLOWED_GIT_SCHEMES = ("https://", "http://", "ssh://", "git://", "file://")


def _reject_symlinks(root: Path) -> None:
    """拒绝含符号链接的 mod 源目录: shutil.copytree 默认解引用符号链接,
    会把目录外敏感文件(如 session_secret)原样拷进 mod 的 ui/ 目录被静态伺服。"""
    if root.is_symlink():
        raise PermissionError(f"mod 目录不允许符号链接: {root.name}")
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for name in (*dirnames, *filenames):
            p = base / name
            if p.is_symlink():
                raise PermissionError(f"mod 内不允许符号链接: {p.relative_to(root)}")


def _resolve_source(source: str, staged: List[Path]) -> tuple:
    """安装来源 → (mod 目录, origin, remote?)。

    - 磁盘目录 → (目录, "local", False)
    - ``git+<url>[#ref]`` → clone --depth 1 到临时目录 → (仓库根, "git", True)
    - ``*.zip`` 本地路径或 http(s) URL → 解压临时目录 → (含 mod.toml 的目录, "zip", True)
    远程拉取物落在 staged 里, 调用方 finally 统一清理。
    """
    import stat
    import subprocess
    import tempfile
    import zipfile

    src = source.strip()
    if src.startswith("git+"):
        url = src[4:].strip()
        ref = None
        if "#" in url:
            url, ref = url.split("#", 1)
            ref = ref.strip() or None
        if (
            not url
            or url.startswith("-")
            or any(c.isspace() or ord(c) < 32 for c in url)
            or not url.startswith(_ALLOWED_GIT_SCHEMES)
        ):
            raise ValueError(f"非法的 git 来源 URL: {url!r}")
        if ref and (
            ref.startswith("-") or any(c.isspace() or ord(c) < 32 for c in ref)
        ):
            raise ValueError(f"非法的 git 分支/标签名: {ref!r}")
        tmp = Path(tempfile.mkdtemp(prefix="sfmod-git-"))
        staged.append(tmp)
        cmd = ["git", "clone", "--depth", "1", "--quiet"]
        if ref:
            cmd += ["--branch", ref]
        # `--` 阻断把 url 当成 git clone 选项注入(如 --upload-pack=...)
        cmd += ["--", url, str(tmp / "repo")]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=_GIT_CLONE_TIMEOUT,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        if proc.returncode != 0:
            raise RuntimeError(f"git clone 失败: {proc.stderr.strip()[:300]}")
        repo = tmp / "repo"
        # 仓库根即 mod 根; 支持多 mod 仓库: 根没有 mod.toml 时取唯一子目录
        if (repo / "mod.toml").is_file():
            return repo, "git", True
        cands = sorted(d for d in repo.iterdir() if (d / "mod.toml").is_file())
        if len(cands) == 1:
            return cands[0], "git", True
        raise FileNotFoundError(f"git 仓库未找到 mod.toml(根目录或唯一子目录): {url}")

    if src.lower().endswith(".zip"):
        tmp = Path(tempfile.mkdtemp(prefix="sfmod-zip-"))
        staged.append(tmp)
        zpath = tmp / "src.zip"
        if src.startswith(("http://", "https://")):
            # 走统一出站守卫(H4 同类): 安装虽然要管理员, 但"管理员点了安装"不等于
            # "允许服务端去连任意地址" —— 未加守卫时这里能打内网端口/云元数据。
            from .science_admin import _guarded_session

            with _guarded_session().get(src, timeout=60, stream=True) as resp:
                resp.raise_for_status()
                if not str(resp.url or "").startswith(("http://", "https://")):
                    raise RuntimeError("zip 下载被重定向到非 http(s) 协议")
                downloaded = 0
                with open(zpath, "wb") as out_fh:
                    for chunk in resp.iter_content(chunk_size=65536):
                        if not chunk:
                            continue
                        downloaded += len(chunk)
                        if downloaded > _MAX_MOD_ARCHIVE_BYTES:
                            raise RuntimeError(
                                f"zip 体积超过上限({_MAX_MOD_ARCHIVE_BYTES} bytes)"
                            )
                        out_fh.write(chunk)
        else:
            local_zip = Path(src).expanduser()
            if local_zip.stat().st_size > _MAX_MOD_ARCHIVE_BYTES:
                raise RuntimeError(f"zip 体积超过上限({_MAX_MOD_ARCHIVE_BYTES} bytes)")
            zpath.write_bytes(local_zip.read_bytes())
        # zip-slip / 符号链接条目 / zip bomb 防护: 先逐条校验再流式按字节计数落盘
        extract = tmp / "mod"
        extract.mkdir(parents=True, exist_ok=True)
        extract_root = extract.resolve()
        extract_prefix = str(extract_root) + os.sep
        with zipfile.ZipFile(zpath) as zf:
            infos = zf.infolist()
            if len(infos) > _MAX_MOD_FILES:
                raise RuntimeError(f"zip 文件数超过上限({_MAX_MOD_FILES})")
            declared_total = 0
            for info in infos:
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise RuntimeError(f"zip 不允许符号链接条目: {info.filename}")
                target = (extract_root / info.filename).resolve()
                if info.is_dir():
                    if target != extract_root and not str(target).startswith(
                        extract_prefix
                    ):
                        raise RuntimeError(
                            f"zip 路径越界(疑似 zip-slip): {info.filename}"
                        )
                else:
                    if not str(target).startswith(extract_prefix):
                        raise RuntimeError(
                            f"zip 路径越界(疑似 zip-slip): {info.filename}"
                        )
                declared_total += max(0, info.file_size)
                if declared_total > _MAX_MOD_UNPACK_BYTES:
                    raise RuntimeError(
                        f"zip 解压总大小超过上限({_MAX_MOD_UNPACK_BYTES} bytes)"
                    )
            unpacked = 0
            for info in infos:
                target = (extract_root / info.filename).resolve()
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as zsrc, open(target, "wb") as dst:
                    while True:
                        buf = zsrc.read(65536)
                        if not buf:
                            break
                        unpacked += len(buf)
                        if unpacked > _MAX_MOD_UNPACK_BYTES:
                            raise RuntimeError(
                                f"zip 解压总大小超过上限({_MAX_MOD_UNPACK_BYTES} bytes)"
                            )
                        dst.write(buf)
        if (extract / "mod.toml").is_file():
            return extract, "zip", True
        cands = sorted(d for d in extract.iterdir() if (d / "mod.toml").is_file())
        if len(cands) == 1:
            return cands[0], "zip", True
        raise FileNotFoundError("zip 内未找到 mod.toml(根目录或唯一子目录)")

    path = Path(src).expanduser().resolve()
    if not (path / "mod.toml").is_file():
        raise FileNotFoundError(f"{path}: mod.toml not found")
    return path, "local", False


# ---------------------------------------------------------------- REST API
def mods_api(subsystem: ModSubsystem = MODS) -> APIRouter:
    from .science import _auth_http, _check_origin, _current_user, _multi_user

    router = APIRouter(prefix="/api/mods", dependencies=[Depends(_auth_http)])

    def _user() -> Optional[str]:
        """多用户模式返回请求者; 单用户返回 None(共享行为, 与历史一致)。"""
        try:
            return _current_user() if _multi_user() else None
        except Exception:  # noqa: BLE001
            return None

    def _require_admin(user: Optional[str], action: str) -> None:
        """多用户模式下把会改变服务进程代码/全局态的操作收口到管理员白名单。"""
        if not _multi_user():
            return
        from .science_admin_api import _is_admin

        if not (user and _is_admin(user)):
            raise HTTPException(status_code=403, detail=f"{action}需要管理员权限")

    @router.get("")
    async def list_mods():
        u = _user()
        subsystem.refresh_user_mods(u)
        return subsystem.describe(u)

    @router.get("/ui/registry")
    async def ui_registry():
        """前端启动引导: 启用中的 UI mod 清单(entry 带 ?v=epoch 防缓存污染)。

        UI mod 判据: manifest 声明 ui 能力或有 ui/entry.js; 未启用/无 UI 不出单。
        """
        u = _user()
        entries = []
        for rec in subsystem.host.registry.all():
            if not subsystem.effective_enabled(rec.mod_id, u):
                continue
            if rec.path is None:
                continue  # core 虚拟记录无磁盘目录(ModRecord.path=None), 没有 ui/ 可装
            entry = rec.path / "ui" / "entry.js"
            if not entry.is_file():
                continue
            if not rec.manifest.capabilities.ui:
                continue  # 未声明 ui 能力不装(设计 §9)
            # 相对路径(无根斜杠): 前端经 CS.api.url 按 endpoint 基址拼全,
            # 自动兼容 /sigmaflow 等部署前缀; ?v=epoch 防缓存也由前端加
            entries.append(
                {
                    "id": rec.mod_id,
                    "name": rec.manifest.name,
                    "version": rec.manifest.version,
                    "entryPath": f"science/m/{rec.mod_id}/entry.js",
                }
            )
        return {"mods": entries, "epoch": subsystem.host.registry.epoch}

    @router.get("/events")
    async def mod_events(limit: int = 100):
        return {"events": subsystem.events(limit, user=_user())}

    @router.post("/{mod_id}/enable")
    async def enable_mod(mod_id: str, request: Request):
        _check_origin(request)
        u = _user()
        if subsystem.scope_of(mod_id) == "shared":
            _require_admin(u, "启停全局 mod ")
        try:
            rec = subsystem.set_enabled(mod_id, True, user=u)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"unknown mod: {mod_id}")
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        return {"mod": rec}

    @router.post("/{mod_id}/disable")
    async def disable_mod(mod_id: str, request: Request):
        _check_origin(request)
        u = _user()
        if subsystem.scope_of(mod_id) == "shared":
            _require_admin(u, "启停全局 mod ")
        try:
            rec = subsystem.set_enabled(mod_id, False, user=u)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"unknown mod: {mod_id}")
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        return {"mod": rec}

    @router.post("/{mod_id}/reload")
    async def reload_mod(mod_id: str, request: Request):
        _check_origin(request)
        u = _user()
        rec_existing = subsystem.host.registry.get(mod_id)
        if rec_existing is None:
            raise HTTPException(status_code=404, detail=f"unknown mod: {mod_id}")
        # 全局/内置 mod 重载会重新执行进程内代码并影响全体用户: 非本人自装 mod 须管理员
        if not (u and rec_existing.origin == f"user:{u}"):
            if rec_existing.origin.startswith("user:"):
                raise HTTPException(
                    status_code=403, detail=f"mod {mod_id!r} 属于其他用户"
                )
            _require_admin(u, "重载全局 mod ")
        try:
            rec = subsystem.reload_mod(mod_id, user=u)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"unknown mod: {mod_id}")
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        return {"mod": rec}

    @router.post("/install")
    async def install_mod(request: Request):
        _check_origin(request)
        u = _user()
        # 安装 mod 会立刻在共享服务进程内加载并执行 entry.py(可读取会话密钥/提权/
        # 持久化到全局 mods 目录): 多用户下只许管理员安装。
        _require_admin(u, "安装 mod ")
        body = await request.json()
        source = str((body or {}).get("source") or "").strip()
        allow_unsigned = bool((body or {}).get("allowUnsigned"))
        if not source:
            raise HTTPException(
                status_code=400, detail="source 不能为空(本地目录/git+url/zip)"
            )
        subsystem.refresh_user_mods(u)
        try:
            rec = subsystem.install(source, allow_unsigned=allow_unsigned, user=u)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"安装失败: {exc}")
        return {"mod": rec}

    @router.delete("/{mod_id}")
    async def uninstall_mod(mod_id: str, request: Request):
        _check_origin(request)
        u = _user()
        rec_existing = subsystem.host.registry.get(mod_id)
        if (
            rec_existing is not None
            and rec_existing.origin not in ("builtin", "core")
            and not (u and rec_existing.origin == f"user:{u}")
        ):
            if rec_existing.origin.startswith("user:"):
                raise HTTPException(
                    status_code=403, detail=f"mod {mod_id!r} 属于其他用户"
                )
            _require_admin(u, "卸载全局 mod ")
        try:
            return subsystem.uninstall(mod_id, user=u)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"unknown mod: {mod_id}")
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))

    @router.get("/{mod_id}/config")
    async def get_config(mod_id: str):
        try:
            return subsystem.config_view(mod_id, user=_user())
        except KeyError:
            raise HTTPException(status_code=404, detail=f"unknown mod: {mod_id}")
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))

    @router.put("/{mod_id}/config")
    async def put_config(mod_id: str, request: Request):
        _check_origin(request)
        u = _user()
        if subsystem.scope_of(mod_id) == "shared":
            _require_admin(u, "修改全局 mod 配置")
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="invalid config payload")
        try:
            return subsystem.update_config(mod_id, body, user=u)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"unknown mod: {mod_id}")
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))

    return router
