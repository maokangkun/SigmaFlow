"""Science 文件域: 项目文件树读写/文本/上传/exec/git 状态/每项目 PTY 会话.

payload 函数由 science.py 路由层调用; PTY 会话跨 websocket 复用。"""

import base64
import bz2
import fcntl
import gzip
import lzma
import os
import shutil
import pty as _pty_mod
import secrets
import select
import signal
import struct
import subprocess
import tarfile
import threading
import time
import zipfile

from contextlib import contextmanager
from typing import Dict

from fastapi import (
    HTTPException,
)

from ..utils import is_protected_path

_SEVEN_ZIP_BIN = None
# rar 解码器在 optional 组 archive-preview 里: 缺失时 .rar 不识别(与改动前一致)
try:
    import rarfile as _rarfile
except Exception:  # pragma: no cover - 取决于是否装了 extra
    _rarfile = None


def _seven_zip_bin() -> str:
    """系统 7z 可执行文件路径; 没有则空串。结果缓存: 每次预览都 which 一次没必要。"""
    global _SEVEN_ZIP_BIN
    if _SEVEN_ZIP_BIN is None:
        _SEVEN_ZIP_BIN = shutil.which("7z") or shutil.which("7za") or ""
    return _SEVEN_ZIP_BIN


_FS_HIDDEN_NAMES = {".git", "__pycache__", "node_modules", ".DS_Store"}
_GIT_STATUS_TTL = 3.0
_GIT_STATUS_CACHE: Dict[str, tuple] = {}
_FS_TEXT_MAX = 512 * 1024

# 文件浏览器分类: markdown/json/代码高亮/图片/PDF 直显, 其余按二进制降级
_MD_EXTS = {"md", "markdown"}
_JSON_EXTS = {"json", "jsonc", "json5"}
_JSONL_EXTS = {"jsonl", "ndjson"}
_IMG_EXTS = {"png", "jpg", "jpeg", "gif", "webp", "svg", "bmp", "ico"}
_IMG_MIME = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
    "svg": "image/svg+xml",
    "bmp": "image/bmp",
    "ico": "image/x-icon",
}
_TABLE_EXTS = {"csv", "tsv"}
_PLAIN_EXTS = {"txt", "log"}
# 压缩包: 多条目(列出清单)与单文件流(解压前若干 KB 直接预览)
_ARCHIVE_EXTS = {"zip", "tar", "tgz", "tbz2", "txz"}
_ARCHIVE_LIST_MAX = 2000  # 清单最多列这么多条(防 zip 炸弹撑爆响应)
_ARCHIVE_ENTRY_MAX = 4 * 1024 * 1024  # 清单内条目可预览的最大解压后大小
_ARCHIVE_TOTAL_MAX = 512 * 1024 * 1024  # 声称的解压后总大小超过它只列清单不给内容
# 一次压缩包读取(清单/条目/压缩流头部)的时间上限: 前端 /fs/file 的超时是 30s
_ARCHIVE_READ_TIMEOUT = 25.0
_PDF_MAX = 24 * 1024 * 1024
_IMG_MAX = 8 * 1024 * 1024
_CODE_EXTS = {
    "py",
    "pyi",
    "js",
    "mjs",
    "cjs",
    "ts",
    "tsx",
    "jsx",
    "sh",
    "bash",
    "zsh",
    "yml",
    "yaml",
    "toml",
    "ini",
    "cfg",
    "conf",
    "css",
    "scss",
    "html",
    "htm",
    "xml",
    "sql",
    "c",
    "h",
    "cpp",
    "hpp",
    "cc",
    "go",
    "rs",
    "java",
    "rb",
    "lua",
    "r",
    "jl",
    "swift",
    "kt",
    "php",
    "pl",
    "ps1",
    "bat",
    "dockerfile",
    "makefile",
    "svgxml",
}


_SEQ_EXTS = {
    "fa",
    "fasta",
    "fna",
    "ffn",
    "faa",
    "frn",
    "fas",  # FASTA 各变体
    "fastq",
    "fq",  # FASTQ
    "gb",
    "genbank",
    "gbk",  # GenBank
    "pdb",
    "cif",
    "mmcif",  # 结构文件(序列在 SEQRES/ATOM 里)
}


def _seq_molecule(text: str, ext: str) -> str:
    """从开头几 KB 判断分子类型: dna / rna / protein / unknown。

    看残基字母表而不是扩展名: .fa 既可能是核酸也可能是蛋白。核酸严格只有
    ACGTN(允许 U 少量、以及 IUPAC 模糊码); 出现 E/F/I/L/P/Q/Z 这类蛋白特有
    字母就是蛋白。比例阈值留余量, 因为序列里有 N 与换行。
    """
    if ext == "faa":
        return "protein"
    if ext == "frn":
        return "rna"
    lines = text.splitlines()
    body = []
    if ext in ("fastq", "fq"):
        # FASTQ 严格 4 行一组; 质量行(I/!/F 等打分字符)会被误当蛋白, 必须跳过
        body = [
            lines[i + 1]
            for i in range(0, len(lines) - 1, 4)
            if lines[i].startswith("@")
        ]
    elif ext in ("gb", "genbank", "gbk"):
        # 只取 ORIGIN 到 // 之间的行(序列带编号, 后面只保留字母)
        taking = False
        for line in lines:
            if line.startswith("ORIGIN"):
                taking = True
                continue
            if not taking:
                continue
            if line.startswith("//"):
                break
            body.append("".join(ch for ch in line if ch.isalpha()))
    elif ext in ("pdb", "cif", "mmcif"):
        body = [line for line in lines if line.startswith("SEQRES")]
    else:
        body = [line for line in lines if not line.startswith((">", "@", ";"))]
    sample = "".join(body)[:20000].upper()
    letters = {c: sample.count(c) for c in set(sample) if c.isalpha()}
    n = sum(letters.values())
    if n == 0:
        return "unknown"
    nucl_letters = sum(letters.get(c, 0) for c in "ACGTUN")
    if n < 20:
        # 样本太小: 显式序列格式(fastq/fasta)下字母表纯是核酸字母就按核酸判,
        # 否则不猜
        if ext in ("fastq", "fq", "fa", "fasta", "fna", "ffn") and nucl_letters == n:
            return "rna" if letters.get("U", 0) > letters.get("T", 0) else "dna"
        return "unknown"
    nucl = sum(letters.get(c, 0) for c in "ACGTUN")
    prot_only = sum(letters.get(c, 0) for c in "EFILPQZBJOX")
    if prot_only / n > 0.02:
        return "protein"
    if nucl / n > 0.85:
        return "rna" if letters.get("U", 0) > letters.get("T", 0) else "dna"
    return (
        "protein"
        if sum(letters.get(c, 0) for c in "ACDEFGHIKLMNPQRSTVWY") / n > 0.9
        else "unknown"
    )


def _seq_stats(text: str, molecule: str, ext: str = "") -> dict:
    """轻量统计: 序列条数、残基数、GC%(仅核酸)、长度分布。给弹层头部显示。

    FASTQ 是严格的 4 行一组(header/seq/plus/qual), 质量行也可能以 '@' 开头,
    所以按组计数而不是按前缀猜。
    """
    records, cur_len, lengths, in_seq = 0, 0, [], False
    gc = at = 0
    lines = text.splitlines()
    if ext in ("fastq", "fq"):
        for i in range(0, len(lines) - 1, 4):
            if lines[i].startswith("@") and i + 1 < len(lines):
                records += 1
                u = lines[i + 1].strip().upper()
                lengths.append(len(u))
                gc += u.count("G") + u.count("C")
                at += u.count("A") + u.count("T") + u.count("U")
        total = sum(lengths)
        return {
            "reads": records,
            "residues": total,
            "readLen": lengths[0] if lengths else 0,
            "gc": round(100.0 * gc / (gc + at), 1) if (gc + at) else None,
        }
    if ext in ("gb", "genbank", "gbk", "pdb", "cif", "mmcif"):
        for line in lines:
            s = line.strip()
            if s.startswith("LOCUS"):
                if in_seq:
                    lengths.append(cur_len)
                records += 1
                cur_len, in_seq = 0, False
                continue
            if s.startswith("ORIGIN"):
                in_seq = True
                continue
            if s.startswith("SEQRES"):
                if not in_seq:
                    records += 1
                    in_seq = True
                cur_len += sum(len(tok) for tok in s.split()[5:] if tok.isalpha())
                continue
            if s.startswith("//"):
                if in_seq:
                    lengths.append(cur_len)
                cur_len, in_seq = 0, False
                continue
            if in_seq and s and s[0].isdigit():
                u = "".join(ch for ch in s if ch.isalpha()).upper()
                cur_len += len(u)
                if molecule in ("dna", "rna"):
                    gc += u.count("G") + u.count("C")
                    at += u.count("A") + u.count("T") + u.count("U")
        if in_seq:
            lengths.append(cur_len)
        total = sum(lengths)
        return {
            "records": records,
            "residues": total,
            "minLen": min(lengths) if lengths else 0,
            "maxLen": max(lengths) if lengths else 0,
            **(
                {"gc": round(100.0 * gc / (gc + at), 1)}
                if (molecule in ("dna", "rna") and gc + at)
                else {}
            ),
        }
    for line in lines:
        s = line.strip()
        if s.startswith(">"):
            if in_seq:
                lengths.append(cur_len)
            records += 1
            cur_len, in_seq = 0, True
            continue
        if not s:
            continue
        if in_seq:
            cur_len += len(s)
            if molecule in ("dna", "rna"):
                u = s.upper()
                gc += u.count("G") + u.count("C")
                at += u.count("A") + u.count("T") + u.count("U")
    if in_seq:
        lengths.append(cur_len)
    total = sum(lengths)
    out = {
        "records": records,
        "residues": total,
        "minLen": min(lengths) if lengths else 0,
        "maxLen": max(lengths) if lengths else 0,
    }
    if molecule in ("dna", "rna") and (gc + at):
        out["gc"] = round(100.0 * gc / (gc + at), 1)
    return out


def _archive_format(name: str) -> str:
    """多条目压缩包的类型(zip / tar / tar.gz / tar.bz2 / tar.xz); 不是则返回 ""。

    只认显式后缀: tar 的魔数在头部、gzip 的在尾部, 靠探测容易把 .fastq.gz
    这种单文件流误判成 tar。
    """
    low = (name or "").lower()
    for suf, fmt in (
        (".tar.gz", "tar.gz"),
        (".tar.bz2", "tar.bz2"),
        (".tar.xz", "tar.xz"),
        (".tgz", "tar.gz"),
        (".tbz2", "tar.bz2"),
        (".txz", "tar.xz"),
        (".tar", "tar"),
        (".zip", "zip"),
    ):
        if low.endswith(suf):
            return fmt
    # 7z / rar: 没有对应工具/库就不认(与改动前一致), 而不是认了再在读取时失败
    if low.endswith(".7z") and _seven_zip_bin():
        return "7z"
    if low.endswith(".rar") and _rarfile is not None:
        return "rar"
    return ""


def _stream_compressor(name: str):
    """单文件压缩流(gz / bz2 / xz)的打开函数; 不是则 None。.tar.gz 等归压缩包。"""
    low = (name or "").lower()
    if _archive_format(low):
        return None
    if low.endswith(".gz"):
        return gzip.open
    if low.endswith(".bz2"):
        return bz2.open
    if low.endswith(".xz"):
        return lzma.open
    return None


