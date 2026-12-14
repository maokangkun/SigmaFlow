import os
import sys
import re
import shlex
import signal
from typing import Any, Optional, cast
import yaml
import time
import json
import uuid
import difflib
import arxiv
import requests
import threading
import contextvars
import subprocess
import shutil
from rich import print
from pathlib import Path
import queue
from collections import defaultdict, deque

from ..utils import is_protected_path
from .conf import *
from .harness import (
    GOAL,
    memory_list as _harness_memory_list,
    memory_read as _harness_memory_read,
    memory_save as _harness_memory_save,
    run_cancel_cron as _harness_cancel_cron,
    run_list_crons as _harness_list_crons,
    run_schedule_cron as _harness_schedule_cron,
    spawn_teammate as _harness_spawn_teammate,
    list_teammates as _harness_list_teammates,
)
from .sciverse_api import SCIVERSE_TOOL_HANDLERS, SCIVERSE_TOOLS

# -- Tools --
# 会话工作目录: Science 的聊天按项目绑定工作目录(存 thread-local, 由服务层在
# 工具执行线程上设置); 未设置时保持默认 WORKDIR(应用根), 行为不变。
# 沙箱语义随之切换: 相对路径解析与越界检查都以当前会话工作目录为根。
_SESSION_WORKDIR = threading.local()

# 会话作用域: task/job/inbox 这类"有状态"工具按会话隔离(服务层把 runId 绑
# 到工具执行线程上), 每个会话只看到自己的任务列表、后台作业与收件箱。
# 未绑定线程(本地 SDK 等)回落到 "default", 与历史全局行为完全一致。
_SESSION_SCOPE = threading.local()
_SCOPE_RE = __import__("re").compile(r"[^A-Za-z0-9._-]")
_SCOPE_INSTANCES: dict = {}
_SCOPE_LOCK = threading.Lock()


def set_session_scope(scope) -> None:
    """Bind the calling thread's session scope; None restores the default."""
    _SESSION_SCOPE.scope = str(scope) if scope else None


def get_session_scope() -> str:
    """Resolve the effective scope key for stateful tools on this thread."""
    return getattr(_SESSION_SCOPE, "scope", None) or "default"


def _scope_dir_name(scope: str) -> str:
    """目录名安全化: runId 天然满足白名单, 其余字符fold成下划线。"""
    return _SCOPE_RE.sub("_", str(scope or "default"))[:80] or "default"


def _scoped_instance(kind: str, factory, scope: str):
    """按 scope 缓存有状态工具的实例(每会话一份目录/分片)。"""
    key = (kind, _scope_dir_name(scope))
    with _SCOPE_LOCK:
        inst = _SCOPE_INSTANCES.get(key)
        if inst is None:
            inst = factory(scope)
            _SCOPE_INSTANCES[key] = inst
        return inst


class _ScopedProxy:
    """把属性访问转发到当前线程 scope 对应的实例: 调用方(TM/BG/BUS 的
    既有引用)零改动即可获得会话隔离。"""

    def __init__(self, kind, factory):
        self._kind = kind
        self._factory = factory

    def __getattr__(self, name):
        inst = _scoped_instance(self._kind, self._factory, get_session_scope())
        return getattr(inst, name)


def set_session_workdir(path) -> None:
    """Bind the calling thread's session workdir; None restores the default."""
    _SESSION_WORKDIR.workdir = Path(path).resolve() if path else None


def get_session_workdir() -> Path:
    """Resolve the effective workdir for tool execution on this thread."""
    override = getattr(_SESSION_WORKDIR, "workdir", None)
    return Path(override) if override else WORKDIR


def safe_path(p: str) -> Path:
    root = get_session_workdir()
    path = (root / p).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"Path escapes workspace: {p}")
    return path


BASH_TIMEOUT_DEFAULT = CMD_TIMEOUT
BASH_TIMEOUT_MAX = 3600


def _bash_timeout(timeout) -> int:
    """模型自报的超时做区间钳制: 太小无意义(不如默认), 太大放大外层占用。"""
    try:
        t = int(timeout)
    except (TypeError, ValueError):
        return BASH_TIMEOUT_DEFAULT
    if t <= 0:
        return BASH_TIMEOUT_DEFAULT
    return max(5, min(BASH_TIMEOUT_MAX, t))


# 重定向写入设备文件: > /dev/sda 一类会破坏块设备。/dev/null 与标准流
# 是最常用的无害重定向目标, 必须放行(此前 "> /dev/" 子串一概拦下,
# `cmd > /dev/null` 这类常规写法全部误伤)。
_DANGEROUS_DEV_RE = re.compile(r">+\s*/dev/(?!null\b|stdout\b|stderr\b|fd/)")


_BASH = "/bin/bash" if os.path.exists("/bin/bash") else None


def _kill_proc_tree(proc) -> None:
    """杀掉命令的整个进程组。

    bash -c "sleep 300" 里只 kill bash 壳时, sleep 会被 init 收养继续跑
    (bash 工具的输出还告诉用户可以 kill_job 放弃任务)。Popen 以
    start_new_session 建独立进程组后, 这里按组广播 SIGKILL; 非组会话
    (历史任务/异常形态)回退只杀主进程。
    """
    if proc is None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


# bash 工具承诺的就是 bash: shell=True 会退到 /bin/sh(dash), [[ ]]、
# 进程替换 <()、数组等 bashism 直接语法报错。显式 ["bash", "-c", ...]。
def _shell_argv(command: str):
    return [_BASH, "-c", command] if _BASH else command


# 与 server/science_sandbox.SHADOWED_ROOTS 同一口径: 沙箱把这几个根整体换成 tmpfs,
# 只有放行清单里的子树能 bind 回来。因此"工作目录在这些根之外"就等于"沙箱里根本
# 不存在" —— 必须退回原生执行, 否则用户选 /srv、/mnt 之类的工作目录时, 沙箱里的
# cd 会失败(或更糟: 在别处跑)。
_SANDBOX_COVERED_ROOTS = ("/home", "/data")


def _sandbox_covers(workdir: str) -> bool:
    """工作目录是否落在沙箱能表达的位置(即在被遮蔽的根之下)。"""
    try:
        real = os.path.realpath(str(workdir or ""))
    except Exception:  # noqa: BLE001
        return False
    if not real or not os.path.isabs(real):
        return False
    return any(real == r or real.startswith(r + os.sep) for r in _SANDBOX_COVERED_ROOTS)


def _sandboxed() -> bool:
    """当前进程是否挂了沙箱(服务端启用时)。

    ``sigmaflow.server.science_sandbox`` 只在服务端存在 —— CLI 单跑 agent 时没有
    模块, 直接走原生 bash。
    """
    try:
        from ..server.science_sandbox import enabled

        return bool(enabled())
    except Exception:  # noqa: BLE001
        return False


def _sandbox_argv(command: str, workdir: str) -> list:
    """把命令包成沙箱启动命令; 没有沙箱时返回原生 argv。

    账号取 :func:`science_sandbox.current_account`: 先看 contextvar(请求级绑定),
    再回落到最近一次绑定 —— 后台任务线程、超时包装线程都不继承 contextvar, 只看
    contextvar 的话它们算不出 ``--user``, 命令会被启动器在参数解析阶段拒绝。

    **工作机器优先于本地沙箱**: 用户在输入框选中了 SSH 机器时, 命令整体送到远端
    跑(machine_argv 返回的已经是完整 argv), 本地沙箱包装被替换 —— 远端没有
    sf-sandbox, 也不该假设它的隔离。这条检查在沙箱判断之前: 沙箱未启用的部署
    同样可以选远端执行。
    """
    try:
        from ..server.science_machines import (
            machine_argv,
            selected_machine,
        )
        from ..server.science_sandbox import current_account

        machine = selected_machine(current_account())
        if machine:
            return machine_argv(machine, command, workdir)
    except Exception:  # noqa: BLE001 —— 选择状态损坏只回退本地, 不打断执行
        pass
    try:
        from ..server.science_sandbox import current_account, sandbox_argv

        if enabled_or_false() and _sandbox_covers(workdir):
            return sandbox_argv(
                command, workdir=workdir, user=current_account() or None
            )
    except Exception:  # noqa: BLE001
        pass
    return _shell_argv(command)


def enabled_or_false() -> bool:
    try:
        from ..server.science_sandbox import enabled

        return bool(enabled())
    except Exception:  # noqa: BLE001
        return False


def run_bash(command: str, timeout=None) -> str:
    if command == "":
        return "Error: command cannot be empty"
    dangerous = ["rm -rf /", "sudo", "shutdown", "reboot"]
    if any(d in command for d in dangerous) or _DANGEROUS_DEV_RE.search(command):
        return "Error: Dangerous command blocked"
    _wait = _bash_timeout(timeout)
    workdir = str(get_session_workdir())
    # 沙箱(服务端): 命令在一次性命名空间里跑, 只看得见会话工作目录与只读工具链,
    # 内网不可达, 也不能再提权。未启用时退化成原来的直接 bash —— 行为完全一样。
    argv = _sandbox_argv(command, workdir)
    proc = subprocess.Popen(
        argv,
        shell=False if _sandboxed() else not _BASH,
        cwd=workdir,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,  # 独立进程组: kill_job/超时能整组终止(见 _kill_proc_tree)
    )
    try:
        out, err = proc.communicate(timeout=_wait)
        out = (out or "") + (err or "")
        return out.strip() or "(no output)"
    except subprocess.TimeoutExpired:
        # 超时不杀进程: 收养为后台 job 继续跑, 把决定权交给模型 ——
        # 继续等(sleep 后 check_job)或放弃(继续其它工作), 会话循环不中断(lcc s11 思路)
        task_id = str(uuid.uuid4())[:8]
        BG.adopt(task_id, proc, command, _wait, get_session_workdir())
        return (
            f"Error: Timeout — the command has been running for {_wait}s and is "
            f"STILL RUNNING in the background as job {task_id} (it was NOT killed; "
            "its output will be captured). You decide: (a) to keep waiting, call bash "
            f"with something like `sleep 120` then check_job with job_id {task_id}, "
            "and repeat as needed; (b) to stop waiting, just continue with other work "
            "and check_job later; (c) to abandon it, call kill_job with job_id "
            f"{task_id}. Do NOT re-run the same command — it is already running."
        )
    except Exception as e:
        return f"Error: {e}"


def run_grep(tool: str, args: str) -> str:
    if not tool:
        return f"Error: tool is required. Available: {', '.join(AVAILABLE_GREP_TOOLS) or '(none)'}"
    if not args:
        return "Error: args cannot be empty"
    if tool not in AVAILABLE_GREP_TOOLS or not shutil.which(tool):
        return f"Error: unavailable grep tool '{tool}'. Available: {', '.join(AVAILABLE_GREP_TOOLS) or '(none)'}"
    try:
        argv = shlex.split(args)
        if argv[0] == tool:
            argv = argv[1:]
    except ValueError as e:
        return f"Error: failed to parse args: {e}"
    if not argv:
        return "Error: args cannot be empty"
    try:
        r = subprocess.run(
            [tool, *argv],
            cwd=get_session_workdir(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=CMD_TIMEOUT,
        )
        out = (r.stdout + r.stderr).strip()
        return (out or "(no matches)")[:50000]
    except subprocess.TimeoutExpired:
        return f"Error: Timeout ({CMD_TIMEOUT}s)"
    except Exception as e:
        return f"Error: {e}"


def run_read(
    path: str, offset: Optional[int] = None, limit: Optional[int] = None
) -> str:
    if path == "":
        return "Error: path cannot be empty"
    try:
        # 路径参数与解析后的文件对象分别保存, 避免 mypy 对重赋值的类型冲突
        file = (get_session_workdir() / path).resolve()
        text = file.read_text()
        lines = text.splitlines()

        if offset and 0 < offset < len(lines):
            lines = [f"[{offset} lines skipped] ..."] + lines[offset:]
            if limit:
                limit += 1

        if limit and limit < len(lines):
            lines = lines[:limit] + [f"... [{len(lines) - limit} more lines]"]

        return "\n".join(lines)[:50000]
    except Exception as e:
        return f"Error: {e}"


def run_write(path: str, content: str) -> str:
    if path == "":
        return "Error: path cannot be empty"
    if content == "":
        return "Error: content cannot be empty"
    try:
        fp = safe_path(path)
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content)
        return f"Wrote {len(content)} bytes to {path}"
    except Exception as e:
        return f"Error: {e}"


def run_edit(path: str, old_text: str, new_text: str) -> str:
    if path == "":
        return "Error: path cannot be empty"
    if old_text == "" or new_text == "":
        return "Error: old_text and new_text cannot be empty"
    try:
        fp = safe_path(path)
        content = fp.read_text()
        if old_text not in content:
            return f"Error: old_text not found in {path}"
        new_content = content.replace(old_text, new_text, 1)
        fp.write_text(new_content)
        diff = difflib.unified_diff(
            content.splitlines(),
            new_content.splitlines(),
            fromfile=f"old: {path}",
            tofile=f"new: {path}",
            lineterm="",
        )
        return "\n".join(diff) or f"Edited {path} (no changes)"
    except Exception as e:
        return f"Error: {e}"


def arxiv_search(query: str, max_results: int = 5) -> "str | list[dict[str, Any]]":
    if query == "":
        return "Error: query cannot be empty"
    client = arxiv.Client()
    search = arxiv.Search(
        query=query, max_results=max_results, sort_by=arxiv.SortCriterion.SubmittedDate
    )
    results = []
    for result in client.results(search):
        paper = {
            "id": result.entry_id.split("/abs/")[-1],
            "title": result.title,
            "authors": [a.name for a in result.authors],
            "abstract": result.summary,
            "publicationDate": result.published.astimezone().strftime("%Y-%m-%d"),
            "url": result.entry_id,
        }
        results.append(paper)
    return results[::-1]  # oldest first


# arXiv 编号形态: 新式 2101.00001 / 2101.00001v2, 老式 hep-th/9901001v1,
# 以及少数带点的分类名(如 math.GT/0309136)。只允许这些字符, 其余一律拒绝 ——
# 这个参数来自模型(间接来自用户), 拼进 shell 命令前必须白名单。
_ARXIV_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]*(?:/[A-Za-z0-9.\-]+)?(?:v\d+)?$")


