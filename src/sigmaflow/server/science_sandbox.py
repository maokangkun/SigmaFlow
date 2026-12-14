"""命令沙箱: Agent 的 bash、网页终端(PTY)与 ``/fs/exec`` 都在这里起进程。

为什么需要它
------------
渗透测试报告 H1: 三处执行入口原先都是直接 ``subprocess``, 继承服务进程的身份。
服务进程跑在哪个账号上, ``bash`` 就有什么权限 —— 本机那个账号还能 ``sudo`` 免密,
于是一条自然语言指令就能拿到 root、读会话签名密钥与全部账号表。

设计(对应 docs/SECURITY_SANDBOX.md)
----------------------------------
1. **服务进程降权**: 单元里以非特权用户 ``sigmaflow`` 运行, 并 ``NoNewPrivileges=yes``
   —— 服务自己再也不能提权。
2. **唯一保留的提权通道**: sudoers 里那一条窄规则
   ``sigmaflow ALL=(root) NOPASSWD: /usr/local/sbin/sf-sandbox``。
   启动器本身也校验调用者: 只有 root 才能跑的那部分(建命名空间/挂载)做完之后,
   立刻把 uid 降回调用它的那个用户。
3. **一次性命名空间**: 每次执行都新开 mount/pid/net 命名空间:
   - mount: ``/home`` 与 ``/data`` 整体 tmpfs 遮蔽, 再把放行清单逐个 bind 回原路径
     (路径不变, 用户程序与相对路径都不用改); 放行清单之外一律不可见。
   - net: 新的网络命名空间, 只有回环 + 公网 —— 内网(RFC1918/链路本地/云元数据)
     在沙箱里根本不可达, 沙箱自己的 127.0.0.1 也碰不到宿主上的服务。
   - pid: 看不到宿主进程表。
4. **--no-new-privs**: 沙箱里的 sudo/setuid 二进制会被内核直接拒绝。

三处入口都经 :func:`sandbox_argv` 拼命令行, 口径因此一致; 未启用(单机/无 helper)
时原样返回, 行为与从前完全一样。
"""

import contextvars
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Iterable, List, Optional

#: 启动器的默认安装路径(sudoers 里也写这个路径, 两处必须一致)。
#: 实际取 :func:`helper_path` —— 每次读环境变量, 部署与测试都能临时切换。
SANDBOX_HELPER = "/usr/local/sbin/sf-sandbox"

#: 沙箱要遮蔽掉的家/数据根(放行清单之外的部分因此不可见)
SHADOWED_ROOTS = ("/home", "/data")

#: 只读工具链: 沙箱里要用 python/conda 等, 这些必须可见
TOOLCHAIN_ROOTS = ("/usr", "/opt", "/etc", "/var")

#: 当前请求对应的沙箱账号(<名>-sf)。由 server 每请求设置, agent 的 bash 工具读它。
_SANDBOX_USER: contextvars.ContextVar[str] = contextvars.ContextVar(
    "sf_sandbox_user", default=""
)


#: 最近一次成功绑定的账号。contextvar 只活在"设置它的那个上下文"里: 后台任务线程、
#: 线程池、定时任务都不继承它, 于是这些路径上的 sandbox_user() 是空串。账号本身
#: 是部署期确定的(登录名 → <名>-sf 的纯函数), 而 "未绑定" 从不意味着 "该跑在服务
#: 身份下" —— 请求级绑定随请求消失时, 回落到这里; 服务启动时也会种一次。
_LAST_BOUND: str = ""


def last_bound_user() -> str:
    """最近一次绑定的沙箱账号(无则空串); 供不继承 contextvar 的线程回落。"""
    return _LAST_BOUND


def current_account() -> str:
    """本进程当前该用的沙箱账号: 先看上下文, 再回落到最近一次绑定。"""
    return sandbox_user() or _LAST_BOUND


def sandbox_user() -> str:
    """当前请求的沙箱账号; 未设置时返回空串(启动器会拒绝没有 --user 的调用)。"""
    return _SANDBOX_USER.get() or ""