def _inner_name(name: str) -> str:
    """去掉单层压缩后缀后的名字(用于按内层扩展名归类)。"""
    low = (name or "").lower()
    for suf in (".gz", ".bz2", ".xz"):
        if low.endswith(suf) and len(low) > len(suf):
            return name[: -len(suf)]
    return name


def _archive_call(fn, *args):
    """Run one archive read (listing / entry / stream head) under a deadline.

    构造出来的压缩包能把一次读取拖到几分钟: 1.2MB 的 tar.gz 里放一个 1200MiB
    的成员, 读它后面的条目要先把整个成员解压完; 调用方跑在 asyncio.to_thread
    里, 卡住的是 anyio 线程池的一个线程, 几十个并发请求就能让所有人的 to_thread
    (文件树、上传、聊天负载)排队。到点就放弃这次读取(504); 后台线程把压缩包
    读完自行结束, 不再占用请求线程。正常压缩包多付一次线程创建(~0.1ms)。
    """
    box: dict = {}

    def _run():
        try:
            box["value"] = fn(*args)
        except BaseException as err:  # noqa: BLE001 — 跨线程原样抛回调用方
            box["error"] = err

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    worker.join(_ARCHIVE_READ_TIMEOUT)
    if worker.is_alive():
        raise HTTPException(status_code=504, detail="压缩包读取超时，未在页面内展开")
    if "error" in box:
        raise box["error"]
    return box["value"]


def _stream_head(path: str, opener) -> bytes:
    """单文件压缩流的开头若干 KB(供 _archive_call 加期限)."""
    with opener(path, "rb") as fh:
        return fh.read(_FS_TEXT_MAX + 64 * 1024)


def _zip_listing(path: str) -> dict:
    """zip 的条目清单: 只读中央目录, 不解压任何数据。"""
    with zipfile.ZipFile(path) as zf:
        infos = zf.infolist()
        total = sum(i.file_size for i in infos)
        truncated = len(infos) > _ARCHIVE_LIST_MAX
        entries = [
            {
                "name": i.filename,
                "size": i.file_size,
                "packed": i.compress_size,
                "dir": i.is_dir(),
                "at": "%04d-%02d-%02d %02d:%02d" % i.date_time[:5],
            }
            for i in infos[:_ARCHIVE_LIST_MAX]
        ]
    return {
        "entries": entries,
        "total": total,
        "truncated": truncated,
        "count": len(infos),
    }


def _7z_listing(path: str) -> dict:
    """7z 清单: ``7z l -slt`` 只读头不解数据。

    输出的第一块是压缩包自身的属性(Type = Archive), 要跳过。
    """
    bin_ = _seven_zip_bin()
    try:
        proc = subprocess.run(
            [bin_, "l", "-slt", "-p", "--", path],
            capture_output=True,
            timeout=30,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired) as err:
        raise RuntimeError("7z listing failed: %s" % type(err).__name__) from err
    if proc.returncode != 0:
        raise RuntimeError("7z cannot open archive")
    text = proc.stdout.decode("utf-8", "replace")
    body = text.split("----------", 1)[-1]  # 头部是版本横幅, 分隔线之后才是条目
    entries, total, count = [], 0, 0
    for block in body.split("\n\n"):
        rec = {}
        for line in block.splitlines():
            if " = " in line:
                k, _, v = line.partition(" = ")
                rec[k.strip()] = v.strip()
        if "Path" not in rec or rec.get("Type") == "Archive":
            continue
        count += 1
        size = int(rec.get("Size") or 0)
        total += size
        if len(entries) < _ARCHIVE_LIST_MAX:
            entries.append(
                {
                    "name": rec["Path"],
                    "size": size,
                    "packed": int(rec.get("Packed Size") or 0),
                    "dir": rec.get("Attributes", "").startswith("D"),
                    "at": rec.get("Modified", "")[:16],
                }
            )
    return {
        "entries": entries,
        "total": total,
        "truncated": count > _ARCHIVE_LIST_MAX,
        "count": count,
    }


def _rar_backend() -> str:
    """rarfile 当前可用的外部后端; 空串表示只有纯 Python(够 store 条目)。"""
    try:
        return _rarfile.tool_setup() or ""
    except Exception:
        return ""


def _rar_listing(path: str) -> dict:
    """rar 清单: 读头不解数据。压缩条目需系统 unrar/unar, 缺失时标 needsTool。"""
    with _rarfile.RarFile(path, mode="r") as rf:
        infos = rf.infolist()
    total = sum(i.file_size for i in infos)
    entries = [
        {
            "name": i.filename,
            "size": i.file_size,
            "packed": i.compress_size,
            "dir": i.is_dir(),
            "at": "%04d-%02d-%02d %02d:%02d"
            % (
                i.date_time[0],
                i.date_time[1],
                i.date_time[2],
                i.date_time[3],
                i.date_time[4],
            ),
        }
        for i in infos[:_ARCHIVE_LIST_MAX]
    ]
    # compress_type 0x30 = store(不压缩); 其它都是压缩方法, 纯 Python 解不了
    compressed = any(i.compress_type != 0x30 for i in infos if not i.is_dir())
    return {
        "entries": entries,
        "total": total,
        "truncated": len(infos) > _ARCHIVE_LIST_MAX,
        "count": len(infos),
        "needsTool": bool(compressed and not _rar_backend()),
    }


def _tar_listing(path: str, fmt: str) -> dict:
    """tar(含 gz/bz2/xz)的条目清单: 流式读头, 读到上限即停。

    gz 的成员头分散在整个流里, 必须解压过去才能枚举 —— 所以读到条目上限
    就停下来并在清单上标"未列完", 不把一个大包整个解压一遍。
    """
    mode = {"tar": "r:", "tar.gz": "r:gz", "tar.bz2": "r:bz2", "tar.xz": "r:xz"}[fmt]
    entries, total, count, truncated = [], 0, 0, False
    with tarfile.open(path, mode) as tf:
        while True:
            try:
                ti = tf.next()
            except (tarfile.TarError, EOFError, OSError):
                truncated = True
                break
            if ti is None:
                break
            count += 1
            total += ti.size
            if len(entries) < _ARCHIVE_LIST_MAX:
                entries.append(
                    {
                        "name": ti.name,
                        "size": ti.size,
                        "packed": 0,
                        "dir": ti.isdir(),
                        "at": time.strftime("%Y-%m-%d %H:%M", time.gmtime(ti.mtime)),
                    }
                )
            if count >= _ARCHIVE_LIST_MAX:
                truncated = True
                break
            if fmt != "tar" and total > _ARCHIVE_TOTAL_MAX:
                # 声称的解压后总量已超限(清单会标 entriesLocked): gz/xz 的下一个成员头
                # 必须先把这个超大成员的压缩流全部解完才读得到 —— 612KB 的 .tar.gz
                # 可含 600MiB 零成员, 不在这里停下就是一次几百 MiB 的解压。未压缩 tar
                # 的 seek 不读数据, 不受影响。
                truncated = True
                break
    return {"entries": entries, "total": total, "truncated": truncated, "count": count}


def _archive_entry_text(path: str, fmt: str, entry: str) -> dict:
    """取压缩包里一个条目的开头内容(文本类), 供清单点击预览。

    清单里声称的大小不可信(zip 炸弹), 以实际读出的字节为准截断。
    """
    limit = _FS_TEXT_MAX
    hard = _ARCHIVE_ENTRY_MAX
    if "\x00" in (entry or ""):
        raise HTTPException(status_code=400, detail="条目名无效")
    if fmt == "7z":
        bin_ = _seven_zip_bin()
        # 7z 把条目名当通配符、把 @ 开头的参数当 listfile: 只接受包内真实存在的
        # 字面条目名(与 zip/rar 分支的 getinfo 同语义), 否则 '*' 能把整包内容吐出来
        if (
            entry.startswith("-")
            or any(ch in entry for ch in "*?\r\n")
            or entry.startswith("@")
        ):
            raise HTTPException(status_code=400, detail="条目名无效")
        if entry not in {e["name"] for e in _7z_listing(path)["entries"]}:
            raise HTTPException(status_code=404, detail="压缩包内没有这个条目")
        try:
            proc = subprocess.Popen(
                [bin_, "x", "-so", "-p", "--", path, entry],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env={**os.environ, "LC_ALL": "C"},
            )
        except OSError as err:
            raise HTTPException(status_code=500, detail="无法调用 7z") from err
        # stdout.read 没有超时: 7z 卡住(超大字典/交换抖动)时到点杀掉, 不留一个
        # 永远握着管道的子进程 —— 外层 _archive_call 只能放弃线程, 杀不了它
        timed_out = [False]

        def _kill_7z():
            timed_out[0] = True
            try:
                proc.kill()
            except OSError:
                pass

        watchdog = threading.Timer(_ARCHIVE_READ_TIMEOUT, _kill_7z)
        watchdog.daemon = True
        watchdog.start()
        try:
            data = proc.stdout.read(limit + 1)  # 读够即止, 之后关管道让 7z 退出
        finally:
            watchdog.cancel()
            try:
                proc.stdout.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if timed_out[0]:
            raise HTTPException(
                status_code=504, detail="压缩包读取超时，未在页面内展开"
            )
        # 条目存在性已在起进程前用清单确认过: 读到空内容就是空文件
    elif fmt == "rar":
        with _rarfile.RarFile(path, mode="r") as rf:
            try:
                info = rf.getinfo(entry)
            except KeyError as err:
                raise HTTPException(
                    status_code=404, detail="压缩包内没有这个条目"
                ) from err
            if info.is_dir():
                raise HTTPException(status_code=400, detail="这是一个目录")
            if info.file_size > hard:
                raise HTTPException(status_code=413, detail="条目过大，不在页面内展开")
            if info.compress_type != 0x30 and not _rar_backend():
                raise HTTPException(
                    status_code=501,
                    detail="RAR 压缩内容需要系统安装 unrar 或 unar 才能预览；清单可正常查看",
                )
            with rf.open(info) as fh:
                data = fh.read(limit + 1)
    elif fmt == "zip":
        with zipfile.ZipFile(path) as zf:
            try:
                info = zf.getinfo(entry)
            except KeyError as err:
                raise HTTPException(
                    status_code=404, detail="压缩包内没有这个条目"
                ) from err
            if info.is_dir():
                raise HTTPException(status_code=400, detail="这是一个目录")
            if info.file_size > hard:
                raise HTTPException(status_code=413, detail="条目过大，不在页面内展开")
            with zf.open(info) as fh:
                data = fh.read(limit + 1)
    else:
        mode = {"tar": "r:", "tar.gz": "r:gz", "tar.bz2": "r:bz2", "tar.xz": "r:xz"}[
            fmt
        ]
        # 流式扫描: 条目数与累计跳过字节双上限(与清单对齐), 不再把整个压缩包解压扫完
        # (156KB 的 .tar.xz 可含 1GiB 零成员)。同名条目取最后一个(与 getmember 一致):
        # 未压缩 tar 命中后继续扫(零成本), 压缩 tar 已读到内容即停, 不为可能的重名解压。
        data = None
        with tarfile.open(path, mode) as tf:
            count = 0
            scanned = 0
            while count < _ARCHIVE_LIST_MAX:
                try:
                    ti = tf.next()
                except (tarfile.TarError, EOFError, OSError):
                    break
                if ti is None:
                    break
                count += 1
                if ti.name == entry:
                    if not ti.isfile():
                        raise HTTPException(status_code=400, detail="这不是文件")
                    if ti.size > hard:
                        raise HTTPException(
                            status_code=413, detail="条目过大，不在页面内展开"
                        )
                    fh = tf.extractfile(ti)
                    if fh is None:
                        raise HTTPException(status_code=400, detail="条目不可读")
                    with fh:
                        data = fh.read(limit + 1)
                    if fmt == "tar":
                        continue
                scanned += max(0, ti.size)
                if fmt != "tar" and scanned > _ARCHIVE_TOTAL_MAX:
                    # 下一次 tf.next() 必须先把刚才那个超大成员的压缩流全部解完才够得到下一个头
                    if data is not None:
                        break  # 命中条目已读到: 不再为"可能存在的重名"解压整包
                    raise HTTPException(
                        status_code=413, detail="压缩包过大，不在页面内展开"
                    )
            if data is None:
                raise HTTPException(status_code=404, detail="压缩包内没有这个条目")
    return {"data": data, "truncated": len(data) > limit}