def read_arxiv(paper_id: str) -> str:
    """抓 arXiv 论文正文(arxiv2md)。

    paper_id 拼进的是**shell 命令**, 而这条路径此前既没过危险命令过滤、也没走沙箱
    (对比 run_bash / 后台任务都会包沙箱), 一个 ``;`` 就能以服务进程身份执行任意
    命令(渗透测试 H1 的同类变体)。三重防护: 形态白名单 → 走沙箱 → 参数用 -- 隔断。
    """
    if not paper_id:
        return "Error: paper_id is required"
    pid = str(paper_id).strip()
    if not _ARXIV_ID_RE.match(pid) or len(pid) > 64:
        return "Error: invalid arXiv id"
    command = f"arxiv2md -- {pid} --remove-refs --remove-toc -o -"
    try:
        workdir = str(get_session_workdir())
        r = subprocess.run(
            _sandbox_argv(command, workdir),
            shell=False if _sandboxed() else not _BASH,
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=120,
        )
        out = (r.stdout + r.stderr).strip()
        return out[:50000] if out else "(no output)"
    except subprocess.TimeoutExpired:
        return "Error: Timeout (120s)"


def rag(query: str):
    if not query:
        return "Error: query cannot be empty"
    d = {"query": query, "mode": "naive", "chunk_top_k": 5, "enable_rerank": False}
    r = requests.post(RAG_ENDPOINT, json=d, timeout=300)
    j = r.json()
    return j["data"].get("chunks", [])


def skills_dir_field(skills_dir) -> str:
    """技能段里 `Skills dir: <path>` 一行的单点措辞。

    get_descriptions 用它构造, science 模板预览用 skills_dir_from_listing 提取真值后
    经同一函数换成 {skills_dir} 占位——改措辞/标题只需改这两个函数, 三处自动同步。
    """
    return f"Skills dir: {skills_dir}"


def skills_listing_block(skills_dir, body: str) -> str:
    """系统提示词技能段文本(# Skills 标题 + 使用指引 + 清单)。"""
    return (
        f"\n# Skills\nUse `load_skill` to access specialized knowledge before tackling unfamiliar topics.\n"
        f"{skills_dir_field(skills_dir)}\nSkills available:\n{body}"
    )


def skills_dir_from_listing(text: str):
    """从 skills_listing_block 产出的文本里提取运行时技能目录真值(未命中返回 None)。"""
    m = re.search(re.escape("Skills dir: ") + r"([^\n]+)", text)
    return m.group(1).strip() if m else None


def parse_skill_frontmatter(text: str) -> tuple:
    """Parse YAML frontmatter between --- delimiters."""
    match = re.match(r"^---\n(.*?)\n---\n(.*)", text, re.DOTALL)
    if not match:
        return {}, text
    meta = yaml.safe_load(match.group(1).strip())
    return meta, match.group(2).strip()


# -- SkillLoader: scan skills/<name>/SKILL.md with YAML frontmatter --
class SkillLoader:
    def __init__(self, skills_dir: Path):
        self.skills_dir = skills_dir
        self.skills: dict[str, Any] = {}
        self._load_all()

    def _load_all(self):
        if not self.skills_dir.exists():
            return
        for f in sorted(self.skills_dir.rglob("SKILL.md")):
            text = f.read_text()
            meta, body = self._parse_frontmatter(text)
            name = meta.get("name", f.parent.name)
            self.skills[name] = {"meta": meta, "body": body, "path": str(f)}

    def _parse_frontmatter(self, text: str) -> tuple:
        """Parse YAML frontmatter between --- delimiters."""
        return parse_skill_frontmatter(text)

    def get_descriptions(self) -> str:
        """Layer 1: short descriptions for the system prompt."""
        if not self.skills:
            return skills_listing_block(self.skills_dir, "(no skills available)")
        lines = []
        for name, skill in self.skills.items():
            desc = skill["meta"].get("description", "No description")
            tags = skill["meta"].get("tags", "")
            line = f"  - {name}: {desc}"
            if tags:
                line += f" [{tags}]"
            lines.append(line.strip())
        return skills_listing_block(self.skills_dir, "\n".join(lines))

    def get_content(self, name: str) -> str:
        """Layer 2: full skill body returned in tool_result."""
        skill = self.skills.get(name)
        if not skill:
            return f"Error: Unknown skill '{name}'. Available: {', '.join(self.skills.keys())}"
        return (
            f'<skill name="{name}" path="{skill["path"]}">\n{skill["body"]}\n</skill>'
        )


skill_loader = SkillLoader(SKILLS_DIR)


# -- 会话项目技能: 实时扫描 <workdir>/skills, 同名优先于全局 --
# 会话项目目录复用上文的 session workdir 机制(_SESSION_WORKDIR, 服务端在
# 会话进入/结束时绑定/清除), load_skill/create_skill 据此解析项目技能。
def _bound_project_dir():
    """线程上显式绑定的项目目录; 不回落 WORKDIR —— 项目技能语义必须真实绑定。

    get_session_workdir() 对文件工具有 WORKDIR 回落(服务 cwd), 直接沿用会把
    无项目会话的"项目技能"错误地写进服务目录, 故这里单独读取原始绑定值。"""
    return getattr(_SESSION_WORKDIR, "workdir", None)


# 项目技能扫描缓存: {project_root: (monotonic_ts, scan_result)}; TTL 内直接命中,
# create_skill 落盘后主动失效(见 project_skills_scan docstring)
_PROJECT_SKILLS_TTL = 2.0
_PROJECT_SKILLS_CACHE: dict[str, tuple[float, dict]] = {}
_PROJECT_SKILLS_LOCK = threading.Lock()


def bound_project_dir():
    """Public alias of _bound_project_dir: raw binding without WORKDIR fallback.

    Agent 的并行工具线程重绑定时必须用原始值 —— 经 get_session_workdir() 捕获
    会把 WORKDIR 回落值固化成"绑定", 项目技能解析随之指向服务 cwd。"""
    return _bound_project_dir()


def project_skills_cache_clear(workdir=None) -> None:
    """Drop the scan cache for one project (or all); used by tests and ops."""
    with _PROJECT_SKILLS_LOCK:
        if workdir is None:
            _PROJECT_SKILLS_CACHE.clear()
        else:
            try:
                _PROJECT_SKILLS_CACHE.pop(str(Path(workdir).resolve()), None)
            except OSError:
                pass


def project_skills_scan(workdir) -> dict:
    """Live-ish scan of <workdir>/skills/**/SKILL.md -> {name: {meta, body, path}}.

    Results are cached per project with a short TTL: a several-thousand-skill
    project must not rglob + re-read every file on every turn of system-prompt
    assembly. Edits still surface promptly (TTL 2s is far below a typical
    turn) and create_skill invalidates the entry it wrote immediately.
    Callers get a shallow copy so cache contents are never mutated.
    """
    if not workdir:
        return {}
    try:
        key = str(Path(workdir).resolve())
    except OSError:
        return {}
    now = time.monotonic()
    with _PROJECT_SKILLS_LOCK:
        hit = _PROJECT_SKILLS_CACHE.get(key)
        if hit and now - hit[0] < _PROJECT_SKILLS_TTL:
            return dict(hit[1])
    out: dict[str, Any] = {}
    root = Path(workdir) / "skills"
    if root.exists():
        for f in sorted(root.rglob("SKILL.md")):
            try:
                text = f.read_text(encoding="utf-8")
            except OSError:
                continue
            meta, body = parse_skill_frontmatter(text)
            if not isinstance(meta, dict):
                meta = {}
            name = str(meta.get("name") or "").strip() or f.parent.name
            out[name] = {"meta": meta, "body": body, "path": str(f), "project": True}
    with _PROJECT_SKILLS_LOCK:
        _PROJECT_SKILLS_CACHE[key] = (time.monotonic(), out)
        # 防膨胀: 项目数超限时淘汰最旧缓存项
        if len(_PROJECT_SKILLS_CACHE) > 64:
            oldest = min(
                _PROJECT_SKILLS_CACHE, key=lambda k: _PROJECT_SKILLS_CACHE[k][0]
            )
            _PROJECT_SKILLS_CACHE.pop(oldest, None)
    return dict(out)


# 会话归属登记表(模块级, 按会话 scope 键): create_skill 的全局写入门控需要
# 用户身份, 而并行工具线程没有 ContextVar/thread-local 绑定 —— 会话 scope
# 已在全链路重绑(get_session_scope), 据此查这张表即可, 不依赖线程状态。
# 登记在会话绑定时写入(science 层), 会话结束时清除。
_SESSION_USERS: dict[str, dict] = {}
_SESSION_USERS_LOCK = threading.Lock()


def set_session_user(scope, name=None, multi=False) -> None:
    """Record (or with name=None forget) the owning account of a session scope."""
    key = str(scope) if scope else "default"
    with _SESSION_USERS_LOCK:
        if name is None:
            _SESSION_USERS.pop(key, None)
        else:
            _SESSION_USERS[key] = {"name": str(name), "multi": bool(multi)}


def _session_user_info() -> dict:
    with _SESSION_USERS_LOCK:
        return dict(_SESSION_USERS.get(get_session_scope()) or {})


def _user_global_skills_dir(name: str) -> Path:
    """Per-user global skills dir in multi-user science deployments.

    Mirrors science_auth._user_data_dir layout (<science root>/users/<user>/):
    全局技能按用户隔离 —— 描述只进入该用户自己的 system prompt, 互不干扰。
    """
    root = os.environ.get("SIGMAFLOW_SCIENCE_DIR") or os.path.join(
        os.path.expanduser("~"), ".sigmaflow", "science"
    )
    return Path(root) / "users" / str(name)[:64] / "skills"


def load_skill_resolved(name: str) -> str:
    """load_skill with project precedence: a same-name project skill wins."""
    name = str(name or "").strip()
    wd = _bound_project_dir()
    if wd:
        sk = project_skills_scan(str(wd)).get(name)
        if sk:
            return (
                f'<skill name="{name}" path="{sk["path"]}" scope="project">\n'
                f"{sk['body']}\n</skill>"
            )
    return skill_loader.get_content(name)


_SKILL_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")


def create_skill(
    name: str = "",
    description: str = "",
    content: str = "",
    scope: str = "project",
    overwrite: bool = False,
) -> str:
    """Create a skill (dir + SKILL.md with frontmatter, agentskills.io form).

    scope='project' writes to <workdir>/skills/<name>/ (requires a bound
    project directory); scope='global' writes to the loader's skills dir.
    Project skills take effect on the next turn (live scan); the global
    loader view is rebuilt right away when the backend supports it.
    """
    name = str(name or "").strip()
    if not _SKILL_NAME_RE.fullmatch(name):
        return (
            "Error: name 必须是 1-64 位小写字母/数字/连字符，"
            "不能以连字符开头或结尾（如 pdf-processing）。"
        )
    description = str(description or "").strip()
    if not description:
        return "Error: description 必填——模型依据它判断何时加载该技能，请写具体。"
    body = str(content or "").strip()
    if not body:
        return "Error: content 必填：SKILL.md 正文（markdown，不要自带 frontmatter）。"
    scope = str(scope or "project").strip().lower()
    if scope in ("project", "workdir", "local"):
        wd = _bound_project_dir()
        if not wd:
            return "Error: 当前会话未绑定项目目录，无法创建项目技能；请改用 scope='global'。"
        root = Path(wd) / "skills" / name
        scope_label = "project"
    elif scope in ("global", "user"):
        # 全局技能按用户隔离: 多用户会话写入该用户自己的全局目录(读取侧
        # _ScienceSkillView 本就按用户解析同一目录), 不同用户互不干扰;
        # 单用户模式沿用共享 skills 目录, 行为不变。
        info = _session_user_info()
        if info.get("multi") and info.get("name"):
            root = _user_global_skills_dir(info["name"]) / name
        else:
            root = Path(str(skill_loader.skills_dir)) / name
        scope_label = "global"
    else:
        return "Error: scope 只支持 'project' 或 'global'。"
    target = root / "SKILL.md"
    if target.exists() and not overwrite:
        return f"Error: 技能已存在：{target}。如需覆盖请传 overwrite=true。"
    if body.startswith("---"):
        # 模型直接给了完整 frontmatter 文本: 原样落盘
        text = body if body.endswith("\n") else body + "\n"
    else:
        front = yaml.safe_dump(
            {"name": name, "description": description},
            allow_unicode=True,
            sort_keys=False,
        )
        text = f"---\n{front}---\n\n{body}\n"
    try:
        root.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    except OSError as e:
        return f"Error: 写入失败：{e}"
    if scope_label == "project" and wd:
        # 落盘后立即失效该项目缓存, 本轮/下次扫描即可见
        try:
            key = str(Path(wd).resolve())
            with _PROJECT_SKILLS_LOCK:
                _PROJECT_SKILLS_CACHE.pop(key, None)
        except OSError:
            pass
    # 全局目录落盘后立刻刷新 loader 视图: 项目技能靠实时扫描, 无需刷新;
    # science 多用户视图按用户重建(rebuild(user=...) 显式传用户 —— 并行池线程
    # 没有 ContextVar, 默认重建会回落 OS 用户写坏当前用户视图); 单机回落 _load_all
    if scope_label == "global":
        try:
            if info.get("multi") and info.get("name"):
                skill_loader.rebuild(user=info["name"])
            else:
                getattr(skill_loader, "rebuild", skill_loader._load_all)()
        except TypeError:
            try:
                skill_loader.rebuild()
            except Exception:
                pass
        except Exception:
            pass
    return f"Skill created: {target}\nscope: {scope_label}\nname: {name}\n" + (
        "项目技能下一轮对话即生效（实时扫描）。"
        if scope_label == "project"
        else "全局技能清单已刷新。"
    )


# -- Compactor: compact history --
# 参考 pi 的 compaction 设计重写: 触发提前(window-reserve)/保尾窗口/
# 结构化摘要/previousSummary 迭代/文件清单累计/序列化截断/切点永不落在
# 工具结果上。旧方案一次性丢掉全部历史, 模型失去近期工作细节; 新方案
# 保留最近约 COMPACT_KEEP_RECENT_TOKENS 的原文, 只替换更早的部分。

_COMPACT_MARKER = "[Conversation compressed"

# 摘要时视为文件操作的工具名: read_* 只读, write/edit 修改
_COMPACT_READ_TOOLS = {"read", "read_arxiv", "rag"}
_COMPACT_WRITE_TOOLS = {"write", "edit"}


