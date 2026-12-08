"""运行时调优: 默认线程池上限(与分片/部署无关的进程级设置)。"""

from __future__ import annotations

import asyncio
import concurrent.futures
import os
import sys


def executor_workers() -> int:
    """默认线程池上限。

    每个 science 会话会整段占用一个 to_thread 线程(阻塞在模型流上), 而 asyncio
    默认池上限是 min(32, CPU+4)。并发一高, 排队发生在池入口而不是模型侧: 实测
    1000 并发 × 3s/轮时, 32 个槽位意味着每个会话每轮要等 1000/32×20s≈625s 才
    轮得到下一次调用, 端到端延迟被池本身放大数倍。

    默认 min(200, 2×CPU)。可用环境变量覆盖:
        SIGMAFLOW_EXECUTOR_WORKERS=0   保持解释器默认(旧行为)
        SIGMAFLOW_EXECUTOR_WORKERS=N   指定线程数
    """
    raw = str(os.getenv("SIGMAFLOW_EXECUTOR_WORKERS", "") or "").strip()
    if raw == "0":
        return 0
    if raw.isdigit():
        return max(1, int(raw))
    return min(200, max(32, (os.cpu_count() or 4) * 2))


async def tune_default_executor() -> None:
    """把当前事件循环的默认执行器换成更大的池(幂等; 失败只记一行日志)。"""
    workers = executor_workers()
    if workers <= 0:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.set_default_executor(
        concurrent.futures.ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="sf-worker"
        )
    )
    print(f"[serve] default executor: {workers} threads", file=sys.stderr, flush=True)