def set_sandbox_user(name: str):
    """设置当前请求的沙箱账号, 返回 token(调用方 finally 里 reset)。

    同时记下"最近一次绑定": 后台任务线程 / 线程池不继承 contextvar, 它们靠这个
    回落, 否则每条命令都会算不出 ``--user``(见 :func:`current_account`)。
    """
    global _LAST_BOUND
    text = str(name or "")
    token = _SANDBOX_USER.set(text)
    if text:
        _LAST_BOUND = text
    return token


_helper_ok: Optional[bool] = None
_helper_lock = threading.Lock()


def helper_path() -> str:
    """启动器的可执行路径(``SIGMAFLOW_SANDBOX_HELPER`` 可覆盖)。"""
    return (
        str(os.environ.get("SIGMAFLOW_SANDBOX_HELPER") or "").strip() or SANDBOX_HELPER
    )


_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


def _config_flag() -> Optional[bool]:
    """部署配置里的开关(``sandbox.enabled``); 未配置/读不到时 None。

    配置是**关口**, 环境变量只是部署期覆盖: 两者都没表态时按**关闭**处理。
    这条路径每次都读一次部署对象(进程内单例, 无 IO), 所以改配置重启即生效。
    """
    try:
        from .science_deployment import current as _deploy

        return _deploy().sandbox_enabled()
    except Exception:  # noqa: BLE001 —— 配置读不到按"未表态"处理
        return None


def enabled() -> bool:
    """沙箱是否启用: 配置 ``sandbox.enabled``(或环境变量覆盖)为真, 且启动器可执行。

    默认**关闭** —— 这是配置关口而不是常量: 没有 helper(普通 pip 安装、容器里没装
    启动器)、或用不到隔离的部署, 不让所有执行都失败; 需要隔离的部署(pathoseer)
    在配置里显式打开, 由部署脚本把 helper 装到 root 可写的位置。

    优先级: 环境变量 ``SIGMAFLOW_SANDBOX`` > 配置 ``sandbox.enabled`` > 关闭。
    """
    global _helper_ok
    env = str(os.environ.get("SIGMAFLOW_SANDBOX") or "").strip().lower()
    if env in _TRUE:
        flag = True
    elif env in _FALSE:
        flag = False
    else:
        configured = _config_flag()
        flag = bool(configured) if configured is not None else False
    if not flag:
        return False
    if _helper_ok is None:
        with _helper_lock:
            if _helper_ok is None:
                path = helper_path()
                _helper_ok = bool(shutil.which(path) and os.access(path, os.X_OK))
    return bool(_helper_ok)


def reset_cache() -> None:
    """清掉 helper 可用性的缓存(测试与部署切换时用)。"""
    global _helper_ok
    with _helper_lock:
        _helper_ok = None


def _ro_roots() -> List[str]:
    """只读放行清单: 部署声明的共享数据 + 本包安装位置 + 环境变量补充。

    - 部署配置 ``files.dataRoots``(公共只读数据, 如 OpenPathogen 数据集)
    - ``SIGMAFLOW_SANDBOX_RO``(冒号分隔): 部署方补的额外只读目录
    - 本包的安装目录与其虚拟环境(沙箱里要能 import 我们自己的模块、跑 numpy)
    """
    out: List[str] = []

    def _add(path: str) -> None:
        text = str(path or "").strip()
        if not text or not os.path.isabs(text):
            return
        text = os.path.realpath(text.rstrip("/") or "/")
        if text != "/" and text not in out and os.path.exists(text):
            out.append(text)

    try:
        from .science_deployment import current as _deploy

        dep = _deploy()
        for item in dep.data_roots():
            _add(item)
        # sandbox.readOnly: 数据集/工具链这类"沙箱里要用但不该改"的目录
        for item in dep.sandbox_roots():
            _add(item)
    except Exception:  # noqa: BLE001 —— 部署配置读不到不该让执行失败
        pass
    for item in str(os.environ.get("SIGMAFLOW_SANDBOX_RO") or "").split(":"):
        _add(item)
    return out


def lib_dir() -> str:
    """本包所在目录(…/src 或 …/site-packages); 沙箱里挂到 /opt/sigmaflow-lib。

    不按原路径放行: 那样等于把整个 git 仓库(源码、.env、部署配置)暴露给用户命令。
    """
    here = os.path.dirname(os.path.abspath(__file__))  # …/sigmaflow/server
    pkg = os.path.dirname(here)  # …/sigmaflow
    root = os.path.dirname(pkg)  # …/src 或 site-packages
    return root if os.path.isdir(pkg) else ""