def _archive_listing(path: str, fmt: str) -> dict:
    """按格式分派清单读取。"""
    if fmt == "zip":
        return _zip_listing(path)
    if fmt == "7z":
        return _7z_listing(path)
    if fmt == "rar":
        return _rar_listing(path)
    return _tar_listing(path, fmt)


def _fs_file_kind(rel: str) -> tuple:
    """Map a path to (kind, lang/mime): markdown | json | jsonl | code | image | pdf | text | binary."""
    name = os.path.basename(rel).lower()
    ext = rel.rsplit(".", 1)[-1].lower() if "." in os.path.basename(rel) else ""
    if name in ("dockerfile", "makefile"):
        return ("code", name)
    if ext in _MD_EXTS:
        return ("markdown", "")
    if ext in _JSONL_EXTS:
        return ("jsonl", "jsonl")
    if ext in _JSON_EXTS:
        return ("json", "json")
    if ext in _IMG_EXTS:
        return ("image", _IMG_MIME.get(ext, "application/octet-stream"))
    if ext == "pdf":
        return ("pdf", "")
    if ext in _TABLE_EXTS:
        return ("table", ext)
    if ext in _SEQ_EXTS:
        return ("sequence", ext)
    if ext in _CODE_EXTS:
        return ("code", ext)
    if ext in _PLAIN_EXTS:
        return ("text", "txt")
    if _archive_format(name):
        return ("archive", _archive_format(name))
    if _stream_compressor(name):
        return ("compressed", name.rsplit(".", 1)[-1].lower())
    return ("text", "")


def _fs_resolve(project_dir: str, rel: str):
    """Resolve `rel` inside the project dir, refusing escapes (returns abs path)."""
    root = os.path.realpath(project_dir)
    if "\x00" in rel:
        # realpath 对 NUL 抛 ValueError(未捕获即 500): 与越界同样按拒绝处理
        return None, root
    target = os.path.realpath(os.path.join(root, rel)) if rel else root
    if target != root and not target.startswith(root + os.sep):
        return None, root
    return target, root


_FS_UPLOAD_MAX = 32 * 1024 * 1024
# /fs/upload 请求体字节上限: 32 MB 文件的 base64 约 44.7 MB, 留 JSON 包装余量
_FS_UPLOAD_BODY_MAX = 47 * 1024 * 1024
_FS_DIRS_MAX = 500
_FS_DIRS_SCAN_CAP = 5000
_FS_EXEC_TIMEOUT = 180.0
_FS_CWD_SENTINEL = "SIGMAFLOW_CWD"
_FS_EXEC_RE = None
_PTY_BUFFER_MAX = 200 * 1024
_PTY_SESSIONS_MAX = 8


def _pty_argv(cwd: str, user: str = "") -> list:
    """终端(以及 bash 工具)要跑的 argv: 沙箱里是 `sudo -n sf-sandbox … -- bash -l -i`。

    沙箱未启用时就是 ``["/bin/bash", "--login", "-i"]``。交互式 shell 需要 pty,
    所以这里不能用 PIPE 那种一次性执行; 启动器只是把 pty 里的 bash 换个地方起。
    """
    shell = "/bin/bash --login -i"
    try:
        from .science_sandbox import sandbox_argv, sandbox_user

        who = user if isinstance(user, str) else sandbox_user()
        return sandbox_argv(shell, workdir=cwd, user=who or None)
    except Exception:  # noqa: BLE001 —— 沙箱模块异常不该让终端打不开
        return ["/bin/bash", "--login", "-i"]


# /wv/file 整文件读入内存的上限; 超出只提示不内联(图片 8MB / PDF 24MB 同一思路)
_WV_FILE_MAX = 512 * 1024 * 1024
# /wv/file 的本地页面在顶层导航("新窗口"/直接打开链接)时的沙箱: 与 views.js
# 里页内 iframe 的 sandbox 属性同一组能力(另加下载与对话框), 让直接打开的
# 页面也只能在不透明源里跑脚本 —— 本站 cookie、localStorage 与 /api 一律不可见。
# /wv/file 直出的是用户/项目里的 HTML: 以本站源响应, 所以响应头必须自带沙箱。
# 能力集与前端 iframe 的 sandbox 一致 —— 特别是不含 allow-popups-to-escape-sandbox:
# 带上它, 页内弹出的新窗口就脱离沙箱、以本站源运行, 等于把前端(views.js)已去掉的
# 那个逃逸口子从响应头上加回来。弹出的窗口继承本沙箱(不透明源), 拿不到会话。
_WV_FILE_SANDBOX_CSP = (
    "sandbox allow-scripts allow-forms allow-popups allow-downloads allow-modals"
)


def _fs_read_capped(path: str, limit: int) -> bytes:
    """Read a whole file, refusing ones larger than `limit` (HTTP 413)."""
    with open(path, "rb") as fh:
        data = fh.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(status_code=413, detail="文件过大，不支持内联预览")
    return data


def _require_feature(name: str, detail: str) -> None:
    """部署配置 features.<name>=false 时在服务端拒绝(403)。

    开关此前只被前端用来隐藏入口; 服务端不认的话, 关掉终端的对外部署里
    /fs/exec 仍是一条完整的 shell 通道。进程内 dict 查表, 无 IO。
    """
    try:
        from .science_deployment import current as _deploy

        allowed = _deploy().feature(name, True)
    except Exception:  # noqa: BLE001 — 配置读不到时按未配置(放行)处理
        allowed = True
    if not allowed:
        raise HTTPException(status_code=403, detail=detail)


def _fs_scan_dirs(
    base: str,
    max_dirs: int = _FS_DIRS_MAX,
    scan_cap: int = _FS_DIRS_SCAN_CAP,
    include_hidden: bool = False,
    readable_by=None,
):
    """列举目录下的子文件夹(有扫描上限与返回上限, 供 /fs/dirs 与 /fs/mkdir 放线程池调用)。

    ``readable_by`` 给一个 uid 时, 只返回该账号**进得去**的目录(按目标的
    user/group/other 权限位判断, 不切换身份)。多用户部署里目录选择器只该列出
    用户真能用的目录 —— 否则 /home 一列就是整台机器所有人名的清单
    (渗透测试 C5: 实测能枚举出 26 个系统账号)。
    """
    dirs, error = [], ""
    gids = _groups_of(readable_by) if readable_by is not None else None
    try:
        with os.scandir(base) as it:
            scanned = 0
            for entry in it:
                scanned += 1
                if scanned > scan_cap:
                    break
                if entry.name.startswith(".") and not include_hidden:
                    continue
                try:
                    if not entry.is_dir():
                        continue
                    if gids is not None and not _dir_searchable(
                        entry.stat(), readable_by, gids
                    ):
                        continue
                    dirs.append({"name": entry.name, "path": entry.path})
                except OSError:
                    continue
    except OSError:
        error = "目录不存在或不可访问"
    dirs.sort(key=lambda d: d["name"].lower())
    return dirs[:max_dirs], error


# uid -> 该账号的全部组(主组 + 附加组)。按 uid 缓存: 组变动要重启才生效,
# 而这条查询在每次目录列举里都会用到。
_groups_cache: dict = {}


def _groups_of(uid) -> set:
    """某账号的全部 gid(主组 + 附加组); 查不到时按"只有主组"处理。"""
    try:
        key = int(uid)
    except (TypeError, ValueError):
        return set()
    cached = _groups_cache.get(key)
    if cached is not None:
        return cached
    gids = set()
    try:
        import pwd

        pw = pwd.getpwuid(key)
        gids.add(int(pw.pw_gid))
        import grp

        gids.update(
            int(g.gr_gid)
            for g in grp.getgrall()
            if pw.pw_name in g.gr_mem or int(g.gr_gid) == int(pw.pw_gid)
        )
    except Exception:  # noqa: BLE001 —— 查不到就按最保守的身份判断
        gids = {key}
    _groups_cache[key] = gids
    return gids


def _dir_searchable(st, uid, gids) -> bool:
    """目标目录的权限位是否允许 uid 进入(只看 x 位, 不切换身份)。"""
    mode = int(st.st_mode)
    if int(st.st_uid) == int(uid):
        return bool(mode & 0o100)
    if int(st.st_gid) in gids:
        return bool(mode & 0o010)
    return bool(mode & 0o001)


