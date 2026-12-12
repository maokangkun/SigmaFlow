"""Science 管理后台: 数据看板 / 用户管理 / 项目与会话 / 系统与模型.

与旧 ComfyUI 时代的 /admin/api 无关 —— 那套是 pipeline 追踪后台, 已随前端下线。
本模块只服务 science 自己的管理页 (#/admin), 数据全部来自 science 的存储:
<science_dir>/users.json 与 users/<name>/{projects,models,...}.json。

鉴权: 管理员白名单, 环境变量 ``SIGMAFLOW_ADMIN_USERS``(逗号分隔)或
<science_dir>/admin.json 的 ``users`` 数组; 单用户模式下默认放行。
白名单外的登录用户一律 403 —— 管理页能看见所有用户的数据, 不能只靠前端隐藏。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .science_auth import (
    _users_registry_guard,
    _user_names,
    append_user_record,
    _cookie_user,
    _hash_password,
    _load_users,
)
from .science_admin import _atomic_write_json
from .science_common import _multi_user, _science_data_root
from .science_metrics import ACCESS, audit, audit_read, health as host_health

_LOG = logging.getLogger("sigmaflow.admin")


# ---------------------------------------------------------------- 白名单


def _admin_config_path() -> str:
    return os.path.join(_science_data_root(), "admin.json")


def _admin_whitelist() -> List[str]:
    """管理员名单: 环境变量优先, 其次 admin.json, 都没有时单用户模式放行."""
    raw = os.environ.get("SIGMAFLOW_ADMIN_USERS", "")
    names = [x.strip() for x in re.split(r"[,\s]+", raw) if x.strip()]
    if not names:
        path = _admin_config_path()
        try:
            with open(path, encoding="utf-8") as fh:
                cfg = json.load(fh)
            if isinstance(cfg, dict):
                names = [
                    str(x).strip() for x in (cfg.get("users") or []) if str(x).strip()
                ]
        except FileNotFoundError:
            # 未配置是正常状态(多用户无白名单 = 没人能进管理面), 不必告警
            names = []
        except Exception as exc:
            # 读不到 ≠ 没配置。文件存在但读失败(属主/权限错、JSON 损坏)时
            # 若静默成空名单, 管理入口会"无声消失", 排查成本极高。
            # 这里明确记一条 warning, 并保留空名单(仍然拒绝放行, 不降级安全)。
            _LOG.warning(
                "admin.json 不可读(%s: %s) —— 管理员名单按空处理, 管理入口将不出现",
                type(exc).__name__,
                exc,
            )
            names = []
    return names


def _admin_config_error() -> str:
    """admin.json 的读取诊断: 正常(不存在或无权限问题)时返回空串。

    多用户部署里"管理入口消失"最常见的原因是这个文件读不到(属主/权限不对,
    例如容器化后文件仍属于历史属主)。把原因显式暴露在 /admin/me 里,
    比让人去翻日志快得多。只在读取失败时返回一句话, 不含文件内容。
    """
    if os.environ.get("SIGMAFLOW_ADMIN_USERS", "").strip():
        return ""  # 用环境变量配置, 不涉及文件
    path = _admin_config_path()
    try:
        with open(path, encoding="utf-8") as fh:
            json.load(fh)
        return ""
    except FileNotFoundError:
        return ""  # 未配置是正常状态
    except OSError as exc:
        return (
            f"admin.json 不可读({type(exc).__name__}: {exc.strerror or exc});"
            f" 请检查 {path} 的属主与权限, 服务账号需能读"
        )
    except Exception as exc:  # JSON 损坏
        return f"admin.json 解析失败({type(exc).__name__}: {exc})"


def _is_admin(user: str) -> bool:
    if not _multi_user():
        return True  # 单用户模式: 跑服务的人就是管理员
    names = _admin_whitelist()
    if not names:
        # 多用户但没配白名单: 不让任何人进, 避免"默认全开"的管理面
        return False
    return user in names


class _AdminGate:
    """FastAPI 依赖: 解析会话用户并要求其在白名单内."""

    def __call__(self, request: Request) -> str:
        user = _cookie_user(request)
        if not user:
            raise HTTPException(status_code=401, detail="未登录")
        if not _is_admin(user):
            raise HTTPException(status_code=403, detail="当前账号不是管理员")
        return user


admin_gate = _AdminGate()


# ---------------------------------------------------------------- 用户目录


_SAFE_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")

# 账号名是注册时就定死的形态(本地注册与 SSO 派生都落在这一组字符里);
# 管理接口里出现的用户名字段一律要满足它。
_ACCOUNT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{2,31}")


def _reject_bad_name(name: Any) -> None:
    """账号名字段校验: 不合法就 400, 不静默替换。

    越界的用户名不该被"修"成一个别的目录 —— 那会让一次错的请求安静地落到
    某个合法用户身上。合法账号名必须原样通过, 所以这里只做拒绝。
    """
    if not isinstance(name, str) or not _ACCOUNT_NAME.fullmatch(name):
        raise HTTPException(status_code=400, detail="用户名不合法")


def _safe_user_seg(name: str) -> str:
    """把用户名字段压成 users/ 下的单段目录名(兜底规范化)。

    入口已经过 ``_validate_user_params``: 走路由的请求不会带着 ``..`` 到这里。
    但这条函数是最后的防线(例如将来有人新增端点忘了带依赖), 所以仍然只改
    不合法形态、合法名原样返回 —— 已有账号 ``aGArxo_`` 不能被改成 ``aGArxo``
    (实测 science_deployment._safe_segment 会这么干, 属于静默改址)。
    """
    text = str(name or "")
    if _SAFE_NAME.fullmatch(text):
        return text
    seg = "".join("_" if ch in "/\\" else ch for ch in text if ch.isprintable())
    seg = seg.replace(".", "_")  # 编码后的 .. 已还原成点, 连同点开头一并拆掉
    return seg[:64] or "user"


def _validate_user_params(request: Request) -> None:
    """路由级依赖: 一次校验请求里所有用户名参数(路径与查询)。

    管理端每个"按用户名取数据"的端点都靠它把关, 而不是各自在拼路径时记得
    转义 —— 那样漏一处就整条链失守。名字再来历不明, 也到不了 _user_root。
    """
    params = request.path_params if hasattr(request, "path_params") else {}
    query = request.query_params if hasattr(request, "query_params") else {}
    for key in ("user", "name"):
        if key in params:
            _reject_bad_name(params[key])
    if "user" in query:
        _reject_bad_name(query["user"])


def build_admin_router(*, ensure_user_data=None, origin_check=None) -> APIRouter:
    """管理后台路由的唯一装配点: 鉴权 + 用户名参数校验 + 端点注册。

    路由级依赖对下面的每个端点生效(含将来新加的), 调用方不必记得给单个
    端点挂校验。服务端与测试都从这里取, 免得两处的依赖集合悄悄长成两样 ——
    测试若漏了某项依赖, 它守的契约就与实际部署不再一致。

    ``origin_check`` 由调用方注入(同源校验在 science.py, 本模块导入它会成环)。
    """
    from fastapi import Depends as _Depends

    router = APIRouter(
        prefix="/api/admin",
        dependencies=[_Depends(admin_gate), _Depends(_validate_user_params)],
    )
    if origin_check is not None:
        router.dependencies.append(_Depends(origin_check))
    register_admin_routes(router, ensure_user_data=ensure_user_data)

    # /me 是"我是谁、是不是管理员"的身份探测端点, 前端靠它决定侧栏是否显示
    # 管理入口。它挂在路由级 admin_gate 上时, 非管理员会拿到 403 而不是
    # {admin: false}, 前端只能靠 catch 猜 —— 而且白名单读不到时(文件不可读)
    # 整个管理面会"无声消失", 从 API 侧完全看不出原因。
    # 这里把它从守卫里摘出来: 只要求已登录, 由自己判断并在响应里带上诊断字段。
    return router


def build_admin_open_router() -> APIRouter:
    """管理面里**不需要管理员身份**的端点(目前只有 /me 身份探测)。

    单独成一个 router 是因为 FastAPI 的 router 级 dependencies 对内部所有路由
    生效, 无法对单个路由豁免。``/me`` 必须让非管理员也能拿到 200 +
    ``{admin: false}``: 前端靠它决定侧栏是否显示管理入口, 拿到 403 只能靠
    catch 猜; 而白名单文件读不到时, 管理面会"无声消失", 从 API 侧看不出原因。
    其余端点(删用户/改密码等)仍在 admin_gate 之下, 安全边界不变。

    调用方需与 build_admin_router() 一起挂载(同前缀 /api/admin)。
    """
    router = APIRouter(prefix="/api/admin")

    @router.get("/me")
    async def _admin_me_open(request: Request):
        """身份探测: 未登录 401, 否则 200 + admin 布尔与配置诊断."""
        user = _cookie_user(request)
        if not user:
            raise HTTPException(status_code=401, detail="未登录")
        return {
            "user": user,
            "admin": _is_admin(user),
            "multiUser": _multi_user(),
            "whitelist": _admin_whitelist(),
            "configPath": _admin_config_path(),
            "configError": _admin_config_error(),
        }

    return router


def _user_root(name: str) -> str:
    if _multi_user():
        return os.path.join(_science_data_root(), "users", _safe_user_seg(name))
    return _science_data_root()


def _is_under_dir(path: str, root: str) -> str:
    """path(realpath 后)是否严格位于 root 之下; 是则返回该 realpath, 否则空串.

    rmtree 前的边界判定必须按路径段比: 原先 realpath(root) 的纯前缀匹配会把
    同级的 <data>/users_backup 之类也判成在 <data>/users 之下。
    """
    real = os.path.realpath(path)
    base = os.path.realpath(root).rstrip(os.sep) + os.sep
    return real if real.startswith(base) else ""


def _read_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


# 管理端"读 projects.json -> 改 -> 写回"的互斥: 同一用户的两个项目被并发删除时,
# 两路各拿各的快照整份写回, 后写的把先写的那次删除抹掉(丢失更新)
_PROJECT_STORE_LOCK = threading.Lock()


def _dir_bytes(path: str) -> tuple:
    """目录占用(字节, 文件数). 大目录不遍历子项之外的链接."""
    total = 0
    files = 0
    try:
        for root, _dirs, names in os.walk(path):
            for n in names:
                try:
                    st = os.stat(os.path.join(root, n))
                except OSError:
                    continue
                total += st.st_size
                files += 1
    except Exception:
        pass
    return total, files


# ---------------------------------------------------------------- 用量聚合


def _msg_ms(value) -> int:
    """会话消息时间戳归一为 epoch 毫秒(历史数据有 ISO/秒/毫秒多种形态)."""
    from datetime import datetime

    if isinstance(value, (int, float)) and value > 0:
        return int(value) if value > 1e11 else int(value * 1000)
    if isinstance(value, str) and value:
        if value.isdigit():
            iv = int(value)
            return iv if iv > 1e11 else iv * 1000
        try:
            return int(
                datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000
            )
        except Exception:
            return 0
    return 0


def _user_stats(name: str) -> Dict[str, Any]:
    """一个用户的项目/会话/Token/工具调用汇总."""
    root = _user_root(name)
    store = _read_json(os.path.join(root, "projects.json"))
    convs = store.get("conversations") or {}
    projects = store.get("projects") or {}

    tokens_in = tokens_out = 0
    messages = 0
    tool_calls = 0
    models: Dict[str, int] = {}
    last_active = 0
    for conv in convs.values():
        for msg in conv.get("content") or []:
            if not isinstance(msg, dict):
                continue
            at = _msg_ms(msg.get("at"))
            if at > last_active:
                last_active = at
            if msg.get("role") != "assistant":
                continue
            messages += 1
            tokens_in += int(msg.get("promptTokens") or 0)
            tokens_out += int(msg.get("tokens") or 0)
            tools = msg.get("tools") or []
            if isinstance(tools, list):
                tool_calls += len(tools)
            model = str(msg.get("model") or "").strip()
            if model:
                models[model] = models.get(model, 0) + 1

    size, files = _dir_bytes(root)
    return {
        "name": name,
        "projects": len(projects),
        "conversations": len(convs),
        "messages": messages,
        "toolCalls": tool_calls,
        "tokensIn": tokens_in,
        "tokensOut": tokens_out,
        "tokens": tokens_in + tokens_out,
        "models": models,
        "storageBytes": size,
        "storageFiles": files,
        "lastActive": last_active,
    }


def _day_key(ms: int) -> str:
    if not ms:
        return ""
    return time.strftime("%Y-%m-%d", time.localtime(ms / 1000))


def _registration_series(days: int = 30) -> Dict[str, Any]:
    """每日注册数(按本地日期), 兼给累计曲线。

    users.json 里的 createdAt 是 "年-月-日T时:分:秒" 的本地时间字符串,
    老账号可能缺失字段 —— 这种计入 unknown, 不伪造日期。
    """
    from datetime import date, timedelta

    users = _load_users()
    today = date.today()
    buckets: Dict[str, int] = {}
    for i in range(days - 1, -1, -1):
        buckets[(today - timedelta(days=i)).isoformat()] = 0
    unknown = 0
    for entry in users.values():
        raw = str((entry or {}).get("createdAt") or "")
        key = raw[:10]
        if len(key) == 10 and key[4] == "-" and key[7] == "-":
            if key in buckets:
                buckets[key] += 1
            continue
        unknown += 1
    rows = [{"date": k, "count": v} for k, v in buckets.items()]
    running = 0
    for row in rows:
        running += row["count"]
        row["cumulative"] = running
    peak = max((r["count"] for r in rows), default=0)
    return {
        "series": rows,
        "total": len(users),
        "newInWindow": sum(r["count"] for r in rows),
        "unknown": unknown,
        "peak": peak,
        "peakDate": next((r["date"] for r in rows if r["count"] == peak and peak), ""),
    }


def _cost_summary(names: List[str]) -> Dict[str, Any]:
    # 跨用户的 Token 与费用汇总: 直接用 science 里的 _sigma_usage(与设置页用量卡片同源),
    # 避免两处口径不一致; 取不到时回退到本模块的计数。
    total_tokens = 0
    total_cost = 0.0
    models: Dict[str, dict] = {}
    try:
        from .science import _sigma_usage
    except Exception:
        _sigma_usage = None
    for name in names:
        store = _read_json(os.path.join(_user_root(name), "projects.json"))
        convs = store.get("conversations") or {}
        if not convs:
            continue
        u = None
        if _sigma_usage is not None:
            try:
                u = _sigma_usage(convs)
            except Exception:
                u = None
        if isinstance(u, dict):
            total_tokens += int(u.get("totalTokens") or 0)
            total_cost += float(u.get("totalCostUsd") or 0.0)
            for m in u.get("models") or []:
                if not isinstance(m, dict):
                    continue
                key = str(m.get("model") or "?")
                agg = models.setdefault(
                    key, {"model": key, "tokens": 0, "costUsd": 0.0}
                )
                agg["tokens"] += int(m.get("totalTokens") or 0)
                agg["costUsd"] = round(
                    agg["costUsd"] + float(m.get("costUsd") or 0.0), 6
                )
            continue
        stats = _user_stats(name)
        total_tokens += stats["tokens"]
        for model, count in stats["models"].items():
            agg = models.setdefault(
                model, {"model": model, "tokens": 0, "costUsd": 0.0}
            )
            agg["tokens"] += count
    return {
        "totalTokens": total_tokens,
        "totalCostUsd": round(total_cost, 4),
        "models": sorted(models.values(), key=lambda m: m["tokens"], reverse=True)[:12],
        "priced": _sigma_usage is not None,
    }


def _all_user_names() -> List[str]:
    users = list(_load_users().keys())
    if _multi_user():
        root = os.path.join(_science_data_root(), "users")
        try:
            for entry in os.listdir(root):
                if os.path.isdir(os.path.join(root, entry)) and entry not in users:
                    users.append(entry)
        except OSError:
            pass
    return sorted(set(users))


def _series(days: int = 30) -> Dict[str, Any]:
    """近 N 天的时间序列: 会话新增、消息数、Token、工具调用."""
    from collections import OrderedDict

    today = time.time()
    buckets: "OrderedDict[str, dict]" = OrderedDict()
    for i in range(days - 1, -1, -1):
        key = time.strftime("%Y-%m-%d", time.localtime(today - i * 86400))
        buckets[key] = {
            "date": key,
            "conversations": 0,
            "messages": 0,
            "tokens": 0,
            "toolCalls": 0,
        }

    for name in _all_user_names():
        store = _read_json(os.path.join(_user_root(name), "projects.json"))
        for conv in (store.get("conversations") or {}).values():
            key = _day_key(_msg_ms(conv.get("createdAt")))
            if key in buckets:
                buckets[key]["conversations"] += 1
            for msg in conv.get("content") or []:
                if not isinstance(msg, dict) or msg.get("role") != "assistant":
                    continue
                key = _day_key(_msg_ms(msg.get("at")))
                if key not in buckets:
                    continue
                buckets[key]["messages"] += 1
                buckets[key]["tokens"] += int(msg.get("promptTokens") or 0) + int(
                    msg.get("tokens") or 0
                )
                tools = msg.get("tools") or []
                if isinstance(tools, list):
                    buckets[key]["toolCalls"] += len(tools)
    return {"days": days, "series": list(buckets.values())}


# ---------------------------------------------------------------- 路由


class _CreateUser(BaseModel):
    username: str
    password: str


class _ResetPassword(BaseModel):
    password: str


def register_admin_routes(router: APIRouter, *, ensure_user_data=None) -> None:
    """挂载管理接口. ``ensure_user_data`` 由 science.py 传入(建号后种子化用户目录)."""

    @router.get("/overview")
    async def overview(request: Request):
        """数据看板: 总量 + 近 30 天趋势 + 模型/工具分布."""
        names = _all_user_names()
        rows = [_user_stats(n) for n in names]
        models: Dict[str, int] = {}
        for row in rows:
            for model, count in row["models"].items():
                models[model] = models.get(model, 0) + count
        totals = {
            "users": len(names),
            "projects": sum(r["projects"] for r in rows),
            "conversations": sum(r["conversations"] for r in rows),
            "messages": sum(r["messages"] for r in rows),
            "toolCalls": sum(r["toolCalls"] for r in rows),
            "tokensIn": sum(r["tokensIn"] for r in rows),
            "tokensOut": sum(r["tokensOut"] for r in rows),
            "storageBytes": sum(r["storageBytes"] for r in rows),
        }
        series = _series(30)
        top = sorted(rows, key=lambda r: r["tokens"], reverse=True)[:8]
        traffic = ACCESS.summary(30)
        cost = _cost_summary(names)
        registrations = _registration_series(30)
        return {
            "registrations": registrations,
            "cost": cost,
            "traffic": traffic,
            "totals": totals,
            "series": series["series"],
            "models": sorted(
                [{"model": k, "messages": v} for k, v in models.items()],
                key=lambda x: x["messages"],
                reverse=True,
            )[:12],
            "users": top,
            "multiUser": _multi_user(),
        }

    @router.get("/users")
    async def list_users(request: Request):
        registry = _load_users()
        rows = []
        for name in _all_user_names():
            stats = _user_stats(name)
            entry = registry.get(name) or {}
            stats["createdAt"] = entry.get("createdAt") or ""
            stats["hasPassword"] = bool(entry.get("hash"))
            stats["admin"] = _is_admin(name)
            rows.append(stats)
        rows.sort(key=lambda r: r["lastActive"], reverse=True)
        return {"users": rows, "adminUsers": _admin_whitelist()}

    @router.post("/users")
    async def create_user(payload: _CreateUser, request: Request):
        name = str(payload.username or "").strip()
        if not _ACCOUNT_NAME.fullmatch(name):
            raise HTTPException(
                status_code=400, detail="用户名需 3-32 位字母、数字、- 或 _ 开头字母"
            )
        password = str(payload.password or "")
        # 与注册/改密共用同一套密码策略: 管理员建号也不该开出 123456
        from .science_auth import _weak_password_error

        weak = _weak_password_error(password)
        if weak:
            raise HTTPException(status_code=400, detail=weak)
        salt = secrets.token_bytes(16)
        # 与注册接口同理: PBKDF2 出事件循环, 锁只护 users.json 读改写
        digest = await asyncio.to_thread(_hash_password, password, salt)
        with _users_registry_guard():
            if name in _user_names():
                raise HTTPException(status_code=409, detail="用户名已存在")
            # 与自助注册同一条规矩: 11 位纯数字留给手机号验证码登录, 否则有人
            # 建一个号码形态的账号就等着接管真人的验证码登录
            from .science_otp import is_reserved_name as _is_reserved

            if _is_reserved(name):
                raise HTTPException(
                    status_code=400, detail="纯数字的 11 位账号名保留给手机号登录"
                )
            record = {
                "salt": salt.hex(),
                "hash": digest,
                "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            append_user_record(name, record)
        if ensure_user_data:
            try:
                ensure_user_data(name)
            except Exception:
                pass
        audit("user.create", actor=_cookie_user(request) or "", target=name)
        return {"user": {"name": name}}

    @router.post("/users/{name}/password")
    async def reset_password(name: str, payload: _ResetPassword, request: Request):
        password = str(payload.password or "")
        from .science_auth import _weak_password_error

        weak = _weak_password_error(password)
        if weak:
            raise HTTPException(status_code=400, detail=weak)
        salt = secrets.token_bytes(16)
        digest = await asyncio.to_thread(_hash_password, password, salt)
        with _users_registry_guard():
            users = _load_users()
            if name not in users:
                raise HTTPException(status_code=404, detail="用户不存在")
            record = dict(users[name])
            record["salt"] = salt.hex()
            record["hash"] = digest
            append_user_record(name, record)
        audit("user.reset_password", actor=_cookie_user(request) or "", target=name)
        return {"ok": True}

    @router.delete("/users/{name}")
    async def delete_user(name: str, request: Request, purge: bool = False):
        """删除账号. ``purge=true`` 同时删除其数据目录(默认保留, 便于误删恢复)."""
        if _is_admin(name) and _is_admin(_cookie_user(request) or ""):
            raise HTTPException(status_code=400, detail="不能删除管理员账号")
        with _users_registry_guard():
            users = _load_users()
            if name not in users:
                raise HTTPException(status_code=404, detail="用户不存在")
            append_user_record(name, None)  # record=None 即删除标记
        audit(
            "user.delete",
            actor=_cookie_user(request) or "",
            target=name,
            detail="purge=%s" % purge,
        )
        if purge:
            root = _user_root(name)
            data_dir = os.path.join(_science_data_root(), "users")
            target = _is_under_dir(root, data_dir) if _multi_user() else ""
            if target and os.path.isdir(target):
                shutil.rmtree(target, ignore_errors=True)
        return {"ok": True, "purged": bool(purge)}

    # ------------------------------------------------------------ 项目与会话

    @router.get("/projects")
    async def list_projects(request: Request, q: str = "", limit: int = 200):
        rows = []
        needle = (q or "").strip().lower()
        for name in _all_user_names():
            store = _read_json(os.path.join(_user_root(name), "projects.json"))
            convs = store.get("conversations") or {}
            for pid, proj in (store.get("projects") or {}).items():
                if not isinstance(proj, dict):
                    continue
                label = str(proj.get("name") or "")
                if needle and needle not in (label + " " + pid).lower():
                    continue
                own = [c for c in convs.values() if c.get("projectId") == pid]
                rows.append(
                    {
                        "user": name,
                        "id": pid,
                        "name": label,
                        "description": str(proj.get("description") or ""),
                        "conversations": len(own),
                        "updatedAt": proj.get("updatedAt") or 0,
                        "createdAt": proj.get("createdAt") or 0,
                    }
                )
        rows.sort(key=lambda r: r["updatedAt"] or 0, reverse=True)
        return {"projects": rows[: max(1, min(limit, 1000))]}

    @router.delete("/projects/{user}/{project_id}")
    async def delete_project(user: str, project_id: str, request: Request):
        path = os.path.join(_user_root(user), "projects.json")

        def _remove() -> None:
            with _PROJECT_STORE_LOCK:
                store = _read_json(path)
                projects = store.get("projects") or {}
                if project_id not in projects:
                    raise HTTPException(status_code=404, detail="项目不存在")
                projects.pop(project_id, None)
                for conv in (store.get("conversations") or {}).values():
                    if conv.get("projectId") == project_id:
                        conv["projectId"] = None
                try:
                    _atomic_write_json(path, store)
                except Exception as err:  # noqa: BLE001
                    raise HTTPException(status_code=500, detail=f"写入失败: {err}")

        await asyncio.to_thread(_remove)
        audit(
            "project.delete",
            actor=_cookie_user(request) or "",
            target=f"{user}/{project_id}",
        )
        return {"ok": True}

    @router.get("/conversations")
    async def list_conversations(
        request: Request, q: str = "", user: str = "", limit: int = 200
    ):
        needle = (q or "").strip().lower()
        rows = []
        names = [user] if user else _all_user_names()
        for name in names:
            store = _read_json(os.path.join(_user_root(name), "projects.json"))
            projects = store.get("projects") or {}
            for cid, conv in (store.get("conversations") or {}).items():
                if not isinstance(conv, dict):
                    continue
                title = str(conv.get("title") or "")
                if needle and needle not in (title + " " + cid).lower():
                    continue
                msgs = conv.get("content") or []
                rows.append(
                    {
                        "user": name,
                        "id": cid,
                        "title": title,
                        "projectId": conv.get("projectId"),
                        "projectName": str(
                            (projects.get(conv.get("projectId")) or {}).get("name")
                            or ""
                        ),
                        "messages": len(msgs) if isinstance(msgs, list) else 0,
                        "pinned": bool(conv.get("pinned")),
                        "archived": bool(conv.get("archived")),
                        "status": conv.get("status") or "done",
                        "createdAt": conv.get("createdAt") or 0,
                        "updatedAt": conv.get("updatedAt") or 0,
                    }
                )
        rows.sort(key=lambda r: r["updatedAt"] or 0, reverse=True)
        return {"conversations": rows[: max(1, min(limit, 1000))], "total": len(rows)}

    # ------------------------------------------------------------ 系统与模型

    @router.get("/system")
    async def system(request: Request):
        root = _science_data_root()
        root_size, root_files = _dir_bytes(root)
        users = _load_users()
        rows = []
        for name in _all_user_names():
            store = _read_json(os.path.join(_user_root(name), "models.json"))
            # models.json 落盘形态是 {providers: {id: {...}}, models: {id: {...}}};
            # 兼容历史/异常的数组形态
            providers = store.get("providers") or {}
            models = store.get("models") or {}
            if isinstance(providers, list):
                providers = {str(i): p for i, p in enumerate(providers)}
            if isinstance(models, list):
                models = {str(i): m for i, m in enumerate(models)}
            providers = [p for p in providers.values() if isinstance(p, dict)]
            models = [m for m in models.values() if isinstance(m, dict)]
            if not providers and not models:
                continue
            rows.append(
                {
                    "user": name,
                    "providers": [
                        {
                            "id": p.get("id"),
                            "name": p.get("name"),
                            "baseUrl": p.get("baseUrl"),
                            "source": p.get("source"),
                        }
                        for p in providers
                        if isinstance(p, dict)
                    ],
                    "models": [
                        {
                            "id": m.get("id"),
                            "model": m.get("model"),
                            "providerId": m.get("providerId"),
                        }
                        for m in models
                        if isinstance(m, dict)
                    ],
                }
            )
        from .science_common import _os_user

        return {
            "dataRoot": root,
            "storageBytes": root_size,
            "storageFiles": root_files,
            "accounts": len(users),
            "dataDirs": len(
                [n for n in _all_user_names() if os.path.isdir(_user_root(n))]
            ),
            "serviceUser": _os_user(),
            "multiUser": _multi_user(),
            "adminUsers": _admin_whitelist(),
            "adminConfigPath": _admin_config_path(),
            "modelStores": rows,
            "pythonFiles": sorted(
                [p.name for p in Path(os.path.dirname(__file__)).glob("science*.py")]
            ),
        }

    # ------------------------------------------------------------ 访问与运维

    @router.get("/traffic")
    async def traffic(request: Request, days: int = 30):
        """IP 访问统计: 总量、趋势、Top IP、UA 分布、时段分布."""
        return ACCESS.summary(max(1, min(days, 30)))

    @router.get("/audit")
    async def audit_log(request: Request, limit: int = 200):
        """管理操作审计(谁在什么时候改了什么)."""
        return {"events": audit_read(limit)}

    @router.get("/health")
    async def health(request: Request):
        """服务与主机健康: 内存、线程、负载、磁盘、版本、前端构建号."""
        return host_health()

    @router.post("/maintenance/orphans")
    async def orphan_dirs(request: Request):
        """列出没有账号的数据目录(注册残留/测试账号). 只报告, 不删除."""
        users = set(_load_users().keys())
        root = os.path.join(_science_data_root(), "users")
        rows = []
        try:
            for entry in sorted(os.listdir(root)):
                path = os.path.join(root, entry)
                if not os.path.isdir(path) or entry in users:
                    continue
                size, files = _dir_bytes(path)
                rows.append({"name": entry, "bytes": size, "files": files})
        except OSError:
            pass
        rows.sort(key=lambda r: r["bytes"], reverse=True)
        return {"orphans": rows, "total": len(rows)}

    # ------------------------------------------------------------ 管理身份
    # /me 已移到 build_admin_open_router(): 它必须让非管理员也拿到 200 +
    # {admin: false}(前端据此决定侧栏入口), 而本 router 的 admin_gate 会先
    # 返 403。这里不再注册同名路由, 否则两者会撞车。
