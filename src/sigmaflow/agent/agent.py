import re
import json
import time
import uuid
import copy
import base64
import random
import traceback
import threading
import contextvars
from typing import Any, Dict
import concurrent.futures
from rich import print
from openai import OpenAI
from rich.console import Console
from rich.markdown import Markdown
from rich.syntax import Syntax
from anthropic import Anthropic
from pathlib import Path
from functools import singledispatchmethod
from .tools import (
    TOOL_HANDLERS,
    skill_loader,
    Compactor,
    BG,
    MCP,
    get_session_scope,
    set_session_scope,
    set_session_workdir,
    bound_project_dir,
)
from .loop import (
    LOOP_END,
    LOOP_NEXT_TURN,
    LOOP_PROCEED,
    LOOP_TOOLS,
    LoopContext,
    run_agent_loop,
)
from .harness import GOAL
from .utils import KnightRiderStatus, extract_json
from .conf import *

# 静默工具 nudge: 连续调用多个工具(跨轮累计)不产出任何文字时, 注入一条滚动提醒让
# 模型向用户叙述进展(pi/dsh 式"先说明再行动"的工作风格, 底层无法强制,
# 但规律性提醒能把模型的叙述习惯拉回来)。与 max_turn-1 的 finalize 提示
# 同一形态(user 角色的 [System] 短消息)。
_SILENT_TURN_NUDGE_THRESHOLD = 10
_SILENT_TURN_NUDGE = (
    "[System] You have called tools for several turns in a row without "
    "explaining anything to the user. In your next response, FIRST write a "
    "short paragraph (in the user's language) describing what you are "
    "doing, what the results so far show, and what you plan next; THEN "
    "immediately CONTINUE the work by calling the next tools in the SAME "
    "response. The narration is an addition, not the end: the task is NOT "
    "finished, do not stop after explaining."
)
# nudge 后模型把说明当终点(纯文字收尾)时的复活指令: 只注入一次, 强制接续
_CONTINUE_AFTER_NUDGE = (
    "[System] Your last response explained the situation but stopped "
    "without doing the work. Continue the task NOW by calling the next "
    "tools in this response. Keep narrating briefly between calls; only "
    "stop when the original request is fully completed."
)


def _retry_after_seconds(err_text, cap=120):
    """从上游错误文本里提取网关建议的等待秒数(如 429 集群限流的 retry_after: 46)。

    openai SDK 的 RateLimitError 文本里带 JSON 详情; 取不到时返回 0, 调用方
    继续用自己的指数退避。上限封顶, 防异常大的值把会话卡死。"""
    mo = re.search(r"retry_after['\"]?\s*[:=]\s*(\d+)", str(err_text))
    return min(int(mo.group(1)), cap) if mo else 0


# 流中断类错误标记: 网关/LB 掐断已开始的 chunked 响应(httpx.RemoteProtocolError /
# httpcore.ReadError 等)。这类故障瞬态居多, 与限流/配额类不同, 重试策略更激进。
_STREAM_DROP_MARKERS = (
    "peer closed connection",
    "incomplete chunked read",
    "server disconnected",
    "connection reset",
    "remotedisconnect",
    "connection aborted",
)


def _is_stream_drop(err_text: str) -> bool:
    """判定错误是否属于流中断类(用于快速重试与请求瘦身)。"""
    low = str(err_text).lower()
    return any(m in low for m in _STREAM_DROP_MARKERS)


# 请求瘦身的截断尾标记: 判幂等用(已截断的结果不再二次截断)
_SLIMMED_TAIL = "[... result elided to shrink request after repeated stream drops]"


def _slim_tool_results(messages: list, keep_last: int = 12, cap: int = 800) -> int:
    """收紧历史工具结果以缩小上行请求体, 返回被截断的条数。

    场景: 超长会话(百余轮工具调用)的大请求被网关反复掐流, 全量重传只会同样
    失败。最近 keep_last 条工具结果保持原样(当前回合正在消费), 更早的截到
    cap 字。工具结果只截文本、不动 tool_call_id 配对, 对 API 形态合法;
    anthropic 格式的消息(content 为块列表)不受影响。原地修改, 同一列表重试
    时重复调用幂等(带尾标记的跳过)。"""
    tool_idx = [
        i
        for i, m in enumerate(messages)
        if isinstance(m, dict)
        and m.get("role") == "tool"
        and isinstance(m.get("content"), str)
    ]
    n = 0
    for i in tool_idx[: max(0, len(tool_idx) - keep_last)]:
        text = messages[i]["content"]
        if len(text) <= cap or text.endswith(_SLIMMED_TAIL):
            continue
        messages[i]["content"] = (
            text[:cap] + f"\n[... {len(text) - cap} chars omitted]" + _SLIMMED_TAIL
        )
        n += 1
    return n


def _inject_sysnote(on_tool, messages, info, msg_dict, text=None):
    """把注入的 [System] 提示消息同时同步给前端时间线(sysnote 块)。"""
    messages.append(msg_dict)
    info.setdefault("messages", []).append(msg_dict)
    if on_tool is not None:
        try:
            on_tool(
                {
                    "kind": "sysnote",
                    "text": str(
                        text if text is not None else msg_dict.get("content", "")
                    )[:1000],
                }
            )
        except Exception:
            pass


def _model_max_len(model_name: str) -> int:
    """模型最大上下文(tokens): 统一走 litellm 价格库, 查不到落到 131072。

    懒加载 litellm(重模块, 首次调用时导入一次); 服务端进程已在启动期
    warm 过 litellm, 这里通常零开销。
    """
    name = str(model_name or "").strip().lower()
    if not name:
        return 131072
    try:
        import litellm

        cost = getattr(litellm, "model_cost", None)
        entry = cost.get(name) if isinstance(cost, dict) else None
        if entry is None and isinstance(cost, dict):
            for prefix in ("openai/", "anthropic/", "azure/", "vertex_ai/"):
                entry = cost.get(prefix + name)
                if entry:
                    break
        if isinstance(entry, dict):
            for field in ("max_input_tokens", "max_tokens"):
                value = entry.get(field)
                if isinstance(value, (int, float)) and value > 0:
                    return int(value)
    except Exception:
        pass
    return 131072


# 超时命中标记: 与合法的 None/空串返回区分开
_TIMEOUT_HIT = object()


class _ToolError(str):
    """标记工具调用失败的错误文本; str 子类, 发给模型仍是普通字符串."""


def _call_with_timeout(fn, seconds, label):
    """Run fn under a cooperative wall-clock limit (dsh tool-call-timeout-policy style).

    超时后工作线程仍在后台跑(协作式, 无法硬杀), 但调用方立即拿到 _TIMEOUT_HIT,
    由调用方转成模型可读的结构化错误, 避免单个工具挂死整轮对话。
    """
    if not seconds or seconds <= 0:
        return fn()
    box = {}

    def _run():
        try:
            box["out"] = fn()
        except BaseException as e:  # noqa: BLE001
            box["err"] = e

    # 工具跑在新线程里: 不把当前上下文带过去, 请求级绑定(沙箱账号 / 会话作用域 /
    # run 上下文)在新线程里全是默认值 —— 命令沙箱会因此算不出 --user。
    ctx = contextvars.copy_context()
    t = threading.Thread(target=ctx.run, args=(_run,), daemon=True)
    t.start()
    t.join(seconds)
    if "out" in box:
        return box["out"]
    if "err" in box:
        raise box["err"]
    return _TIMEOUT_HIT


SYSTEM += skill_loader.get_descriptions()
SUBAGENT_SYSTEM += skill_loader.get_descriptions()
console = Console()


def _usage_cache_read(usage) -> int:
    """Cache-read tokens from a usage object across provider shapes.

    OpenAI 官方口径放 prompt_tokens_details.cached_tokens; 部分网关平铺
    cached_tokens / prompt_cache_hit_tokens, anthropic 为 cache_read_input_tokens。
    """
    for owner in (getattr(usage, "prompt_tokens_details", None), usage):
        if owner is None:
            continue
        for field in (
            "cached_tokens",
            "prompt_cache_hit_tokens",
            "cache_read_input_tokens",
        ):
            value = getattr(owner, field, None)
            if value:
                return int(value)
    return 0


def _shared_openai_client(base_url: str, api_key: str) -> OpenAI:
    """Reuse one OpenAI client (and its HTTP pool) per (base_url, api_key).

    每次请求新建 client 会每次重新建 TCP 连接, 网关侧按连接做负载均衡,
    换实例 = 原前缀缓存丢失(实测: 同 client 连发稳定命中 8704, 每次新建则必丢)。
    共享连接池并把 keepalive 拉长到 5 分钟, 跨请求钉住同一网关实例。
    """
    key = (base_url, api_key)
    client = _SHARED_OPENAI_CLIENTS.get(key)
    if client is None:
        import httpx

        http_sdk = httpx.Client(
            timeout=90.0,
            limits=httpx.Limits(max_keepalive_connections=16, keepalive_expiry=300.0),
        )
        client = OpenAI(
            base_url=base_url,
            api_key=api_key,
            http_client=http_sdk,
            timeout=90.0,
            max_retries=0,  # 不用 SDK 内置重试; 统一由 agent 循环重试三次
        )
        _SHARED_OPENAI_CLIENTS[key] = client
    return client


_SHARED_OPENAI_CLIENTS: Dict[tuple, OpenAI] = {}