class _PtySession:
    """One bash running on a PTY, with a bounded replay buffer and fan-out.

    master fd 只由 _pump 线程关闭(它退出时在 finally 里关)。此前唯一会关它的是
    kill(): 用户在终端里敲 exit 后 bash 自己退出, 下次 pty.open 用新会话直接覆盖
    旧槽位、旧会话再没人 kill, master fd 就永久泄漏(每次 exit+重开漏一个)。
    kill() 也不再跨线程 close —— 关掉的 fd 号被别的线程复用后, 还在 select/read
    里的泵线程会读到无关文件/管道的字节并推进其偏移; 现在它只发信号, 由泵线程
    在 ≤0.5s 内退出并关闭。写侧(write/resize)与关闭共用 _fd_lock, 不会写到已关闭
    或已被复用的 fd 上。
    """

    def __init__(
        self,
        key: str,
        cwd: str,
        cols: int = 90,
        rows: int = 28,
        user: str = "",
    ):
        self.key = key
        self.cwd = cwd
        self.user = user
        self.created = time.time()
        self.lock = threading.Lock()
        self._fd_lock = threading.Lock()
        self.buffer = bytearray()
        self.seq = 0
        self.subs: list = []
        self.alive = True
        self.cols, self.rows = cols, rows
        self.master, slave = _pty_mod.openpty()
        try:
            self._spawn(slave, rows, cols, cwd)
        except BaseException:
            # 起不来(目录已删/EMFILE...): 两端 fd 都要收回, 否则每次失败漏 2 个
            for fd in (slave, self.master):
                try:
                    os.close(fd)
                except OSError:
                    pass
            raise
        os.close(slave)
        self.thread = threading.Thread(target=self._pump, daemon=True)
        self.thread.start()

    def _spawn(self, slave, rows: int, cols: int, cwd: str) -> None:
        try:
            fcntl.ioctl(slave, 0x5414, struct.pack("HHHH", rows, cols, 0, 0))
        except Exception:
            pass  # struct.error/OSError 都视为回退默认窗口尺寸
        env = dict(os.environ)
        env.update(
            {
                "TERM": "xterm-256color",
                "COLORTERM": "truecolor",
                "PS1": r"\u@\h \w $ ",
                "PAGER": "cat",
            }
        )
        self.proc = subprocess.Popen(
            _pty_argv(cwd, self.user),
            stdin=slave,
            stdout=slave,
            stderr=slave,
            cwd=cwd,
            env=env,
            start_new_session=True,
            close_fds=True,
        )

    def _dispatch(self, kind: str, payload: bytes | None = None):
        """Deliver a frame to every attached websocket queue (thread safe)."""
        with self.lock:
            subs = [(sub["queue"], sub["loop"], sub["seq"]) for sub in self.subs]
        for queue, loop, sub_seq in subs:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, (kind, payload))
            except RuntimeError:
                pass

    def _pump(self):
        master = self.master  # 只有本线程关闭它; 其它线程只经 _fd_lock 读 self.master
        try:
            while True:
                if not self.alive:
                    break
                try:
                    ready, _, _ = select.select([master], [], [], 0.5)
                except (OSError, ValueError):
                    break
                if not ready:
                    if self.proc.poll() is not None:
                        break
                    continue
                try:
                    data = os.read(master, 65536)
                except OSError:
                    break
                if not data:
                    break
                with self.lock:
                    self.buffer.extend(data)
                    overflow = len(self.buffer) - _PTY_BUFFER_MAX
                    if overflow > 0:
                        del self.buffer[:overflow]
                    self.seq += 1
                    current = self.seq
                    for sub in self.subs:
                        if current > sub["seq"]:
                            sub["seq"] = current
                            try:
                                sub["loop"].call_soon_threadsafe(
                                    sub["queue"].put_nowait, ("out", data)
                                )
                            except RuntimeError:
                                pass
            self.proc.wait(timeout=2)
        except Exception:
            pass
        finally:
            self.alive = False
            self._dispatch("closed")
            with self.lock:
                subs = self.subs
                self.subs = []
            for sub in subs:
                try:
                    sub["loop"].call_soon_threadsafe(
                        sub["queue"].put_nowait, ("closed", None)
                    )
                except RuntimeError:
                    pass
            with self._fd_lock:
                self.master = None
                try:
                    os.close(master)
                except OSError:
                    pass

    def subscribe(self, loop, queue):
        """Register a websocket; returns (snapshot bytes, seq start)."""
        with self.lock:
            sub = {"loop": loop, "queue": queue, "seq": self.seq}
            self.subs.append(sub)
            return bytes(self.buffer), self.seq

    def unsubscribe(self, queue):
        with self.lock:
            self.subs = [s for s in self.subs if s["queue"] is not queue]

    @contextmanager
    def _master_fd(self):
        """Hold the fd lock while using master; yields None once the pump closed it."""
        with self._fd_lock:
            yield self.master

    def write(self, data: bytes):
        with self._master_fd() as fd:
            if fd is None:
                return
            try:
                os.write(fd, data)
            except OSError:
                pass

    def resize(self, cols: int, rows: int):
        if cols < 2 or rows < 1 or cols > 500 or rows > 300:
            return
        self.cols, self.rows = cols, rows
        with self._master_fd() as fd:
            if fd is None:
                return
            try:
                fcntl.ioctl(fd, 0x5414, struct.pack("HHHH", rows, cols, 0, 0))
                os.killpg(self.proc.pid, signal.SIGWINCH)
            except OSError:
                pass

    def kill(self):
        self.alive = False
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except OSError:
            pass
        # 不在这里 close(master): 见类说明, 由泵线程退出时关闭


def _pty_key_of(project_id: str, user: str = "") -> str:
    """PTY 会话的登记键: ``pty:<user>:<project_id>``。

    键必须带用户。项目 id 在不同用户之间会重合(每个新账号都有同一批内置
    演示项目; 新建项目时 id 也可由客户端指定), 而会话表是服务级的 ——
    只按 project_id 建键时, 用户 B 凭同一个 id 就能往用户 A 正开着的终端里
    写命令/改尺寸/杀掉它(实测可复现, 终端以服务账号运行, 等于跨用户执行)。
    单用户模式没有租户边界, ``user`` 为空, 行为与从前一致。
    """
    return f"pty:{str(user or '')}:{(project_id or '').strip()[:64]}"


def _fs_exec_payload(project, cmd: str, cwd: str, user: str = "") -> dict:
    """Run one shell command under the project dir; bash session cwd is kept by
    the client passing the previously reported directory back each time.

    命令在沙箱里执行(见 science_sandbox): 只有项目目录可写, 服务数据根与他人
    目录不可见, 内网不可达。沙箱未启用时退化成原来的直接 bash。
    """
    _require_feature("terminal", "当前部署未开放终端")
    base = str((project or {}).get("dir") or "").strip()
    if not base or not os.path.isdir(base):
        raise HTTPException(
            status_code=404, detail="项目目录不存在，请编辑项目并填写本地路径"
        )
    start, root = _fs_resolve(base, cwd or "")
    if start is None or not os.path.isdir(start):
        raise HTTPException(status_code=400, detail="工作目录不可用，已重置到项目根")
    sentinel = f"{_FS_CWD_SENTINEL}_{secrets.token_hex(8)}"
    script = (
        cmd
        + "\n__sf_code=$?\n"
        + 'printf "\001'
        + sentinel
        + ':%s\001\n" "$PWD"\n'
        + "exit $__sf_code"
    )

    def _text(value) -> str:
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode("utf-8", "replace")
        return value

    try:
        from .science_sandbox import sandbox_argv, sandbox_user as _sb_user

        argv = sandbox_argv(script, workdir=start, user=user or _sb_user() or None)
        proc = subprocess.run(
            argv,
            cwd=start,
            capture_output=True,
            text=True,
            timeout=_FS_EXEC_TIMEOUT,
        )
        out, err, code = _text(proc.stdout), _text(proc.stderr), proc.returncode
    except subprocess.TimeoutExpired as exc:
        out, err, code = (
            _text(exc.stdout),
            _text(exc.stderr) + "\n[命令执行超时，已终止]",
            124,
        )
    newcwd = start
    marker = f"\x01{sentinel}:"
    sbegin = out.rfind(marker)
    if sbegin >= 0:
        send = out.find("\x01", sbegin + len(marker))
        if send > sbegin:
            candidate = out[sbegin + len(marker) : send]
            resolved = None
            if candidate:
                resolved, _ = _fs_resolve(
                    base,
                    os.path.relpath(candidate, root)
                    if os.path.isabs(candidate)
                    else candidate,
                )
            if resolved and os.path.isdir(resolved):
                newcwd = resolved
            out = out[:sbegin] + out[send + 1 :]
    return {
        "stdout": out,
        "stderr": err,
        "code": code,
        "cwd": os.path.relpath(newcwd, root).replace(os.sep, "/")
        if newcwd != root
        else "",
        "root": root.replace(os.sep, "/"),
    }


def scoped_project(project: dict, user: str) -> dict:
    """对外部署(files.publicHome)下把项目目录夹在该用户的个人目录内。

    目录由服务端按项目名生成, 但历史数据与配置改动可能留下越界路径 ——
    文件树/终端/上传/右键操作都从这唯一入口取项目, 一处收敛即可。
    未配置个人目录时原样返回, 行为不变。
    """
    if not isinstance(project, dict):
        return project
    try:
        from .science_deployment import current as _deploy
        from .science_deployment import resolve_user_dir as _resolve_user_dir
    except Exception:
        return project
    home_root = _deploy().public_home
    if not home_root:
        # 没有个人目录体系时, 项目目录可以由客户端指定 —— 但**不能是服务数据根**:
        # 指向那里的项目会让"项目内相对路径"通路绕过绝对路径的护栏, 直接读到
        # session_secret(会话签名密钥)与 users.json(渗透测试复测时实测可复现)。
        # 文件树/预览/exec 都从这里取项目, 一处收敛即可。
        dirpath = str(project.get("dir") or "")
        real = os.path.realpath(dirpath) if (dirpath and "\x00" not in dirpath) else ""
        from .science_common import _multi_user

        if _multi_user() and real and _is_science_data_path(real):
            cloned = dict(project)
            cloned["dir"] = ""
            cloned["dirBlocked"] = True
            return cloned
        return project
    user_root = os.path.realpath(_resolve_user_dir(home_root, user))
    dirpath = str(project.get("dir") or "")
    real = os.path.realpath(dirpath) if (dirpath and "\x00" not in dirpath) else ""
    in_scope = real == user_root or real.startswith(user_root + os.sep)
    if in_scope and (real == user_root or os.path.isdir(real)):
        return project
    # 越界或缺失: 落到个人目录本身(不静默新建目录, 避免用猜的名字落盘)
    cloned = dict(project)
    cloned["dir"] = user_root
    return cloned


def user_relative_roots(user: str) -> list:
    """项目缺省时会话的工作目录(对外部署 = 用户个人目录), 供相对路径回退。

    未配置 files.publicHome 时返回空: 单机部署的项目目录就是会话工作目录,
    不需要也不应该把别的目录拉进相对路径解析。
    """
    try:
        from .science_deployment import current as _deploy
        from .science_deployment import resolve_user_dir as _resolve_user_dir
    except Exception:
        return []
    home_root = _deploy().public_home
    if not home_root:
        return []
    return [os.path.realpath(_resolve_user_dir(home_root, user))]


def _check_science_data_root(target: str, user: str) -> bool:
    """把落在服务数据根里的路径挡掉(仅多用户模式), 放行例外只有自己的上传暂存目录。

    为什么需要它: ``/fs/file`` 有两条路 —— 绝对路径(走 _fs_resolve_abs, 早就有这道
    护栏)与**项目相对路径**。项目目录是用户能自己指定的, 于是建一个 dir 指向数据根
    的项目, 再走相对路径就能读到 session_secret 与 users.json(实测可复现)。
    相对路径那条路此前只做"别越出项目目录", 而项目目录本身在数据根里。这里把两条
    路统一到同一道判据上。
    """
    from .science_common import _multi_user, _science_data_root

    if not _multi_user():
        return False
    root = os.path.realpath(_science_data_root())
    if not (target == root or target.startswith(root + os.sep)):
        return False
    try:
        allowed = os.path.realpath(_fs_upload_staging_dir(user, create=False))
    except HTTPException:
        allowed = ""
    legacy = _legacy_upload_staging_dir()
    if (allowed and target.startswith(allowed + os.sep)) or (
        legacy and target.startswith(legacy + os.sep)
    ):
        return True  # 自己的上传暂存目录/旧共享 uploads: 放行
    raise HTTPException(status_code=403, detail="受保护的系统路径")


def _is_science_data_path(target: str) -> bool:
    """True 当真实路径落在服务数据根(SIGMAFLOW_SCIENCE_DIR / ~/.sigmaflow/science)内。"""
    from .science_common import _science_data_root

    data_root = os.path.realpath(_science_data_root())
    return target == data_root or target.startswith(data_root + os.sep)


def _fs_upload_staging_dir(user: str = "", *, create: bool = True) -> str:
    """Staging dir for uploads sent without a project association.

    单用户模式下落在 <science_dir>/uploads(与历史路径一致);
    多用户模式下按用户隔离在 <science_dir>/users/<user>/uploads,
    避免不同租户共享同一目录造成同名冲突、文件名探测与跨用户直读。
    """
    from .science_auth import _user_data_dir
    from .science_common import _current_user, _multi_user, _science_data_root

    if _multi_user():
        owner = user or _current_user()
        candidate = os.path.join(_user_data_dir(owner), "uploads")
        base = os.path.realpath(candidate)
    else:
        base = os.path.realpath(os.path.join(_science_data_root(), "uploads"))
    data_root = os.path.realpath(_science_data_root())
    if not (base == data_root or base.startswith(data_root + os.sep)):
        raise HTTPException(status_code=400, detail="目标路径无效")
    if create:
        os.makedirs(base, exist_ok=True)
    return base