class Compactor:
    def __init__(
        self,
        transcript_dir: Path,
        client=None,
        max_model_len=None,
        model=None,
        overrides=None,
        on_event=None,
    ):
        self.on_event = on_event  # 压缩生命周期回调: 生成摘要前发 {kind:'compactStart'}
        self.transcript_dir = transcript_dir
        self.client = client
        self.max_model_len = max_model_len
        self.model = model
        self.last_meta: Any = None  # 上次压缩的事件元数据(dict)或 None
        # 运行参数覆盖: web 设置面板按 key 写入; 缺省回落到模块常量(env 可调)
        self.overrides: dict = dict(overrides or {})

    def _cfg(self, key: str, kind, default_value):
        # 读取一个压缩参数: overrides(设置面板) > 模块常量(env) > 内置默认
        try:
            v = self.overrides.get(key)
            if v is None:
                v = globals().get(key, default_value)
            return kind(v) if v is not None else default_value
        except Exception:
            return default_value

    # -- token 估算: 中日韩字符约 1 token/字, 其余约 3.5 字符/token --
    @staticmethod
    def _tokens_of(text: object) -> int:
        if not isinstance(text, str):
            text = str(text or "")
        if not text:
            return 0
        cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
        return max(1, int(cjk + (len(text) - cjk) / 3.5))

    def estimate_tokens(self, messages: list) -> int:
        return sum(self._tokens_of(self._msg_text(m)) for m in messages) + 8 * len(
            messages
        )

    @staticmethod
    def _msg_text(m: dict) -> str:
        c = m.get("content")
        if isinstance(c, str):
            return c
        if isinstance(c, list):
            parts = []
            for part in c:
                if isinstance(part, dict):
                    parts.append(str(part.get("text") or part.get("content") or ""))
                else:
                    parts.append(str(part))
            return "\n".join(parts)
        return str(c or "")

    @staticmethod
    def _clip(text: str, limit: int) -> str:
        if len(text) <= limit:
            return text
        return text[:limit] + f"\n[... {len(text) - limit} chars truncated]"

    @staticmethod
    def _is_turn_start(m: dict) -> bool:
        # 安全切点: user 消息且不携带 tool_result(pi: 切点永不落在工具结果上,
        # 工具结果必须与其 tool_call 成对保留)
        if m.get("role") != "user":
            return False
        c = m.get("content")
        if isinstance(c, list) and any(
            isinstance(p, dict) and p.get("type") == "tool_result" for p in c
        ):
            return False
        return True

    # -- 切点: 从尾部往前累计 token 到保尾预算; 切点必须落在轮首 --
    def _cut_index(self, messages: list, keep_tokens: int) -> int:
        n = len(messages)
        if self.max_model_len:
            keep_tokens = min(keep_tokens, max(1500, int(self.max_model_len * 0.15)))
        total = 0
        cut = n
        # 含 index 0: 越过预算的那条作为保留头(pi: 近期重消息原文保留)
        for i in range(n - 1, -1, -1):
            total += self._tokens_of(self._msg_text(messages[i]))
            if total >= keep_tokens:
                cut = i
                break
        else:
            return n  # 全部消息都在保留窗口内, 无可压缩段
        # 落在轮中时回退到轮首(窗口略大, 保证工具结果与其 tool_call 成对)
        while cut > 0 and not self._is_turn_start(messages[cut]):
            cut -= 1
        if cut == 0:
            # split-turn 精神的近似: 越界发生在首条消息 → 首轮整体过大,
            # 从下一个轮首切断, 让巨轮进入摘要段; 没有下一个轮首则整体保留
            for j in range(1, n):
                if self._is_turn_start(messages[j]):
                    return j
            return n
        return cut

    # -- 序列化正文: [User]/[Assistant]/[Tool result] 风格, 单条截断 --
    @staticmethod
    def _call_parts(tc) -> tuple:
        if isinstance(tc, dict):
            fn = tc.get("function") or {}
            tid, name, args = tc.get("id"), fn.get("name"), fn.get("arguments", {})
        else:
            fn = getattr(tc, "function", None)
            tid = getattr(tc, "id", None)
            name = getattr(fn, "name", None)
            args = getattr(fn, "arguments", {})
        if isinstance(args, str):
            args_s = args
        else:
            args_s = json.dumps(args, ensure_ascii=False, default=str)
        return tid, name or "tool", args_s

    def _tool_name_map(self, messages: list) -> dict:
        names = {}
        for m in messages:
            if m.get("role") != "assistant":
                continue
            for tc in m.get("tool_calls") or []:
                tid, name, _ = self._call_parts(tc)
                if tid and name:
                    names[tid] = name
        return names

    def _serialize(self, messages: list, names: dict) -> str:
        result_chars = self._cfg("COMPACT_SERIAL_RESULT_CHARS", int, 2000)
        arg_chars = self._cfg("COMPACT_SERIAL_ARG_CHARS", int, 200)
        lines = []
        for m in messages:
            role = m.get("role")
            if role == "assistant":
                text = self._msg_text(m).strip()
                if text:
                    lines.append(f"[Assistant]: {self._clip(text, 8000)}")
                calls = m.get("tool_calls") or []
                if calls:
                    parts = []
                    for tc in calls:
                        _, name, args_s = self._call_parts(tc)
                        parts.append(f"{name}({self._clip(args_s, arg_chars)})")
                    lines.append("[Assistant tool calls]: " + "; ".join(parts))
            elif role == "user":
                c = m.get("content")
                if isinstance(c, list):
                    for part in c:
                        if isinstance(part, dict) and part.get("type") == "tool_result":
                            tid = part.get("tool_use_id")
                            body = part.get("content")
                            if not isinstance(body, str):
                                body = self._msg_text({"content": body})
                            lines.append(
                                f"[Tool result of {names.get(tid, '') or 'tool'}]: "
                                + self._clip(body.strip(), result_chars)
                            )
                        else:
                            text = (
                                str(part.get("text") or "")
                                if isinstance(part, dict)
                                else str(part)
                            )
                            if text:
                                lines.append(f"[User]: {self._clip(str(text), 8000)}")
                else:
                    text = self._msg_text(m).strip()
                    if text:
                        lines.append(f"[User]: {self._clip(text, 8000)}")
            elif role == "tool":
                tid = m.get("tool_call_id")
                body = self._msg_text(m).strip()
                lines.append(
                    f"[Tool result of {names.get(tid, '') or 'tool'}]: "
                    + self._clip(body, result_chars)
                )
        return "\n".join(lines)

    # -- 文件清单: 从 tool_calls 参数位收集(pi details: read/modified files) --
    def _collect_files(self, messages: list) -> tuple:
        read_files, modified_files = [], []
        for m in messages:
            if m.get("role") != "assistant":
                continue
            for tc in m.get("tool_calls") or []:
                _, name, args_s = self._call_parts(tc)
                base = str(name).split("__")[-1].lower()
                try:
                    args = json.loads(args_s) if args_s.strip().startswith("{") else {}
                except Exception:
                    args = {}
                path = next(
                    (
                        args[k]
                        for k in ("path", "file_path", "filepath", "file")
                        if isinstance(args.get(k), str)
                    ),
                    "",
                )
                if not path:
                    continue
                path = str(path)[:200]
                if base in _COMPACT_WRITE_TOOLS:
                    if path not in modified_files:
                        modified_files.append(path)
                elif base in _COMPACT_READ_TOOLS and path not in read_files:
                    read_files.append(path)
        return read_files, modified_files

    @staticmethod
    def _file_section(prev_summary, tag) -> list:
        if not prev_summary:
            return []
        match = re.search(rf"<{tag}>\n([\s\S]*?)</{tag}>", prev_summary)
        if not match:
            return []
        return [ln.strip() for ln in match.group(1).splitlines() if ln.strip()]

    # -- Layer 2: summary_compact - 摘要较早部分 + 摘要卡追加到会话末尾 --
    # 摘要卡按时间顺序作为最新消息放在保留轮次之后(pi 的 compaction entry 语义);
    # 旧摘要卡(任意位置)移除, 其内容经 previousSummary 并入新摘要
    def summary_compact(
        self,
        messages: list,
        force: bool = False,
        keep_tokens_override: int = 0,
        on_delta=None,
    ) -> list:
        self.last_meta = None
        keep_tokens = int(keep_tokens_override or 0) or self._cfg(
            "COMPACT_KEEP_RECENT_TOKENS", int, 16000
        )
        # 旧摘要卡可在列表任意位置(首次在头部, 之后始终是上轮追加的尾部)
        marker_idx = -1
        for i, m in enumerate(messages):
            c = m.get("content")
            if isinstance(c, str) and c.startswith(_COMPACT_MARKER):
                marker_idx = i
        prev_summary = messages[marker_idx].get("content") if marker_idx >= 0 else None
        cut = self._cut_index(messages, keep_tokens)
        if cut >= len(messages):
            return messages  # 保留窗口覆盖了全部消息, 无可摘要段
        # 摘要跨度 = [0, cut) 且不含旧卡; 旧卡若落在保留区则单独剔除
        span = [m for i, m in enumerate(messages[:cut]) if i != marker_idx]
        old_card_in_kept = marker_idx >= cut
        dropped = len(span) + (1 if marker_idx >= 0 else 0)
        if dropped <= 0 or (
            not force and dropped < self._cfg("COMPACT_MIN_DROPS", int, 4)
        ):
            return messages
        if self.on_event:
            # 开始生成摘要: 前端借此先渲染"压缩会话"等待卡, 摘要完成事件原地填内容
            try:
                self.on_event({"kind": "compactStart"})
            except Exception:
                pass
        kept = [m for i, m in enumerate(messages[cut:]) if i + cut != marker_idx]
        names = self._tool_name_map(messages)
        # 全文转存 transcripts, 供事后审计
        transcript_path = None
        try:
            tdir = Path(self.transcript_dir)
            tdir.mkdir(parents=True, exist_ok=True)
            transcript_path = tdir / f"transcript_{int(time.time())}.jsonl"
            with open(transcript_path, "w", encoding="utf-8") as f:
                for msg in messages:
                    f.write(json.dumps(msg, default=str, ensure_ascii=False) + "\n")
            print(f"{' ' * 12}transcript saved: {transcript_path}")
        except Exception as e:
            print(
                f"{' ' * 12}compact transcript dump failed (compaction still applies): {e}"
            )
        # 文件清单 = 本段 tool_calls 采集 + 旧摘要清单(跨压缩累计)
        sec_read, sec_mod = self._collect_files(span)
        for p2 in self._file_section(prev_summary, "read-files"):
            if p2 not in sec_read:
                sec_read.append(p2)
        for p2 in self._file_section(prev_summary, "modified-files"):
            if p2 not in sec_mod:
                sec_mod.append(p2)
        summary = self._summarize(span, names, prev_summary, on_delta=on_delta)
        if not summary:
            # 摘要失败不阻塞会话: 机械兜底说明, 保尾照常生效
            summary = (
                "(本次压缩的摘要生成失败（模型请求未返回内容）, 早期消息已按原文保留在上方, 上下文占位不变; "
                + (
                    f"原始会话已转存 {transcript_path.name}。 "
                    if transcript_path
                    else ""
                )
                + "可稍后在圆环弹卡再次点击「压缩」重试生成摘要。）"
            )
        marker_text = _COMPACT_MARKER
        if transcript_path is not None:
            marker_text += f" · transcript {transcript_path.name}"
        marker_text += f"]\n\n{summary}"
        if sec_read:
            marker_text += (
                "\n\n<read-files>\n" + "\n".join(sec_read[:200]) + "\n</read-files>"
            )
        if sec_mod:
            marker_text += (
                "\n\n<modified-files>\n"
                + "\n".join(sec_mod[:200])
                + "\n</modified-files>"
            )
        # 新摘要卡按时间顺序追加到末尾(用户视角: 压缩那一刻的最新一条消息)
        new_messages = [*kept, {"role": "user", "content": marker_text}]
        drop_old_idx = (marker_idx - cut) if old_card_in_kept else -1
        self.last_meta = {
            "summaryTokens": int(getattr(self, "last_usage_tokens", 0) or 0),
            "summaryInputTokens": int(getattr(self, "last_input_tokens", 0) or 0),
            "applied": True,
            "removed": cut,  # 前端需从头部删除的条数(含落在其中的旧卡)
            "dropOldIdx": drop_old_idx,  # 旧卡若在保留区, 删头后的相对索引(-1=已随头部删除)
            "kept": len(kept),
            "droppedTotal": dropped,
            "tokens_before": self.estimate_tokens(messages),
            "transcript": transcript_path.name if transcript_path else "",
            "text": marker_text,
        }
        print(
            f"{' ' * 12}compacted: dropped {dropped}, kept {len(kept)}, tokens before ~{self.estimate_tokens(messages)}"
        )
        return new_messages

    # -- 摘要请求: 结构化 pi 摘要 + 迭代 previousSummary; 失败返回空 --
    def _summary_prompt(self, span: list, names: dict, prev_summary=None) -> str:
        conversation = self._serialize(span, names)
        prompt = SUMMARY_PROMPT
        if prev_summary:
            prompt += f"\n\n### Previous summary (iterate on it; keep still-relevant points, do not repeat verbatim):\n{prev_summary}\n"
        prompt += f"\n\n### Conversation:\n{conversation}"
        return prompt

    def _summarize(
        self, span: list, names: dict, prev_summary=None, on_delta=None
    ) -> str:
        if self.client is None:
            return ""
        prompt = self._summary_prompt(span, names, prev_summary)
        # 流式优先: delta 逐段推给调用方(手动压缩的等待消息可以实时渲染);
        # 网关不支持流式时退回非流式路径, 结果一致
        if on_delta is not None:
            text = self._summarize_stream(prompt, on_delta)
            if text is not None:
                return text
        model = self.model or MODEL
        self.last_usage_tokens = 0
        self.last_input_tokens = 0
        try:
            if self.client.__class__.__name__ == "Anthropic":
                response = self.client.messages.create(
                    model=model,
                    messages=[{"role": "user", "content": prompt}],
                    max_tokens=self._cfg("COMPACT_TOKENS", int, 4096),
                )
                summary = response.content[0].text
                self.last_usage_tokens = (
                    getattr(getattr(response, "usage", None), "output_tokens", 0) or 0
                )
                self.last_input_tokens = (
                    getattr(getattr(response, "usage", None), "input_tokens", 0) or 0
                )
            else:
                response = self.client.chat.completions.create(
                    model=model,
                    messages=[{"role": "user", "content": prompt}],
                    max_tokens=self._cfg("COMPACT_TOKENS", int, 4096),
                )
                summary = (response.choices[0].message.content or "").strip()
                self.last_usage_tokens = (
                    getattr(getattr(response, "usage", None), "completion_tokens", 0)
                    or 0
                )
                self.last_input_tokens = (
                    getattr(getattr(response, "usage", None), "prompt_tokens", 0) or 0
                )
            print(
                f"{' ' * 12}summary({len(summary)} chars, {self.last_usage_tokens} tokens) via {model}"
            )
            return summary
        except Exception as e:
            # 摘要失败: 上层走机械兜底, 会话不中断
            print(f"{' ' * 12}compact summary failed, fallback note: {e}")
            return ""

    def _summarize_stream(self, prompt: str, on_delta):
        # 流式摘要: 逐 delta 回调, 返回全文; 失败返回 None 交由非流式路径重试
        if self.client is None:
            return None
        model = self.model or MODEL
        self.last_usage_tokens = 0
        self.last_input_tokens = 0
        try:
            parts: list[str] = []
            buf: list[str] = []

            def _flush(final=False):
                # 服务端先按 ~48 字符合并, 降低回调/SSE 频率
                if buf and (final or sum(len(x) for x in buf) >= 48):
                    text = "".join(buf)
                    buf.clear()
                    parts.append(text)
                    try:
                        on_delta(text)
                    except Exception:
                        # on_delta 故障只影响展示, 压缩照常
                        pass

            if self.client.__class__.__name__ == "Anthropic":
                with self.client.messages.stream(
                    model=model,
                    messages=[{"role": "user", "content": prompt}],
                    max_tokens=self._cfg("COMPACT_TOKENS", int, 4096),
                ) as stream:
                    for t in stream.text_stream:
                        if t:
                            buf.append(t)
                            _flush()
                    _flush(final=True)
                    final_msg = stream.get_final_message()
                    usage = getattr(final_msg, "usage", None)
                    self.last_usage_tokens = getattr(usage, "output_tokens", 0) or 0
                    self.last_input_tokens = getattr(usage, "input_tokens", 0) or 0
            else:
                try:
                    stream = self.client.chat.completions.create(
                        model=model,
                        messages=[{"role": "user", "content": prompt}],
                        max_tokens=self._cfg("COMPACT_TOKENS", int, 4096),
                        stream=True,
                        stream_options={"include_usage": True},
                    )
                except Exception:
                    # 个别网关不识别 stream_options, 去掉后重试
                    stream = self.client.chat.completions.create(
                        model=model,
                        messages=[{"role": "user", "content": prompt}],
                        max_tokens=self._cfg("COMPACT_TOKENS", int, 4096),
                        stream=True,
                    )
                usage_seen = None
                for chunk in stream:
                    ch_usage = getattr(chunk, "usage", None)
                    if ch_usage is not None:
                        usage_seen = ch_usage
                    choices = getattr(chunk, "choices", None) or []
                    delta = ""
                    if choices:
                        delta = (
                            getattr(getattr(choices[0], "delta", None), "content", None)
                            or ""
                        )
                    if delta:
                        buf.append(delta)
                        _flush()
                _flush(final=True)
                if usage_seen is not None:
                    self.last_usage_tokens = (
                        getattr(usage_seen, "completion_tokens", 0) or 0
                    )
                    self.last_input_tokens = (
                        getattr(usage_seen, "prompt_tokens", 0) or 0
                    )
            text = "".join(parts).strip()
            if not text:
                raise RuntimeError("empty stream")
            if not self.last_usage_tokens:
                # 网关流式下没回 usage: 用本地估算兜底
                self.last_usage_tokens = self._tokens_of(text)
            if not self.last_input_tokens:
                self.last_input_tokens = self._tokens_of(prompt)
            print(
                f"{' ' * 12}summary({len(text)} chars, ~{self.last_usage_tokens} tokens) via {model} [stream]"
            )
            return text
        except Exception as e:
            print(
                f"{' ' * 12}compact summary stream failed, falling back to non-stream: {e}"
            )
            return None

    # -- 触发器: 实际用量与估算取大者决定是否走摘要压缩(pi: tokens > window-reserve) --
    def auto_compact(self, messages: list, force=False, context_ratio=0) -> list:
        est_ratio = (
            self.estimate_tokens(messages) / self.max_model_len
            if self.max_model_len
            else 0
        )
        ratio = max(est_ratio, context_ratio or 0)
        threshold = self._cfg("COMPACT_RATIO", float, 0.85)
        hard_limit = self._cfg("COMPACT_THRESHOLD", int, 10**20)
        enabled = self._cfg("COMPACT_ENABLED", bool, True)
        # pi 语义: enabled=False 只关自动触发, 手动 /compact 仍然可用
        window = self.max_model_len or 0
        auto = enabled and (
            ratio >= threshold or (ratio * window if window else 0) > hard_limit
        )
        if force or auto:
            # 双来源数值进日志: est=字符级估读, usage=API 返回摊到窗口的占比; 事后审计一眼分辨触发源
            est_tokens = (
                int(est_ratio * self.max_model_len) if self.max_model_len else est_ratio
            )
            usage_tokens = (
                int((context_ratio or 0) * self.max_model_len)
                if self.max_model_len
                else context_ratio
            )
            reason = (
                "manual"
                if force
                else f"est={est_tokens} tokens, api_usage={usage_tokens} tokens, window={self.max_model_len}"
            )
            print(
                f"{Prompt.Compact}{'manual compact' if force else f'auto compact triggered ({reason})'}"
            )
            return self.summary_compact(messages, force=force)
        # 未触发: 只做轻量裁剪; 未发生压缩时清掉上次的事件残留
        messages = self.tool_compact(messages, context_ratio=context_ratio)
        self.last_meta = None
        return messages

    # -- Layer 1: tool_compact - replace old tool results with placeholders --
    def tool_compact(self, messages: list, context_ratio: float = 0) -> list:
        # Collect tool results while tracking the tool names already seen.
        tool_results = []
        tool_name_map = {}
        for msg in messages:
            content = msg.get("content", [])
            match msg["role"]:
                case "assistant":
                    if isinstance(content, list):
                        for block in content:
                            if hasattr(block, "type") and block.type == "tool_use":
                                tool_name_map[block.id] = block.name
                    for tool_call in msg.get("tool_calls", []):
                        if isinstance(tool_call, dict):
                            tool_id = tool_call.get("id")
                            tool_name = tool_call.get("function", {}).get("name")
                        else:
                            tool_id = getattr(tool_call, "id", None)
                            function = getattr(tool_call, "function", None)
                            tool_name = getattr(function, "name", None)
                        if tool_id and tool_name:
                            tool_name_map[tool_id] = tool_name
                case "user" if isinstance(content, list):
                    for part in content:
                        if isinstance(part, dict) and part.get("type") == "tool_result":
                            tool_name = tool_name_map.get(
                                part.get("tool_use_id", ""), "unknown"
                            )
                            tool_results.append((part, tool_name))
                case "tool":
                    tool_name = tool_name_map.get(
                        msg.get("tool_call_id", ""), "unknown"
                    )
                    tool_results.append((msg, tool_name))
                case _:
                    continue
        if len(tool_results) <= KEEP_RECENT_TOOL:
            pass
        else:
            # Clear old results (keep last KEEP_RECENT_TOOL). 默认禁用, 旧逻辑仅作开关保留
            to_clear = (
                tool_results[:-KEEP_RECENT_TOOL]
                if KEEP_RECENT_TOOL > 0
                else tool_results
            )
            for result, tool_name in to_clear:
                if (
                    isinstance(result.get("content"), str)
                    and len(result["content"]) < 100
                ):
                    continue
                result["content"] = f"[Previous: used {tool_name}]"
        # 软压力裁剪(dsh pruner 思路): 估算 token 或真实占用占比超过阈值时,
        # 把较早的大结果保头截尾 — 零模型调用即可缓解压力, 推迟全量 summary;
        # 原文转存入 transcripts 目录, 可事后审计
        if PRUNE_TOOL_RESULTS:
            token_ratio = (
                self.estimate_tokens(messages) / self.max_model_len
                if self.max_model_len
                else 0
            )
            if max(token_ratio, context_ratio) >= PRUNE_SOFT_RATIO:
                self._prune_tool_results(tool_results)
        return messages

    def _prune_tool_results(self, tool_results: list) -> None:
        """Trim old oversized tool results to head+tail, dumping originals first."""
        if len(tool_results) <= PRUNE_KEEP_RECENT:
            return
        to_prune = tool_results[:-PRUNE_KEEP_RECENT]
        marker = "[middle pruned:"
        dumped = []
        for result, tool_name in to_prune:
            content = result.get("content")
            if not isinstance(content, str) or len(content) < PRUNE_MIN_CHARS:
                continue
            if marker in content:
                continue  # 已经裁剪过, 不重复处理
            dumped.append({"tool": tool_name, "content": content})
            result["content"] = (
                content[:PRUNE_HEAD_CHARS]
                + f"\n[middle pruned: {len(content) - PRUNE_HEAD_CHARS - PRUNE_TAIL_CHARS} chars omitted, "
                f"full result saved to transcript]\n" + content[-PRUNE_TAIL_CHARS:]
            )
        if not dumped:
            return
        try:
            Path(self.transcript_dir).mkdir(exist_ok=True, parents=True)
            dump_path = (
                Path(self.transcript_dir)
                / f"pruned_results_{time.time_ns() // 1000000}.jsonl"
            )
            with open(dump_path, "a", encoding="utf-8") as f:
                for d in dumped:
                    f.write(json.dumps(d, ensure_ascii=False, default=str) + "\n")
            print(
                f"{' ' * 12}pruned {len(dumped)} tool result(s), originals saved: {dump_path}"
            )
        except Exception as e:
            # 转存失败不阻断裁剪本体, 只提示
            print(f"{' ' * 12}prune dump failed (trim still applied): {e}")