def venv_dir() -> str:
    """运行本进程的解释器前缀(venv); 沙箱里挂到 /opt/sf-venv, 其 bin 进 PATH。"""
    import sys

    prefix = os.path.realpath(sys.prefix or "")
    if prefix and os.path.isdir(os.path.join(prefix, "bin")):
        return prefix
    return ""


def sandbox_account(user: str) -> str:
    """登录账号 → 沙箱系统账号名: 小写、去掉不合法字符、加 ``-sf``、总长 ≤ 32。

    调用方可能给登录名(``alice``)也可能给沙箱账号(``alice-sf``), 两种都收:
    已经带后缀的原样返回。
    """
    raw = str(user or "").strip()
    if not raw:
        return ""
    text = raw.lower()
    if text.endswith("-sf") and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,30}-sf", text):
        return text
    folded = re.sub(r"[^a-z0-9_-]", "", text)
    # 无损折算(原名本就小写、无非法字符、未截断)维持历史形态; 否则加 4 位哈希:
    # 注册查重对大小写敏感, Alice 与 alice 是两个账号, 简单小写会让它们共用同一
    # 个沙箱账号与家目录。截断(>26 字符)同理会撞名。
    lossless = folded == raw and len(raw) <= 26 and folded[:1].isalnum()
    base = folded[:26]
    if not base:
        return ""
    if not base[0].isalnum():
        base = "u" + base
        lossless = False
    if not lossless:
        # 8 位 hex(43 亿桶): 4 位在同前缀大量长名时生日碰撞实测 704 对/5 万名,
        # 8 位下同规模碰撞概率 ~1e-5。后缀形态恒为 <stem>-<tag>-sf, 总长 ≤ 32。
        tag = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
        stem = base[: 32 - len(tag) - len("--sf")][:26]
        return stem + "-" + tag + "-sf"
    return base + "-sf"


_warn_lock = threading.Lock()
_last_warn = 0.0


def _note_missing_account(command: str) -> None:
    """算不出沙箱账号时告警(每 60s 至多一条, 免得把日志刷满)。"""
    global _last_warn
    now = time.time()
    with _warn_lock:
        if now - _last_warn < 60.0:
            return
        _last_warn = now
    print(
        "[sandbox] 严重: 当前上下文取不到沙箱账号, 命令以服务进程身份直接执行(未经隔离): "
        f"{str(command)[:80]!r}",
        flush=True,
    )


def install_for_os_user() -> str:
    """把服务的 OS 账号折算成沙箱账号并种进本进程(单用户部署用)。

    多用户部署里服务账号(sigmaflow)自己**没有**沙箱账号(启动器明确拒绝把服务账号
    当目标), 所以调用方要先确认部署形态; 这里只负责"算、种、返回"。
    """
    name = ""
    try:
        import pwd

        name = pwd.getpwuid(os.getuid()).pw_name
    except Exception:  # noqa: BLE001 —— 查不到就退回环境变量
        name = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    account = sandbox_account(name)
    if account:
        set_sandbox_user(account)
    return account


_known_accounts: set = set()
_account_lock = threading.Lock()

#: 准备沙箱身份的 root 侧脚本(sudoers 里与 sf-sandbox 并列的那一条窄规则)。
ACCOUNT_HELPER = "/usr/local/sbin/sf-account"


def account_helper_path() -> str:
    """``sf-account`` 的路径(``SIGMAFLOW_SANDBOX_ACCOUNT_HELPER`` 可覆盖)。"""
    return (
        str(os.environ.get("SIGMAFLOW_SANDBOX_ACCOUNT_HELPER") or "").strip()
        or ACCOUNT_HELPER
    )


#: 沙箱账号 uid 的分配区间。sf-sandbox 拒绝 uid < 100 与 >= 60000, 这里取中段。
_ACCOUNT_UID_LO = 3000
_ACCOUNT_UID_HI = 59999

_registry_lock = threading.Lock()