class Agent:
    def __init__(
        self,
        method="anthropic",
        model=MODEL,
        system=SYSTEM,
        sub_system=SUBAGENT_SYSTEM,
        tools=TOOLS,
        sub_tools=CHILD_TOOLS,
        base_url=None,
        api_key=None,
        available_tools=None,
        retry=5,
        max_turn=1e10,
        nudge_threshold=None,
        max_model_len=None,
        tool_result_limit=30000,
        debug=False,
        support_tool=False,
        on_delta=None,
        on_tool=None,
        on_retry=None,
        on_usage=None,
        steer_poll=None,
        stop_poll=None,
    ):
        self.on_retry = on_retry  # 重试回调: 每次可重试失败后调用 on_retry({"attempt", "total", "error"})
        self.on_delta = on_delta  # 流式回调: 每收到一段增量文本时调用 on_delta(text)
        self.on_tool = on_tool  # 工具事件回调: on_tool({"kind": "call"|"result", "name": ..., ...})
        # 每轮模型调用后推送累计 usage, 前端流式期间即可更新输入 token
        self.on_usage = on_usage
        # steering 轮询(pi steer 语义): 返回排队中的用户插话文本列表;
        # agent 在"当前回合(工具批)结束、下一次模型调用前"注入, 不与
        # 在途回复并发。无 steer 能力的调用方保持 None(零行为变化)
        self.steer_poll = steer_poll
        # 轮次边界停止探测: 返回 True 时主循环立即退出(当前轮的 LLM 流/工具
        # 执行完成后才检查到, 故停止语义是"当前轮自然收尾 + 不再进入下一轮")
        self.stop_poll = stop_poll
        self.method = method
        self.model = model
        self.system = system
        self.sub_system = sub_system
        self.tools = tools
        self.sub_tools = sub_tools
        self.retry = retry
        self.max_turn = max_turn
        self.nudge_threshold = nudge_threshold
        # 传入者(web 模型配置的真实上下文窗)优先, 空则回落 litellm
        self.max_model_len = (
            int(max_model_len) if max_model_len else _model_max_len(model)
        )
        self.tool_result_limit = int(tool_result_limit)
        self.debug = debug
        self.support_tool = support_tool

        if self.support_tool:
            self.system += "\n\nNote: The agent is allowed to use tools. If the agent needs to use a tool, it should respond with a tool call in the format of <tool_call><function=tool_name><parameter=param_name>param_value</parameter></function></tool_call>. The agent should not provide any other text in its response when using a tool."

        # 时间块每个用户轮次都要刷新, 基线单独存一份避免累积拼接
        self._system_base = self.system

        match method:
            case "anthropic":
                self.client = Anthropic(
                    base_url=base_url or ANTHROPIC_BASE_URL, api_key=api_key or API_KEY
                )
                self.tools = [
                    t
                    for t in tools
                    if not available_tools or t["name"] in available_tools
                ]
            case "openai":
                # 共享连接池: 同 base/key 复用同连接, 钉住网关实例保住前缀缓存
                self.client = _shared_openai_client(
                    base_url or OPENAI_BASE_URL, api_key or API_KEY
                )
                tools = self._trans_anthropic_tools_to_openai(self.tools)
                self.tools = [
                    i
                    for i in tools
                    if not available_tools or i["function"]["name"] in available_tools
                ]
                self.sub_tools = self._trans_anthropic_tools_to_openai(sub_tools)
            case _:
                raise ValueError(f"Unsupported method: {method}")

        max_model_len = self.max_model_len  # 压缩触发分母与调用侧同源
        self.compactor = Compactor(
            TRANSCRIPT_DIR,
            self.client,
            max_model_len,
            model=self.model,
            on_event=lambda ev: (
                self.on_tool(ev) if getattr(self, "on_tool", None) else None
            ),
        )

        self.config = {
            "api_method": self.client.__class__.__name__,
            "base_url": self.client.base_url,
            "api_key": self.client.api_key,
            "max_model_len": max_model_len,
            "tools": self.tools,
        }

    def _drain_steer(self) -> list:
        """取走全部排队中的 steering 消息; 轮询器异常时静默为空。"""
        if self.steer_poll is None:
            return []
        try:
            items = self.steer_poll() or []
        except Exception:
            return []
        return [str(t) for t in items if str(t or "").strip()]

    def _inject_steer(self, messages: list, info: dict) -> bool:
        """把排队的插话追加为 user 消息; 有注入返回 True。"""
        _steered = self._drain_steer()
        if not _steered:
            return False
        for _st in _steered:
            messages.append({"role": "user", "content": _st})
            info.setdefault("messages", []).append({"role": "user", "content": _st})
        return True

    def _time_block(self) -> str:
        """Return the per-turn clock context appended after the system prompt."""
        try:
            weekdays = [
                "Monday",
                "Tuesday",
                "Wednesday",
                "Thursday",
                "Friday",
                "Saturday",
                "Sunday",
            ]
            now = time.localtime()
            return (
                "\n\n# Current time\n"
                # 分钟粒度: 秒级时间戳让每次请求的 system 前缀必变, 完全阻断网关的
                # prompt 前缀缓存(跨请求永不命中); 分钟级同样是可靠的“现在”语义
                f"- Now: {time.strftime('%Y-%m-%d %H:%M', now)} ({weekdays[now.tm_wday]})\n"
                f"- Timezone: {time.strftime('%Z', now)} (UTC{time.strftime('%z', now)})\n"
                "- Use this as the current time when interpreting relative dates or "
                "durations from the user. Ask when time zone provenance is unclear."
            )
        except Exception:
            return ""

    def print_info(self, subagent=False):
        k = self.client.api_key or "*****"
        tools = CHILD_TOOLS if subagent else self.tools
        lines = [
            f"{Prompt.Baseurl}{self.client.base_url}",
            f"{Prompt.APIkey}{k[:5]}{'*' * (len(k) - 10)}{k[-5:]}",
            f"{Prompt.Model}[green]{self.model}[/]",
            f"{Prompt.System}{self.system if not subagent else SUBAGENT_SYSTEM}",
            f"{Prompt.MCP}{','.join(f'{k}: {v}' for k, v in MCP.meta.items()) if MCP.meta else None}",
            f"{Prompt.ToolList}{' | '.join(t['name'] if 'name' in t else t['function']['name'] for t in tools)} [{len(tools)}]",
            f"{Prompt.Config}API Method: {self.client.__class__.__name__}, Max Tokens: {MAX_TOKENS}, Compact {{threshhold: {COMPACT_THRESHOLD}, summary token: {COMPACT_TOKENS}, tool keep: {KEEP_RECENT_TOOL}}}",
        ]
        if not subagent:
            lines.append(Prompt.Tips)

        for line in lines:
            print(line)

        return lines

    @singledispatchmethod
    def __call__(
        self,
        messages: list,
        tools=None,
        subagent=False,
        print_inp=False,
        is_print=True,
        show_processing=True,
        max_turn=None,
        on_delta=None,
    ) -> dict:
        """单入口不变(str 重载仍在类体末尾)。

        P2 起 __call__ 只做装配: 构造 LoopContext 后交 run_agent_loop 驱动
        阶段管线(设计 §6.1); loop 可被 mod 整体替换(experimental)。
        """
        lc = self._loop_setup(
            messages,
            tools,
            subagent,
            print_inp,
            is_print,
            show_processing,
            max_turn,
            on_delta,
        )
        return run_agent_loop(self, lc)

    # ------------------------------------------------------------ loop 阶段
    # 阶段方法: 逐字搬移自原 __call__, 共享态经 lc; 控制流返回 LOOP_* 常量。
    # LOOP_PROCEED=继续, LOOP_NEXT_TURN=下一轮, LOOP_END=结束, LOOP_TOOLS=放行工具分发。

    def _stage_turn_begin(self, lc):
        """阶段 1: 停止探测 → steer① → 压缩 → system 补插 → 后台通知。"""
        messages = lc.messages
        info = lc.info
        # 用户停止探测(轮次边界): 置位后当前轮收尾即退出, 不再发起下一轮
        try:
            _user_stopped = bool(self.stop_poll()) if self.stop_poll else False
        except Exception:
            _user_stopped = False
        if _user_stopped:
            info["stopped"] = True
            return LOOP_END
        # steering 注入点①: 上一回合的工具批已执行完、下一次模型调用
        # 尚未发出 —— 排队插话在此进入上下文, 成为下一段回复的输入
        self._inject_steer(messages, info)
        from .loop import feature_enabled

        if feature_enabled("compaction", lc.user):
            messages[:] = self.compactor.auto_compact(
                messages, force=lc.manual_compact, context_ratio=lc.ratio
            )
        elif lc.manual_compact:
            # core-compaction 停用时手动压缩也不静默: 明确告知走不通
            _inject_sysnote(
                self.on_tool,
                messages,
                info,
                {
                    "role": "user",
                    "content": "[System] Compaction is disabled by mod core-compaction.",
                },
            )
            lc.manual_compact = False
        # 压缩发生时同步通知前端: 前端丢弃被摘要的轮次并渲染摘要卡(pi CompactionEntry)
        cmeta = getattr(self.compactor, "last_meta", None)
        if cmeta and isinstance(cmeta, dict) and cmeta.get("applied"):
            info["compaction"] = {k: v for k, v in cmeta.items() if k != "text"}
            if self.on_tool is not None:
                try:
                    self.on_tool(
                        {
                            "kind": "compact",
                            "removed": cmeta.get("removed"),
                            "dropOldIdx": cmeta.get("dropOldIdx", -1),
                            "kept": cmeta.get("kept"),
                            "tokensBefore": cmeta.get("tokens_before"),
                            "transcript": cmeta.get("transcript"),
                            "text": cmeta.get("text"),
                        }
                    )
                except Exception:
                    pass
            # 压缩对模型也要显式宣告: 只给摘要不给说明时, 模型可能把截断的
            # 上下文当成会话本就如此, 重复已完成工作或答非所问。
            # 仅注入 messages 不发前端事件: 用户側的"压缩会话"等待卡承担全部呈现
            _compact_note = {
                "role": "user",
                "content": (
                    "[System] Conversation history was just compacted: "
                    "earlier turns were replaced by the summary above "
                    "(marked [Conversation compressed]). Continue the "
                    "current task from that summary; do not redo work "
                    "that is already recorded."
                ),
            }
            messages.append(_compact_note)
            info.setdefault("messages", []).append(_compact_note)
        # 压缩只收缩上下文(摘要卡追加尾部), 原本占头部的 system 消息可能被
        # 摘要吞掉: 每轮压缩后都补插一次, 与函数开头的装配保持一致
        if messages[0]["role"] != "system":
            messages.insert(
                0,
                {
                    "role": "system",
                    "content": self.system if not lc.subagent else self.sub_system,
                },
            )
        lc.manual_compact = False

        lc.notifs = BG.drain_notifications()
        if lc.notifs and messages:
            for n in lc.notifs:
                lc.print(
                    f"{Prompt.Bgtask}Task ID: {n['task_id']}, Status: {n['status']}, Result: {n['result']}"
                )
            notif_text = "\n".join(
                f"[bg:{n['task_id']}] {n['status']}: {n['result']}" for n in lc.notifs
            )
            _bg_msg = {
                "role": "user",
                "content": f"<background-results>\n{notif_text}\n</background-results>",
            }
            _inject_sysnote(self.on_tool, messages, info, _bg_msg)
            messages.append(
                {"role": "assistant", "content": "Noted background results."}
            )

        lc.knight_rider = (
            KnightRiderStatus("", width=11, color="#5c9cf5", fps=30)
            if lc.is_print and lc.show_processing and not self.debug
            else None
        )

    def _stage_llm_call(self, lc):
        """阶段 2: 带重试的模型调用(anthropic 流式 / openai 双形态)。"""
        messages = lc.messages
        info = lc.info
        lc.tried = 0
        while lc.tried < self.retry:
            try:
                if lc.knight_rider:
                    lc.knight_rider.start()
                start_time = time.time()
                match self.method:
                    case "anthropic":
                        # 流式优先: ThinkingEvent/TextEvent 边到边推 on_delta,
                        # 终态由 get_final_message 聚合(usage/stop_reason/内容块
                        # 与非流式完全同构, 下游逻辑零改动); SDK 不支持 stream
                        # 上下文管理器时回退非流式并整段补发
                        _streamed = [False]

                        def _anthropic_call():
                            try:
                                with self.client.messages.stream(
                                    model=self.model,
                                    system=self.system,
                                    messages=messages,
                                    tools=lc.usable_tools,
                                    max_tokens=MAX_TOKENS,
                                ) as _stream:
                                    _streamed[0] = True
                                    for _ev in _stream:
                                        _t = type(_ev).__name__
                                        if self.on_delta is not None:
                                            if _t == "ThinkingEvent" and getattr(
                                                _ev, "thinking", ""
                                            ):
                                                self.on_delta(None, _ev.thinking)
                                            elif _t == "TextEvent" and getattr(
                                                _ev, "text", ""
                                            ):
                                                self.on_delta(_ev.text)
                                    return _stream.get_final_message()
                            except TypeError:
                                return self.client.messages.create(
                                    model=self.model,
                                    system=self.system,
                                    messages=messages,
                                    tools=lc.usable_tools,
                                    max_tokens=MAX_TOKENS,
                                )

                        lc.response = _anthropic_call()
                        lc.response.content = sorted(
                            lc.response.content,
                            key=lambda x: 0 if x.type == "thinking" else 1,
                        )
                        # 回退路径(未走流式)整段补发思考/正文, 保证服务端聊天
                        # 管线(science 的 stream_chat)总能收到增量事件
                        if self.on_delta is not None and not _streamed[0]:
                            for _blk in lc.response.content:
                                if getattr(_blk, "type", "") == "thinking":
                                    if getattr(_blk, "thinking", ""):
                                        self.on_delta(None, _blk.thinking)
                                elif getattr(_blk, "type", "") == "text":
                                    if getattr(_blk, "text", ""):
                                        self.on_delta(_blk.text)
                        info["cost_tokens"] += (
                            lc.response.usage.input_tokens
                            + lc.response.usage.output_tokens
                        )
                        info["prompt_tokens"] += (
                            getattr(lc.response.usage, "input_tokens", 0) or 0
                        )
                        info["completion_tokens"] += (
                            getattr(lc.response.usage, "output_tokens", 0) or 0
                        )
                        info["last_prompt_tokens"] = (
                            getattr(lc.response.usage, "input_tokens", 0) or 0
                        )
                        info["cache_read_tokens"] += _usage_cache_read(
                            lc.response.usage
                        )
                        messages.append(
                            {"role": "assistant", "content": lc.response.content}
                        )
                        info["messages"].append(
                            {
                                "role": "assistant",
                                "content": [i.dict() for i in lc.response.content],
                            }
                        )
                    case "openai" if self.on_delta is not None:
                        # 流式路径: 逐块推送增量文本/思考, 同时累积完整响应供后续逻辑使用。
                        # 支持工具调用: 增量聚合 tool_calls 分片, 聚合结果走与非流式
                        # 分支相同的工具执行路径。
                        class _DeltaMsg:
                            # 动态聚合的流式响应壳: 字段在流过程中逐个赋值
                            content: Any = None
                            tool_calls: Any = None
                            usage: Any = None
                            choices: Any = None

                        class _DeltaUsage:
                            def __init__(self):
                                self.total_tokens = 0
                                self.prompt_tokens = 0
                                self.completion_tokens = 0
                                self.prompt_tokens_details: Any = None

                        class _ToolCall:
                            def __init__(self, id, name, arguments):
                                self.id, self.type = id, "function"
                                self.function = type(
                                    "F", (), {"name": name, "arguments": arguments}
                                )()

                        response_text_parts: list[Any] = []
                        tool_calls_acc: list = []
                        # 思考按轮聚合: reasoning_parts 是跨轮扁平流, 没有轮次边界;
                        # think_acc 把本轮思考挂到 info 记录上, 兜底归档的块时间线
                        # 才能按「每轮先思考后工具」交错还原
                        think_acc: list = []
                        think_key = None
                        usage = _DeltaUsage()
                        stream_kwargs = {
                            "stream": True,
                            "stream_options": {"include_usage": True},
                        }
                        if lc.usable_tools:
                            stream_kwargs |= {
                                "tools": lc.usable_tools,
                                "tool_choice": "auto",
                            }
                        try:
                            _stream = self.client.chat.completions.create(
                                model=self.model,
                                messages=messages,
                                max_tokens=MAX_TOKENS,
                                **stream_kwargs,
                            )
                        except Exception:
                            # 部分兼容网关不支持 stream_options, 去掉后重试
                            _fallback = dict(stream_kwargs)
                            _fallback.pop("stream_options", None)
                            _stream = self.client.chat.completions.create(
                                model=self.model,
                                messages=messages,
                                max_tokens=MAX_TOKENS,
                                **_fallback,
                            )
                        # 空流检测: 部分网关(deepseek/pjlab)对 stream_options 返回无 deltas 的流
                        # (HTTP 200 但 completion=1 token 直接收 eos) — 此时去掉 stream_options 重发一次。
                        _had_content = False
                        for chunk in _stream:
                            if getattr(chunk, "usage", None):
                                usage.total_tokens = (
                                    getattr(chunk.usage, "total_tokens", 0) or 0
                                )
                                usage.prompt_tokens = (
                                    getattr(chunk.usage, "prompt_tokens", 0) or 0
                                )
                                usage.completion_tokens = (
                                    getattr(chunk.usage, "completion_tokens", 0) or 0
                                )
                                # 缓存字段引用透传: 手工壳只拷标准三字段会丢
                                # prompt_tokens_details, 网关(http cache 命中)的上报无处可取
                                _ptd = getattr(
                                    chunk.usage, "prompt_tokens_details", None
                                )
                                if _ptd is not None:
                                    usage.prompt_tokens_details = _ptd
                            choices = getattr(chunk, "choices", None)
                            if not choices:
                                continue
                            delta = choices[0].delta
                            think = getattr(
                                delta, "reasoning_content", None
                            ) or getattr(delta, "reasoning", None)
                            if think:
                                _had_content = True
                                # 同一条流内来源字段恒定, 以首个 chunk 判定
                                if think_key is None:
                                    think_key = (
                                        "reasoning_content"
                                        if getattr(delta, "reasoning_content", None)
                                        else "reasoning"
                                    )
                                think_acc.append(think)
                                info.setdefault("reasoning_parts", []).append(think)
                                try:
                                    self.on_delta(None, think)
                                except Exception:
                                    pass
                            piece = getattr(delta, "content", None)
                            if piece:
                                _had_content = True
                                response_text_parts.append(piece)
                                try:
                                    self.on_delta(piece)
                                except Exception:
                                    pass
                            for tc in getattr(delta, "tool_calls", None) or []:
                                _had_content = True
                                if tc.index is None:
                                    tc.index = len(tool_calls_acc)
                                while len(tool_calls_acc) <= tc.index:
                                    tool_calls_acc.append(
                                        {
                                            "id": None,
                                            "type": "function",
                                            "function": {
                                                "name": "",
                                                "arguments": "",
                                            },
                                        }
                                    )
                                if tc.id:
                                    tool_calls_acc[tc.index]["id"] = tc.id
                                if getattr(tc.function, "name", None):
                                    tool_calls_acc[tc.index]["function"]["name"] += (
                                        tc.function.name
                                    )
                                if getattr(tc.function, "arguments", None):
                                    tool_calls_acc[tc.index]["function"][
                                        "arguments"
                                    ] += tc.function.arguments
                        if not _had_content and stream_kwargs.get("stream_options"):
                            # 空流(无 deltas 无 tool_calls)且带了 stream_options: 认定网关不支持,
                            # 去掉后重发一次; usage 由不含 stream_options 的路径无法获得, 保持 0。
                            try:
                                _stream.close()
                            except Exception:
                                pass
                            _fallback = dict(stream_kwargs)
                            _fallback.pop("stream_options", None)
                            _stream = self.client.chat.completions.create(
                                model=self.model,
                                messages=messages,
                                max_tokens=MAX_TOKENS,
                                **_fallback,
                            )
                            stream_kwargs = _fallback
                            _had_content = False
                            for chunk in _stream:
                                if getattr(chunk, "usage", None):
                                    usage.total_tokens = (
                                        getattr(chunk.usage, "total_tokens", 0) or 0
                                    )
                                    usage.prompt_tokens = (
                                        getattr(chunk.usage, "prompt_tokens", 0) or 0
                                    )
                                    usage.completion_tokens = (
                                        getattr(chunk.usage, "completion_tokens", 0)
                                        or 0
                                    )
                                choices = getattr(chunk, "choices", None)
                                if not choices:
                                    continue
                                delta = choices[0].delta
                                think = getattr(
                                    delta, "reasoning_content", None
                                ) or getattr(delta, "reasoning", None)
                                if think:
                                    if think_key is None:
                                        think_key = (
                                            "reasoning_content"
                                            if getattr(delta, "reasoning_content", None)
                                            else "reasoning"
                                        )
                                    think_acc.append(think)
                                    info.setdefault("reasoning_parts", []).append(think)
                                    try:
                                        self.on_delta(None, think)
                                    except Exception:
                                        pass
                                piece = getattr(delta, "content", None)
                                if piece:
                                    response_text_parts.append(piece)
                                    try:
                                        self.on_delta(piece)
                                    except Exception:
                                        pass
                                for tc in getattr(delta, "tool_calls", None) or []:
                                    if tc.index is None:
                                        tc.index = len(tool_calls_acc)
                                    while len(tool_calls_acc) <= tc.index:
                                        tool_calls_acc.append(
                                            {
                                                "id": None,
                                                "type": "function",
                                                "function": {
                                                    "name": "",
                                                    "arguments": "",
                                                },
                                            }
                                        )
                                    if tc.id:
                                        tool_calls_acc[tc.index]["id"] = tc.id
                                    if getattr(tc.function, "name", None):
                                        tool_calls_acc[tc.index]["function"][
                                            "name"
                                        ] += tc.function.name
                                    if getattr(tc.function, "arguments", None):
                                        tool_calls_acc[tc.index]["function"][
                                            "arguments"
                                        ] += tc.function.arguments
                        info["cost_tokens"] += usage.total_tokens
                        info["prompt_tokens"] += usage.prompt_tokens or 0
                        info["completion_tokens"] += usage.completion_tokens or 0
                        info["cache_read_tokens"] += _usage_cache_read(usage)
                        # 最后一轮当次 prompt: 反映单次请求的真实窗口占用(累计值是多轮求和)
                        info["last_prompt_tokens"] = usage.prompt_tokens or 0
                        lc.msg = _DeltaMsg()
                        lc.msg.content = "".join(response_text_parts)
                        lc.msg.tool_calls = [
                            _ToolCall(
                                t["id"],
                                t["function"]["name"],
                                t["function"]["arguments"],
                            )
                            for t in tool_calls_acc
                        ] or None
                        # 空响应校验在写回 messages 之前: 空轮次不能进入历史,
                        # 否则重试时发回"空 assistant 消息"会触发上游 400。
                        if not lc.msg.tool_calls and not (lc.msg.content or "").strip():
                            raise ValueError(
                                "Model returned an empty response (no content, no tool calls)"
                            )
                        _think_txt = "".join(think_acc) or None
                        if lc.msg.tool_calls:
                            # 与非流式分支一致: 工具调用轮的 assistant 消息要写回 messages,
                            # 供下一轮连同 tool 结果一起发送
                            m = {"role": "assistant"}
                            if lc.msg.content and lc.msg.content.strip():
                                m["content"] = lc.msg.content
                            m["tool_calls"] = tool_calls_acc
                            messages.append(m)
                            # 思考只进记录副本, 不改写上行请求形态, 网关兼容零风险
                            info["messages"].append(
                                {**m, think_key: _think_txt}
                                if _think_txt and think_key
                                else m
                            )
                        elif _think_txt:
                            info["last_reasoning"] = _think_txt
                        lc.response = _DeltaMsg()
                        lc.response.usage = usage
                        lc.response.choices = [_DeltaMsg()]
                        lc.response.choices[0].message = lc.msg
                    case "openai":
                        tool_param = (
                            {"tools": lc.usable_tools, "tool_choice": "auto"}
                            if lc.usable_tools
                            else {}
                        )
                        lc.response = self.client.chat.completions.create(
                            model=self.model,
                            messages=messages,
                            max_tokens=MAX_TOKENS,
                            **tool_param,
                        )
                        if isinstance(lc.response, str) or not hasattr(
                            lc.response, "usage"
                        ):
                            raise ValueError(
                                f"Unexpected response from provider: {str(lc.response)[:200]}"
                            )
                        info["cost_tokens"] += (
                            getattr(lc.response.usage, "total_tokens", 0)
                            if lc.response.usage
                            else 0
                        )
                        info["prompt_tokens"] += (
                            getattr(lc.response.usage, "prompt_tokens", 0)
                            if lc.response.usage
                            else 0
                        )
                        info["last_prompt_tokens"] = (
                            getattr(lc.response.usage, "prompt_tokens", 0)
                            if lc.response.usage
                            else 0
                        )
                        info["cache_read_tokens"] += (
                            _usage_cache_read(lc.response.usage)
                            if lc.response.usage
                            else 0
                        )
                        info["completion_tokens"] += (
                            getattr(lc.response.usage, "completion_tokens", 0)
                            if lc.response.usage
                            else 0
                        )
                        assert lc.response.choices is not None, (
                            f"Response is None: {lc.response}"
                        )
                        lc.msg = lc.response.choices[0].message
                        # 与流式分支一致: 空轮次不进入历史, 直接触发重试。
                        if (
                            not getattr(lc.msg, "tool_calls", None)
                            and not (getattr(lc.msg, "content", None) or "").strip()
                        ):
                            raise ValueError(
                                "Model returned an empty response (no content, no tool calls)"
                            )
                        m = {"role": "assistant"}
                        if lc.msg.content and lc.msg.content.strip():
                            m["content"] = lc.msg.content
                        if lc.msg.tool_calls:
                            m["tool_calls"] = [t.dict() for t in lc.msg.tool_calls]
                        messages.append(m)
                        if (
                            r := lc.msg.reasoning_content
                            if hasattr(lc.msg, "reasoning_content")
                            else None
                        ):
                            if lc.msg.tool_calls:
                                m["reasoning_content"] = r
                                info["messages"].append(m)
                            else:
                                info["messages"].append(m | {"reasoning_content": r})
                        elif (
                            r := lc.msg.reasoning
                            if hasattr(lc.msg, "reasoning")
                            else None
                        ):
                            if lc.msg.tool_calls:
                                m["reasoning"] = r
                                info["messages"].append(m)
                            else:
                                info["messages"].append(m | {"reasoning": r})
                        else:
                            info["messages"].append(m)

                lc.cost_time = time.time() - start_time
                if lc.knight_rider:
                    lc.knight_rider.stop()
                info["error"] = None
                return LOOP_PROCEED
            except Exception as e:
                if lc.knight_rider:
                    lc.knight_rider.stop()
                console.print(f"{Prompt.Error}[red]{e}[/]")
                info["error"] = str(e)
                if any([e in info["error"] for e in API_ERRORS]):
                    lc.tried = self.retry
                else:
                    lc.tried += 1
                    if lc.tried < self.retry:
                        # 流中断类错误(网关/LB 掐断已开始的 chunked 响应,
                        # 如 pjlab 的 peer closed): 多为瞬时故障,
                        # 前两次 1.5s/4s 快速重试命中率最高;
                        # 之后回落到指数退避(约 5s/15s/45s/135s/300s, 封顶 300s)加随机抖动。
                        # 网关明确给了 retry_after(如集群 RPM 限流 429, 常见 40~60s)时
                        # 尊重之: 按自己的短退避只会连吃 429 烧光重试次数。
                        _dropped = _is_stream_drop(str(e))
                        if _dropped and lc.tried <= 2:
                            _backoff = 1.5 if lc.tried == 1 else 4.0
                        else:
                            _backoff = min(300, 5 * 3 ** (lc.tried - 1))
                        _backoff = max(_backoff, _retry_after_seconds(str(e)))
                        # 同一大请求反复被掐流(第 3 次起): 上行体积过大是慢性诱因
                        # (长会话+多轮工具结果, 每次重试全量重传只会同样被掐),
                        # 收紧历史工具结果(最近 12 条保持原样, 更早的截到 800 字)
                        # 缩小请求体再试; 新连接重传小请求往往就能活。
                        if _dropped and lc.tried >= 3:
                            _slimmed = _slim_tool_results(lc.messages, 12, 800)
                            if _slimmed > 0:
                                console.print(
                                    f"{Prompt.Warning}stream dropped repeatedly; "
                                    f"trimmed {_slimmed} old tool results "
                                    f"to shrink the request"
                                )
                        # 只对还会重试的失败发通知; UI 显示第 N 次失败、原因与
                        # 等待倒计时(wait 为本次退避秒数)
                        if self.on_retry is not None:
                            try:
                                self.on_retry(
                                    {
                                        "attempt": lc.tried,
                                        "total": self.retry,
                                        "error": str(e)[:200],
                                        "wait": int(_backoff),
                                    }
                                )
                            except Exception:
                                pass
                        time.sleep(_backoff + random.uniform(0, 2))
                    if lc.tried == self.retry:
                        console.print(f"{Prompt.Error}{traceback.format_exc()}")
        else:
            return LOOP_END

    def _stage_settle(self, lc):
        """阶段 3: 终文判定(后台等待/steer②/goal/nudge)或放行工具分发。"""
        messages = lc.messages
        info = lc.info
        match self.method:
            case "anthropic":
                if lc.response.stop_reason != "tool_use":
                    if (
                        "qwen" in self.model.lower()
                        and (t := lc.response.content[-1].text.strip())
                        and "<tool_call>" in t
                        and "</tool_call>" in t
                    ):
                        lc.response.content = self._parse_to_anthropic_toolcall(t)
                        lc.response.stop_reason = "tool_use"
                    else:
                        for block in lc.response.content:
                            if block.type == "text":
                                md = Markdown(block.text)
                                lc.print(f"{Prompt.Assistant}")
                                lc.print(md)
                                info["last_response"] = block.text
                            elif block.type == "thinking":
                                lc.print(
                                    f"{Prompt.Assistant}[dim][italic]thinking[/]\n{block.thinking}[/]"
                                )
                            else:
                                lc.print(f"{Prompt.Assistant}{block}")

                        lc.ratio = (
                            lc.response.usage.input_tokens
                            + lc.response.usage.output_tokens
                        ) / lc.max_model_len
                        lc.print(
                            f"{Prompt.Tokens}inp: {lc.response.usage.input_tokens}, out: {lc.response.usage.output_tokens}, time: {lc.cost_time:.2f}s, {lc.response.usage.output_tokens / lc.cost_time:.2f} tokens/s, tools: {sum(not i[-1].startswith('Error:') for i in info['used_tools'])}/{len(info['used_tools'])}, skills: {sum(not i[-1].startswith('Error:') for i in info['used_skills'])}/{len(info['used_skills'])}, context: {Prompt.RedLine * round(lc.ratio * 10)}{Prompt.BlueLine * (10 - round(lc.ratio * 10))} {lc.ratio:.1%}"
                        )

                        if not BG.is_finished or BG._notification_queue:
                            with KnightRiderStatus(
                                "run background tasks",
                                width=11,
                                color="#fbd367",
                                fps=30,
                            ):
                                while not BG.is_finished:
                                    time.sleep(0.1)
                            return LOOP_NEXT_TURN

                        if lc.response.stop_reason == "max_tokens" or (
                            info["last_response"] is None
                            and lc.response.usage.output_tokens == MAX_TOKENS
                        ):
                            console.print(f"{Prompt.Error}[red]Max tokens reached[/]")
                            info["error"] = (
                                "Max tokens reached, output may be incomplete"
                            )

                        # steering 注入点②: 模型已给出终文, 但队列里有用户
                        # 插话 —— 排队消息要求再一次响应(pi: queued message
                        # requires another response), 不允许终文吞掉插话
                        if self._inject_steer(messages, info):
                            return LOOP_NEXT_TURN

                        # s17 goal stop hook: 模型停止调工具不等于目标达成,
                        # 有活跃 goal 时先让独立评估器判定, 未达成则注入提示继续下一轮
                        _goal_action, _goal_reason = GOAL.evaluate_after_turn(
                            messages, background_running=not BG.is_finished
                        )
                        if _goal_action in ("block", "error"):
                            _goal_msg = {
                                "role": "user",
                                "content": (
                                    "[Goal still active]\n"
                                    f"Condition: {GOAL.active['condition'] if GOAL.active else ''}\n"
                                    f"Evaluator: {_goal_action}: {_goal_reason}\n"
                                    "Continue working and surface the missing evidence."
                                ),
                            }
                            _inject_sysnote(self.on_tool, messages, info, _goal_msg)
                            return LOOP_NEXT_TURN

                        if lc.nudge_armed > 0:
                            # nudge 复活: 模型把说明写成了终点, 强制接续一次
                            _inject_sysnote(
                                self.on_tool,
                                messages,
                                info,
                                {"role": "user", "content": _CONTINUE_AFTER_NUDGE},
                            )
                            lc.nudge_armed = 0
                            return LOOP_NEXT_TURN

                        return LOOP_END
            case "openai":
                if (
                    r := lc.msg.reasoning_content
                    if hasattr(lc.msg, "reasoning_content")
                    else (lc.msg.reasoning if hasattr(lc.msg, "reasoning") else None)
                ):
                    lc.print(f"{Prompt.Assistant}[dim][italic]thinking[/]\n{r}[/]")

                # content 可能为 None(deepseek 只回 reasoning/工具调用时给 content:null), 统一安全化
                content_txt = lc.msg.content or ""
                if not lc.msg.tool_calls:
                    if (
                        "qwen" in self.model.lower()
                        and content_txt
                        and "<tool_call>" in content_txt
                        and content_txt.endswith("</tool_call>")
                    ):
                        lc.msg.tool_calls = self._parse_to_openai_toolcall(content_txt)
                    elif (
                        "intern" in self.model.lower()
                        and content_txt
                        and (
                            "```tool" in content_txt or '"tool_calls": [' in content_txt
                        )
                    ):
                        lc.msg.tool_calls = self._parse_intern_to_openai_toolcall(
                            content_txt
                        )
                    elif self.support_tool and (
                        (
                            "<tool_call>" in content_txt
                            and content_txt.endswith("</tool_call>")
                        )
                        or ("｜DSML｜invoke" in content_txt)
                    ):
                        lc.msg.tool_calls = self._parse_to_openai_toolcall(content_txt)
                    else:
                        # 空响应(无内容也无工具调用)视为可重试失败: 提供商偶发提前断流时
                        # 原实现把空串当最终回复返回, 上层只报"模型没有返回内容"且不重试。
                        if not content_txt.strip():
                            raise ValueError(
                                "Model returned an empty response (no content, no tool calls)"
                            )
                        lc.print(f"{Prompt.Assistant}{content_txt}")
                        info["last_response"] = content_txt

                        _usage = (
                            lc.response.usage
                            if hasattr(lc.response.usage, "total_tokens")
                            else None
                        )
                        lc.ratio = (
                            _usage.total_tokens / lc.max_model_len if _usage else 0
                        )
                        lc.print(
                            f"{Prompt.Tokens}inp: {_usage.prompt_tokens if _usage else '?'}, out: {_usage.completion_tokens if _usage else '?'}, time: {lc.cost_time:.2f}s, {(_usage.completion_tokens or 0) / lc.cost_time if _usage else 0:.2f} tokens/s, tools: {sum(not i[-1].startswith('Error:') for i in info['used_tools'])}/{len(info['used_tools'])}, skills: {sum(not i[-1].startswith('Error:') for i in info['used_skills'])}/{len(info['used_skills'])}, context: {Prompt.RedLine * round(lc.ratio * 10)}{Prompt.BlueLine * (10 - round(lc.ratio * 10))} {lc.ratio:.1%}"
                        )

                        if (
                            info["last_response"] is None
                            and _usage
                            and _usage.completion_tokens == MAX_TOKENS
                        ):
                            console.print(f"{Prompt.Error}[red]Max tokens reached[/]")
                            info["error"] = (
                                "Max tokens reached, output may be incomplete"
                            )

                        # steering 注入点②(同 anthropic 分支): 终文不许吞掉排队插话
                        if self._inject_steer(messages, info):
                            return LOOP_NEXT_TURN

                        # s17 goal stop hook: 同 anthropic 分支, 无工具调用时先问独立评估
                        _goal_action, _goal_reason = GOAL.evaluate_after_turn(
                            messages, background_running=not BG.is_finished
                        )
                        if _goal_action in ("block", "error"):
                            _goal_msg = {
                                "role": "user",
                                "content": (
                                    "[Goal still active]\n"
                                    f"Condition: {GOAL.active['condition'] if GOAL.active else ''}\n"
                                    f"Evaluator: {_goal_action}: {_goal_reason}\n"
                                    "Continue working and surface the missing evidence."
                                ),
                            }
                            _inject_sysnote(self.on_tool, messages, info, _goal_msg)
                            return LOOP_NEXT_TURN

                        if lc.nudge_armed > 0:
                            # nudge 复活: 模型把说明写成了终点, 强制接续一次
                            _inject_sysnote(
                                self.on_tool,
                                messages,
                                info,
                                {"role": "user", "content": _CONTINUE_AFTER_NUDGE},
                            )
                            lc.nudge_armed = 0
                            return LOOP_NEXT_TURN

                        return LOOP_END
                else:
                    if lc.msg.content and lc.msg.content.strip():
                        lc.print(f"{Prompt.Assistant}{lc.msg.content}")

        return LOOP_TOOLS

    def _stage_exec_tools(self, lc):
        """阶段 4: 工具提取/分发/并行执行/结果后处理。"""
        messages = lc.messages
        info = lc.info
        match self.method:
            case "anthropic":
                lc.ratio = (
                    lc.response.usage.input_tokens + lc.response.usage.output_tokens
                ) / lc.max_model_len
                tool_count = len(
                    [b for b in lc.response.content if b.type == "tool_use"]
                )
                lc.print(
                    f"{Prompt.Tokens}inp: {lc.response.usage.input_tokens}, out: {lc.response.usage.output_tokens}, time: {lc.cost_time:.2f}s, {lc.response.usage.output_tokens / lc.cost_time:.2f} tokens/s, tools: {tool_count}, context: {Prompt.RedLine * round(lc.ratio * 10)}{Prompt.BlueLine * (10 - round(lc.ratio * 10))} {lc.ratio:.1%}"
                )
            case "openai":
                lc.ratio = (
                    lc.response.usage.total_tokens / lc.max_model_len
                    if lc.response.usage
                    else 0
                )
                lc.print(
                    f"{Prompt.Tokens}inp: {lc.response.usage.prompt_tokens}, out: {lc.response.usage.completion_tokens}, time: {lc.cost_time:.2f}s, {(lc.response.usage.completion_tokens or 0) / lc.cost_time:.2f} tokens/s, tool calls: {len(lc.msg.tool_calls)}, context: {Prompt.RedLine * round(lc.ratio * 10)}{Prompt.BlueLine * (10 - round(lc.ratio * 10))} {lc.ratio:.1%}"
                )

        # Tools calling
        # 两段式: 第一段解析 tool_use 块并广播 call 事件; 第二段执行、打印并回填结果。
        # 同轮的多个普通工具互不依赖, 可并行执行; task(子 agent)与单工具保持串行。
        lc.nudge_armed = 0  # 有工具调用的响应说明模型已在正常接续
        lc.calls = []
        for block in (
            lc.response.content if self.method == "anthropic" else lc.msg.tool_calls
        ):
            match block.type:
                case "text":
                    lc.print(f"{Prompt.Assistant}{block.text}")
                case "thinking":
                    lc.print(
                        f"{Prompt.Assistant}[dim][italic]thinking[/]\n{block.thinking}[/]"
                    )
                case "tool_use" | "function":
                    if block.type == "tool_use":
                        func = block.name
                        inp = block.input
                    else:
                        func = block.function.name
                        try:
                            inp = json.loads(block.function.arguments or "{}")
                        except json.JSONDecodeError:
                            inp = block.function.arguments
                            lc.print(
                                f"{Prompt.Error}Failed to parse function arguments as JSON, using raw string. Function: {func}, Arguments: {inp}"
                            )
                            lc.calls.append(
                                {
                                    "block": block,
                                    "func": func,
                                    "inp": None,
                                    "output": _ToolError(
                                        "Failed to parse function arguments as JSON."
                                    ),
                                    "task": False,
                                }
                            )
                            continue
                    if (
                        func == "write"
                        and (t := inp.get("content", ""))
                        and len(t) > 1000
                    ):
                        inp_prt = inp.copy()
                        inp_prt["content"] = t[:400] + "..." + t[-400:]
                    elif func == "edit":
                        inp_prt = inp.copy()
                        if (t := inp.get("old_text", "")) and len(t) > 1000:
                            inp_prt["old_text"] = t[:400] + "..." + t[-400:]
                        if (t := inp.get("new_text", "")) and len(t) > 1000:
                            inp_prt["new_text"] = t[:400] + "..." + t[-400:]
                    else:
                        inp_prt = inp
                    lc.print(
                        f"{Prompt.Assistant}[orange3][italic]tool_use[/]\nname: {func}\ninput: [/]{inp_prt}"
                    )
                    lc.calls.append(
                        {
                            "block": block,
                            "func": func,
                            "inp": inp,
                            "output": None,
                            "task": func == "task",
                        }
                    )
                case _:
                    lc.print(f"{Prompt.Assistant}{block}")

        # call 事件按原始顺序广播, 前端按 name 与未完成状态配对结果
        for c in lc.calls:
            if self.on_tool is not None:
                try:
                    self.on_tool(
                        {
                            "kind": "call",
                            "name": c["func"],
                            "args": c["inp"]
                            if isinstance(c["inp"], dict)
                            else str(c["inp"]),
                        }
                    )
                except Exception:
                    pass

        # 原始绑定值: None 原样传递, 不经 get_session_workdir() 的 WORKDIR 回落 ——
        # 回落值一旦被 set 回线程, 项目技能解析(load_skill)会指向服务 cwd
        session_wd = bound_project_dir()
        session_scope = get_session_scope()

        def _tool_exec(c):
            # 失败不中断会话: 任何异常都转成错误文本, 作为该次调用的结果返回给模型
            func, inp = c["func"], c["inp"]
            try:
                if c["task"]:
                    console.rule("Subagent Started", style="bold red")
                    self.print_info(subagent=True)
                    sub_messages = [{"role": "user", "content": inp["prompt"]}]
                    sub_info = {}
                    try:
                        sub_info = self(sub_messages, subagent=True) or {}
                        sub_out = (
                            sub_messages[-1]["content"][0].text
                            if sub_messages
                            else "(no summary)"
                        )
                    except Exception as sub_err:
                        sub_out = _ToolError(
                            f"subagent failed: {type(sub_err).__name__}: {str(sub_err)[:300]}"
                        )
                    # 子代理改过的文件并入父会话的产出清单(dsh deliverables 思路)
                    _dl = info.setdefault("deliverables", [])
                    for d in sub_info.get("deliverables") or []:
                        if not any(x.get("path") == d.get("path") for x in _dl):
                            _dl.append(d)
                    console.rule("Subagent End", style="bold red")
                    return sub_out
                handler = TOOL_HANDLERS.get(func)
                if handler is None:
                    return _ToolError(f"unknown tool {func}")
                # ask 类工具需要把问题卡片推给前端并阻塞等待回答,
                # 通过 _notify 注入本会话的 on_tool 回调(允许被用户重命名, 认 __ask_tool__ 标记)
                if getattr(handler, "__ask_tool__", False):
                    # ask 由用户回答节奏决定, 不设外层超时
                    inp.pop("_notify", None)
                    return str(handler(_notify=self.on_tool, **inp))
                if getattr(handler, "__notify_tool__", False):
                    # 需要事件通道的工具(present): 弹答案走 on_tool,
                    # 与 ask 同一注入机制但保留外层超时
                    inp.pop("_notify", None)
                    return str(handler(_notify=self.on_tool, **inp))
                timeout = TOOL_TIMEOUTS.get(func, TOOL_TIMEOUT_DEFAULT)
                # bash 的模型自报等待: 外层超时退让(内层 + 30s 余量),
                # 保证先触发的是"收养为后台 job"语义而不是外层硬截
                if func == "bash" and isinstance(inp, dict) and inp.get("timeout"):
                    try:
                        timeout = max(
                            timeout,
                            int(inp["timeout"]) + 30,
                        )
                    except (TypeError, ValueError):
                        pass
                # 会话工作目录是 thread-local: 超时包装可能把 handler 挪到新线程,
                # 必须在执行前把当前会话的目录绑到那个线程, 否则相对路径会
                # 回退到进程根目录, 破坏项目隔离
                _wd = bound_project_dir()
                _scope = get_session_scope()

                def _run_handler():
                    # workdir 与会话作用域都是 thread-local: 超时包装把 handler
                    # 挪进新线程, 必须在执行前把两者都绑过去, 否则相对路径
                    # 回退进程根目录、task/job/inbox 落回全局共享
                    set_session_workdir(_wd)
                    set_session_scope(_scope)
                    return handler(**inp)

                # agent.tool.exec 包裹点(P2): mod 可拦截/改参/改结果/跳过
                # (next_fn() 执行真实调用); 无订阅时零开销直通。
                if lc.hooks is not None:
                    from .loop import set_loop_user

                    set_loop_user(lc.user)
                    _exec_chain = lc.hooks.resolve(
                        "agent.tool.exec",
                        lambda **_kw: _call_with_timeout(
                            _run_handler, int(timeout), func
                        ),
                    )
                    out = _exec_chain(func=func, inp=inp)
                else:
                    out = _call_with_timeout(_run_handler, int(timeout), func)
                if out is _TIMEOUT_HIT:
                    # 结构化超时错误: 让模型知道该换路, 而不是拿到裸异常
                    return _ToolError(
                        f"Tool {func} did not finish within {int(timeout)}s "
                        "(timeout). The call was abandoned and may still be running "
                        "in the background. Try a different approach or split the work; "
                        "do not repeat this exact call."
                    )
                return str(out)
            except Exception as tool_err:
                return _ToolError(f"{type(tool_err).__name__}: {tool_err}")[:400]

        # 渐进式重复守卫(dsh repeat-tool-reminder 思路): 同一工具+完全相同参数
        # 第 2/3 次仍放行(合法场景: 改完代码重跑同一条测试), 但在结果后附提醒;
        # 第 4 次起判定为死循环, 不再执行, 直接回上次结果并强制要求作答。
        # 计数在 info['used_tools'] 上, 其生命周期=一个用户轮次, 天然随新消息清零。
        def _call_key(inp):
            try:
                return json.dumps(inp, sort_keys=True, ensure_ascii=False)
            except Exception:
                return repr(inp)

        def _count_repeats(c):
            k = _call_key(c["inp"])
            n = 0
            for u in info["used_tools"]:
                try:
                    if u[0] == c["func"] and (u[1] == c["inp"] or _call_key(u[1]) == k):
                        n += 1
                except Exception:
                    continue
            return n

        for c in lc.calls:
            if c["output"] is not None:
                continue
            repeats = _count_repeats(c)
            if repeats >= 3:
                k = _call_key(c["inp"])
                prev = next(
                    (
                        u
                        for u in reversed(info["used_tools"])
                        if u[0] == c["func"]
                        and (u[1] == c["inp"] or _call_key(u[1]) == k)
                    ),
                    None,
                )
                if prev is not None:
                    c["output"] = (
                        str(prev[2])[:4000]
                        + "\n[System] This exact tool call was already executed "
                        f"{repeats} time(s) with the result above. This is a repeated-loop pattern. "
                        "Do NOT call it again; answer the user now based on the results you already have."
                    )
                    continue
            elif repeats >= 1:
                c["repeat_note"] = repeats

        # 长工具执行心跳: bash 等 360s 内无任何 WS 事件时, 前端 180s 空闲计时
        # 会误杀会话("模型响应超时")。看门狗线程每 45s 发一次 progress 事件,
        # 前端 resetTimer 保持连接; 事件对模型不可见, 纯展示层保活。
        def _tool_exec_cwd(c):
            # 工具的工作目录与会话作用域存在 thread-local 上, 并行线程需要重新
            # 绑定。对所有工具统一重绑(不仅 needs_wd 文件工具): load_skill 的
            # 项目技能解析同样依赖这份绑定, 并行批里它可能落在任意池线程 ——
            # 池线程的残留/未绑定状态会把项目解析悄悄降级成全局
            try:
                set_session_scope(session_scope)
            except Exception:
                pass
            try:
                set_session_workdir(session_wd)
            except Exception:
                pass
            return _tool_exec(c)

        def _with_heartbeat(c):
            """执行工具并每 45s 发一次 progress 心跳, 结果返回后停止。"""
            if self.on_tool is None:
                return _tool_exec_cwd(c)
            done = {"v": False}
            started = time.time()

            def beat():
                while not done["v"]:
                    time.sleep(45)
                    if done["v"]:
                        break
                    try:
                        self.on_tool(
                            {
                                "kind": "progress",
                                "name": c["func"],
                                "elapsed": int(time.time() - started),
                            }
                        )
                    except Exception:
                        return

            heartbeat = threading.Thread(target=beat, daemon=True)
            heartbeat.start()
            try:
                return _tool_exec_cwd(c)
            finally:
                done["v"] = True

        runnable = [c for c in lc.calls if c["output"] is None]

        def _note(c, o):
            # 第 n 次重复执行的软提醒: 只附在成功结果后面, 不影响错误回传
            n = c.pop("repeat_note", None)
            if n and isinstance(o, str) and not o.startswith("Error:"):
                o += (
                    "\n[System] Reminder: this exact call has now been executed "
                    f"{n + 1} time(s) with identical arguments. If nothing changed "
                    "since the previous run the result will be the same — review it "
                    "and continue, or change your approach."
                )
            return o

        if len(runnable) > 1 and not any(c["task"] for c in runnable):
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(4, len(runnable))
            ) as pool:
                outs = list(pool.map(_with_heartbeat, runnable))
            for c, o in zip(runnable, outs):
                c["output"] = _note(c, o)
        else:
            for c in runnable:
                c["output"] = _note(
                    c, _with_heartbeat(c) if not c["task"] else _tool_exec(c)
                )

        results = []
        for c in lc.calls:
            func, inp, output = c["func"], c["inp"], c["output"]
            out_prt = output
            if len(output) > 1000:
                out_prt = output[:400] + "\n......\n" + output[-400:]
            if func in MCP.tools:
                lc.print(f"{Prompt.MCP}[magenta]{func.upper()}[/]\n{out_prt}")
            elif func == "edit" and not output.startswith("Error:"):
                lc.print(f"{Prompt.Tool}[magenta]{func.upper()}[/]")
                self._print_syntax(output, "diff")
            elif func in {"read", "write"} and not output.startswith("Error:"):
                code = output if func == "read" else inp.get("content", "")
                lc.print(f"{Prompt.Tool}[magenta]{func.upper()}[/]")
                offset = inp.get("offset")
                start_line = (
                    offset
                    if offset and code.startswith(f"[{offset} lines skipped]")
                    else 1
                )
                self._print_syntax(
                    code,
                    Syntax.guess_lexer(inp.get("path", ""), code=code),
                    start_line=start_line,
                )
                if func == "write":
                    lc.print(out_prt)
            else:
                lc.print(f"{Prompt.Tool}[magenta]{func.upper()}[/]\n{out_prt}")

            if self.on_tool is not None:
                try:
                    self.on_tool(
                        {
                            "kind": "result",
                            "name": func,
                            "result": str(output)[:30000],
                            "isError": isinstance(output, _ToolError),
                        }
                    )
                except Exception:
                    pass
            # 超长结果截短后才进 messages: 全文直入会让下一轮窗口估算爆炸误触压缩
            result_text = str(output)[: self.tool_result_limit]
            if len(str(output)) > self.tool_result_limit:
                result_text += (
                    f"\n[... {len(str(output)) - self.tool_result_limit} chars omitted]"
                )
            match self.method:
                case "anthropic":
                    results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": c["block"].id,
                            "content": result_text,
                        }
                    )
                    # anthropic: 同样把 tool_result 补回 messages, 供下一轮发送。
                    messages.append(
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": c["block"].id,
                                    "content": result_text,
                                }
                            ],
                        }
                    )
                case "openai":
                    results.append(
                        {
                            "role": "tool",
                            "tool_call_id": c["block"].id,
                            "content": result_text,
                        }
                    )
                    # 工具结果必须进入 messages, 否则下一轮模型看不到结果 (deepseek 等会反复空回)
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": c["block"].id,
                            "content": result_text,
                        }
                    )

            # 产出文件收集(dsh deliverables 思路): 只信 edit/write 的参数位置,
            # 不依赖模型正文提名, 前端在回合结束渲染「本轮修改文件」
            if func in ("write", "edit") and isinstance(inp, dict):
                _p = str(inp.get("path") or "").strip()
                if _p and not str(output).startswith("Error:"):
                    _dl = info.setdefault("deliverables", [])
                    if not any(d["path"] == _p for d in _dl):
                        _dl.append({"path": _p, "op": func})

            if func == "load_skill":
                info["used_skills"].append((inp.get("name"), output))
            else:
                info["used_tools"].append((func, inp, output))

    def _stage_turn_end(self, lc):
        """阶段 5: usage 推送/静默 nudge 计分/轮次推进/收官提示。"""
        messages = lc.messages
        info = lc.info
        if getattr(self, "on_usage", None):
            try:
                self.on_usage(
                    {
                        "promptTokens": info.get("prompt_tokens", 0),
                        "completionTokens": info.get("completion_tokens", 0),
                        "cacheTokens": info.get("cache_read_tokens", 0),
                    }
                )
            except Exception:
                pass
        # 静默轮计分: 本轮有可见文字即清零; 纯工具轮累计, 超阈值注入滚动
        # nudge(旧 nudge 先移除, 历史不叠加)。只看本轮 assistant 是否对
        # 用户产出了文字, 与 ask/后台通知等 user 注入无关。
        if self.method == "anthropic":
            # anthropic 分支无 openai 的 msg 壳: 文本/工具信息在 response.content 块里
            _turn_text = "".join(
                getattr(_b, "text", "")
                for _b in lc.response.content
                if getattr(_b, "type", "") == "text"
            ).strip()
            _turn_tools = any(
                getattr(_b, "type", "") == "tool_use" for _b in lc.response.content
            )
        else:
            _turn_text = str(getattr(lc.msg, "content", "") or "").strip()
            _turn_tools = bool(getattr(lc.msg, "tool_calls", None))
        if _turn_text:
            lc.silent_tools = 0
            messages[:] = [
                m
                for m in messages
                if not (
                    m.get("role") == "user" and m.get("content") == _SILENT_TURN_NUDGE
                )
            ]
        elif _turn_tools:
            # 按连续工具调用数而非轮数累计: 一轮并行多工具时同等计数
            lc.silent_tools += max(1, len(lc.calls))
            if lc._nudge_at > 0 and lc.silent_tools >= lc._nudge_at:
                _inject_sysnote(
                    self.on_tool,
                    messages,
                    info,
                    {"role": "user", "content": _SILENT_TURN_NUDGE},
                )
                lc.nudge_armed = 1
                lc.silent_tools = 0
        lc.cur_turn += 1
        if lc.cur_turn == lc.max_turn - 1:
            console.print(
                f"{Prompt.Warning}Max turn {lc.max_turn} will be reached in the next turn, stopping to avoid infinite loop."
            )
            _fin = (
                "[System] Max turn will be reached in the next turn. "
                "Do NOT call any more tools in the next response: reply with a "
                "final summary of what has been done so far, what remains, and "
                "how to continue. Stopping to avoid infinite loop."
            )
            lc.print(f"{Prompt.User}{_fin}")
            _inject_sysnote(
                self.on_tool, messages, info, {"role": "user", "content": _fin}
            )

    def _loop_teardown(self, lc):
        """阶段 6(epilogue): 残留引导通告/预算耗尽标记/汇总返回。"""
        info = lc.info
        # 循环最终退出(终文已续跑过排队插话/预算耗尽/重试耗尽)后仍残留的引导:
        # 不再驱动模型(预算契约), 但必须显式告知前端 —— steerDropped 事件渲染
        # "引导未送达"提示, 不静默吞掉用户插话
        if self.steer_poll is not None:
            _dropped = self._drain_steer()
            if _dropped and self.on_tool is not None:
                try:
                    self.on_tool(
                        {
                            "kind": "steerDropped",
                            "count": len(_dropped),
                            "texts": [t[:120] for t in _dropped],
                        }
                    )
                except Exception:
                    pass

        # 轮次预算耗尽且模型从未输出正文(长工具链任务被截停): 标记错误为轮次上限语义,
        # 前端据此给出可理解的提示, 而不是误导性的"模型没有返回内容"
        if (
            not lc.subagent
            and lc.cur_turn >= lc.max_turn
            and not info.get("last_response")
        ):
            info["error"] = (
                f"已达单次回复的轮次上限({lc.max_turn}轮): 长任务在预算内未完成, "
                "工具轨迹已保留, 可发送『继续』接续执行。"
            )

        if not lc.subagent and self.on_tool is not None and info.get("deliverables"):
            # 放在最末尾: 前端块按事件到达顺序排列, 产出文件行要落在最终文本之后
            try:
                self.on_tool({"kind": "deliverables", "files": info["deliverables"]})
            except Exception:
                pass

        info["cost_time"] = time.time() - lc.begin_time
        lc.print(
            f"{Prompt.Ended}total tokens: {info['cost_tokens']}, time: {info['cost_time']:.2f}s, tools: {len(info['used_tools'])}, skills: {len(info['used_skills'])}, rounds: {lc.cur_turn}"
        )
        return info

    def _loop_setup(
        self,
        messages,
        tools,
        subagent,
        print_inp,
        is_print,
        show_processing,
        max_turn,
        on_delta,
    ):
        """阶段 0(prologue): 原方法 385-472 行逐字搬移; 共享态一律落 lc。"""
        lc = LoopContext(
            messages=messages,
            subagent=subagent,
            is_print=is_print,
            show_processing=show_processing,
            max_turn=max_turn if max_turn else self.max_turn,
        )
        if on_delta is not None:
            self.on_delta = on_delta
        # system 恒定字节级稳定, 最大化网关前缀缓存命中; 不再注入任何会变内容
        # (模型需要当前时间时可自行调用 bash 等工具获取)
        if not lc.subagent:
            self.system = self._system_base
            # goal 评估器随主 Agent 配置: 否则 _client 恒 None, evaluate_after_turn
            # 每轮走 error 分支且不计入 consecutive_blocks, goal_set 后循环注入
            # "继续工作" 直到烧完轮次预算(goal 工具的 schema 与提示词一直在暴露)
            GOAL.configure(self.client, self.model)
        if self.method == "openai" and messages[0]["role"] != "system":
            messages.insert(
                0,
                {
                    "role": "system",
                    "content": self.system if not lc.subagent else self.sub_system,
                },
            )
        elif self.method == "anthropic" and messages[0]["role"] == "system":
            messages.pop(0)

        info = {
            "config": self.config,
            "messages": [
                {
                    "role": "system",
                    "content": self.system if not lc.subagent else self.sub_system,
                }
            ]
            + copy.deepcopy(messages[1:]),
            "last_response": None,
            "cost_tokens": 0,
            "completion_tokens": 0,  # 辅助上屏 tok/s 统计: 与 cost_tokens 分开, 只计补全侧
            "prompt_tokens": 0,  # 输入侧 token, 多轮工具循环时逐轮累加
            "cache_read_tokens": 0,  # 缓存读取 token(成本远低于未命中输入), 逐轮累加
            "cost_time": 0,
            "used_tools": [],
            "used_skills": [],
            "error": None,
        }

        lc.print = console.print if lc.is_print else lambda *_a, **_k: None

        if print_inp:
            for lc.msg in info["messages"]:
                match lc.msg.get("role"):
                    case "user":
                        lc.print(f"{Prompt.User}{lc.msg['content']}")
                    case "assistant":
                        lc.print(f"{Prompt.Assistant}{lc.msg['content']}")
                    case "system":
                        lc.print(f"{Prompt.System}{lc.msg['content']}")
                    case "tool":
                        lc.print(f"{Prompt.Tool}{lc.msg['content']}")
                    case _:
                        lc.print(f"{Prompt.Unknown}{lc.msg}")

        for m in messages:
            if m["role"] == "user":
                m["content"] = self._process_query(m["content"])

        T = self.sub_tools if lc.subagent else self.tools
        lc.usable_tools = (
            []
            if not self.support_tool
            else (
                T
                if tools is None
                else [
                    t
                    for t in T
                    if t.get("name", t.get("function", {}).get("name")) in tools
                ]
            )
        )

        lc.cur_turn = len([m for m in messages if m["role"] == "assistant"])
        lc.max_turn = lc.max_turn or self.max_turn
        lc._nudge_at = (
            self.nudge_threshold
            if self.nudge_threshold is not None
            else _SILENT_TURN_NUDGE_THRESHOLD
        )
        lc.begin_time = time.time()
        lc.manual_compact = False
        lc.ratio = 0
        lc.silent_tools = 0
        lc.nudge_armed = 0
        lc.max_model_len = (
            self.max_model_len
        )  # 构造时已定(litellm 或显式传入), 不随轮重查

        lc.info = info
        # mod 扩展面(P2): 事件总线 + 当前世代的阶段覆盖快照(设计 §6.1/§8)
        # 属主用户由调用方挂到 self.user(多用户隔离的钩子门控依据)
        from .loop import loop_hooks, loop_overrides_snapshot

        lc.hooks = loop_hooks()
        lc.stage_overrides = loop_overrides_snapshot()
        lc.user = getattr(self, "user", None)
        return lc

    @__call__.register(str)
    def _(self, query: str, **kw):
        m = [{"role": "user", "content": query}]
        return self(m, **kw)

    def _process_query(self, query: str):
        if type(query) is str:
            pattern = r"@\S+.[png|jpg|jpeg|txt|pdf|docx|xlsx]\s"
            last_end = 0
            result: list[dict[str, Any]] = []
            for match in re.finditer(pattern, query):
                start, end = match.span()
                if t := query[last_end:start].strip():
                    result.append({"type": "text", "text": t})
                img = Path(query[start + 1 : end].strip())
                if img.exists():
                    match self.method:
                        case "anthropic":
                            result.append(
                                {
                                    "type": "image",
                                    "source": {
                                        "type": "base64",
                                        "media_type": "image/jpeg"
                                        if img.suffix in [".jpg", ".jpeg"]
                                        else "image/png",
                                        "data": base64.standard_b64encode(
                                            img.open("rb").read()
                                        ).decode("utf-8"),
                                    },
                                }
                            )
                        case "openai":
                            result.append(
                                {
                                    "type": "image_url",
                                    "image_url": {
                                        "url": "data:image/png;base64,"
                                        + base64.b64encode(
                                            img.open("rb").read()
                                        ).decode("utf-8")
                                    },
                                }
                            )
                last_end = end
            if t := query[last_end:].strip():
                result.append({"type": "text", "text": t})

            if [r for r in result if r["type"].startswith("image")]:
                return result

        return query

    def _trans_anthropic_tools_to_openai(self, tools):
        return [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": t.get("input_schema", {}),
                },
            }
            for t in tools
        ]

    def _parse_to_openai_toolcall(self, xml_string):
        from openai.types.chat import ChatCompletionMessageToolCall
        from openai.types.chat.chat_completion_message_tool_call import Function

        tool_calls: list = []
        pattern = r"<tool_call>\s*<function=([\w\d_.-]+)>\s*(.*?)\s*</function>\s*</tool_call>"
        matches = re.findall(pattern, xml_string, re.DOTALL)
        # DeepSeek 系模型常把工具调用以 DSML 形式泄漏到正文:
        # <｜DSML｜invoke name="bash"><｜DSML｜parameter name="command" string="true">ls</｜DSML｜parameter></｜DSML｜invoke>
        if not matches:
            dsml_re = re.compile(
                r'<｜DSML｜invoke name="([\w\d_.-]+)"\s*>([\s\S]*?)</｜DSML｜invoke>'
            )
            for func_name, func_body in dsml_re.findall(xml_string):
                params = {}
                pre = re.compile(
                    r'<｜DSML｜parameter name="([\w_.-]+)"[^>]*>([\s\S]*?)</｜DSML｜parameter>'
                )
                for p_name, p_value in pre.findall(func_body):
                    if p_value.strip():
                        params[p_name] = p_value.strip()
                tool_calls.append(
                    ChatCompletionMessageToolCall(
                        id=f"call_{str(uuid.uuid4()).replace('-', '')[:8]}",
                        type="function",
                        function=Function(name=func_name, arguments=json.dumps(params)),
                    )
                )
            return tool_calls

        for func_name, func_body in matches:
            params = {}
            param_pattern = r"<parameter=([\w_.-]+)>\s*(.*?)\s*</parameter>"
            param_matches = re.findall(param_pattern, func_body, re.DOTALL)
            for param_name, param_value in param_matches:
                param_value = param_value.strip()
                if param_value:
                    params[param_name] = param_value

            tool_call = ChatCompletionMessageToolCall(
                id=f"call_{str(uuid.uuid4()).replace('-', '')[:8]}",
                type="function",
                function=Function(name=func_name, arguments=json.dumps(params)),
            )

            tool_calls.append(tool_call)
        return tool_calls

    def _parse_intern_to_openai_toolcall(self, text):
        from openai.types.chat import ChatCompletionMessageToolCall
        from openai.types.chat.chat_completion_message_tool_call import Function

        if data := extract_json(text):
            tool_calls = []
            for item in data.get("tool_calls", []):
                tool_call = ChatCompletionMessageToolCall(
                    id=item.get("id", f"call_{str(uuid.uuid4()).replace('-', '')[:8]}"),
                    type="function",
                    function=Function(
                        name=item.get("function", {}).get("name", ""),
                        arguments=json.dumps(
                            item.get("function", {}).get("arguments", {})
                        ),
                    ),
                )
                tool_calls.append(tool_call)
            return tool_calls

        return self._parse_to_openai_toolcall(text)

    def _parse_to_anthropic_toolcall(self, xml_string):
        from anthropic.types.tool_use_block import ToolUseBlock

        pattern = r"<tool_call>\s*<function=([\w\d_.-]+)>\s*(.*?)\s*</function>\s*</tool_call>"
        matches = re.findall(pattern, xml_string, re.DOTALL)

        tool_calls = []
        for func_name, func_body in matches:
            params = {}
            param_pattern = r"<parameter=([\w_.-]+)>\s*(.*?)\s*</parameter>"
            param_matches = re.findall(param_pattern, func_body, re.DOTALL)
            for param_name, param_value in param_matches:
                param_value = param_value.strip()
                if param_value:
                    params[param_name] = param_value

            tool_call = ToolUseBlock(
                id=f"call_{str(uuid.uuid4())[:24]}",
                input=params,
                name=func_name,
                type="tool_use",
            )
            tool_calls.append(tool_call)
        return tool_calls

    def _print_syntax(self, code: str, lexer: str, start_line: int = 1):
        if len(code) <= 1000:
            console.print(Syntax(code, lexer, line_numbers=True, start_line=start_line))
            return

        lines = code.splitlines(keepends=True)
        head_count = 0
        head_length = 0
        for line in lines:
            if head_count and head_length + len(line) > 400:
                break
            head_count += 1
            head_length += len(line)

        tail_start = len(lines)
        tail_length = 0
        while tail_start > head_count:
            line = lines[tail_start - 1]
            if tail_length and tail_length + len(line) > 400:
                break
            tail_start -= 1
            tail_length += len(line)

        if tail_start == head_count:
            console.print(Syntax(code, lexer, line_numbers=True, start_line=start_line))
            return

        head = "".join(lines[:head_count]).removesuffix("\n").removesuffix("\r")
        tail = "".join(lines[tail_start:]).removesuffix("\n").removesuffix("\r")
        console.print(Syntax(head, lexer, line_numbers=True, start_line=start_line))
        console.print(
            Syntax("\n     ... content omitted ...\n", lexer, line_numbers=False)
        )
        console.print(
            Syntax(tail, lexer, line_numbers=True, start_line=start_line + tail_start)
        )

    def llm(self, query: str) -> str:
        msg = [{"role": "user", "content": self._process_query(query)}]
        out = None
        match self.method:
            case "anthropic":
                response = self.client.messages.create(
                    model=self.model,
                    messages=msg,
                    max_tokens=MAX_TOKENS,
                )
                out = response.content[0].text
            case "openai":
                response = self.client.chat.completions.create(
                    model=self.model,
                    messages=msg,
                )
                out = response.choices[0].message.content
            case _:
                raise ValueError(f"Unsupported method: {self.method}")
        return out