# -- TaskManager: CRUD with dependency graph, persisted as JSON files --
class TaskManager:
    # 单把锁串行化所有读写: 曾出现过并发 create 同时取到同一 _next_id、并行 write_text
    # 相互截断, 造成任务文件里出现「两个 JSON 尾部重叠拼接」的损坏记录
    _lock = threading.Lock()

    def __init__(self, tasks_dir: Path):
        self.dir = tasks_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        with TaskManager._lock:
            self._next_id = self._max_id() + 1

    def _max_id(self) -> int:
        ids = [int(f.stem.split("_")[1]) for f in self.dir.glob("task_*.json")]
        return max(ids) if ids else 0

    def _load(self, task_id: int) -> dict:
        path = self.dir / f"task_{task_id}.json"
        if not path.exists():
            raise ValueError(f"Task {task_id} not found")
        raw = path.read_text()
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            # 兼容历史损坏文件: 提取首个完整 JSON 对象并原子重写回去
            obj, _end = json.JSONDecoder().raw_decode(raw.lstrip())
            print(f"{' ' * 12}repaired corrupted task file: {path.name}")
            self._save(dict(obj))
            return obj

    def _save(self, task: dict):
        # 原子写: 先落临时文件再 rename, 避免写一半被并发读/进程中断截断
        path = self.dir / f"task_{task['id']}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(task, indent=2, ensure_ascii=False))
        tmp.replace(path)

    def create(self, subject: str, description: str = "") -> str:
        with TaskManager._lock:
            task = {
                "id": self._next_id,
                "subject": subject,
                "description": description,
                "status": "pending",
                "blockedBy": [],
                "blocks": [],
                "owner": "",
            }
            self._save(task)
            self._next_id += 1
            return json.dumps(task, indent=2, ensure_ascii=False)

    def get(self, task_id: int) -> str:
        return json.dumps(self._load(task_id), indent=2, ensure_ascii=False)

    def update(
        self,
        task_id: int,
        status: Optional[str] = None,
        add_blocked_by: Optional[list] = None,
        add_blocks: Optional[list] = None,
    ) -> str:
        with TaskManager._lock:
            return self._update_locked(task_id, status, add_blocked_by, add_blocks)

    def _update_locked(
        self,
        task_id: int,
        status: Optional[str] = None,
        add_blocked_by: Optional[list] = None,
        add_blocks: Optional[list] = None,
    ) -> str:
        task = self._load(task_id)
        if status:
            if status not in ("pending", "in_progress", "completed"):
                raise ValueError(f"Invalid status: {status}")
            task["status"] = status
            # When a task is completed, remove it from all other tasks' blockedBy
            if status == "completed":
                self._clear_dependency(task_id)
        if add_blocked_by:
            task["blockedBy"] = list(set(task["blockedBy"] + add_blocked_by))
        if add_blocks:
            task["blocks"] = list(set(task["blocks"] + add_blocks))
            # Bidirectional: also update the blocked tasks' blockedBy lists
            for blocked_id in add_blocks:
                try:
                    blocked = self._load(blocked_id)
                    if task_id not in blocked["blockedBy"]:
                        blocked["blockedBy"].append(task_id)
                        self._save(blocked)
                except ValueError:
                    pass
        self._save(task)
        return json.dumps(task, indent=2, ensure_ascii=False)

    def _clear_dependency(self, completed_id: int):
        """Remove completed_id from all other tasks' blockedBy lists."""
        for f in self.dir.glob("task_*.json"):
            try:
                task = self._load(int(f.stem.split("_")[1]))
            except (ValueError, json.JSONDecodeError):
                continue  # 无法解析的文件跳过, 不让整个列表视图崩溃
            if completed_id in task.get("blockedBy", []):
                task["blockedBy"].remove(completed_id)
                self._save(task)

    def list_all(self) -> str:
        with TaskManager._lock:
            tasks = []
            for f in sorted(self.dir.glob("task_*.json")):
                try:
                    tasks.append(self._load(int(f.stem.split("_")[1])))
                except (ValueError, json.JSONDecodeError):
                    continue  # 无法解析的文件跳过, 不让整个列表视图崩溃
        if not tasks:
            return "No tasks."
        lines = []
        for t in tasks:
            marker = {"pending": "[ ]", "in_progress": "[>]", "completed": "[x]"}.get(
                t["status"], "[?]"
            )
            blocked = f" (blocked by: {t['blockedBy']})" if t.get("blockedBy") else ""
            lines.append(f"{marker} #{t['id']}: {t['subject']}{blocked}")
        return "\n".join(lines)


def _tm_factory(scope: str) -> "TaskManager":
    d = TASKS_DIR / _scope_dir_name(scope) if scope != "default" else TASKS_DIR
    return TaskManager(d)


# 代理: TM.create/task_list 等经线程 scope 转发, 每会话独立目录与编号
TM = _ScopedProxy("task", _tm_factory)