def account_registry_path() -> str:
    """账号注册表位置: ``<science 数据根>/sandbox-accounts.json``。

    为什么需要它: 沙箱账号的 **uid 就是身份**。容器化部署里个人目录是宿主 bind
    进来的, 属主按宿主那个账号的 uid; 而容器内 ``useradd`` 会按容器自己的序列分配
    (实测 test-sf 拿到 992, 宿主是 985) —— uid 错位会让"切身份"落到错误的人身上,
    用户也写不进自己的目录。所以 uid 由**这个文件**说了算, 宿主与容器共用同一份
    (数据根是同一个 bind), 创建账号时显式传 --uid/--gid。
    """
    try:
        from .science_common import _science_data_root

        root = _science_data_root()
    except Exception:  # noqa: BLE001
        root = ""
    return os.path.join(root, "sandbox-accounts.json") if root else ""


def _load_account_registry() -> dict:
    path = account_registry_path()
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 —— 坏文件按空处理, 会重建
        return {}


def _save_account_registry(data: dict) -> bool:
    """原子替换 + 独占锁写入(多 worker / 多进程同时建号时的唯一真相)。"""
    path = account_registry_path()
    if not path:
        return False
    tmp = path + ".tmp"
    try:
        import fcntl

        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".lock", "a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, ensure_ascii=False, indent=1, sort_keys=True)
                    fh.write("\n")
                os.chmod(tmp, 0o600)
                os.replace(tmp, path)
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        return True
    except Exception as err:  # noqa: BLE001
        print(f"[sandbox] 写账号注册表失败({path}): {err}", flush=True)
        return False


def _reserve_account(account: str, home: str = "") -> dict:
    """在注册表里为 account 预留一个 uid/gid; 已有则原样返回。"""
    with _registry_lock:
        data = _load_account_registry()
        entry = data.get(account)
        if isinstance(entry, dict) and isinstance(entry.get("uid"), int):
            return entry
        used = {e.get("uid") for e in data.values() if isinstance(e, dict)}
        known = {
            int(e["uid"])
            for e in data.values()
            if isinstance(e, dict) and isinstance(e.get("uid"), int)
        }
        # 也要避开本机已有账号占用的 uid, 否则 useradd 会冲突
        try:
            import pwd

            for item in pwd.getpwall():
                known.add(int(item.pw_uid))
        except Exception:  # noqa: BLE001
            pass
        uid = _ACCOUNT_UID_LO
        while uid in known and uid < _ACCOUNT_UID_HI:
            uid += 1
        if uid >= _ACCOUNT_UID_HI:
            return {}
        # gid 用**组名**而不是新号: 沙箱账号的主组统一是 sf-runner(宿主/容器同为
        # 984), 组的一致性让"服务可写、同组可读"在两边表现一致。留空表示"让
        # sf-account 用默认组"。
        entry = {"uid": uid, "gid": 0, "home": home or "", "account": account}
        data[account] = entry
        if not _save_account_registry(data):
            return {}
        _ = used
        return entry


def account_identity(account: str) -> dict:
    """该账号应有的 uid/gid(先查系统, 再查注册表); 都没有时为空 dict。"""
    try:
        import pwd

        item = pwd.getpwnam(account)
        return {"uid": int(item.pw_uid), "gid": int(item.pw_gid)}
    except Exception:  # noqa: BLE001
        pass
    entry = _load_account_registry().get(account)
    if isinstance(entry, dict) and isinstance(entry.get("uid"), int):
        return {"uid": int(entry["uid"]), "gid": int(entry.get("gid") or 0)}
    return {}


def sync_account_registry() -> int:
    """把本机已存在的 ``<名>-sf`` 记进注册表(宿主侧启动时调用), 返回新增条数。

    宿主上账号是部署期建的, 注册表是后加的 —— 先在这里补登记, 容器那边才有 uid 可
    照抄。容器内则不写(它看到的账号本来就是按注册表建的)。
    """
    try:
        import pwd

        data = _load_account_registry()
        added = 0
        for item in pwd.getpwall():
            name = item.pw_name
            if not name.endswith("-sf") or name in data:
                continue
            data[name] = {
                "uid": int(item.pw_uid),
                "gid": int(item.pw_gid),
                "home": item.pw_dir,
                "account": name,
            }
            added += 1
        if added and _save_account_registry(data):
            print(f"[sandbox] 账号注册表补齐 {added} 条", flush=True)
        return added
    except Exception:  # noqa: BLE001
        return 0