def _legacy_upload_staging_dir() -> str:
    """改造前多用户共享的无项目上传目录 <data_root>/uploads(只读旧数据用)。"""
    from .science_common import _science_data_root

    return os.path.realpath(os.path.join(_science_data_root(), "uploads"))


def _public_home_real() -> str:
    """部署配置 files.publicHome 的真实路径; 未配置/读不到时为空串。"""
    try:
        from .science_deployment import current as _deploy

        home_root = _deploy().public_home
    except Exception:
        return ""
    return os.path.realpath(home_root) if home_root else ""


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root + os.sep)


def _fs_abs_target(rel: str) -> str:
    """realpath + 既有系统路径黑名单(NUL 与受保护路径均 403)。"""
    if "\x00" in rel:
        raise HTTPException(status_code=403, detail="越界路径")
    target = os.path.realpath(rel)
    if is_protected_path(target):
        raise HTTPException(status_code=403, detail="受保护的系统路径")
    return target


def _fs_resolve_abs(rel: str, user: str = "") -> str:
    """绝对路径预览的统一护栏(/fs/file 与 /wv/file/~abs~ 共用, 仅多用户模式加严)。

    既有黑名单(utils.is_protected_path)照旧; 多用户模式下再补两条租户边界:
    1) 服务数据根(session_secret / users.json / wechat.json / 他人 models.json
       与 projects.json 等)一律拒绝, 仅放行当前用户自己的无项目上传暂存目录;
    2) 配置了 files.publicHome 时, 落在 publicHome 内的路径只放行当前用户自己的
       个人目录, 拒绝跨用户读他人目录。
    单用户模式没有租户边界, 行为不变(个人目录/项目目录本来就可能在数据根内)。
    """
    target = _fs_abs_target(rel)
    from .science_common import _current_user, _multi_user
    from .science_deployment import resolve_user_dir as _resolve_user_dir

    if not _multi_user():
        return target
    owner = user or _current_user()
    home_root = _public_home_real()
    if home_root and _under(target, home_root):
        # 对外部署的个人目录体系: 只放行当前用户自己的目录
        user_root = os.path.realpath(_resolve_user_dir(home_root, owner, create=False))
        if not _under(target, user_root):
            raise HTTPException(status_code=403, detail="越界路径")
        return target
    # 服务数据根里的凭据与配置对预览通道不可见; 只放行自己的上传暂存目录,
    # 以及改造前共享的 <data_root>/uploads(历史会话里的附件引用仍可预览, 只读旧数据)
    staging_ok = _check_science_data_root(target, owner)
    if not staging_ok and _is_home_secret(target):
        # 家目录里的点文件/点目录(.bash_history、.tailscale、.config/... 里的凭据):
        # 黑名单只列了 .ssh/.aws 等几个, 但渗透测试正是从 .bash_history 里拿到了
        # 明文 Tailscale 认证密钥。规则改为按形态判: 家目录下的隐藏项一律不走预览。
        # 例外: 上面已判为"自己的上传暂存目录"的路径 —— 数据根本身通常就在
        # ~/.sigmaflow 下, 否则刚上传的附件自己都预览不了(实测会 403)。
        raise HTTPException(status_code=403, detail="受保护的系统路径")
    return target


def _is_home_secret(target: str) -> bool:
    """True 当路径落在某个家目录的隐藏项/隐藏子目录里(含 .bash_history 这类凭据点).

    ``/home/<user>/`` 之后只要有任意一段以点开头就算: 既覆盖 ``~/.bash_history``
    这类文件, 也覆盖 ``~/.config/...`` 这类藏着令牌的目录。测试环境的家目录常在
    ``/tmp/pytest-*/.../home/<user>/``, 所以按路径里出现的 ``home``/``Users`` 段判,
    而不是假定它就在根下。
    """
    parts = [p for p in str(target or "").split(os.sep) if p not in ("", ".")]
    for i, part in enumerate(parts):
        if part in ("home", "Users"):
            rest = parts[i + 1 :]
            if not rest:
                return False
            # rest[0] 通常是用户名; 家目录本身也可能直接跟着点文件
            # (测试环境常见 .../home/.bash_history 这种形态)
            at_home = rest if rest[0].startswith(".") else rest[1:]
            return bool(at_home) and at_home[0].startswith(".")
    # /root/... 整个目录都是服务账号的凭据区
    return bool(parts) and parts[0] == "root"


_FS_UPLOAD_B64_MAX = ((_FS_UPLOAD_MAX + 2) // 3) * 4 + 1024


def _fs_upload_payload(project, name: str, data_base64: str, user: str = "") -> dict:
    """Upload one file into the project directory (no overwrite).

    Without a project the file lands in the per-user staging dir and the
    response carries its absolute path (readable via /fs/file absolute-path
    support, so @references and previews keep working before a project is
    ever associated).
    """
    _require_feature("fileUpload", "当前部署未开放文件上传")
    # 读入口(tree/file)早已拒绝"项目目录指向服务数据根", 但**写入口原先漏了** ——
    # 于是同一条越权链换个方向即可: 建一个 dir 指向数据根的项目, 再往里面上传
    # 文件覆盖 users.json / session_secret。守卫必须读写一致。
    _reject_blocked_dir(project)
    staging = project is None
    base = (
        _fs_upload_staging_dir(user)
        if staging
        else str((project or {}).get("dir") or "").strip()
    )
    if not staging and (not base or not os.path.isdir(base)):
        raise HTTPException(
            status_code=404, detail="项目目录不存在，请编辑项目并填写本地路径"
        )
    clean = os.path.basename(str(name or "").replace("\\", "/").replace("\x00", ""))[
        :200
    ]
    # .git 文件(gitdir: 指向别的仓库)会让随后的 git add/status 落到无关仓库的
    # 索引上; 与 /fs/op 的受保护目录名同一份黑名单(这些名字在文件树里也本就不可见)
    if (
        not clean
        or clean in (".", "..")
        or clean in _FS_HIDDEN_NAMES
        or len(clean.encode("utf-8")) > 255
    ):
        raise HTTPException(status_code=400, detail="文件名无效")
    # 剥去 data:<mime>;base64, 前缀时只扫前 128 字符, 避免对几十 MB 串做 split 整串拷贝
    comma = data_base64.find(",", 0, 128)
    b64_part = data_base64[comma + 1 :] if comma >= 0 else data_base64
    if len(b64_part) > _FS_UPLOAD_B64_MAX:
        raise HTTPException(status_code=400, detail="文件超过 32 MB 限制")
    try:
        raw = base64.b64decode(b64_part, validate=False)
    except Exception:
        raw = b""
    if not raw:
        raise HTTPException(status_code=400, detail="文件内容为空")
    if len(raw) > _FS_UPLOAD_MAX:
        raise HTTPException(status_code=400, detail="文件超过 32 MB 限制")
    target, root = _fs_resolve(base, clean)
    if target is None or os.path.isdir(target):
        raise HTTPException(status_code=400, detail="目标路径无效")
    # 原子排他创建("xb"): 消除 exists + open("wb") 之间的并发覆盖窗口
    try:
        with open(target, "xb") as fh:
            fh.write(raw)
    except FileExistsError:
        raise HTTPException(status_code=400, detail="同名文件已存在，请改名后再上传")
    except OSError as err:
        # 磁盘满/权限不足等: 若已创建半截文件就清掉, 报 400 而非 500
        try:
            os.unlink(target)
        except OSError:
            pass
        raise HTTPException(status_code=400, detail=f"写入失败：{err.strerror or err}")
    try:
        # --literal-pathspecs: 文件名里的 * ? [ 在 git 里是 pathspec 通配, 名为 "*.py"
        # 的上传会把所在仓库里所有 .py 一并暂存(项目目录可能落在一个更大的仓库内)
        subprocess.run(
            ["git", "--literal-pathspecs", "-C", root, "add", "-A", "--", clean],
            capture_output=True,
            timeout=10,
        )
    except Exception:
        pass
    out_path = target.replace(os.sep, "/") if staging else clean.replace(os.sep, "/")
    return {"name": clean, "size": len(raw), "path": out_path}


def _git_status_map(root: str) -> Dict[str, str]:
    """Repo-relative path -> one-letter git status (M/A/D/R/U for untracked).

    Cached briefly per project so expanding a few directories does not re-run
    `git status` each time.
    """
    cached = _GIT_STATUS_CACHE.get(root)
    now = time.time()
    if cached and now - cached[0] < _GIT_STATUS_TTL:
        return cached[1]
    result: Dict[str, str] = {}
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                root,
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
            ],
            capture_output=True,
            text=True,
            timeout=8,
        )
        if proc.returncode == 0:
            items = proc.stdout.split("\0")
            i = 0
            while i < len(items):
                item = items[i]
                i += 1
                if len(item) < 4:
                    continue
                xy = item[:2]
                path = item[3:]
                if xy == "??":
                    status = "U"
                else:
                    status = xy[1].strip() or xy[0].strip() or "M"
                if status == "R" and i < len(items) - 1:
                    i += 1  # rename records carry the old path in the next field
                if path:
                    result[path] = status
    except Exception:
        return {}
    _GIT_STATUS_CACHE[root] = (now, result)
    return result


def _reject_blocked_dir(project) -> None:
    """项目目录被判定不可用(落在服务数据根里)时明确拒绝, 不要退回含糊的 404。"""
    if isinstance(project, dict) and project.get("dirBlocked"):
        raise HTTPException(
            status_code=403,
            detail="该目录属于服务数据，不能作为项目目录",
        )


def _fs_tree_payload(project, rel: str) -> dict:
    """Directory listing + git status for the project file browser."""
    _reject_blocked_dir(project)
    base = str((project or {}).get("dir") or "").strip()
    if not base or not os.path.isdir(base):
        raise HTTPException(
            status_code=404, detail="项目目录不存在，请编辑项目并填写本地路径"
        )
    target, root = _fs_resolve(base, rel)
    if target is None or not os.path.isdir(target):
        raise HTTPException(status_code=404, detail="目录不存在")
    entries = []
    try:
        names = os.listdir(target)
    except PermissionError:
        names = []
    for name in sorted(names, key=str.lower):
        if name in _FS_HIDDEN_NAMES or name.startswith("."):
            continue
        full = os.path.join(target, name)
        is_dir = os.path.isdir(full)
        if not is_dir and not os.path.isfile(full):
            continue  # sockets / broken symlinks 等
        entries.append(
            {
                "name": name,
                "type": "dir" if is_dir else "file",
                "path": os.path.relpath(full, root).replace(os.sep, "/"),
            }
        )
        if len(entries) >= 500:
            break
    return {
        "root": root.replace(os.sep, "/"),
        "path": rel,
        "entries": entries,
        "git": _git_status_map(root),
    }