# -- BackgroundManager: threaded execution + notification queue --
class BackgroundManager:
    def __init__(self):
        self.tasks = {}  # task_id -> {status, result, command}
        self._notification_queue = []  # completed task results
        self._lock = threading.Lock()

    def run(self, command: str) -> str:
        """Start a background thread, return task_id immediately."""
        task_id = str(uuid.uuid4())[:8]
        self.tasks[task_id] = {
            "status": "running",
            "result": None,
            "command": command,
            "proc": None,
        }
        # 线程不继承 ContextVar: 不带上下文过去, 后台命令就取不到请求级的沙箱账号,
        # 也读不到会话里设置的 run/项目上下文(与 chat 线程同一处理)。
        ctx = contextvars.copy_context()
        thread = threading.Thread(
            target=ctx.run,
            args=(self._execute, task_id, command, get_session_workdir()),
            daemon=True,
        )
        thread.start()
        return f"Background job {task_id} started: {command[:80]}"

    def adopt(self, task_id: str, proc, command: str, waited: int, workdir=None) -> str:
        """收养一个已超时的前台进程: 进程不杀, 继续跑完; 模型可 check_job 轮询。

        bash 工具超时时调用 —— 与杀进程相比, 长任务(如 metagenomic 组装)的
        已有进度不会丢失, 由模型决定继续等待还是放弃。"""
        self.tasks[task_id] = {
            "status": "running",
            "result": None,
            "command": command,
            "proc": proc,
        }
        ctx = contextvars.copy_context()
        thread = threading.Thread(
            target=ctx.run,
            args=(self._adopt_execute, task_id),
            daemon=True,
        )
        thread.start()
        return task_id

    def _adopt_execute(self, task_id: str):
        """收养进程的等待线程: 不设 timeout(前台等待已耗尽预算, 这里无限期),
        完成后走与 _execute 相同的登记/通知路径。"""
        entry = self.tasks.get(task_id) or {}
        proc = entry.get("proc")
        if proc is None:
            self.tasks[task_id]["status"] = "error"
            self.tasks[task_id]["result"] = "Error: adopted job lost its process handle"
            return
        status, output = "completed", ""
        try:
            out, err = proc.communicate()
            output = ((out or "") + (err or "")).strip()[:50000] or "(no output)"
            if proc.returncode != 0:
                status = "error"
            with self._lock:
                if self.tasks[task_id].get("status") == "killed":
                    status = "killed"
        except Exception as e:
            output = f"Error: {e}"
            status = "error"
        killed = self.tasks[task_id].get("status") == "killed"
        if not killed:
            self.tasks[task_id]["status"] = status
            self.tasks[task_id]["result"] = output
            with self._lock:
                self._notification_queue.append(
                    {"task_id": task_id, "status": status, "result": output[:300]}
                )

    def _execute(self, task_id: str, command: str, workdir=None):
        """Thread target: run subprocess, capture output, push to queue.

        workdir is captured on the caller thread (thread-local does not cross
        threads); background tasks run where the session was bound.

        Popen 而非 subprocess.run: 保留进程句柄供 kill_job 中止任务。
        """
        status, output = "completed", ""
        proc = None
        try:
            # 前台 run_bash 走沙箱, 后台任务此前直接用原生 shell —— 同一个会话换个
            # 入口就绕过了 H1 的隔离(服务身份执行、可见数据根与内网)。三处 exec
            # 入口必须一致。
            _wd = str(workdir or WORKDIR)
            proc = subprocess.Popen(
                _sandbox_argv(command, _wd),
                shell=False if _sandboxed() else not _BASH,
                cwd=_wd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,  # 独立进程组: kill_job 按组终止
            )
            self.tasks[task_id]["proc"] = proc
            out, err = proc.communicate(timeout=300)
            output = (out + err).strip()[:50000]
            if proc.returncode != 0:
                status = "error"
            with self._lock:
                if self.tasks[task_id].get("status") == "killed":
                    status = "killed"
        except subprocess.TimeoutExpired:
            try:
                if proc is not None:
                    _kill_proc_tree(proc)
                    proc.communicate()
            except Exception:
                pass
            output = "Error: Timeout (300s)"
            status = "timeout"
        except Exception as e:
            output = f"Error: {e}"
            status = "error"
        # kill 竞态保护: 若执行期间被 kill_job 标记, 不覆盖 killed 状态;
        # killed 的完成通知已由 kill() 入队, 这里不再重复
        killed = self.tasks[task_id].get("status") == "killed"
        if not killed:
            self.tasks[task_id]["status"] = status
            self.tasks[task_id]["result"] = output or "(no output)"
            with self._lock:
                self._notification_queue.append(
                    {
                        "task_id": task_id,
                        "status": status,
                        "command": command[:80],
                        "result": (output or "(no output)")[:500],
                    }
                )

    def kill(self, task_id: Optional[str] = None) -> str:
        """Kill a running background task (or all running when id omitted)."""
        with self._lock:
            targets = (
                [tid for tid, t in self.tasks.items() if t["status"] == "running"]
                if task_id is None
                else (
                    [task_id]
                    if self.tasks.get(task_id, {}).get("status") == "running"
                    else []
                )
            )
            if task_id and not targets:
                return f"Error: no running background job {task_id}"
            for tid in targets:
                self.tasks[tid]["status"] = "killed"
                self.tasks[tid]["result"] = "(killed by request)"
                proc = self.tasks[tid].get("proc")
                if proc is not None and proc.poll() is None:
                    _kill_proc_tree(proc)
                self._notification_queue.append(
                    {
                        "task_id": tid,
                        "status": "killed",
                        "command": self.tasks[tid]["command"][:80],
                        "result": "(killed by request)",
                    }
                )
        return f"Killed {len(targets)} background job(s): {', '.join(targets)}"

    def check(self, task_id: Optional[str] = None) -> str:
        """Check status of one task or list all."""
        if task_id:
            t = self.tasks.get(task_id)
            if not t:
                return f"Error: unknown job {task_id}"
            return (
                f"[{t['status']}] {t['command'][:60]}\n{t.get('result') or '(running)'}"
            )
        lines = []
        for tid, t in self.tasks.items():
            lines.append(f"{tid}: ({t['status']}) {t['command'][:60]}")
        return "\n".join(lines) if lines else "No background jobs."

    def drain_notifications(self) -> list:
        """Return and clear all pending completion notifications."""
        with self._lock:
            notifs = list(self._notification_queue)
            self._notification_queue.clear()
        return notifs

    @property
    def is_finished(self):
        return all(t["status"] != "running" for t in self.tasks.values())


def _bg_factory(scope: str) -> "BackgroundManager":
    """每个会话一份后台作业管理器: check_job/kill_job/完成通知只见本会话。"""
    return BackgroundManager()


BG = _ScopedProxy("bg", _bg_factory)


# -- MessageBus: JSONL inbox per teammate --
class MessageBus:
    def __init__(self, inbox_dir: Path):
        self.dir = inbox_dir
        self.dir.mkdir(parents=True, exist_ok=True)

    def send(
        self,
        sender: str,
        to: str,
        content: str,
        msg_type: str = "message",
        extra: Optional[dict] = None,
    ) -> str:
        if msg_type not in VALID_MSG_TYPES:
            return f"Error: Invalid type '{msg_type}'. Valid: {VALID_MSG_TYPES}"
        msg = {
            "type": msg_type,
            "from": sender,
            "content": content,
            "timestamp": time.time(),
        }
        if extra:
            msg.update(extra)
        inbox_path = self.dir / f"{to}.jsonl"
        with open(inbox_path, "a") as f:
            f.write(json.dumps(msg) + "\n")
        return f"Sent {msg_type} to {to}"

    def read_inbox(self, name: str) -> list:
        inbox_path = self.dir / f"{name}.jsonl"
        if not inbox_path.exists():
            return []
        messages = []
        for line in inbox_path.read_text().strip().splitlines():
            if line:
                messages.append(json.loads(line))
        inbox_path.write_text("")
        return messages

    def active_members(self) -> list:
        # 广播收件人名单: 取收件箱目录里既有的收件人文件(曾有交互的对象)
        if not self.dir.exists():
            return []
        return sorted(p.stem for p in self.dir.glob("*.jsonl"))

    def broadcast(self, sender: str, content: str, teammates: list) -> str:
        count = 0
        for name in teammates:
            if name != sender:
                self.send(sender, name, content, "broadcast")
                count += 1
        return f"Broadcast to {count} teammates"


def _bus_factory(scope: str) -> "MessageBus":
    """每个会话独立收件箱: read_inbox/broadcast 不再读到其他会话的消息。"""
    d = INBOX_DIR / _scope_dir_name(scope) if scope != "default" else INBOX_DIR
    return MessageBus(d)


BUS = _ScopedProxy("bus", _bus_factory)

# -- MCPClient: list tools and call tools on configured MCP servers --
# class MCPClient:
#     def __init__(self):
#         self.config = MCP_CONF
#         self.session: aiohttp.ClientSession | None = None
#         self.tools = {}
#         self.meta = defaultdict(int)
#         asyncio.run(self._init_mcp())

#     async def __aenter__(self):
#         self.session = aiohttp.ClientSession()
#         return self

#     async def __aexit__(self, *args):
#         if self.session:
#             await self.session.close()

#     async def _init_mcp(self):
#         async with self:
#             for server_name in self.config["mcpServers"]:
#                 tools = await self.list_tools(server_name)
#                 for tool in tools:
#                     self.tools[tool.name] = tool
#                     self.meta[tool.server_name] += 1

#     async def list_tools(self, server_name: str) -> List[MCPTool]:
#         server_cfg = self.config["mcpServers"][server_name]
#         url = server_cfg["url"]

#         payload = {
#             "jsonrpc": "2.0",
#             "id": 1,
#             "method": "tools/list",
#             "params": {}
#         }

#         async with self.session.post(
#             url,
#             json=payload,
#             headers=HEADERS
#         ) as resp:
#             resp.raise_for_status()
#             data = await resp.json()

#             return [
#                 MCPTool(
#                     name=t["name"],
#                     description=t.get("description", ""),
#                     input_schema=t.get("inputSchema", {}),
#                     server_name=server_name,
#                     server_url=url,
#                 )
#                 for t in data.get("result", {}).get("tools", [])
#             ]


#     async def call_tool(self, tool_name: str, arguments: Dict[str, Any]) -> str:
#         tool = self.tools[tool_name]
#         payload = {
#             "jsonrpc": "2.0",
#             "id": 1,
#             "method": "tools/call",
#             "params": {
#                 "name": tool.name,
#                 "arguments": arguments
#             }
#         }
#         try:
#             async with self:
#                 async with self.session.post(
#                     tool.server_url,
#                     json=payload,
#                     headers=HEADERS
#                 ) as resp:
#                     resp.raise_for_status()
#                     data = await resp.json()
#                     return data.get("result", {}).get("content", "")
#         except Exception as e:
#             return f'Error: {str(e)}'
class MCPClient:
    def __init__(self):
        self.config = MCP_CONF
        self.session = requests.Session()
        self.session.headers.update(HEADERS)
        # self.session.proxies.update({
        #     "http": "socks5h://127.0.0.1:1080",
        #     "https": "socks5h://127.0.0.1:1080",
        # })
        self.tools = {}
        self.meta = defaultdict(int)
        self._init_mcp()

    def _init_mcp(self):
        for server_name in self.config["mcpServers"]:
            tools = self.list_tools(server_name)
            for tool in tools:
                self.tools[tool.name] = tool
                self.meta[tool.server_name] += 1

    def list_tools(self, server_name: str) -> list["MCPTool"]:
        server_cfg = self.config["mcpServers"][server_name]
        url = server_cfg["url"]
        payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        try:
            # 与 call_tool 一致地带上该服务器配置的请求头: 以前列工具时不带,
            # 配了 Authorization 的服务器列工具就是匿名请求; 本服务自带的回环
            # MCP 入口现在也要凭内部令牌, 不带就连工具都列不出来。
            resp = self.session.post(
                url,
                json=payload,
                headers=server_cfg.get("headers") or None,
                timeout=30,
            )
            resp.raise_for_status()
            data = resp.json()
            return [
                MCPTool(
                    name=t["name"],
                    description=t.get("description", ""),
                    input_schema=t.get("inputSchema", {}),
                    server_name=server_name,
                    server_url=url,
                    server_headers=server_cfg.get("headers", {}),
                )
                for t in data.get("result", {}).get("tools", [])
            ]
        except Exception as e:
            print(f"{Prompt.Error}MCP from {server_name}: {e}")
            return []

    def call_tool(self, tool_name: str, arguments: Dict[str, Any]) -> str:
        tool = self.tools[tool_name]
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool.name, "arguments": arguments},
        }
        try:
            resp = self.session.post(
                tool.server_url, json=payload, headers=tool.server_headers, timeout=60
            )
            resp.raise_for_status()
            data = resp.json()
            return data.get("result", {}).get("content", "")
        except Exception as e:
            return f"Error: {str(e)}"

    def close(self):
        self.session.close()


# -- The dispatch map: {tool_name: handler} --
class AskManager:
    """Bridge between the `ask` tool and the web UI.

    `ask()` blocks the calling tool thread until the UI replies via `answer()`,
    the chat is stopped via `cancel()`, or the timeout elapses.
    """

    def __init__(self, timeout: int = 3600):
        self.timeout = timeout
        self._lock = threading.Lock()
        self._waiters: dict = {}

    def ask(self, questions: list, notify=None) -> str:
        """Block until the user answers from the UI; return the model-facing result."""
        ask_id = "ask-" + uuid.uuid4().hex[:12]
        entry = {"event": threading.Event(), "answers": None, "cancelled": False}
        with self._lock:
            self._waiters[ask_id] = entry
        if notify is not None:
            try:
                notify({"kind": "ask", "id": ask_id, "questions": questions})
            except Exception:
                pass
        cast(Any, entry["event"]).wait(self.timeout)
        with self._lock:
            self._waiters.pop(ask_id, None)
            answers, cancelled = entry["answers"], entry["cancelled"]
        if cancelled:
            return (
                "Error: the user stopped this chat before answering. "
                "Do not call ask again; finalize with what you already have."
            )
        if answers is None:
            return (
                "Error: no answer arrived (timeout or no live UI). "
                "Do not call ask again; finalize with what you already have."
            )
        return "User answers (JSON list of {id, selected, custom}):\n" + json.dumps(
            answers, ensure_ascii=False, indent=2
        )

    def answer(self, ask_id: str, answers) -> bool:
        """Deliver UI answers to the blocked ask(); False when nobody is waiting."""
        with self._lock:
            entry = self._waiters.get(ask_id)
            if entry is None or entry["event"].is_set():
                return False
            entry["answers"] = answers
            entry["event"].set()
            return True

    def cancel(self, ask_id: str) -> None:
        """Wake a pending ask() without answers (chat stopped or socket dropped)."""
        with self._lock:
            entry = self._waiters.get(ask_id)
            if entry is not None and not entry["event"].is_set():
                entry["cancelled"] = True
                entry["event"].set()