def ensure_account(account: str, home: str = "") -> bool:
    """确保沙箱账号存在; 缺了就用 sudo 的窄规则建一个(幂等, 每进程只试一次)。

    为什么要自动建: 注册是自助的, 新账号第一次登录时系统里并没有 ``<名>-sf``。
    没有它, :func:`sandbox_argv` 只能退回原生 bash —— 新用户拿到的是一条**没有隔离**
    的 shell, 比"命令失败"更糟。``sf-account`` 是部署时装的 root 侧脚本, 只认
    ``<名>-sf`` 形态并把家目录指到公共根下, 这里直接复用, 不碰系统账号表的其它部分。

    失败(脚本缺失/无 sudo 权限/名字不合法)返回 False, 由调用方决定是否告警 ——
    绑定本身不能因此让整个请求 500。
    """
    if not account:
        return False
    if account in _known_accounts:
        return True
    exists = False
    try:
        import pwd

        pwd.getpwnam(account)
        exists = True
    except KeyError:
        exists = False
    except Exception:  # noqa: BLE001 —— 查不了就按"需要建"处理
        exists = False
    if not exists:
        helper = account_helper_path()
        if not os.path.exists(helper):
            return False
        sudo = shutil.which("sudo") or "/usr/bin/sudo"
        argv = [sudo, "-n", helper, "--user", account]
        if home:
            argv += ["--home", home]
        # uid/gid 以注册表为准: 容器内 useradd 会按容器自己的序列发号, 与宿主
        # bind 进来的目录属主对不上(实测 992 vs 985), 身份就会切错人。
        ident = _reserve_account(account, home)
        if ident.get("uid"):
            argv += ["--uid", str(ident["uid"])]
            if ident.get("gid"):
                argv += ["--gid", str(ident["gid"])]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        except Exception as err:  # noqa: BLE001
            print(f"[sandbox] 建沙箱账号失败({account}): {err}", flush=True)
            return False
        if proc.returncode != 0:
            print(
                "[sandbox] 建沙箱账号失败(%s): %s"
                % (account, ((proc.stderr or "") + (proc.stdout or "")).strip()[:200]),
                flush=True,
            )
            return False
    with _account_lock:
        _known_accounts.add(account)
    return True


def container_mode() -> bool:
    """本进程是否跑在容器里(``/.dockerenv`` 或 cgroup 里有 docker)。"""
    if os.path.exists("/.dockerenv"):
        return True
    try:
        with open("/proc/1/cgroup", encoding="utf-8") as fh:
            return "docker" in fh.read()
    except Exception:  # noqa: BLE001
        return False


def isolate_home(workdir: str) -> str:
    """容器模式: 把"个人目录公共根"换成**该用户自己的目录**再挂。

    容器里如果把整棵 ``<publicHome>`` 挂进来, 每个人的目录都真实存在, 于是
    ``<名>-sf`` 的主组同为 sf-runner(984) 就能写别人的 ``2770`` 目录 —— 宿主上不成立
    的跨用户写, 在容器里会成立。这里改成**只挂他自己那一层**:

        <publicHome>/<名>/<项目>  ->  <publicHome>/<名>

    沙箱随后在自己的命名空间里遮蔽 /home /data 并 bind 回工作目录, 别人的目录在
    容器里根本不挂载, 因此不存在。宿主侧没有这个"整棵挂进来"的问题, 所以只在
    容器模式启用(检测 /.dockerenv / cgroup), 其余部署行为不变。
    """
    if not container_mode():
        return workdir
    try:
        from .science_deployment import current as _deploy

        public = _deploy().public_home
    except Exception:  # noqa: BLE001
        public = None
    if not public or not workdir:
        return workdir
    try:
        real_pub = os.path.realpath(public).rstrip(os.sep)
        real_wd = os.path.realpath(workdir)
    except Exception:  # noqa: BLE001
        return workdir
    if not real_wd.startswith(real_pub + os.sep):
        return workdir
    rest = real_wd[len(real_pub) + 1 :]
    first = rest.split(os.sep)[0]
    candidate = os.path.join(real_pub, first)
    return candidate if os.path.isdir(candidate) else workdir