def _fs_file_payload(
    project, rel: str, fallback_dirs=(), entry: str = "", user: str = ""
) -> dict:
    """Read one file for the read-only preview modal.

    分类预览: markdown/json/代码返回文本给前端渲染; 图片与 PDF 返回 base64
    直显(浏览器内建 PDF 查看器); 其余按 NUL 探测的原始二进制降级为提示。

    ``fallback_dirs`` 是项目缺省时的相对路径解析根: 会话没有 projectId 时
    工作目录回落到用户个人目录, present 卡片里存的正是相对该目录的路径,
    只按 projectId 解析会让这类卡片全部报"不在项目目录内"。越界判定不变,
    只是在多个根里找一个真实存在的文件。
    """
    _reject_blocked_dir(project)
    base = str((project or {}).get("dir") or "").strip()
    if os.path.isabs(rel):
        # 绝对路径(present 卡片支持项目外文件如 /tmp 产物): 与 /wv/file/~abs~
        # 走同一护栏(系统敏感目录 + 服务数据根 + 他人 publicHome 一律拒绝)
        target = _fs_resolve_abs(rel, user)
    else:
        roots = [base] if base and os.path.isdir(base) else []
        roots += [d for d in fallback_dirs if d and os.path.isdir(d)]
        if not roots:
            raise HTTPException(status_code=404, detail="项目目录不存在")
        target = None
        for cand_root in roots:
            cand, _ = _fs_resolve(cand_root, rel)
            if cand is not None and os.path.isfile(cand):
                target = cand
                break
        if target is None:
            # 一个都没命中: 先判越界(403)再报不存在(404), 与单根时的语义一致
            if _fs_resolve(roots[0], rel)[0] is None:
                raise HTTPException(status_code=403, detail="越界路径")
            raise HTTPException(status_code=404, detail="文件不存在")
        # 相对路径同样要过数据根护栏: 项目目录本身可能是数据根(用户可自建项目)
        _check_science_data_root(target, user)
    if not os.path.isfile(target):
        raise HTTPException(status_code=404, detail="文件不存在")
    size = os.path.getsize(target)
    kind, lang = _fs_file_kind(rel)
    payload = {"path": rel, "size": size, "kind": kind, "lang": lang}
    if kind == "archive":
        # 压缩包: 列清单; entry 参数取其中一个文本类条目的开头
        try:
            if entry:
                got = _archive_call(_archive_entry_text, target, lang, entry)
                raw = got["data"][:_FS_TEXT_MAX]
                if b"\x00" in raw[:8192]:
                    payload.update({"binary": True, "content": "", "entry": entry})
                    return payload
                inner_kind, inner_lang = _fs_file_kind(_inner_name(entry))
                payload.update(
                    {
                        "binary": False,
                        "content": raw.decode("utf-8", "replace"),
                        "truncated": got["truncated"],
                        "entry": entry,
                        "entryKind": inner_kind
                        if inner_kind
                        in (
                            "table",
                            "text",
                            "code",
                            "json",
                            "jsonl",
                            "markdown",
                            "sequence",
                        )
                        else "text",
                        "entryLang": inner_lang,
                    }
                )
                if inner_kind == "sequence":
                    _text = raw.decode("utf-8", "replace")
                    payload["entryMolecule"] = _seq_molecule(_text, inner_lang)
                    payload["entryStats"] = _seq_stats(
                        _text, payload["entryMolecule"], inner_lang
                    )
                return payload
            listing = _archive_call(_archive_listing, target, lang)
        except HTTPException:
            raise
        except Exception as err:  # 损坏/加密/不支持的压缩格式: 给原因而不是 500
            payload.update(
                {
                    "binary": True,
                    "content": "",
                    "note": "压缩包无法读取: %s" % (type(err).__name__),
                }
            )
            return payload
        payload.update(
            {
                "binary": False,
                "content": "",
                "entries": listing["entries"],
                "totalSize": listing["total"],
                "count": listing["count"],
                "truncated": listing["truncated"],
                # 声称的解压后总量过大: 清单照列, 但不再提供条目内容
                "entriesLocked": listing["total"] > _ARCHIVE_TOTAL_MAX,
            }
        )
        if listing.get("needsTool"):
            payload["note"] = (
                "RAR 压缩包：清单可查看，条目内容需要系统安装 unrar 或 unar"
            )
        return payload
    if kind == "compressed":
        # 单文件压缩流: 解压前若干 KB, 按内层扩展名归类
        opener = _stream_compressor(target)
        try:
            head = _archive_call(_stream_head, target, opener)
        except HTTPException:
            raise
        except Exception as err:
            payload.update(
                {
                    "binary": True,
                    "content": "",
                    "note": "压缩流无法读取: %s" % (type(err).__name__),
                }
            )
            return payload
        if b"\x00" in head[:8192]:
            payload.update({"binary": True, "content": ""})
            return payload
        inner = _inner_name(os.path.basename(target))
        inner_kind, inner_lang = _fs_file_kind(inner)
        payload.update(
            {
                "binary": False,
                # 流式读取无法得知解压后总长: 只在读满时标"可能更长"
                "content": head[:_FS_TEXT_MAX].decode("utf-8", "replace"),
                "truncated": len(head) >= _FS_TEXT_MAX,
                # 实际解压读取到的字节数(前端显示用; 按字符数会把多字节算少)
                "streamBytes": min(len(head), _FS_TEXT_MAX),
                "innerName": inner,
                "innerKind": inner_kind
                if inner_kind
                in ("table", "text", "code", "json", "jsonl", "markdown", "sequence")
                else "text",
                "innerLang": inner_lang,
            }
        )
        if inner_kind == "sequence":
            _iname = _inner_name(os.path.basename(target))
            _iext = _iname.rsplit(".", 1)[-1].lower() if "." in _iname else ""
            payload["innerMolecule"] = _seq_molecule(payload["content"], _iext)
            payload["innerStats"] = _seq_stats(
                payload["content"], payload["innerMolecule"], _iext
            )
        return payload
    if kind == "sequence":
        with open(target, "rb") as fh:
            head = fh.read(min(size, _FS_TEXT_MAX + 64 * 1024))
        if b"\x00" in head[:8192]:
            payload.update({"binary": True, "content": ""})
            return payload
        text = head[:_FS_TEXT_MAX].decode("utf-8", "replace")
        molecule = _seq_molecule(text, lang)
        payload.update(
            {
                "binary": False,
                "content": text,
                "truncated": size > _FS_TEXT_MAX,
                "molecule": molecule,
                "stats": _seq_stats(text, molecule, lang),
            }
        )
        return payload
    if kind == "table":
        with open(target, "rb") as fh:
            head = fh.read(min(size, _FS_TEXT_MAX + 64 * 1024))
        if b"\x00" in head[:8192]:
            payload.update({"binary": True, "content": ""})
            return payload
        payload.update(
            {
                "binary": False,
                "content": head[:_FS_TEXT_MAX].decode("utf-8", "replace"),
                "truncated": size > _FS_TEXT_MAX,
                "sep": "\t" if lang == "tsv" else ",",
            }
        )
        return payload
    if kind == "image":
        if size > _IMG_MAX:
            payload.update(
                {"binary": True, "content": "", "note": "图片超过 8MB，仅可下载查看。"}
            )
            return payload
        import base64 as _b64

        with open(target, "rb") as fh:
            img_bytes = fh.read(_IMG_MAX + 1)
        if len(img_bytes) > _IMG_MAX:
            payload.update(
                {"binary": True, "content": "", "note": "图片超过 8MB，仅可下载查看。"}
            )
            return payload
        payload["dataUrl"] = (
            f"data:{lang};base64,{_b64.b64encode(img_bytes).decode('ascii')}"
        )
        return payload
    if kind == "pdf":
        # 前端用 <iframe> 嵌入浏览器内建 PDF 查看器, agent 无需引入 pdf.js
        if size > _PDF_MAX:
            payload.update(
                {"binary": True, "content": "", "note": "PDF 超过 24MB，仅可下载查看。"}
            )
            return payload
        import base64 as _b64

        with open(target, "rb") as fh:
            pdf_bytes = fh.read(_PDF_MAX + 1)
        if len(pdf_bytes) > _PDF_MAX:
            payload.update(
                {"binary": True, "content": "", "note": "PDF 超过 24MB，仅可下载查看。"}
            )
            return payload
        payload["dataUrl"] = "data:application/pdf;base64," + _b64.b64encode(
            pdf_bytes
        ).decode("ascii")
        return payload
    with open(target, "rb") as fh:
        head = fh.read(min(size, _FS_TEXT_MAX + 64 * 1024))
    if b"\x00" in head[:8192]:
        payload.update({"binary": True, "content": ""})
        return payload
    truncated = size > _FS_TEXT_MAX
    text = head[:_FS_TEXT_MAX].decode("utf-8", "replace")
    payload.update({"binary": False, "content": text, "truncated": truncated})
    return payload


_FS_OP_ACTIONS = {"delete", "touch", "mkdir", "move", "rename", "copy"}


def _fs_op_payload(project, action: str, src: str, dst: str, name: str) -> dict:
    """文件浏览器的右键操作: delete/move/copy/rename/touch/mkdir。

    所有路径都经 _fs_resolve 限制在项目根内, 并拒绝触碰 .git 等受保护目录;
    move/copy 的目标已存在时直接报错(不静默覆盖)。
    """
    if action not in _FS_OP_ACTIONS:
        raise HTTPException(status_code=400, detail=f"未知操作: {action}")
    # 同 _fs_upload_payload: 写入口也要拒绝落在服务数据根里的项目目录
    _reject_blocked_dir(project)
    base = str((project or {}).get("dir") or "").strip()
    if not base or not os.path.isdir(base):
        raise HTTPException(
            status_code=404, detail="项目目录不存在，请编辑项目并填写本地路径"
        )
    protected = list(_FS_HIDDEN_NAMES)

    def _resolved(rel: str):
        target, root = _fs_resolve(base, rel)
        if target is None or target == root:
            raise HTTPException(status_code=400, detail="路径无效或越出项目目录")
        for seg in target[len(root) + 1 :].split(os.sep):
            if seg in protected:
                raise HTTPException(status_code=400, detail=f"受保护目录: {seg}")
        return target, root

    src_t, _ = _resolved(src)

    if action == "delete":
        if src_t == os.path.realpath(base):
            raise HTTPException(status_code=400, detail="不能删除项目根目录")
        try:
            if os.path.isdir(src_t) and not os.path.islink(src_t):
                shutil.rmtree(src_t)
            else:
                os.unlink(src_t)
        except FileNotFoundError:
            pass
        except OSError as err:
            raise HTTPException(
                status_code=400, detail=f"删除失败：{err.strerror or err}"
            )
        return {"ok": True}

    if action == "touch" or action == "mkdir":
        if not os.path.isdir(src_t):
            raise HTTPException(status_code=400, detail="目标父路径不是目录")
        clean = os.path.basename(
            str(name or "").replace("\\", "/").replace("\x00", "")
        )[:200]
        if (
            not clean
            or clean in (".", "..")
            or "/" in clean
            or clean in protected
            or len(clean.encode("utf-8")) > 255
        ):
            raise HTTPException(status_code=400, detail="名称无效")
        target = os.path.join(src_t, clean)
        if os.path.lexists(target):
            raise HTTPException(status_code=400, detail="同名条目已存在")
        try:
            if action == "mkdir":
                os.makedirs(target, exist_ok=False)
            else:
                with open(target, "x", encoding="utf-8"):
                    pass
        except FileExistsError:
            raise HTTPException(status_code=400, detail="同名条目已存在")
        except OSError as err:
            raise HTTPException(
                status_code=400, detail=f"创建失败：{err.strerror or err}"
            )
        return {"ok": True}

    # move / copy / rename: 目标必须不存在(不静默覆盖)
    dst_t, _ = _resolved(dst)
    if dst_t == src_t or dst_t.startswith(src_t + os.sep):
        raise HTTPException(status_code=400, detail="不能将目录移动或复制到自身内部")
    if os.path.lexists(dst_t):
        raise HTTPException(status_code=400, detail="目标路径已存在")
    try:
        if action in ("move", "rename"):
            shutil.move(src_t, dst_t)
            return {"ok": True}
        if action == "copy":
            if os.path.isdir(src_t):
                # symlinks=True: 保持符号链接本身而非解引用拷贝, 防止借目录复制把
                # 指向项目外/受保护路径的符号链接实体化成项目内的普通文件绕过 _fs_resolve
                shutil.copytree(src_t, dst_t, symlinks=True)
            else:
                shutil.copy2(src_t, dst_t)
            return {"ok": True}
    except (OSError, shutil.Error) as err:
        raise HTTPException(status_code=400, detail=f"操作失败：{err}")
    raise HTTPException(status_code=400, detail=f"未知操作: {action}")