ASK = AskManager()


def _ask_loads_lenient(s: str):
    """Parse a possibly JSON-encoded string; repair bracket truncation or salvage texts."""
    if not isinstance(s, str) or s.strip()[:1] not in ("{", "["):
        return None
    try:
        return json.loads(s)
    except Exception:
        pass
    try:
        # 截断容错: 按括号配平补齐后再试一次
        stack, in_str, esc = [], False, False
        for ch in s:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = not in_str
            elif not in_str:
                if ch in "[{":
                    stack.append(ch)
                elif ch in "]}":
                    if stack and stack[-1] == {"}": "{", "]": "["}.get(ch):
                        stack.pop()
        if not in_str and stack:
            return json.loads(
                s + "".join("]" if c == "[" else "}" for c in reversed(stack))
            )
    except Exception:
        pass
    # 兜底: 正则抠出所有 question 文本, 至少不把整坨 JSON 当问题展示
    salvaged = [
        q.strip()
        for q in re.findall(r'"question"\s*:\s*"((?:[^"\\]|\\.)*)"', s)
        if q.strip()
    ]
    return [{"question": q} for q in salvaged] if salvaged else None


def _ask_flatten(item, out, depth=0):
    """Flatten one model-supplied question entry into out; tolerates double-encoded
    JSON strings, wrapper dicts without question text, and question dicts nested
    inside the options array (deepseek occasionally emits all of these)."""
    if depth > 4 or len(out) >= 20:
        return
    if isinstance(item, str):
        parsed = _ask_loads_lenient(item)
        if parsed is not None:
            item = parsed
        else:
            s = item.strip()
            if s:
                out.append({"id": f"q{len(out) + 1}", "question": s})
            return
    if isinstance(item, list):
        for sub in item:
            _ask_flatten(sub, out, depth + 1)
        return
    if not isinstance(item, dict):
        return
    question = str(item.get("question") or "").strip()
    opts_raw = item.get("options") if isinstance(item.get("options"), list) else []
    if not question:
        # 无正文的包装层: 嵌套项都藏在 options/questions 里
        for key in ("questions", "options"):
            if isinstance(item.get(key), list):
                for sub in item[key]:
                    _ask_flatten(sub, out, depth + 1)
        return
    nested = [
        o
        for o in opts_raw
        if isinstance(o, dict) and str(o.get("question") or "").strip()
    ]
    if opts_raw and len(nested) == len(opts_raw):
        # 所有“选项”其实都是完整问题: 本体是包装层, 不重复出题
        for sub in nested:
            _ask_flatten(sub, out, depth + 1)
        return
    entry = {"id": str(item.get("id") or f"q{len(out) + 1}")[:64], "question": question}
    header = str(item.get("header") or "").strip()
    if header:
        entry["header"] = header[:80]
    options = []
    for opt in opts_raw:
        if isinstance(opt, dict) and str(opt.get("question") or "").strip():
            _ask_flatten(opt, out, depth + 1)
            continue
        label = str(
            (opt or {}).get("label") if isinstance(opt, dict) else opt or ""
        ).strip()
        if not label:
            continue
        desc = (
            str(opt.get("description") or "").strip() if isinstance(opt, dict) else ""
        )
        options.append({"label": label, **({"description": desc} if desc else {})})
    if options:
        entry["options"] = options[:12]
        if item.get("multi_select") is True or item.get("multiSelect") is True:
            entry["multi_select"] = True
    out.append(entry)


def run_ask(questions=None, _notify=None):
    """Handle the `ask` tool; normalize model input and wait for the user's reply."""
    if _notify is None:
        return (
            "Error: ask is unavailable in this session (no live UI channel). "
            "Finalize with what you already have."
        )
    out: list = []
    if isinstance(questions, str):
        parsed = _ask_loads_lenient(questions)
        questions = parsed if parsed is not None else [{"question": questions.strip()}]
    if isinstance(questions, dict):
        questions = [questions]
    if isinstance(questions, list):
        for item in questions:
            _ask_flatten(item, out)
    if not out:
        return "Error: ask received no valid question; do not call it with empty questions."
    return ASK.ask(out, notify=_notify)


setattr(run_ask, "__ask_tool__", True)  # 标记 ask 工具, 供 agent 侧识别

# present: 模型在对话中向用户主动展示文件(图片/3D/音视频/PDF/文本等)。
# 事件经 _notify 流向前端(与 ask 同机制), 展示为时间线上的独立卡片;
# typ 字段为将来的非文件形态(url/结构化卡片)预留。
_PRESENT_CLASSES = {
    "image": "png jpg jpeg gif webp svg bmp tiff ico",
    "video": "mp4 webm mov mkv avi",
    "audio": "mp3 wav ogg flac m4a aac",
    "3d": "glb gltf fbx obj stl",
    "pdf": "pdf",
    "html": "html htm",
    "archive": "zip tar gz 7z rar",
}


def _present_klass(ext: str) -> str:
    ext = (ext or "").lower().lstrip(".")
    for k, exts in _PRESENT_CLASSES.items():
        if ext in exts.split():
            return k
    text_like = (
        "md txt json csv tsv yml yaml toml ini log diff patch".split()
        + "py js ts jsx tsx sh bash c cpp h hpp java go rs rb php r css scss xml sql ipynb".split()
    )
    return "text" if ext in text_like else "other"


def run_present(path, title="", note="", _notify=None):
    """把文件以富媒介卡片呈给用户; 文件本体由前端按需加载。

    路径策略是黑名单制: 项目目录(相对或绝对路径均可)与 /tmp 等任意可读
    位置都放行, 仅拒绝系统敏感目录(/etc /proc /usr 等)与家目录凭据点
    (~/.ssh 等)。项目内文件投影成相对路径, 项目外保留绝对路径(前端与
    /fs/file 均支持绝对路径取件)。
    """
    p = str(path or "").strip()
    if not p:
        return "Error: path is required"
    root = get_session_workdir()
    expanded = os.path.expanduser(p)
    abs_full = Path(
        os.path.realpath(
            expanded if os.path.isabs(expanded) else os.path.join(root, expanded)
        )
    )
    # 黑名单: 系统敏感目录/凭据点一律拒绝, 其余(含项目外如 /tmp)均可展示
    if is_protected_path(abs_full):
        return (
            "Error: path is in a protected system location; pick a file in the"
            " project directory, /tmp or another non-sensitive location."
        )
    # 项目内投影成相对路径(前端按项目相对路径取件预览); 项目外保留绝对路径
    try:
        if abs_full.is_relative_to(Path(os.path.realpath(root))):
            p = os.path.relpath(abs_full, root)
        else:
            p = abs_full.as_posix()
    except (OSError, ValueError):
        return "Error: invalid path"
    if not os.path.isfile(abs_full):
        return f"Error: file not found: {p}"
    size = abs_full.stat().st_size
    ext = abs_full.suffix.lstrip(".").lower()
    ev = {
        "kind": "present",
        "typ": "file",
        "path": p,
        "name": abs_full.name,
        "ext": ext,
        "klass": _present_klass(ext),
        "size": size,
        "title": str(title or "")[:200],
        "note": str(note or "")[:500],
    }
    if _notify is not None:
        try:
            _notify(ev)
        except Exception:
            pass  # 事件通道异常不阻断工具返回(卡片丢失由前端兜底, 不落调试文件)
    return f"Presented {abs_full.name} to the user."


setattr(run_present, "__notify_tool__", True)  # 需要事件通道的工具(与 ask 同款)

# ---- webview: 消息流里的可交互网页 ----
# 两类场景: 1) 反爬/人机验证页交给用户在会话里操作, Cookie 落在服务端会话罐,
# 模型随后用 webview_fetch 复用同一罐子确认通过; 2) 前端开发预览: 本地 HTML
# 经同源路径路由呈出, 相对资源(css/js/图)自然解析。会话罐本身极简(requests
# Session + 最后访问时间), 代理与改写在 server/science.py 的 /wv 路由完成。
_WEBVIEW_SESSIONS: dict = {}
_WEBVIEW_LOCK = threading.Lock()
_WEBVIEW_MAX = 16
_WEBVIEW_TTL = 7200.0
_WEBVIEW_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko)"
    " Chrome/126.0.0.0 Safari/537.36"
)


def webview_session_state():
    """暴露 (会话罐, 锁) 给 server 侧 /wv 代理路由共享访问。"""
    return _WEBVIEW_SESSIONS, _WEBVIEW_LOCK


def _webview_touch(sid: str, origin: str = ""):
    """取/建 sid 的 Cookie 罐(TTL 2h); 超量按最久未访问淘汰。"""
    now = time.time()
    with _WEBVIEW_LOCK:
        st = _WEBVIEW_SESSIONS.get(sid)
        if st and now - st["at"] > _WEBVIEW_TTL:
            _WEBVIEW_SESSIONS.pop(sid, None)
            st = None
        if st is None:
            st = {"session": requests.Session(), "origin": origin, "at": now}
            st["session"].headers.update({"User-Agent": _WEBVIEW_UA})
            _WEBVIEW_SESSIONS[sid] = st
            while len(_WEBVIEW_SESSIONS) > _WEBVIEW_MAX:
                oldest = min(
                    _WEBVIEW_SESSIONS, key=lambda k: _WEBVIEW_SESSIONS[k]["at"]
                )
                _WEBVIEW_SESSIONS.pop(oldest, None)
        else:
            st["at"] = now
            if origin:
                st["origin"] = origin
        return st


# ---- live browser(browser-use 式): 服务端真 Chrome + 裸 CDP ----
# Cookie 交接对用户太繁琐; 强质询场景改为在服务端跑一个真 headless Chrome,
# 页面以 screencast JPEG 帧流给前端, 用户在卡片里直接操作(点击/拖拽/滚动/
# 输入), 输入事件经 CDP dispatch 进真浏览器 —— Cookie 天然落在服务端浏览器
# 里, webview_fetch 随时把 CDP Cookie 导出进 requests 罐即可复用。
_WV_LIVE: dict = {}
_WV_LIVE_LOCK = threading.Lock()
# 同一 URL 只开一个会话: 模型重复调 webview 打同一地址时复用既有 sid,
# 不再叠加新卡片/新浏览器(消息刷屏 + chrome 泛滥的根源)
_WV_URL_SID: dict = {}
# 同 URL 创建互斥: 模型一轮并行发多个相同 webview 调用时, 去重检查有
# TOCTOU 竞态(都查到"没有"→都新建)。per-key 锁把创建串行化, 后到者
# 等先到者登记完再走复用分支。
_WV_KEY_LOCKS: dict = {}
_WV_KEY_LOCKS_GUARD = threading.Lock()


def _wv_key_lock(key: str) -> threading.Lock:
    with _WV_KEY_LOCKS_GUARD:
        lk = _WV_KEY_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _WV_KEY_LOCKS[key] = lk
        return lk


_WV_LIVE_MAX = 3
_WV_LIVE_TTL = 1800.0
# Chrome 二进制发现顺序: 环境变量 > playwright 缓存 > 系统 chromium
_CHROME_GLOBS = (
    os.path.expanduser("~/.cache/ms-playwright/chromium-*/chrome-linux*/chrome"),
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
)


def _find_chrome() -> str:
    env = os.environ.get("SIGMAFLOW_WV_CHROME", "").strip()
    if env and os.access(env, os.X_OK):
        return env
    import glob as _glob

    for pat in _CHROME_GLOBS:
        for c in sorted(_glob.glob(pat), reverse=True):
            if os.access(c, os.X_OK):
                return c
    return ""


_WV_FALLBACK_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko)"
    " Chrome/153.0.0.0 Safari/537.36"
)


def _start_xvfb(width: int, height: int):
    """起一个 Xvfb 虚拟显示供有头 Chrome 使用; 不可用返回 None 回退 headless。"""
    import subprocess as _sp

    if shutil.which("Xvfb") is None:
        return None
    for n in range(90, 100):
        disp = f":{n}"
        lock = f"/tmp/.X{n}-lock"
        if os.path.exists(lock):
            continue
        try:
            proc = _sp.Popen(
                [
                    "Xvfb",
                    disp,
                    "-screen",
                    "0",
                    f"{width}x{height}x24",
                    "-nolisten",
                    "tcp",
                ],
                stdout=_sp.DEVNULL,
                stderr=_sp.DEVNULL,
            )
        except Exception:
            return None
        deadline = time.time() + 3
        while time.time() < deadline:
            if os.path.exists(lock):
                return {"id": disp, "proc": proc}
            if proc.poll() is not None:
                break
            time.sleep(0.1)
        proc.terminate()
    return None


def _vk_of(key: str) -> int:
    return {
        "Enter": 13,
        "Backspace": 8,
        "Tab": 9,
        "Escape": 27,
        "ArrowLeft": 37,
        "ArrowUp": 38,
        "ArrowRight": 39,
        "ArrowDown": 40,
        "Delete": 46,
        "Home": 36,
        "End": 35,
        "PageUp": 33,
        "PageDown": 34,
    }.get(key, 0)


