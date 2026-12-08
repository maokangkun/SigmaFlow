"""present 工具路径黑名单策略: 项目内/项目外(/tmp 等)放行, 系统敏感目录拒绝。

同时覆盖 /fs/file 的绝对路径取件(present 卡片预览的数据通道): 同一黑名单。
"""

import shutil
import subprocess

import pytest
from fastapi import HTTPException

from sigmaflow.agent import tools
from sigmaflow.server import science_fs
from sigmaflow.utils import is_protected_path


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.setattr(tools, "WORKDIR", proj)
    return proj


def _present(path, monkeypatch=None):
    """收集 _notify 事件的便捷调用: 返回 (工具返回文本, 事件或 None)。"""
    box = {}
    out = tools.run_present(path, _notify=lambda ev: box.update(ev))
    return out, (box or None)


def test_relative_project_file_allowed(tmp_path, workdir):
    f = workdir / "report.md"
    f.write_text("# hi")
    out, ev = _present("report.md")
    assert out.startswith("Presented")
    assert ev["path"] == "report.md"


def test_absolute_inside_workdir_projected_to_relative(tmp_path, workdir):
    f = workdir / "sub" / "plot.png"
    f.parent.mkdir()
    f.write_bytes(b"png")
    out, ev = _present(str(f))
    assert out.startswith("Presented")
    assert ev["path"] == "sub/plot.png"


def test_tmp_file_allowed_with_absolute_path(tmp_path, workdir):
    f = tmp_path / "outside.txt"  # tmp_path 根不在项目目录内 → 项目外路径
    f.write_text("data")
    out, ev = _present(str(f))
    assert out.startswith("Presented")
    assert ev["path"] == str(f)  # 项目外保留绝对路径


def test_etc_blocked(workdir):
    out, ev = _present("/etc/passwd")
    assert out.startswith("Error: path is in a protected system location")
    assert ev is None


def test_home_ssh_blocked(workdir):
    out, _ = _present("~/.ssh/id_rsa")
    assert out.startswith("Error: path is in a protected system location")


def test_relative_escape_to_etc_blocked(tmp_path, workdir):
    # expanduser + realpath 链: ~/../../etc/passwd 解析回 /etc/passwd, 黑名单拦截
    out, _ = _present("~/../../etc/passwd")
    assert out.startswith("Error: path is in a protected system location")


def test_missing_file_reports_not_found(tmp_path, workdir):
    out, _ = _present(tmp_path / "nope.txt")
    assert out.startswith("Error: file not found")


def test_is_protected_path_prefix_semantics():
    assert is_protected_path("/etc")
    assert is_protected_path("/etc/hosts")
    assert not is_protected_path("/etcetera/x")  # 前缀必须按目录边界匹配
    assert not is_protected_path("/tmp/a.png")


# ---- /fs/file 绝对路径取件(前端 present 卡片预览的数据通道) ----


def test_fs_file_payload_absolute_outside_project(tmp_path):
    f = tmp_path / "out.md"
    f.write_text("# outside")
    payload = science_fs._fs_file_payload({}, str(f))
    assert payload["content"] == "# outside"


def test_fs_file_payload_absolute_protected(tmp_path):
    with pytest.raises(HTTPException) as ei:
        science_fs._fs_file_payload({}, "/etc/hosts")
    assert ei.value.status_code == 403