# ---------------------------------------------------------------- 远程机器上的文件操作
def _remote_rel_guard(rel: str) -> str:
    """前端相对路径的词法校验: 拒绝绝对路径/..(远端命令一律引号包裹)。"""
    rel = str(rel or "").replace("\\", "/").replace("\x00", "")
    if rel.startswith("/"):
        raise HTTPException(status_code=400, detail="远程文件面板暂不支持绝对路径")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise HTTPException(status_code=400, detail="越界路径")
    return "/".join(parts)


def _remote_run(machine, script: str, input_bytes=None, timeout: float = 40.0):
    """在所选机器上执行脚本: 走 machine_argv(ssh), 先 cd 到机器的远程工作目录。"""
    from .science_machines import machine_argv

    argv = machine_argv(machine, script, "~")
    return subprocess.run(argv, capture_output=True, timeout=timeout, input=input_bytes)


def _remote_fail(proc) -> HTTPException:
    err = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
    detail = err[-1][:180] if err else "退出码 %d" % proc.returncode
    return HTTPException(status_code=502, detail="远程机器操作失败: " + detail)


def _remote_root(machine) -> str:
    return str(machine.get("remoteWorkdir") or "").strip() or "~"


def _remote_fs_tree_payload(machine, rel: str) -> dict:
    """远端一层目录列表 + git 状态, 输出形状与 _fs_tree_payload 完全一致。"""
    import re as _re

    rel = _remote_rel_guard(rel)
    script = (
        'printf "\001PWD\001%s\001\n" "$PWD"\n'
        "for f in * .[!.]* ..?*; do\n"
        '  [ -e "$f" ] || continue\n'
        '  if [ -d "$f" ]; then printf "d\t%s\n" "$f"; elif [ -f "$f" ]; then printf "f\t%s\n" "$f"; fi\n'
        "done\n"
        'printf "\001GIT\001\n"\n'
        "git status --porcelain=v1 -z --untracked-files=all 2>/dev/null | head -c 200000\n"
        'printf "\001END\001\n"\n'
    )
    try:
        proc = _remote_run(machine, script, timeout=30.0)
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="远程目录读取超时")
    if proc.returncode not in (0, 1):
        raise _remote_fail(proc)
    text = (proc.stdout or b"").decode("utf-8", "replace")
    pwd_m = _re.match("\x01PWD\x01(.*?)\x01\r?\n", text)
    root = pwd_m.group(1) if pwd_m else _remote_root(machine)
    rest = text[pwd_m.end() :] if pwd_m else text
    listing, _, git_blob = rest.partition("\x01GIT\x01")
    entries = []
    for line in listing.splitlines():
        if not line or "\x01" in line:
            continue
        t, _, name = line.partition("\t")
        name = name.strip()
        if not name or name in _FS_HIDDEN_NAMES or name.startswith("."):
            continue
        parts = rel.split("/") if rel else []
        entries.append(
            {
                "name": name,
                "type": "dir" if t == "d" else "file",
                "path": "/".join(parts + [name]),
            }
        )
        if len(entries) >= 500:
            break
    entries.sort(key=lambda e: e["name"].lower())
    git: Dict[str, str] = {}
    for item in git_blob.split("\0"):
        if len(item) < 4:
            continue
        xy = item[:2]
        path = item[3:]
        git[path] = "U" if xy == "??" else (xy[1].strip() or xy[0].strip() or "M")
    return {"root": root, "path": rel, "entries": entries, "git": git}


def _remote_fs_file_payload(machine, rel: str, entry: str = "") -> dict:
    """远端读文件: ssh 取字节, 分类逻辑与本地一致(kind/lang/截断/图片PDF base64)。"""
    import base64 as _b64
    import shlex as _sh

    rel = _remote_rel_guard(rel)
    if not rel:
        raise HTTPException(status_code=400, detail="远程文件读取需要相对路径")
    q = _sh.quote(rel)
    fetch_cap = max(_FS_TEXT_MAX, _IMG_MAX, _PDF_MAX) + 65536
    script = (
        "stat -c %s -- "
        + q
        + " 2>/dev/null || echo 0\n"
        + "head -c "
        + str(fetch_cap)
        + " -- "
        + q
        + "\n"
    )
    try:
        proc = _remote_run(machine, script, timeout=60.0)
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="远程文件读取超时")
    if proc.returncode != 0:
        errtext = (proc.stderr or b"").decode("utf-8", "replace")
        if "No such file" in errtext or "cannot open" in errtext:
            raise HTTPException(status_code=404, detail="远程文件不存在")
        raise _remote_fail(proc)
    out = proc.stdout or b""
    nl = out.find(b"\n")
    try:
        size = int(out[:nl].strip() or 0)
    except ValueError:
        size = 0
    raw = out[nl + 1 :]
    if not raw and size:
        raise HTTPException(status_code=404, detail="远程文件不存在")
    kind, lang = _fs_file_kind(rel)
    payload = {"path": rel, "size": size, "kind": kind, "lang": lang}
    if kind in ("archive", "compressed"):
        payload.update(
            {
                "binary": True,
                "content": "",
                "note": "远程压缩包暂不支持在线预览，仅可下载查看。",
            }
        )
        return payload
    if kind == "image":
        if size > _IMG_MAX:
            payload.update(
                {"binary": True, "content": "", "note": "图片超过 8MB，仅可下载查看。"}
            )
            return payload
        payload["dataUrl"] = "data:%s;base64,%s" % (
            lang,
            _b64.b64encode(raw[:_IMG_MAX]).decode("ascii"),
        )
        return payload
    if kind == "pdf":
        if size > _PDF_MAX:
            payload.update(
                {"binary": True, "content": "", "note": "PDF 超过 24MB，仅可下载查看。"}
            )
            return payload
        payload["dataUrl"] = "data:application/pdf;base64," + _b64.b64encode(
            raw[:_PDF_MAX]
        ).decode("ascii")
        return payload
    if b"\x00" in raw[:8192]:
        payload.update({"binary": True, "content": ""})
        return payload
    payload.update(
        {
            "binary": False,
            "content": raw[:_FS_TEXT_MAX].decode("utf-8", "replace"),
            "truncated": size > _FS_TEXT_MAX,
        }
    )
    return payload


def _remote_fs_upload_payload(machine, name: str, data_base64: str) -> dict:
    """远端上传(base64 解码落地, 排他创建), 返回形状与本地一致。"""
    clean = os.path.basename(str(name or "").replace("\\", "/").replace("\x00", ""))[
        :200
    ]
    if (
        not clean
        or clean in (".", "..")
        or clean in _FS_HIDDEN_NAMES
        or len(clean.encode("utf-8")) > 255
    ):
        raise HTTPException(status_code=400, detail="文件名无效")
    comma = data_base64.find(",", 0, 128)
    b64_part = data_base64[comma + 1 :] if comma >= 0 else data_base64
    if len(b64_part) > _FS_UPLOAD_B64_MAX:
        raise HTTPException(status_code=400, detail="文件超过 32 MB 限制")
    try:
        raw = base64.b64decode(b64_part, validate=False)
    except Exception:
        raw = b""
    if not raw:
        raise HTTPException(status_code=400, detail="文件内容为空")
    if len(raw) > _FS_UPLOAD_MAX:
        raise HTTPException(status_code=400, detail="文件超过 32 MB 限制")
    import shlex as _sh

    script = (
        "f="
        + _sh.quote(clean)
        + "\n"
        + 'if [ -e "$f" ]; then echo EXISTS; exit 3; fi\n'
        + 'base64 -d > "$f" && echo WROTE\n'
    )
    try:
        proc = _remote_run(
            machine, script, input_bytes=b64_part.encode("ascii"), timeout=60.0
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="远程上传超时")
    out = (proc.stdout or b"").decode("utf-8", "replace").strip()
    if proc.returncode == 3 or out == "EXISTS":
        raise HTTPException(status_code=400, detail="同名文件已存在，请改名后再上传")
    if proc.returncode != 0:
        raise _remote_fail(proc)
    return {"name": clean, "size": len(raw), "path": clean}


def _remote_fs_op_payload(machine, action: str, src: str, dst: str, name: str) -> dict:
    """远端文件浏览器右键操作(delete/move/rename/copy/touch/mkdir)。"""
    import shlex as _sh

    if action not in _FS_OP_ACTIONS:
        raise HTTPException(status_code=400, detail=f"未知操作: {action}")
    src_rel = _remote_rel_guard(src)
    dst_rel = _remote_rel_guard(dst) if action in ("move", "rename", "copy") else ""
    clean = os.path.basename(str(name or "").replace("\\", "/").replace("\x00", ""))[
        :200
    ]
    if action in ("touch", "mkdir") and (
        not clean
        or clean in (".", "..")
        or "/" in clean
        or clean in _FS_HIDDEN_NAMES
        or len(clean.encode("utf-8")) > 255
    ):
        raise HTTPException(status_code=400, detail="名称无效")

    def _parts(rel):
        return [p for p in rel.split("/") if p]

    def _q(rel):
        return _sh.quote(rel)

    for rel in [src_rel] + ([dst_rel] if dst_rel else []):
        for seg in _parts(rel):
            if seg in _FS_HIDDEN_NAMES:
                raise HTTPException(status_code=400, detail=f"受保护目录: {seg}")
    if action in ("move", "rename", "copy") and not dst_rel and clean:
        parent = src_rel.rsplit("/", 1)[0] if "/" in src_rel else ""
        dst_rel = _remote_rel_guard((parent + "/" if parent else "") + clean)
    if action in ("move", "rename", "copy") and not dst_rel:
        raise HTTPException(status_code=400, detail="缺少目标路径")
    exists = "[ -e " + _q(dst_rel) + " ] && exit 5; "
    cmds = {
        "delete": "rm -rf -- " + _q(src_rel),
        "touch": "[ -d "
        + _q(src_rel)
        + " ] || exit 4; [ -e "
        + _q(src_rel + "/" + clean)
        + " ] && exit 7; : > "
        + _q(src_rel + "/" + clean),
        "mkdir": "[ -d "
        + _q(src_rel)
        + " ] || exit 4; [ -e "
        + _q(src_rel + "/" + clean)
        + " ] && exit 7; mkdir -- "
        + _q(src_rel + "/" + clean),
        "move": exists + "mv -- " + _q(src_rel) + " " + _q(dst_rel),
        "rename": exists + "mv -- " + _q(src_rel) + " " + _q(dst_rel),
        "copy": exists + "cp -r -- " + _q(src_rel) + " " + _q(dst_rel),
    }
    try:
        proc = _remote_run(machine, cmds[action], timeout=30.0)
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="远程操作超时")
    if proc.returncode == 4:
        raise HTTPException(status_code=400, detail="目标父路径不是目录")
    if proc.returncode == 5:
        raise HTTPException(status_code=400, detail="目标已存在")
    if proc.returncode == 6:
        raise HTTPException(status_code=400, detail="目录已存在")
    if proc.returncode == 7:
        raise HTTPException(status_code=400, detail="同名文件已存在")
    if proc.returncode != 0:
        raise _remote_fail(proc)
    return {"ok": True}