def sandbox_argv(
    command: str,
    *,
    workdir: str,
    ro_roots: Optional[Iterable[str]] = None,
    user: Optional[str] = None,
) -> List[str]:
    """把一条 shell 命令包成沙箱启动命令; 未启用时退化成 ``bash -c``。

    ``workdir`` 是用户可写的唯一目录(会话工作目录)。``ro_roots`` 不给时按
    :func:`_ro_roots` 取。``user`` 可以是登录名也可以是沙箱账号 —— 这里统一
    折算成 ``<名>-sf``(启动器只认这个形态)。

    **算不出账号时退回原生 ``bash -c``**(并记一条告警): 启动器在参数解析阶段就
    要求 ``--user``, 拼一条 ``--user-dir … -- <命令>`` 的残缺 argv 只会让每条命令
    以 ``sf-sandbox: --user required`` 失败, 把"取不到账号"变成"整个 bash 通道不可用"。
    """
    # 工作机器(SSH): 用户在输入框选中的机器优先于本地沙箱 —— 命令整体送到
    # 远端跑, **替换**本地沙箱 argv(远端没有 sf-sandbox, 也不该假设它的隔离)。
    # 这条检查必须在 enabled() 检查之前: 沙箱关闭的部署同样可以选远端执行。
    try:
        from .science_machines import machine_argv, selected_machine

        machine = selected_machine(
            sandbox_account(user or current_account()) or current_account()
        )
        if machine:
            return machine_argv(machine, command, workdir)
    except Exception:  # noqa: BLE001 —— 选择状态损坏只回退本地, 不打断执行
        pass
    if not enabled():
        return ["bash", "-c", command]
    # 容器模式: 只放行该用户自己的那一层个人目录(见 isolate_home)
    workdir = isolate_home(workdir)
    base = os.path.realpath(workdir or "")
    if not base or not os.path.isdir(base):
        return ["bash", "-c", command]
    roots = list(ro_roots) if ro_roots is not None else _ro_roots()
    account = sandbox_account(user or current_account())
    if not account:
        _note_missing_account(command)
        return ["bash", "-c", command]
    argv: List[str] = []
    sudo = shutil.which("sudo") or "/usr/bin/sudo"
    argv += [sudo, "-n", helper_path()]
    argv += ["--user", account]
    argv += ["--user-dir", base]
    lib, venv = lib_dir(), venv_dir()
    if lib:
        argv += ["--lib", lib]
    if venv:
        argv += ["--venv", venv]
    for item in roots:
        path = os.path.realpath(str(item or ""))
        if not path or not os.path.isabs(path) or not os.path.isdir(path):
            continue
        if path == base or path.startswith(base + os.sep):
            continue  # 已经随工作目录可写, 不用再列只读
        argv += ["--ro", path]
    argv += ["--", command]
    return argv


def run(
    command: str,
    *,
    workdir: str,
    timeout: Optional[float] = None,
    user: Optional[str] = None,
) -> subprocess.CompletedProcess:
    """在沙箱里跑一条命令并等待(供 ``/fs/exec`` 这类一次性命令用)。"""
    return subprocess.run(
        sandbox_argv(command, workdir=workdir, user=user),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def spawn(
    command: str,
    *,
    workdir: str,
    user: Optional[str] = None,
    **kwargs,
) -> subprocess.Popen:
    """在沙箱里起一条长命命令(bash 工具 / PTY)。关键字参数原样传给 Popen。"""
    return subprocess.Popen(
        sandbox_argv(command, workdir=workdir, user=user),
        **kwargs,
    )


def describe() -> dict:
    """设置页/诊断用的一句话状态(不含任何提权细节)。"""
    env = str(os.environ.get("SIGMAFLOW_SANDBOX") or "").strip().lower()
    source = "env" if env in _TRUE + _FALSE else "config"
    return {
        "enabled": enabled(),
        "decidedBy": source,
        "config": _config_flag(),
        "helper": helper_path(),
        "shadowed": list(SHADOWED_ROOTS),
        "readOnly": _ro_roots(),
        "lib": lib_dir(),
        "venv": venv_dir(),
    }