def test_fs_file_payload_relative_still_confined(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.md").write_text("x")
    payload = science_fs._fs_file_payload({"dir": str(proj)}, "a.md")
    assert payload["content"] == "x"
    with pytest.raises(HTTPException) as ei:
        science_fs._fs_file_payload({"dir": str(proj)}, "../../etc/hosts")
    assert ei.value.status_code == 403


# ---- 项目缺省(无 projectId)时, 相对路径按个人目录回退 ----


def test_fs_file_payload_relative_fallback_dir(tmp_path):
    base = tmp_path / "home" / "alice"
    (base / "t3spill" / "out").mkdir(parents=True)
    (base / "t3spill" / "out" / "fig.png").write_bytes(b"PNG")
    payload = science_fs._fs_file_payload({}, "t3spill/out/fig.png", [str(base)])
    assert payload["kind"] == "image"
    assert payload["dataUrl"].startswith("data:image/png;base64,")


def test_fs_file_payload_fallback_still_refuses_escape(tmp_path):
    base = tmp_path / "home" / "alice"
    base.mkdir(parents=True)
    with pytest.raises(HTTPException) as ei:
        science_fs._fs_file_payload({}, "../../etc/hosts", [str(base)])
    assert ei.value.status_code == 403
    # 根内的不存在的文件: 404, 与单根语义一致
    with pytest.raises(HTTPException) as ei2:
        science_fs._fs_file_payload({}, "nope.png", [str(base)])
    assert ei2.value.status_code == 404


def test_fs_file_payload_project_dir_wins_over_fallback(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.md").write_text("in-project")
    base = tmp_path / "home" / "alice"
    base.mkdir(parents=True)
    (base / "a.md").write_text("in-home")
    payload = science_fs._fs_file_payload({"dir": str(proj)}, "a.md", [str(base)])
    assert payload["content"] == "in-project"


# ---- 预览分类: 表格 / 压缩包 / 单文件压缩流 ----


def _kind_of(name):
    return science_fs._fs_file_kind(name)[0]


def test_table_kinds():
    assert _kind_of("a.tsv") == "table"
    assert _kind_of("a.csv") == "table"
    assert _kind_of("notes.txt") == "text"


def test_archive_vs_stream_classification():
    # 多条目压缩包
    for n in ("p.zip", "p.tar", "p.tar.gz", "p.tgz", "p.tar.bz2", "p.tar.xz"):
        assert _kind_of(n) == "archive", n
    # 单文件压缩流: 测序/日志/表格的 gz 很常见, 不能被当成 tar
    for n in ("reads.fastq.gz", "x.tsv.gz", "log.bz2", "a.xz"):
        assert _kind_of(n) == "compressed", n
    assert science_fs._archive_format("reads.fastq.gz") == ""


def test_tsv_payload_is_table_with_sep(tmp_path):
    p = tmp_path / "t.tsv"
    p.write_text("g\tc1\tc2\nA\t1\t2\n")
    payload = science_fs._fs_file_payload({"dir": str(tmp_path)}, "t.tsv")
    assert payload["kind"] == "table"
    assert payload["sep"] == "\t"
    assert "A\t1\t2" in payload["content"]


def test_stream_compressed_text_preview(tmp_path):
    import gzip

    p = tmp_path / "reads.fastq.gz"
    p.write_bytes(gzip.compress(b"@r1\nACGT\n+\nIIII\n"))
    payload = science_fs._fs_file_payload({"dir": str(tmp_path)}, "reads.fastq.gz")
    assert payload["kind"] == "compressed"
    assert payload["binary"] is False
    # .fastq.gz 的内层是序列格式: 按序列预览(彩虹色块), 不是纯文本
    assert payload["innerKind"] == "sequence"
    assert payload["innerMolecule"] == "dna"
    assert payload["content"].startswith("@r1")


def test_stream_compressed_tsv_inner_kind(tmp_path):
    import gzip

    p = tmp_path / "x.tsv.gz"
    p.write_bytes(gzip.compress(b"a\tb\n1\t2\n"))
    payload = science_fs._fs_file_payload({"dir": str(tmp_path)}, "x.tsv.gz")
    assert payload["innerKind"] == "table"


def test_stream_compressed_binary_is_flagged(tmp_path):
    import gzip

    p = tmp_path / "blob.bin.gz"
    p.write_bytes(gzip.compress(b"\x00\x01" * 100))
    payload = science_fs._fs_file_payload({"dir": str(tmp_path)}, "blob.bin.gz")
    assert payload["binary"] is True


def _make_zip(path):
    import zipfile

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("README.md", "# pack\n")
        zf.writestr("data/t.tsv", "k\tv\na\t1\n")
        zf.writestr("bin.dat", b"\x00" * 300)
        zf.writestr("d/", "")
    return path


def test_zip_listing_and_entries(tmp_path):
    _make_zip(tmp_path / "p.zip")
    listing = science_fs._fs_file_payload({"dir": str(tmp_path)}, "p.zip")
    assert listing["kind"] == "archive"
    names = [e["name"] for e in listing["entries"]]
    assert names == ["README.md", "data/t.tsv", "bin.dat", "d/"]
    assert listing["count"] == 4
    assert listing["entriesLocked"] is False

    md = science_fs._fs_file_payload({"dir": str(tmp_path)}, "p.zip", (), "README.md")
    assert md["entry"] == "README.md"
    assert md["entryKind"] == "markdown"
    assert "# pack" in md["content"]

    tsv = science_fs._fs_file_payload({"dir": str(tmp_path)}, "p.zip", (), "data/t.tsv")
    assert tsv["entryKind"] == "table"

    binry = science_fs._fs_file_payload({"dir": str(tmp_path)}, "p.zip", (), "bin.dat")
    assert binry["binary"] is True


def test_zip_missing_entry_and_dir(tmp_path):
    _make_zip(tmp_path / "p.zip")
    with pytest.raises(HTTPException) as ei:
        science_fs._fs_file_payload({"dir": str(tmp_path)}, "p.zip", (), "nope.txt")
    assert ei.value.status_code == 404
    with pytest.raises(HTTPException) as ei2:
        science_fs._fs_file_payload({"dir": str(tmp_path)}, "p.zip", (), "d/")
    assert ei2.value.status_code == 400


def test_tar_gz_listing_and_entry(tmp_path):
    import io
    import tarfile

    t = tmp_path / "p.tar.gz"
    with tarfile.open(t, "w:gz") as tf:
        body = b"A\n"
        ti = tarfile.TarInfo("a.txt")
        ti.size = len(body)
        tf.addfile(ti, io.BytesIO(body))
    listing = science_fs._fs_file_payload({"dir": str(tmp_path)}, "p.tar.gz")
    assert listing["kind"] == "archive"
    assert [e["name"] for e in listing["entries"]] == ["a.txt"]
    got = science_fs._fs_file_payload({"dir": str(tmp_path)}, "p.tar.gz", (), "a.txt")
    assert got["content"] == "A\n"
    with pytest.raises(HTTPException) as ei:
        science_fs._fs_file_payload({"dir": str(tmp_path)}, "p.tar.gz", (), "nope")
    assert ei.value.status_code == 404


def test_corrupt_archive_reports_note_not_crash(tmp_path):
    p = tmp_path / "broken.zip"
    p.write_bytes(b"PK\x03\x04 not a zip")
    payload = science_fs._fs_file_payload({"dir": str(tmp_path)}, "broken.zip")
    assert payload["binary"] is True
    assert "无法读取" in payload["note"]


def test_archive_entry_cannot_escape_listing(tmp_path, monkeypatch):
    # 条目名只能是包内真实存在的成员: "../x" 之类在 zip 里要么不存在(404),
    # 要么即便存在也只是包内一个名字, 解出来不会写到磁盘上任何地方
    _make_zip(tmp_path / "p.zip")
    with pytest.raises(HTTPException) as ei:
        science_fs._fs_file_payload(
            {"dir": str(tmp_path)}, "p.zip", (), "../../etc/hosts"
        )
    assert ei.value.status_code == 404


def test_archive_entry_size_cap(tmp_path, monkeypatch):
    import zipfile

    z = tmp_path / "big.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("big.txt", "x" * 5000)
    monkeypatch.setattr(science_fs, "_ARCHIVE_ENTRY_MAX", 1000)
    with pytest.raises(HTTPException) as ei:
        science_fs._fs_file_payload({"dir": str(tmp_path)}, "big.zip", (), "big.txt")
    assert ei.value.status_code == 413


# ---- 7z(系统命令) / rar(rarfile) ----

_7Z = shutil.which("7z") or shutil.which("7za")


def _make_7z(path, files):
    src = path.parent / "_src"
    for name, body in files.items():
        p = src / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body if isinstance(body, bytes) else body.encode())
    subprocess.run(
        ["7z", "a", "-bso0", "-bsp0", str(path)] + sorted(files),
        cwd=str(src),
        check=True,
        capture_output=True,
    )
    shutil.rmtree(src)
    return path


@pytest.mark.skipif(not _7Z, reason="no 7z binary")
def test_7z_listing_and_entries(tmp_path):
    _make_7z(
        tmp_path / "p.7z",
        {"README.md": "# 7z\n", "d/t.tsv": "k\tv\na\t1\n", "b.bin": b"\x00" * 300},
    )
    listing = science_fs._fs_file_payload({"dir": str(tmp_path)}, "p.7z")
    assert listing["kind"] == "archive"
    names = sorted(e["name"] for e in listing["entries"])
    assert names == ["README.md", "b.bin", "d/t.tsv"]
    got = science_fs._fs_file_payload({"dir": str(tmp_path)}, "p.7z", (), "README.md")
    assert got["entryKind"] == "markdown" and "# 7z" in got["content"]
    tsv = science_fs._fs_file_payload({"dir": str(tmp_path)}, "p.7z", (), "d/t.tsv")
    assert tsv["entryKind"] == "table"
    assert (
        science_fs._fs_file_payload({"dir": str(tmp_path)}, "p.7z", (), "b.bin")[
            "binary"
        ]
        is True
    )


@pytest.mark.skipif(not _7Z, reason="no 7z binary")
def test_7z_missing_dir_and_dash_names(tmp_path):
    _make_7z(tmp_path / "p.7z", {"a.txt": "A\n"})
    with pytest.raises(HTTPException) as ei:
        science_fs._fs_file_payload({"dir": str(tmp_path)}, "p.7z", (), "nope")
    assert ei.value.status_code == 404
    with pytest.raises(HTTPException) as ei2:
        science_fs._fs_file_payload({"dir": str(tmp_path)}, "p.7z", (), "-x")
    assert ei2.value.status_code == 400


@pytest.mark.skipif(not _7Z, reason="no 7z binary")
def test_7z_corrupt_reports_note(tmp_path):
    p = tmp_path / "broken.7z"
    p.write_bytes(b"7z\xbc\xaf\x27\x1c nope")
    payload = science_fs._fs_file_payload({"dir": str(tmp_path)}, "broken.7z")
    assert payload["binary"] is True and "无法读取" in payload["note"]


@pytest.mark.skipif(not _7Z, reason="no 7z binary")
def test_7z_stream_read_stops_at_limit(tmp_path, monkeypatch):
    # 声称很大的条目: 只读上限字节就关管道, 不会把整个条目解完
    _make_7z(tmp_path / "p.7z", {"big.txt": "x" * 3_000_000})
    monkeypatch.setattr(science_fs, "_FS_TEXT_MAX", 4096)
    got = science_fs._fs_file_payload({"dir": str(tmp_path)}, "p.7z", (), "big.txt")
    assert len(got["content"]) == 4096
    assert got["truncated"] is True


def test_7z_recognition_requires_binary(tmp_path, monkeypatch):
    monkeypatch.setattr(science_fs, "_SEVEN_ZIP_BIN", "")
    assert science_fs._fs_file_kind("a.7z") == ("text", "")
    if _7Z:
        monkeypatch.setattr(science_fs, "_SEVEN_ZIP_BIN", _7Z)
        assert science_fs._fs_file_kind("a.7z") == ("archive", "7z")


# rarfile 只读不写, 宿主也没有 rar 工具造样本: 用 monkeypatch 喂一个假的 infolist,
# 直接验证 _rar_listing 对 needsTool 的判定。
def test_rar_listing_needs_tool_logic(tmp_path, monkeypatch):
    class Info:
        def __init__(self, ct):
            self.filename = "a.txt"
            self.file_size = 3
            self.compress_size = 3
            self.compress_type = ct
            self.date_time = (2026, 12, 8, 10, 30, 0)

        def is_dir(self):
            return False

    class RF:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def infolist(self):
            return [Info(0x30), Info(0x35)]  # 一个 store, 一个压缩

    monkeypatch.setattr(
        science_fs, "_rarfile", type("M", (), {"RarFile": RF, "tool_setup": lambda: ""})
    )
    listing = science_fs._rar_listing(str(tmp_path / "x.rar"))
    assert listing["needsTool"] is True  # 有压缩条目且无外部工具
    assert [e["name"] for e in listing["entries"]] == ["a.txt", "a.txt"]
    monkeypatch.setattr(science_fs._rarfile, "tool_setup", lambda: "unrar")
    assert science_fs._rar_listing(str(tmp_path / "x.rar"))["needsTool"] is False


def test_rar_recognition_requires_lib(tmp_path, monkeypatch):
    monkeypatch.setattr(science_fs, "_rarfile", None)
    assert science_fs._fs_file_kind("a.rar") == ("text", "")


# ---- 序列文件(fasta / fastq / genbank): 归为 sequence, 探测分子类型, 给统计 ----

_SEQ_CASES = [
    ("g.fna", ">vb\nATGCAAACGTTACGTAGCTACGTACGTAG\n", "dna", 1, 29),
    ("p.faa", ">p\nMSKGEELFTGVVPILVELDGDVNNGHKFSVS\n", "protein", 1, 31),
    ("r.fa", ">r\nAUGCAAACGUUACGUAGCUACGUACGUAG\n", "rna", 1, 29),
]


@pytest.mark.parametrize("name,text,mol,nrec,nres", _SEQ_CASES)
def test_sequence_kinds_and_molecule(tmp_path, name, text, mol, nrec, nres):
    p = tmp_path / name
    p.write_text(text)
    assert science_fs._fs_file_kind(name) == ("sequence", name.rsplit(".", 1)[-1])
    payload = science_fs._fs_file_payload({"dir": str(tmp_path)}, name)
    assert payload["kind"] == "sequence"
    assert payload["molecule"] == mol
    assert payload["stats"]["records"] == nrec
    assert payload["stats"]["residues"] == nres


def test_sequence_gc_only_for_nucleic(tmp_path):
    (tmp_path / "a.fna").write_text(">a\nATGC\n")
    (tmp_path / "b.faa").write_text(">b\nMSKG\n")
    dna = science_fs._fs_file_payload({"dir": str(tmp_path)}, "a.fna")
    prot = science_fs._fs_file_payload({"dir": str(tmp_path)}, "b.faa")
    assert dna["stats"]["gc"] == 50.0
    assert "gc" not in prot["stats"]


def test_fastq_molecule_ignores_quality_lines(tmp_path):
    # 质量行是 IIII... / FFFF..., 字母表与蛋白重叠; 必须按 4 行一组只看序列行
    fq = "".join(f"@r{i}\nACGTACGTAC\n+\nIIIIIIIIII\n" for i in range(3))
    (tmp_path / "r.fastq").write_text(fq)
    payload = science_fs._fs_file_payload({"dir": str(tmp_path)}, "r.fastq")
    assert payload["molecule"] == "dna"
    assert payload["stats"]["reads"] == 3
    assert payload["stats"]["readLen"] == 10
    assert payload["stats"]["residues"] == 30


def test_fastq_gz_inherits_sequence_kind(tmp_path):
    import gzip

    fq = "@r1\nACGTACGTACGT\n+\nIIIIIIIIIIII\n"
    (tmp_path / "r.fastq.gz").write_bytes(gzip.compress(fq.encode()))
    payload = science_fs._fs_file_payload({"dir": str(tmp_path)}, "r.fastq.gz")
    assert payload["kind"] == "compressed"
    assert payload["innerKind"] == "sequence"
    assert payload["innerMolecule"] == "dna"
    assert payload["innerStats"]["reads"] == 1


def test_genbank_sequence_lines_and_stats(tmp_path):
    gb = (
        "LOCUS       test                100 bp    DNA\n"
        "DEFINITION  a test record\n"
        "ORIGIN      \n"
        "        1 atgcaaacgt tacgtagcta cgtacgtacg\n"
        "       41 tagctagcta gcatcgatcg\n"
        "//\n"
    )
    (tmp_path / "t.gb").write_text(gb)
    payload = science_fs._fs_file_payload({"dir": str(tmp_path)}, "t.gb")
    assert payload["kind"] == "sequence"
    assert payload["molecule"] == "dna"
    assert payload["stats"]["records"] == 1
    assert payload["stats"]["residues"] == 50


def test_plain_text_not_sequence(tmp_path):
    (tmp_path / "n.txt").write_text("hello\n")
    assert (
        science_fs._fs_file_payload({"dir": str(tmp_path)}, "n.txt")["kind"] == "text"
    )


def test_sequence_binary_guard(tmp_path):
    (tmp_path / "x.fna").write_bytes(b"\x00\x01\x02" * 100)
    payload = science_fs._fs_file_payload({"dir": str(tmp_path)}, "x.fna")
    assert payload["binary"] is True