# 远端采集脚本(见工作区 remote-stats-src.py 的内容, 以 base64 常量内嵌):
# OS/CPU/内存/磁盘(home)/GPU(nvidia-smi), 输出形状与 _system_stats 对齐。
_REMOTE_STATS_B64 = "aW1wb3J0IGpzb24sIG9zLCBwbGF0Zm9ybSwgc2h1dGlsLCBzdWJwcm9jZXNzCm91dCA9IHsib3MiOiAiIiwgImNwdSI6IHt9LCAibWVtb3J5Ijoge30sICJkaXNrcyI6IFtdLCAiZ3B1cyI6IFtdLCAibmV0IjogeyJ1cF9icHMiOiAwLCAiZG93bl9icHMiOiAwfX0KdHJ5OgogICAgd2l0aCBvcGVuKCIvZXRjL29zLXJlbGVhc2UiKSBhcyBmaDoKICAgICAgICBmb3IgbGluZSBpbiBmaDoKICAgICAgICAgICAgaWYgbGluZS5zdGFydHN3aXRoKCJQUkVUVFlfTkFNRT0iKToKICAgICAgICAgICAgICAgIG91dFsib3MiXSA9IGxpbmUuc3BsaXQoIj0iLCAxKVsxXS5zdHJpcCgpLnN0cmlwKCciJykKICAgICAgICAgICAgICAgIGJyZWFrCmV4Y2VwdCBFeGNlcHRpb246CiAgICBwYXNzCmlmIG5vdCBvdXRbIm9zIl06CiAgICBvdXRbIm9zIl0gPSBwbGF0Zm9ybS5zeXN0ZW0oKSArICIgIiArIHBsYXRmb3JtLnJlbGVhc2UoKQp0cnk6CiAgICB3aXRoIG9wZW4oIi9wcm9jL2NwdWluZm8iKSBhcyBmaDoKICAgICAgICBmb3IgbGluZSBpbiBmaDoKICAgICAgICAgICAgaWYgbGluZS5zdGFydHN3aXRoKCJtb2RlbCBuYW1lIik6CiAgICAgICAgICAgICAgICBvdXRbImNwdSJdWyJtb2RlbCJdID0gbGluZS5zcGxpdCgiOiIsIDEpWzFdLnN0cmlwKCkKICAgICAgICAgICAgICAgIGJyZWFrCmV4Y2VwdCBFeGNlcHRpb246CiAgICBwYXNzCm91dFsiY3B1Il1bImNvcmVzIl0gPSBvcy5jcHVfY291bnQoKSBvciAwCnRyeToKICAgIHdpdGggb3BlbigiL3Byb2MvbWVtaW5mbyIpIGFzIGZoOgogICAgICAgIG1lbSA9IHt9CiAgICAgICAgZm9yIGxpbmUgaW4gZmg6CiAgICAgICAgICAgIGssIF8sIHYgPSBsaW5lLnBhcnRpdGlvbigiOiIpCiAgICAgICAgICAgIG1lbVtrLnN0cmlwKCldID0gaW50KHYuc3RyaXAoKS5zcGxpdCgpWzBdKSBpZiB2LnN0cmlwKCkgZWxzZSAwCiAgICB0b3RhbF9rYiA9IG1lbS5nZXQoIk1lbVRvdGFsIiwgMCkKICAgIGF2YWlsX2tiID0gbWVtLmdldCgiTWVtQXZhaWxhYmxlIiwgMCkKICAgIG91dFsibWVtb3J5Il0gPSB7CiAgICAgICAgInRvdGFsX2diIjogcm91bmQodG90YWxfa2IgLyAxMDQ4NTc2LCAxKSwKICAgICAgICAidXNlZF9nYiI6IHJvdW5kKCh0b3RhbF9rYiAtIGF2YWlsX2tiKSAvIDEwNDg1NzYsIDEpLAogICAgICAgICJwZXJjZW50Ijogcm91bmQoKHRvdGFsX2tiIC0gYXZhaWxfa2IpICogMTAwIC8gdG90YWxfa2IsIDEpIGlmIHRvdGFsX2tiIGVsc2UgMCwKICAgIH0KZXhjZXB0IEV4Y2VwdGlvbjoKICAgIHBhc3MKdHJ5OgogICAgaG9tZSA9IG9zLnBhdGguZXhwYW5kdXNlcigifiIpCiAgICBkdSA9IHNodXRpbC5kaXNrX3VzYWdlKGhvbWUpCiAgICBvdXRbImRpc2tzIl0gPSBbewogICAgICAgICJwYXRoIjogaG9tZSwKICAgICAgICAidG90YWxfZ2IiOiByb3VuZChkdS50b3RhbCAvIDEwNzM3NDE4MjQsIDEpLAogICAgICAgICJ1c2VkX2diIjogcm91bmQoZHUudXNlZCAvIDEwNzM3NDE4MjQsIDEpLAogICAgICAgICJwZXJjZW50Ijogcm91bmQoZHUudXNlZCAqIDEwMCAvIGR1LnRvdGFsLCAxKSBpZiBkdS50b3RhbCBlbHNlIDAsCiAgICB9XQpleGNlcHQgRXhjZXB0aW9uOgogICAgcGFzcwp0cnk6CiAgICBwID0gc3VicHJvY2Vzcy5ydW4oWyJudmlkaWEtc21pIiwgIi0tcXVlcnktZ3B1PW5hbWUsbWVtb3J5LnRvdGFsLG1lbW9yeS51c2VkLHV0aWxpemF0aW9uLmdwdSIsCiAgICAgICAgICAgICAgICAgICAgICAiLS1mb3JtYXQ9Y3N2LG5vaGVhZGVyLG5vdW5pdHMiXSwgY2FwdHVyZV9vdXRwdXQ9VHJ1ZSwgdGV4dD1UcnVlLCB0aW1lb3V0PTEwKQogICAgaWYgcC5yZXR1cm5jb2RlID09IDA6CiAgICAgICAgZm9yIGxuIGluIHAuc3Rkb3V0LnN0cmlwKCkuc3BsaXRsaW5lcygpOgogICAgICAgICAgICBwYXJ0cyA9IFt4LnN0cmlwKCkgZm9yIHggaW4gbG4uc3BsaXQoIiwiKV0KICAgICAgICAgICAgaWYgbGVuKHBhcnRzKSA9PSA0OgogICAgICAgICAgICAgICAgb3V0WyJncHVzIl0uYXBwZW5kKHsKICAgICAgICAgICAgICAgICAgICAibmFtZSI6IHBhcnRzWzBdLAogICAgICAgICAgICAgICAgICAgICJtZW1fdG90YWxfZ2IiOiByb3VuZChmbG9hdChwYXJ0c1sxXSkgLyAxMDI0LCAxKSwKICAgICAgICAgICAgICAgICAgICAibWVtX3VzZWRfZ2IiOiByb3VuZChmbG9hdChwYXJ0c1syXSkgLyAxMDI0LCAxKSwKICAgICAgICAgICAgICAgICAgICAidXNhZ2UiOiBmbG9hdChwYXJ0c1szXSksCiAgICAgICAgICAgICAgICB9KQpleGNlcHQgRXhjZXB0aW9uOgogICAgcGFzcwpwcmludChqc29uLmR1bXBzKG91dCkpCg=="


def _remote_system_stats(machine) -> dict:
    """远端机器的硬件信息条数据: ssh 到该机器执行采集脚本(远端需有 python3)。"""
    import json as _json

    # 脚本经 stdin 送达(避免 shell 引号/特殊字符在 ssh 传输中被再解释):
    #   远端 python3 -c 'import base64;exec(base64.b64decode(__import__("sys").stdin.read()))'
    script = 'python3 -c "import base64,sys;exec(base64.b64decode(sys.stdin.read()))"'
    try:
        proc = _remote_run(
            machine, script, input_bytes=_REMOTE_STATS_B64.encode("ascii"), timeout=25.0
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="远程机器状态采集超时")
    if proc.returncode != 0:
        raise _remote_fail(proc)
    text = (proc.stdout or b"").decode("utf-8", "replace")
    start = text.find("{")
    if start < 0:
        raise HTTPException(status_code=502, detail="远程机器状态采集失败")
    try:
        data = _json.loads(text[start:])
    except ValueError:
        raise HTTPException(status_code=502, detail="远程机器状态解析失败")
    data["machine"] = str(machine.get("name") or machine.get("host") or "")
    return data


def _remote_fs_dirs(machine, path: str) -> dict:
    """远端机器的目录选择器数据: 返回形状与 /fs/dirs 本地分支一致。

    初始(path 为空)落在远端登录用户的 home; 列一层子目录(限 500, 不含隐藏)。
    """
    import shlex as _sh

    target = (path or "").strip() or "~"
    # 裸 ~ 不能加引号(引号会阻止波浪线展开); 其余路径一律引号包裹。
    cd_arg = "~" if target == "~" else _sh.quote(target)
    script = "\n".join(
        [
            "cd " + cd_arg + " 2>/dev/null || { echo __SF_ERR__; exit 3; }",
            "pwd",
            "find . -maxdepth 1 -type d ! -name . | sort | head -500",
        ]
    )
    try:
        proc = _remote_run(machine, script, timeout=30.0)
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="远程目录读取超时")
    if proc.returncode == 3:
        raise HTTPException(status_code=404, detail="远程目录不存在")
    if proc.returncode != 0:
        raise _remote_fail(proc)
    text = (proc.stdout or b"").decode("utf-8", "replace")
    lines = text.splitlines()
    base = lines[0].strip() if lines else target
    names = [
        ln[2:] for ln in lines[1:] if ln.startswith("./") and not ln.startswith("./.")
    ]
    dirs = [{"name": n, "path": base.rstrip("/") + "/" + n} for n in names][:500]
    stripped = base.rstrip("/")
    parent = stripped.rsplit("/", 1)[0] if "/" in stripped else None
    if parent == stripped:
        parent = None
    return {"root": base, "path": base, "parent": parent, "dirs": dirs, "error": None}


def _remote_fs_mkdir(machine, path: str, name: str) -> dict:
    """远端机器上建文件夹(目录选择器的「新建」): 建完返回父目录的新列表。"""
    import shlex as _sh

    base = (path or "").strip()
    clean = str(name or "").strip().strip("/")[:120]
    if (
        not clean
        or clean in (".", "..")
        or "/" in clean
        or "\\" in clean
        or "\x00" in clean
        or len(clean.encode("utf-8")) > 255
    ):
        raise HTTPException(status_code=400, detail="文件夹名称无效")
    if not base:
        raise HTTPException(status_code=400, detail="缺少目标目录")
    target = base.rstrip("/") + "/" + clean
    script = "mkdir -- " + _sh.quote(target)
    try:
        proc = _remote_run(machine, script, timeout=20.0)
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="远程创建超时")
    if proc.returncode != 0:
        errtext = (proc.stderr or b"").decode("utf-8", "replace")
        detail = "同名文件夹已存在" if "exists" in errtext else "创建失败"
        raise HTTPException(status_code=400, detail=detail)
    return _remote_fs_dirs(machine, base)