class _WvLive:
    """一个服务端真浏览器会话: chrome 子进程 + CDP sync 线程。"""

    def __init__(self, sid: str, url: str, width: int = 1280, height: int = 800):
        self.sid, self.url = sid, url
        self.width, self.height = width, height
        self.proc = None
        self.xvfb = None
        self.userdir = ""
        self.ws = None
        self.session_id = ""
        self.msg_id = 0
        self.pending: dict = {}
        self.pend_lock = threading.Lock()
        self.frames: deque = deque(maxlen=2)
        self.frame_ev = threading.Event()
        self.inq: "queue.Queue" = queue.Queue()
        self.cur_url = url
        self.ua = ""
        self.dead = False
        self.err = ""
        self.at = time.time()
        self.thread = None

    # ---- CDP 基元 ----
    def _send(self, method: str, params: dict = None, session: bool = True) -> int:
        self.msg_id += 1
        mid = self.msg_id
        msg = {"id": mid, "method": method, "params": params or {}}
        if session and self.session_id:
            msg["sessionId"] = self.session_id
        with self.pend_lock:
            self.pending[mid] = {"ev": threading.Event(), "result": None}
        self.ws.send(json.dumps(msg))
        return mid

    def call(
        self,
        method: str,
        params: dict = None,
        timeout: float = 10.0,
        session: bool = True,
    ):
        """线程安全命令: 发送 + 等响应(recv 线程回填)。"""
        if self.dead or self.ws is None:
            raise RuntimeError("live session closed")
        mid = self._send(method, params, session=session)
        with self.pend_lock:
            slot = self.pending.get(mid)
        try:
            if slot is None or not slot["ev"].wait(timeout):
                raise TimeoutError(f"CDP {method} timeout")
            res = slot["result"]
        finally:
            # 超时也必须清槽: 响应迟到时 recv 线程只回填不删除,
            # 慢/丢响应的命令会永久滞留 pending
            with self.pend_lock:
                self.pending.pop(mid, None)
        if res is None:
            raise RuntimeError(f"CDP {method} failed")
        return res

    def feed(self, cmd: dict):
        """WS 路由投递用户输入/导航命令。"""
        if not self.dead:
            self.inq.put(cmd)
            self.at = time.time()

    # ---- 生命周期 ----
    def start(self):
        import subprocess as _sp
        import tempfile as _tf
        from websockets.sync.client import connect as _wsconn

        chrome = _find_chrome()
        if not chrome:
            raise RuntimeError(
                "no chromium binary found (set SIGMAFLOW_WV_CHROME or install playwright chromium)"
            )
        self.userdir = _tf.mkdtemp(prefix="wv-live-")
        # 反检测首选有头模式(Xvfb 虚拟显示): 真渲染管线/插件/WebGL 指纹齐全,
        # Cloudflare 等据 HeadlessChrome UA 就能直接判机器人; 无 Xvfb 再回退
        display = _start_xvfb(self.width, self.height)
        self.xvfb = display and display.get("proc")
        base_flags = [
            "--remote-debugging-port=0",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled",
            f"--window-size={self.width},{self.height}",
            f"--user-data-dir={self.userdir}",
            "about:blank",
        ]
        env = None
        if display:
            env = dict(os.environ, DISPLAY=display["id"])
        else:
            base_flags = [
                "--headless=new",
                "--disable-gpu",
                "--hide-scrollbars",
            ] + base_flags

        def _launch(flags):
            """起一次 chrome, 等 DevTools 端点。返回 (ws_url, stderr 前若干行)。"""
            proc = _sp.Popen(
                [chrome] + flags,
                stdout=_sp.DEVNULL,
                stderr=_sp.PIPE,
                env=env,
            )
            seen = []
            deadline = time.time() + 15
            found = ""
            while time.time() < deadline:
                line = (
                    proc.stderr.readline().decode("utf-8", "replace")
                    if proc.stderr
                    else ""
                )
                if line:
                    seen.append(line)
                m = re.search(r"DevTools listening on (ws://\S+)", line)
                if m:
                    found = m.group(1)
                    break
                if proc.poll() is not None:
                    break
                time.sleep(0.1)
            return proc, found, "".join(seen[:40])

        self.proc, browser_ws, launch_err = _launch(base_flags)
        if not browser_ws and "No usable sandbox" in launch_err:
            # 容器/CI 里内核 userns 不可用时 chrome 会直接 abort(FATAL: No usable sandbox),
            # 没有任何端点可等。这是环境限制而不是页面行为, 所以降到 --no-sandbox 重试一次。
            # 只在认出这条错误时降级: 沙箱本身可用的机器始终带沙箱启动, 防护不减。
            # (旧版 chrome 的报错文案是 "Running as root without --no-sandbox is not supported")
            sys.stderr.write(
                "[wv] chrome could not use its sandbox here; retrying once with --no-sandbox\n"
            )
            self._reap()
            base_flags = base_flags + ["--no-sandbox", "--disable-setuid-sandbox"]
            self.proc, browser_ws, launch_err = _launch(base_flags)
        if not browser_ws:
            self.close()
            raise RuntimeError("chrome devtools endpoint not found")
        self.ws = _wsconn(browser_ws, max_size=None)

        # stderr 持续排水: 启动探测后管道若无人读, chrome 累积的 stderr
        # (GPU/网络告警等)写满 64KB 内核缓冲后会阻塞在 write 上, 整个浏览器
        # 随之冻结。daemon 线程读到 EOF(进程退出)为止。
        def _drain_stderr():
            try:
                while self.proc and self.proc.poll() is None:
                    if not self.proc.stderr.readline():
                        break
            except Exception:
                pass

        threading.Thread(target=_drain_stderr, daemon=True).start()

        def _boot_call(method: str, params: dict, timeout: float = 10.0):
            """启动阶段内联收包: recv 线程还没起来, 响应只能自己等。"""
            self.msg_id += 1
            mid = self.msg_id
            self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    msg = json.loads(self.ws.recv(timeout=0.3))
                except TimeoutError:
                    continue
                if msg.get("id") == mid:
                    if "error" in msg:
                        raise RuntimeError(f"CDP {method}: {msg['error']}")
                    return msg.get("result") or {}
            raise TimeoutError(f"CDP {method} timeout")

        # 建目标页并 attach(flat session)
        tgt = _boot_call("Target.createTarget", {"url": self.url})
        target_id = tgt["targetId"]
        att = _boot_call(
            "Target.attachToTarget", {"targetId": target_id, "flatten": True}
        )
        self.session_id = att["sessionId"]
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        # 等首帧或超时(导航慢时也放行, 帧稍后到)
        self.frame_ev.wait(8.0)
        self.at = time.time()
        # UA 覆写: headless 回退路径的 UA 带 HeadlessChrome 字样, 是最廉价的
        # 机器人指纹; 有头路径顺手补 acceptLanguage。覆写后页内 navigator.userAgent
        # 与 HTTP 头一致。
        ua = self.ua or _WV_FALLBACK_UA
        try:
            self.call(
                "Emulation.setUserAgentOverride",
                {
                    "userAgent": ua.replace("HeadlessChrome", "Chrome"),
                    "acceptLanguage": "zh-CN,zh;q=0.9,en;q=0.8",
                    "platform": "Linux x86_64",
                },
            )
        except Exception:
            pass

    def _fire(self, method: str, params: dict = None):
        """线程内专用: 只发不等(响应由本线程的收包循环按 id 匹配后丢弃)。"""
        try:
            self._send(method, params)
        except Exception:
            self.dead = True

    def _loop(self):
        """单线程: CDP 事件接收 + 命令回填 + 输入队列消化。

        注意: 本线程内不能 call()(自等自读死锁), 一律 _fire() 只发不等;
        需要结果的(UA 查询)登记到延迟槽, 收包循环回填。
        """
        ua_mid = [0]

        def _fire_waitable(method: str, params: dict) -> int:
            mid = self._send(method, params)
            with self.pend_lock:
                self.pending[mid] = {"ev": threading.Event(), "result": None}
            ua_mid[0] = mid
            return mid

        try:
            self._fire("Page.enable")
            self._fire("Runtime.enable")
            self._fire("Network.enable")
            self._fire(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": self.width,
                    "height": self.height,
                    "deviceScaleFactor": 1,
                    "mobile": False,
                },
            )
            self._fire(
                "Page.startScreencast",
                {
                    "format": "jpeg",
                    "quality": 70,
                    "maxWidth": self.width,
                    "maxHeight": self.height,
                },
            )
            _fire_waitable(
                "Runtime.evaluate",
                {"expression": "navigator.userAgent", "returnByValue": True},
            )
        except Exception as err:
            self.err = str(err)[:200]
            self.dead = True
            return
        while not self.dead:
            # 1) 消化输入/导航命令
            try:
                while True:
                    cmd = self.inq.get_nowait()
                    self._exec_cmd(cmd)
            except queue.Empty:
                pass
            # 2) 收 CDP 消息(小超时, 让输入命令及时消化)
            try:
                raw = self.ws.recv(timeout=0.08)
                msg = json.loads(raw)
            except TimeoutError:
                continue
            except Exception:
                self.dead = True
                break
            if "id" in msg:
                with self.pend_lock:
                    slot = self.pending.get(msg["id"])
                if slot:
                    slot["result"] = msg.get("result") if "error" not in msg else None
                    slot["ev"].set()
                    if msg["id"] == ua_mid[0] and not self.ua:
                        try:
                            self.ua = str(
                                (
                                    ((msg.get("result") or {}).get("result") or {}).get(
                                        "value"
                                    )
                                )
                                or ""
                            )
                        except Exception:
                            pass
                continue
            m, params = msg.get("method", ""), msg.get("params", {})
            if m == "Page.screencastFrame":
                meta = params.get("metadata") or {}
                self.frames.append(
                    (
                        params.get("data") or "",
                        int(meta.get("deviceWidth") or self.width),
                        int(meta.get("deviceHeight") or self.height),
                    )
                )
                self.frame_ev.set()
                try:
                    self._send(
                        "Page.screencastFrameAck",
                        {"sessionId": params.get("sessionId")},
                    )
                except Exception:
                    pass
            elif (
                m == "Page.frameNavigated"
                and (params.get("frame") or {}).get("parentId") is None
            ):
                self.cur_url = str(
                    (params.get("frame") or {}).get("url") or self.cur_url
                )
                self.at = time.time()
        self.dead = True

    def _exec_cmd(self, cmd: dict):
        """收包线程内消化用户输入: 一律 _fire 只发不等(等响应会自死锁)。"""
        t = cmd.get("t")
        try:
            if t == "mouse":
                self._fire(
                    "Input.dispatchMouseEvent",
                    {
                        "type": {
                            "pressed": "mousePressed",
                            "released": "mouseReleased",
                            "moved": "mouseMoved",
                        }.get(cmd.get("st"), "mouseMoved"),
                        "x": float(cmd.get("x", 0)),
                        "y": float(cmd.get("y", 0)),
                        "button": "left",
                        "clickCount": 1,
                        "buttons": 1
                        if cmd.get("st") in ("pressed",) or cmd.get("drag")
                        else 0,
                    },
                )
            elif t == "wheel":
                # 滚轮带光标坐标: 命中测试决定滚动哪个容器(iframe/局部滚动区)
                self._fire(
                    "Input.dispatchMouseEvent",
                    {
                        "type": "mouseWheel",
                        "x": float(cmd.get("x", 0)),
                        "y": float(cmd.get("y", 0)),
                        "deltaX": float(cmd.get("dx", 0)),
                        "deltaY": float(cmd.get("dy", 0)),
                    },
                )
            elif t == "key":
                key, text = str(cmd.get("key") or ""), str(cmd.get("text") or "")
                vk = _vk_of(key) or (ord(text) if len(text) == 1 else 0)
                for typ in ("keyDown", "keyUp"):
                    p = {
                        "type": typ,
                        "key": key or text,
                        "code": str(cmd.get("code") or ""),
                        "windowsVirtualKeyCode": vk,
                        "nativeVirtualKeyCode": vk,
                    }
                    if typ == "keyDown" and text:
                        p["text"] = text
                    self._fire("Input.dispatchKeyEvent", p)
            elif t == "paste":
                self._fire("Input.insertText", {"text": str(cmd.get("text") or "")})
            elif t == "nav":
                self._fire("Page.navigate", {"url": str(cmd.get("url") or "")})
            elif t == "reload":
                self._fire("Page.reload", {})
            elif t == "bye":
                self.close()
        except Exception:
            pass  # 单条输入失败不杀会话

    def cookies(self) -> list:
        """CDP Cookie 全量导出(name/value/domain)。"""
        res = self.call("Network.getCookies", {}, timeout=8.0)
        out = []
        for c in res.get("cookies") or []:
            if c.get("name") and c.get("value") is not None:
                out.append((c["name"], c["value"], str(c.get("domain") or "")))
        return out

    def _reap(self):
        """释放当前这次启动占用的进程/临时目录, 但不置 dead。

        start() 在回退重试前调用: close() 会把 self.dead 置 True, 而 dead 是"会话已失效"
        的业务标记(GC 与复用都会读它), 重试期间不该被置位。
        """
        import tempfile as _tmpf

        try:
            if getattr(self, "proc", None) and self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(3)
                except Exception:
                    self.proc.kill()
        except Exception:
            pass
        self.proc = None
        if getattr(self, "userdir", ""):
            shutil.rmtree(self.userdir, ignore_errors=True)
        self.userdir = _tmpf.mkdtemp(prefix="wv-live-")

    def close(self):
        self.dead = True
        try:
            if self.ws:
                self.ws.close()
        except Exception:
            pass
        try:
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(3)
                except Exception:
                    self.proc.kill()
        except Exception:
            pass
        if self.xvfb is not None:
            try:
                if self.xvfb.poll() is None:
                    self.xvfb.terminate()
                    try:
                        self.xvfb.wait(2)
                    except Exception:
                        self.xvfb.kill()
            except Exception:
                pass
            self.xvfb = None
        if self.userdir:
            shutil.rmtree(self.userdir, ignore_errors=True)


def _wv_live_gc():
    """TTL + 上限回收: 关掉最旧/超时的真浏览器。"""
    now = time.time()
    doomed = []
    with _WV_LIVE_LOCK:
        for sid in [
            k for k, v in _WV_LIVE.items() if v.dead or now - v.at > _WV_LIVE_TTL
        ]:
            if sid in _WV_LIVE:
                doomed.append(_WV_LIVE.pop(sid))
        while len(_WV_LIVE) > _WV_LIVE_MAX:
            oldest = min(_WV_LIVE, key=lambda k: _WV_LIVE[k].at)
            doomed.append(_WV_LIVE.pop(oldest))
    # close 在锁外做: terminate/wait(最长 ~5s)+rmtree 期间不阻塞
    # 其他会话的 feed/帧读取(它们也要拿 _WV_LIVE_LOCK)
    for sess in doomed:
        try:
            sess.close()
        except Exception:
            pass
        # URL→sid 映射修剪: 会话两头(live 真浏览器 / requests 罐)都不在了才删,
        # 只查 _WV_LIVE 会把代理罐的去重项误剪
        with _WEBVIEW_LOCK:
            jars_alive = set(_WEBVIEW_SESSIONS.keys())
        for k in [
            k
            for k, v in _WV_URL_SID.items()
            if v not in _WV_LIVE and v not in jars_alive
        ]:
            _WV_URL_SID.pop(k, None)


