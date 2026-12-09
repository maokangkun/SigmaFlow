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
import select
import signal
import struct
import subprocess
import tarfile
import threading
import time
import zipfile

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
            [bin_, "l", "-slt", "-p", path],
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
    return {"entries": entries, "total": total, "truncated": truncated, "count": count}


def _archive_entry_text(path: str, fmt: str, entry: str) -> dict:
    """取压缩包里一个条目的开头内容(文本类), 供清单点击预览。

    清单里声称的大小不可信(zip 炸弹), 以实际读出的字节为准截断。
    """
    limit = _FS_TEXT_MAX
    hard = _ARCHIVE_ENTRY_MAX
    if fmt == "7z":
        bin_ = _seven_zip_bin()
        if entry.startswith("-"):
            raise HTTPException(status_code=400, detail="条目名无效")
        try:
            proc = subprocess.Popen(
                [bin_, "x", "-so", "-p", "--", path, entry],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env={**os.environ, "LC_ALL": "C"},
            )
        except OSError as err:
            raise HTTPException(status_code=500, detail="无法调用 7z") from err
        try:
            data = proc.stdout.read(limit + 1)  # 读够即止, 之后关管道让 7z 退出
        finally:
            try:
                proc.stdout.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if not data:
            # 区分「条目不存在」与「空文件」: 再问一次清单
            names = _7z_listing(path)["entries"]
            if entry not in {e["name"] for e in names}:
                raise HTTPException(status_code=404, detail="压缩包内没有这个条目")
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
        with tarfile.open(path, mode) as tf:
            try:
                ti = tf.getmember(entry)
            except KeyError as err:
                raise HTTPException(
                    status_code=404, detail="压缩包内没有这个条目"
                ) from err
            if not ti.isfile():
                raise HTTPException(status_code=400, detail="这不是文件")
            if ti.size > hard:
                raise HTTPException(status_code=413, detail="条目过大，不在页面内展开")
            fh = tf.extractfile(ti)
            if fh is None:
                raise HTTPException(status_code=400, detail="条目不可读")
            with fh:
                data = fh.read(limit + 1)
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
    target = os.path.realpath(os.path.join(root, rel)) if rel else root
    if target != root and not target.startswith(root + os.sep):
        return None, root
    return target, root


_FS_UPLOAD_MAX = 32 * 1024 * 1024
_FS_EXEC_TIMEOUT = 180.0
_FS_CWD_SENTINEL = "SIGMAFLOW_CWD"
_FS_EXEC_RE = None
_PTY_BUFFER_MAX = 200 * 1024
_PTY_SESSIONS_MAX = 8


class _PtySession:
    """One bash running on a PTY, with a bounded replay buffer and fan-out."""

    def __init__(self, key: str, cwd: str, cols: int = 90, rows: int = 28):
        self.key = key
        self.cwd = cwd
        self.created = time.time()
        self.lock = threading.Lock()
        self.buffer = bytearray()
        self.seq = 0
        self.subs: list = []
        self.alive = True
        self.cols, self.rows = cols, rows
        self.master, slave = _pty_mod.openpty()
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
            ["/bin/bash", "--login", "-i"],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            cwd=cwd,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
        os.close(slave)
        self.thread = threading.Thread(target=self._pump, daemon=True)
        self.thread.start()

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
        try:
            while True:
                try:
                    ready, _, _ = select.select([self.master], [], [], 0.5)
                except (OSError, ValueError):
                    break
                if not ready:
                    if self.proc.poll() is not None:
                        break
                    continue
                try:
                    data = os.read(self.master, 65536)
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

    def subscribe(self, loop, queue):
        """Register a websocket; returns (snapshot bytes, seq start)."""
        with self.lock:
            sub = {"loop": loop, "queue": queue, "seq": self.seq}
            self.subs.append(sub)
            return bytes(self.buffer), self.seq

    def unsubscribe(self, queue):
        with self.lock:
            self.subs = [s for s in self.subs if s["queue"] is not queue]

    def write(self, data: bytes):
        try:
            os.write(self.master, data)
        except OSError:
            pass

    def resize(self, cols: int, rows: int):
        if cols < 2 or rows < 1 or cols > 500 or rows > 300:
            return
        self.cols, self.rows = cols, rows
        try:
            fcntl.ioctl(self.master, 0x5414, struct.pack("HHHH", rows, cols, 0, 0))
            os.killpg(self.proc.pid, signal.SIGWINCH)
        except OSError:
            pass

    def kill(self):
        self.alive = False
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except OSError:
            pass
        for fd in (self.master,):
            try:
                os.close(fd)
            except OSError:
                pass