def _webview_live_state():
    """暴露 (live 会话表, 锁) 给 server 侧 WS 路由。"""
    return _WV_LIVE, _WV_LIVE_LOCK


def _webview_live_export_cookies(sid: str):
    """把 live 浏览器的 Cookie + UA 导入 requests 罐(webview_fetch 复用)。"""
    with _WV_LIVE_LOCK:
        live = _WV_LIVE.get(str(sid))
    if live is None or live.dead:
        return False
    pairs = live.cookies()
    # 注意锁序: _webview_touch 内部也取 _WEBVIEW_LOCK(非重入), 必须在锁外调用
    with _WEBVIEW_LOCK:
        st = _WEBVIEW_SESSIONS.get(str(sid))
    if st is None:
        from urllib.parse import urlparse as _up

        p = _up(live.url)
        st = _webview_touch(str(sid), f"{p.scheme}://{p.netloc}")
    sess = st["session"]
    for name, value, domain in pairs:
        host = domain.lstrip(".") or ""
        try:
            sess.cookies.set(name, value, domain=host.split(":")[0])
        except Exception:
            pass
    if live.ua:
        sess.headers["User-Agent"] = live.ua
    return True


def _webview_ingest_cookies(sid: str, cookie: str, ua: str = "") -> int:
    """把用户浏览器里复制的 Cookie 请求头注入 sid 的会话罐。

    Cloudflare 等强质询的放行凭据(cf_clearance)绑定 IP+UA+Cookie 三元组;
    部署在同内网的用户与服务器共享出口 IP, 前端同时交来用户浏览器 UA 后,
    服务端后续请求即可复用这条放行。返回注入的 cookie 对数。
    """
    with _WEBVIEW_LOCK:
        st = _WEBVIEW_SESSIONS.get(str(sid))
    if st is None:
        return -1
    from urllib.parse import urlparse

    # hostname 不带端口: requests 的 cookie 域匹配按主机名, netloc 的 :端口 会让 Cookie 不随请求发送
    host = urlparse(st.get("origin") or "").hostname
    count = 0
    for part in str(cookie or "").replace("\n", ";").split(";"):
        if "=" not in part:
            continue
        name, _, value = part.strip().partition("=")
        name = name.strip()
        if not name:
            continue
        try:
            if host:
                st["session"].cookies.set(name, value.strip(), domain=host)
            else:
                st["session"].cookies.set(name, value.strip())
            count += 1
        except Exception:
            pass
    if ua:
        st["session"].headers["User-Agent"] = str(ua)[:300]
    st["at"] = time.time()
    return count


def _webview_live_or_reuse(u: str, key: str, ev: dict, h: int, _notify):
    """live 真浏览器的「复用或创建」; 调用方已持 per-key 锁(并行去重安全)。"""
    with _WV_LIVE_LOCK:
        _old = _WV_LIVE.get(_WV_URL_SID.get(key, ""))
        if _old is not None and not _old.dead and time.time() - _old.at < _WV_LIVE_TTL:
            _old.at = time.time()
            sid = _old.sid
            ev.update({"mode": "remote", "url": u[:800], "sid": sid, "live": 1})
            if _notify is not None:
                try:
                    _notify(ev)
                except Exception:
                    pass
            return (
                f"Web view card shown again for the ALREADY-OPEN live session {sid}"
                " (same URL reuses the same server browser - no new session)."
                " Cookies and page state are preserved; ask the user to operate"
                " the existing card if they have not finished yet."
            )
    sid = "wv" + uuid.uuid4().hex[:10]
    try:
        sess = _WvLive(sid, u)
        sess.start()
    except Exception as err:
        return f"Error: live browser failed: {str(err)[:200]}"
    # 先登记再回收: gc 会修剪 _WV_URL_SID 里未进 _WV_LIVE 的映射,
    # 顺序反了会把刚建的去重项当场剪掉
    with _WV_LIVE_LOCK:
        for k in [k for k, v in _WV_LIVE.items() if v.dead]:
            _WV_LIVE.pop(k, None)
        _WV_LIVE[sid] = sess
        _WV_URL_SID[key] = sid
    _wv_live_gc()
    ev.update({"mode": "remote", "url": u[:800], "sid": sid, "live": 1})
    tip = (
        f"LIVE server browser shown to the user (session {sid}). They operate"
        " it directly in the card - clicks, drags, typing all land in the"
        " server-side Chrome, so cookies stay server-side automatically."
        " After they finish (e.g. pass a challenge), call webview_fetch with"
        f" sid={sid} to read pages with those cookies."
    )
    if _notify is not None:
        try:
            _notify(ev)
        except Exception:
            pass
    return tip


def run_webview(url="", title="", note="", height=420, live=False, _notify=None):
    """向用户展示一个可交互网页卡片; 远程页经服务端代理(带 Cookie 罐)。"""
    from urllib.parse import urlparse

    u = str(url or "").strip()
    if not u:
        return "Error: url is required (an http(s) URL or a local HTML path)."
    try:
        h = max(240, min(900, int(height or 420)))
    except (TypeError, ValueError):
        h = 420
    ev = {
        "kind": "webview",
        "title": str(title or "")[:200],
        "note": str(note or "")[:500],
        "height": h,
    }
    if str(live or "").lower() in ("1", "true", "yes") and u.lower().startswith(
        ("http://", "https://")
    ):
        # 同 URL 去重: 既有活会话直接复用(不新起浏览器, 不重复占 LRU 名额)
        key = u.rstrip("/")
        with _wv_key_lock(key):
            return _webview_live_or_reuse(u, key, ev, h, _notify)
    if u.lower().startswith(("http://", "https://")):
        p = urlparse(u)
        if p.scheme not in ("http", "https") or not p.netloc:
            return "Error: invalid URL."
        # 同 URL 去重(持 per-key 锁防并行竞态): 复用既有代理罐(Cookie 保留)
        _pkey = u.rstrip("/")
        with _wv_key_lock(_pkey):
            with _WV_LIVE_LOCK:
                _psid = _WV_URL_SID.get(_pkey)
            if _psid:
                with _WEBVIEW_LOCK:
                    _pst = _WEBVIEW_SESSIONS.get(_psid)
                if _pst is not None and time.time() - _pst["at"] <= _WEBVIEW_TTL:
                    _pst["at"] = time.time()
                    sid = _psid
                    ev.update({"mode": "remote", "url": u[:800], "sid": sid})
                    if _notify is not None:
                        try:
                            _notify(ev)
                        except Exception:
                            pass
                    return (
                        f"Web view card shown again for the already-open session"
                        f" {sid} (same URL reuses the same cookie jar)."
                    )
            sid = "wv" + uuid.uuid4().hex[:10]
            with _WV_LIVE_LOCK:
                _WV_URL_SID[_pkey] = sid
            _webview_touch(sid, f"{p.scheme}://{p.netloc}")
            ev.update({"mode": "remote", "url": u[:800], "sid": sid})
        tip = (
            f"Interactive web view shown to the user (session {sid}). Cookies set"
            " while the user operates the embedded page are kept server-side."
            " Poll progress with webview_fetch(url=..., sid=..."
            f"{sid}) or wait for the user to confirm, then retry the blocked task."
        )
    else:
        # 本地 HTML 预览: 与 present 同一黑名单护栏, 项目内外均可(相对/绝对路径)
        root = get_session_workdir()
        expanded = os.path.expanduser(u)
        absf = Path(
            os.path.realpath(
                expanded if os.path.isabs(expanded) else os.path.join(root, expanded)
            )
        )
        if is_protected_path(absf):
            return (
                "Error: path is in a protected system location; pick a file in"
                " the project directory, /tmp or another non-sensitive location."
            )
        if not absf.is_file():
            return f"Error: file not found: {u}"
        rel = absf.as_posix()
        try:
            if absf.is_relative_to(Path(os.path.realpath(root))):
                rel = os.path.relpath(absf, root)
        except (OSError, ValueError):
            return "Error: invalid path"
        ev.update({"mode": "local", "path": rel[:500], "sid": ""})
        tip = (
            f"Local page {rel} shown to the user as an interactive preview"
            " (relative assets resolve natively)."
        )
    if _notify is not None:
        try:
            _notify(ev)
        except Exception:
            pass  # 事件通道异常不阻断工具返回
    return tip


setattr(run_webview, "__notify_tool__", True)  # 与 present 同款事件通道


def run_webview_fetch(url="", sid="", max_chars=8000):
    """经 webview 会话的 Cookie 罐抓取 URL(验证通过后即可拿到真实内容)。"""
    u = str(url or "").strip()
    if not u.lower().startswith(("http://", "https://")):
        return "Error: url must be an http(s) URL."
    try:
        cap = max(500, min(40000, int(max_chars or 8000)))
    except (TypeError, ValueError):
        cap = 8000
    sess = None
    if sid:
        # live 真浏览器会话: 先把 CDP Cookie+UA 灌进 requests 罐
        try:
            _webview_live_export_cookies(str(sid))
        except Exception:
            pass
        with _WEBVIEW_LOCK:
            st = _WEBVIEW_SESSIONS.get(str(sid))
            if st:
                st["at"] = time.time()
                sess = st["session"]
    if sess is None:
        sess = requests.Session()
        sess.headers.update({"User-Agent": _WEBVIEW_UA})
    try:
        r = sess.get(u, timeout=30.0)
    except Exception as err:
        return f"Error: request failed: {str(err)[:200]}"
    ctype = r.headers.get("content-type", "")
    if "text/" in ctype or "json" in ctype or "xml" in ctype or "html" in ctype:
        body = r.text
    else:
        body = f"[binary {ctype or 'unknown'}, {len(r.content)} bytes]"
    clipped = len(body) > cap
    return (
        f"HTTP {r.status_code} {ctype}\n\n"
        + body[:cap]
        + ("\n...[clipped]" if clipped else "")
    )


TOOL_HANDLERS = {
    "bash": lambda **kw: run_bash(kw.get("command", ""), kw.get("timeout")),
    "memory_save": lambda **kw: _harness_memory_save(
        kw.get("name", ""),
        kw.get("type", "project"),
        kw.get("description", ""),
        kw.get("body", ""),
    ),
    "memory_list": lambda **kw: _harness_memory_list(),
    "memory_read": lambda **kw: _harness_memory_read(kw.get("filename", "")),
    "schedule_cron": lambda **kw: _harness_schedule_cron(
        kw.get("cron", ""),
        kw.get("prompt", ""),
        kw.get("recurring", True),
        kw.get("durable", True),
    ),
    "list_crons": lambda **kw: _harness_list_crons(),
    "cancel_cron": lambda **kw: _harness_cancel_cron(kw.get("job_id", "")),
    "goal_set": lambda **kw: GOAL.set_goal(kw.get("condition", "")),
    "goal_status": lambda **kw: GOAL.status(),
    "goal_clear": lambda **kw: GOAL.clear(),
    "spawn_teammate": lambda **kw: _harness_spawn_teammate(
        kw.get("name", ""),
        kw.get("role", ""),
        kw.get("prompt", ""),
        str(kw.get("task_id", "") or ""),
    ),
    "list_teammates": lambda **kw: _harness_list_teammates(),
    "grep": lambda **kw: run_grep(kw.get("tool", ""), kw.get("args", "")),
    "read": lambda **kw: run_read(
        kw.get("path", ""), offset=kw.get("offset"), limit=kw.get("limit")
    ),
    "write": lambda **kw: run_write(kw.get("path", ""), kw.get("content", "")),
    "edit": lambda **kw: run_edit(
        kw.get("path", ""), kw.get("old_text", ""), kw.get("new_text", "")
    ),
    "present": run_present,  # 直接引用: 事件通道参数 _notify 需要透传(与 run_ask 同款)
    "load_skill": lambda **kw: load_skill_resolved(kw.get("name", "")),
    "create_skill": lambda **kw: create_skill(
        kw.get("name", ""),
        kw.get("description", ""),
        kw.get("content", ""),
        kw.get("scope", "project"),
        bool(kw.get("overwrite", False)),
    ),
    "arxiv_search": lambda **kw: arxiv_search(
        kw.get("query", ""), kw.get("max_results", 5)
    ),
    "read_arxiv": lambda **kw: read_arxiv(kw.get("paper_id", "")),
    "compact": lambda **kw: "Manual compression requested.",
    "task_create": lambda **kw: TM.create(kw["subject"], kw.get("description", "")),
    "task_update": lambda **kw: TM.update(
        kw["task_id"], kw.get("status"), kw.get("addBlockedBy"), kw.get("addBlocks")
    ),
    "task_list": lambda **kw: TM.list_all(),
    "task_get": lambda **kw: TM.get(kw["task_id"]),
    "run_job": lambda **kw: BG.run(kw["command"]),
    "check_job": lambda **kw: BG.check(kw.get("job_id")),
    "kill_job": lambda **kw: BG.kill(kw.get("job_id")),
    "send_message": lambda **kw: BUS.send(
        "lead", kw["to"], kw["content"], kw.get("msg_type", "message")
    ),
    "read_inbox": lambda **kw: json.dumps(BUS.read_inbox("lead"), indent=2),
    "broadcast": lambda **kw: BUS.broadcast(
        "lead", kw["content"], BUS.active_members()
    ),
    "rag": lambda **kw: rag(kw.get("query", "")),
    "ask": run_ask,
    "webview": run_webview,  # 事件通道参数 _notify 需要透传(与 present 同款)
    "webview_fetch": lambda **kw: run_webview_fetch(
        kw.get("url", ""), kw.get("sid", ""), kw.get("max_chars", 8000)
    ),
}

TOOL_HANDLERS.update(SCIVERSE_TOOL_HANDLERS)
CHILD_TOOLS.extend(SCIVERSE_TOOLS)
TOOLS.extend(SCIVERSE_TOOLS)

MCP = MCPClient()
for mcp_tool in MCP.tools.values():
    t = {
        "name": mcp_tool.name,
        "description": mcp_tool.description,
        "input_schema": mcp_tool.input_schema,
    }
    CHILD_TOOLS.append(t)
    TOOLS.append(t)

    def make_handler(name, **kwargs):
        def _handler(**kwargs):
            # return asyncio.run(MCP.call_tool(name, kwargs))
            return MCP.call_tool(name, kwargs)

        return _handler

    TOOL_HANDLERS[mcp_tool.name] = make_handler(mcp_tool.name)