def _pty_key_of(project_id: str, user: str = "") -> str:
    """PTY 会话的登记键: ``pty:<user>:<project_id>``。

    键必须带用户。项目 id 在不同用户之间会重合(每个新账号都有同一批内置
    演示项目; 新建项目时 id 也可由客户端指定), 而会话表是服务级的 ——
    只按 project_id 建键时, 用户 B 凭同一个 id 就能往用户 A 正开着的终端里
    写命令/改尺寸/杀掉它(实测可复现, 终端以服务账号运行, 等于跨用户执行)。
    单用户模式没有租户边界, ``user`` 为空, 行为与从前一致。
    """
    return f"pty:{str(user or '')}:{(project_id or '').strip()[:64]}"


def _fs_exec_payload(project, cmd: str, cwd: str) -> dict:
    """Run one shell command under the project dir; bash session cwd is kept by
    the client passing the previously reported directory back each time."""
    base = str((project or {}).get("dir") or "").strip()
    if not base or not os.path.isdir(base):
        raise HTTPException(
            status_code=404, detail="项目目录不存在，请编辑项目并填写本地路径"
        )
    start, root = _fs_resolve(base, cwd or "")
    if start is None or not os.path.isdir(start):
        raise HTTPException(status_code=400, detail="工作目录不可用，已重置到项目根")
    script = (
        cmd
        + "\n__sf_code=$?\n"
        + 'printf "\001'
        + _FS_CWD_SENTINEL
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
        proc = subprocess.run(
            ["bash", "-c", script],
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
    marker = f"\x01{_FS_CWD_SENTINEL}:"
    sbegin = out.find(marker)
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
        return project
    user_root = os.path.realpath(_resolve_user_dir(home_root, user))
    dirpath = str(project.get("dir") or "")
    real = os.path.realpath(dirpath) if dirpath else ""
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


def _fs_upload_staging_dir() -> str:
    """Staging dir for uploads sent without a project association.

    Shared across accounts under the science data dir (single-user default;
    multi-user deployments keep their established trust model where every
    authenticated user already has full local fs access via PTY/fs routes).
    """
    root = os.environ.get("SIGMAFLOW_SCIENCE_DIR") or os.path.join(
        os.path.expanduser("~"), ".sigmaflow", "science"
    )
    base = os.path.join(root, "uploads")
    os.makedirs(base, exist_ok=True)
    return base


def _fs_upload_payload(project, name: str, data_base64: str) -> dict:
    """Upload one file into the project directory (no overwrite).

    Without a project the file lands in the per-user staging dir and the
    response carries its absolute path (readable via /fs/file absolute-path
    support, so @references and previews keep working before a project is
    ever associated).
    """
    staging = project is None
    base = (
        _fs_upload_staging_dir()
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
    if not clean or clean in (".", ".."):
        raise HTTPException(status_code=400, detail="文件名无效")
    try:
        raw = base64.b64decode(data_base64.split(",")[-1], validate=False)
    except Exception:
        raw = b""
    if not raw:
        raise HTTPException(status_code=400, detail="文件内容为空")
    if len(raw) > _FS_UPLOAD_MAX:
        raise HTTPException(status_code=400, detail="文件超过 32 MB 限制")
    target, root = _fs_resolve(base, clean)
    if target is None or os.path.isdir(target):
        raise HTTPException(status_code=400, detail="目标路径无效")
    if os.path.exists(target):
        raise HTTPException(status_code=400, detail="同名文件已存在，请改名后再上传")
    with open(target, "wb") as fh:
        fh.write(raw)
    try:
        subprocess.run(
            ["git", "-C", root, "add", "-A", "--", clean],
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


def _fs_tree_payload(project, rel: str) -> dict:
    """Directory listing + git status for the project file browser."""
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


def _fs_file_payload(project, rel: str, fallback_dirs=(), entry: str = "") -> dict:
    """Read one file for the read-only preview modal.

    分类预览: markdown/json/代码返回文本给前端渲染; 图片与 PDF 返回 base64
    直显(浏览器内建 PDF 查看器); 其余按 NUL 探测的原始二进制降级为提示。

    ``fallback_dirs`` 是项目缺省时的相对路径解析根: 会话没有 projectId 时
    工作目录回落到用户个人目录, present 卡片里存的正是相对该目录的路径,
    只按 projectId 解析会让这类卡片全部报"不在项目目录内"。越界判定不变,
    只是在多个根里找一个真实存在的文件。
    """
    base = str((project or {}).get("dir") or "").strip()
    if os.path.isabs(rel):
        # 绝对路径(present 卡片支持项目外文件如 /tmp 产物): 与 present 工具
        # 同一黑名单护栏, 系统敏感目录一律拒绝; 项目目录此时不需要
        target = os.path.realpath(rel)
        if is_protected_path(target):
            raise HTTPException(status_code=403, detail="受保护的系统路径")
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
    if not os.path.isfile(target):
        raise HTTPException(status_code=404, detail="文件不存在")
    size = os.path.getsize(target)
    kind, lang = _fs_file_kind(rel)
    payload = {"path": rel, "size": size, "kind": kind, "lang": lang}
    if kind == "archive":
        # 压缩包: 列清单; entry 参数取其中一个文本类条目的开头
        try:
            if entry:
                got = _archive_entry_text(target, lang, entry)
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
            listing = _archive_listing(target, lang)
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
            with opener(target, "rb") as fh:
                head = fh.read(_FS_TEXT_MAX + 64 * 1024)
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
            payload["dataUrl"] = (
                f"data:{lang};base64,{_b64.b64encode(fh.read()).decode('ascii')}"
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
            payload["dataUrl"] = "data:application/pdf;base64," + _b64.b64encode(
                fh.read()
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


def _fs_op_payload(project, action: str, src: str, dst: str, name: str) -> dict:
    """文件浏览器的右键操作: delete/move/copy/rename/touch/mkdir。

    所有路径都经 _fs_resolve 限制在项目根内, 并拒绝触碰 .git 等受保护目录;
    move/copy 的目标已存在时直接报错(不静默覆盖)。
    """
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
        return {"ok": True}

    if action == "touch" or action == "mkdir":
        clean = os.path.basename(
            str(name or "").replace("\\", "/").replace("\x00", "")
        )[:200]
        if not clean or clean in (".", "..") or "/" in clean or clean in protected:
            raise HTTPException(status_code=400, detail="名称无效")
        target = os.path.join(src_t, clean)
        if os.path.exists(target):
            raise HTTPException(status_code=400, detail="同名条目已存在")
        if action == "mkdir":
            os.makedirs(target, exist_ok=False)
        else:
            with open(target, "x", encoding="utf-8"):
                pass
        return {"ok": True}

    # move / copy / rename: 目标必须不存在(不静默覆盖)
    dst_t, _ = _resolved(dst)
    if os.path.exists(dst_t):
        raise HTTPException(status_code=400, detail="目标路径已存在")
    if action in ("move", "rename"):
        shutil.move(src_t, dst_t)
        return {"ok": True}
    if action == "copy":
        if os.path.isdir(src_t):
            shutil.copytree(src_t, dst_t)
        else:
            shutil.copy2(src_t, dst_t)
        return {"ok": True}
    raise HTTPException(status_code=400, detail=f"未知操作: {action}")
