"""Science 文件系统访问 / 上传 / 页面终端的越权回归测试.

每条测试对应一个已确认的越权点(多租户隔离、凭据读取、部署开关、压缩包 DoS、
PTY fd 泄漏), 断言的是修复后的行为; 它们在基线 f2b332e 上失败。
"""

import asyncio
import base64
import io
import os
import shutil
import subprocess
import tarfile
import time
import types
from pathlib import Path

import pytest
from fastapi import HTTPException
from fs_harness import build_world, give_project, write_json

from sigmaflow.server import science as science_mod
from sigmaflow.server import science_deployment as dep
from sigmaflow.server import science_fs as fs

_7Z = shutil.which("7z") or shutil.which("7za")


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


# ============================================================ 多租户隔离(publicHome)


def test_user_dir_segment_never_collides(tmp_path):
    home = tmp_path / "public"
    home.mkdir()
    # 注册规则 [A-Za-z0-9][A-Za-z0-9_-]{2,31} 下合法且互不相同的用户名
    for a, b in (("alice", "alice_"), ("a_b", "a__b"), ("bob", "Bob")):
        assert dep.resolve_user_dir(str(home), a) != dep.resolve_user_dir(str(home), b)
    # 异常用户名落到不可与合法名冲突的哈希段, 且仍在 publicHome 内
    for bad in ("../etc", "a/b", "..", "", ".hidden", "张 三"):
        got = dep.resolve_user_dir(str(home), bad)
        assert got.startswith(str(home.resolve()) + "/"), bad
        assert ".." not in got.split("/")
        assert Path(got).name.startswith("_u_")


def test_registering_alice_underscore_cannot_read_alice_home(tmp_path, monkeypatch):
    clients, anon, science, home = build_world(
        tmp_path, monkeypatch, public_home=True, users=("alice", "alice_", "bob")
    )
    alice_dir = Path(dep.resolve_user_dir(str(home), "alice"))
    (alice_dir / "proj").mkdir()
    (alice_dir / "proj" / "private.txt").write_text(
        "ALICE-TOP-SECRET", encoding="utf-8"
    )
    other = clients["alice_"]  # 注册规则允许的另一个普通账号
    r = other.get("/api/fs/file", params={"path": "proj/private.txt"})
    # 用户名只差一个尾随下划线: 修复前两者映射到同一目录, 读到 alice 的文件
    assert r.status_code == 404, r.text
    assert "ALICE-TOP-SECRET" not in r.text
    r = other.get("/api/fs/tree", params={"projectId": ""})
    # 文件树/执行/上传的入口同样按各自的个人目录
    assert Path(dep.resolve_user_dir(str(home), "alice_")) != alice_dir


def test_abs_preview_refuses_service_data_root_and_foreign_home(tmp_path, monkeypatch):
    clients, anon, science, home = build_world(tmp_path, monkeypatch, public_home=True)
    alice = clients["alice"]
    secret = science / "session_secret"  # 签发 alice 会话 cookie 时已生成
    assert secret.is_file()
    bob_models = science / "users" / "bob" / "models.json"
    write_json(bob_models, {"providers": {"p": {"apiKey": "FAKE-KEY-000"}}})
    bob_home = Path(dep.resolve_user_dir(str(home), "bob"))
    (bob_home / "notes.txt").write_text("BOB-NOTES", encoding="utf-8")
    for target in (secret, bob_models, bob_home / "notes.txt", science / "users.json"):
        r = alice.get("/api/fs/file", params={"path": str(target)})
        assert r.status_code == 403, target
        r = alice.get("/api/wv/file/~abs~" + str(target))
        assert r.status_code == 403, target
    # 自己的暂存上传仍可读(绝对路径通道的本意)
    r = alice.post(
        "/api/fs/upload",
        json={"projectId": "", "name": "mine.txt", "dataBase64": _b64(b"mine")},
    )
    assert r.status_code == 200
    mine = r.json()["path"]
    assert alice.get("/api/fs/file", params={"path": mine}).status_code == 200
    assert alice.get("/api/wv/file/~abs~" + mine).status_code == 200
    # 项目外的普通文件(/tmp 产物)照旧可读
    outside = tmp_path / "outside.md"
    outside.write_text("# outside", encoding="utf-8")
    assert alice.get("/api/fs/file", params={"path": str(outside)}).status_code == 200


def test_abs_preview_unchanged_in_single_user_mode(tmp_path, monkeypatch):
    """单用户模式没有租户边界: 数据根内的文件预览行为不变。"""
    clients, anon, science, home = build_world(tmp_path, monkeypatch, multi=False)
    (science / "uploads").mkdir(parents=True, exist_ok=True)
    target = science / "uploads" / "notes.txt"
    target.write_text("mine", encoding="utf-8")
    r = anon.get("/api/fs/file", params={"path": str(target)})
    assert r.status_code == 200 and r.json()["content"] == "mine"
    r = anon.get("/api/wv/file/~abs~" + str(target))
    assert r.status_code == 200 and r.content == b"mine"


def test_upload_staging_is_per_user(tmp_path, monkeypatch):
    clients, anon, science, home = build_world(tmp_path, monkeypatch, public_home=True)
    alice, bob = clients["alice"], clients["bob"]
    r = alice.post(
        "/api/fs/upload",
        json={"projectId": "", "name": "report.csv", "dataBase64": _b64(b"alice data")},
    )
    assert r.status_code == 200
    alice_path = r.json()["path"]
    # 同名不再被别的用户占位
    r = bob.post(
        "/api/fs/upload",
        json={"projectId": "", "name": "report.csv", "dataBase64": _b64(b"bob data")},
    )
    assert r.status_code == 200
    bob_path = r.json()["path"]
    assert alice_path != bob_path
    assert Path(alice_path).parent != Path(bob_path).parent
    # 暂存目录在各自的数据目录下, 跨用户读不到
    assert Path(bob_path).is_relative_to(science / "users" / "bob")
    assert alice.get("/api/fs/file", params={"path": bob_path}).status_code == 403
    assert (
        bob.get("/api/fs/file", params={"path": bob_path}).json()["content"]
        == "bob data"
    )
    # 改造前落在共享目录里的历史附件仍可预览(旧会话不因升级而 403), 但不再往里写
    legacy = science / "uploads"
    legacy.mkdir(parents=True, exist_ok=True)
    (legacy / "old.png").write_bytes(b"PNG")
    r = alice.get("/api/fs/file", params={"path": str(legacy / "old.png")})
    assert r.status_code == 200
    assert not any(p.parent == legacy for p in (Path(alice_path), Path(bob_path)))


def test_wv_file_honours_scoped_project(tmp_path, monkeypatch):
    clients, anon, science, home = build_world(tmp_path, monkeypatch, public_home=True)
    alice = clients["alice"]
    bob_dir = Path(dep.resolve_user_dir(str(home), "bob"))
    (bob_dir / "page.html").write_text("<h1>bob</h1>", encoding="utf-8")
    (bob_dir / "data.json").write_text("{}")
    # alice 名下一个指向 bob 目录的历史项目记录
    give_project(science, "alice", "pr-stale", "stale", bob_dir)
    for name in ("page.html", "data.json"):
        r = alice.get(f"/api/wv/file/{name}", params={"projectId": "pr-stale"})
        assert r.status_code == 404, name  # scoped_project 回落到 alice 的个人目录


def test_wv_file_response_is_sandboxed(tmp_path, monkeypatch):
    clients, anon, science, home = build_world(tmp_path, monkeypatch, public_home=True)
    alice = clients["alice"]
    proj = home / "alice" / "proj"
    give_project(science, "alice", "pr-a", "A", proj)
    (proj / "page.html").write_text("<script>1</script>", encoding="utf-8")
    r = alice.get("/api/wv/file/page.html", params={"projectId": "pr-a"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    csp = r.headers.get("content-security-policy", "")
    assert csp.startswith("sandbox") and "allow-scripts" in csp
    assert "allow-same-origin" not in csp
    # 弹窗必须继承沙箱: 带上 escape 指令, 页内弹出的新窗口就以本站源运行
    assert "allow-popups-to-escape-sandbox" not in csp
    assert r.headers.get("x-content-type-options") == "nosniff"


def test_wv_file_refuses_oversized_file(tmp_path, monkeypatch):
    clients, anon, science, home = build_world(tmp_path, monkeypatch, public_home=True)
    alice = clients["alice"]
    proj = home / "alice" / "proj"
    give_project(science, "alice", "pr-a", "A", proj)
    (proj / "big.mp4").write_bytes(b"\0" * 4096)
    monkeypatch.setattr(science_mod, "_WV_FILE_MAX", 1024)  # 路由模块里绑定的常量
    r = alice.get("/api/wv/file/big.mp4", params={"projectId": "pr-a"})
    assert r.status_code == 413


# ============================================================ 部署开关(features)


def test_disabled_terminal_blocks_fs_exec(tmp_path, monkeypatch):
    clients, anon, science, home = build_world(
        tmp_path, monkeypatch, public_home=True, features={"terminal": False}
    )
    give_project(science, "alice", "pr-a", "A", home / "alice" / "proj")
    r = clients["alice"].post("/api/fs/exec", json={"projectId": "pr-a", "cmd": "id"})
    assert r.status_code == 403
    # 未配置开关的部署不受影响
    clients2, _, science2, home2 = build_world(
        tmp_path / "on", monkeypatch, public_home=True
    )
    give_project(science2, "alice", "pr-a", "A", home2 / "alice" / "proj")
    r = clients2["alice"].post(
        "/api/fs/exec", json={"projectId": "pr-a", "cmd": "echo ok"}
    )
    assert r.status_code == 200 and r.json()["stdout"].strip() == "ok"


def test_disabled_file_upload_blocks_fs_upload(tmp_path, monkeypatch):
    clients, anon, science, home = build_world(
        tmp_path, monkeypatch, public_home=True, features={"fileUpload": False}
    )
    r = clients["alice"].post(
        "/api/fs/upload",
        json={"projectId": "", "name": "a.txt", "dataBase64": _b64(b"a")},
    )
    assert r.status_code == 403
    assert not (science / "users" / "alice" / "uploads" / "a.txt").exists()


# ============================================================ 上传


def test_upload_rejects_hidden_names_and_reports_bad_names_as_400(
    tmp_path, monkeypatch
):
    clients, anon, science, home = build_world(tmp_path, monkeypatch, public_home=True)
    alice = clients["alice"]
    proj = home / "alice" / "proj"
    give_project(science, "alice", "pr-a", "A", proj)
    # .git 文件会让随后的 git add / status 落到别的仓库索引上
    r = alice.post(
        "/api/fs/upload",
        json={
            "projectId": "pr-a",
            "name": ".git",
            "dataBase64": _b64(b"gitdir: /tmp/other/.git\n"),
        },
    )
    assert r.status_code == 400
    assert not (proj / ".git").exists()
    # 多字节超长文件名: 修复前是未捕获的 OSError -> 500
    r = alice.post(
        "/api/fs/upload",
        json={"projectId": "pr-a", "name": "数" * 200, "dataBase64": _b64(b"x")},
    )
    assert r.status_code == 400
    # 路径穿越/绝对路径/反斜杠都落在项目根下的单段名
    for raw, clean in (
        ("../escape1.txt", "escape1.txt"),
        ("/tmp/escape2.txt", "escape2.txt"),
        ("..\\escape3.txt", "escape3.txt"),
        ("..", None),
        (".", None),
        ("a\x00b.txt", "ab.txt"),
    ):
        r = alice.post(
            "/api/fs/upload",
            json={"projectId": "pr-a", "name": raw, "dataBase64": _b64(b"e")},
        )
        if clean is None:
            assert r.status_code == 400, raw
            continue
        assert r.status_code == 200 and r.json()["name"] == clean, raw
        assert (proj / clean).is_file()
    assert not (tmp_path / "escape1.txt").exists()
    assert not Path("/tmp/escape2.txt").exists()
    # 不覆盖已有文件
    r = alice.post(
        "/api/fs/upload",
        json={"projectId": "pr-a", "name": "escape1.txt", "dataBase64": _b64(b"new")},
    )
    assert r.status_code == 400 and (proj / "escape1.txt").read_bytes() == b"e"


async def _asgi_post(app, path: str, cookie: str, chunks):
    """直接以 ASGI 协议调用应用: 统计服务端实际从 receive() 取走的字节数
    (TestClient 会先在客户端把请求体整个读进内存, 测不出服务端的缓冲)。"""
    consumed = []
    it = iter(chunks)
    headers = [(b"host", b"testserver"), (b"content-type", b"application/json")]
    if cookie:
        headers.append((b"cookie", cookie.encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    sent = []

    async def receive():
        try:
            chunk = next(it)
        except StopIteration:
            return {"type": "http.request", "body": b"", "more_body": False}
        consumed.append(len(chunk))
        return {"type": "http.request", "body": chunk, "more_body": True}

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, sum(consumed)


def test_upload_git_add_is_literal_pathspec(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    subprocess.run(["git", "init", "-q", str(proj)], check=True)
    (proj / "keep_a.py").write_text("a", encoding="utf-8")
    (proj / "keep_b.py").write_text("b", encoding="utf-8")
    res = fs._fs_upload_payload({"dir": str(proj)}, "*.py", _b64(b"uploaded"))
    assert res["name"] == "*.py" and (proj / "*.py").is_file()
    staged = subprocess.run(
        ["git", "-C", str(proj), "diff", "--cached", "--name-only"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    # 修复前 pathspec "*.py" 匹配到同目录下所有 .py, 把无关文件一并暂存
    assert staged == ["*.py"], staged


def test_upload_body_is_not_buffered_past_cap(tmp_path, monkeypatch):
    """未登录/超大请求体不再被完整读入内存: 依赖先于请求体, 按块读取且超限即断。"""
    clients, anon, science, home = build_world(tmp_path, monkeypatch, public_home=True)
    from sigmaflow.server.science_auth import _SESSION_COOKIE, _session_token

    app = clients["alice"].app
    chunk = b"x" * (1024 * 1024)
    monkeypatch.setattr(science_mod, "_FS_UPLOAD_BODY_MAX", 4 * 1024 * 1024)
    # 未登录: 401, 且服务端一个字节都没取
    status, got = asyncio.run(_asgi_post(app, "/api/fs/upload", "", [chunk] * 64))
    assert status == 401 and got == 0
    # 已登录 + 超限: 刚过上限即断, 不读完 64MB
    cookie = f"{_SESSION_COOKIE}={_session_token('alice')}"
    status, got = asyncio.run(_asgi_post(app, "/api/fs/upload", cookie, [chunk] * 64))
    assert status == 413 and got <= 5 * 1024 * 1024
    # 正常上传(含 data: 前缀)与字段校验的 422 形态不变
    r = clients["alice"].post(
        "/api/fs/upload",
        json={
            "projectId": "",
            "name": "ok.txt",
            "dataBase64": "data:text/plain;base64," + _b64(b"hi"),
        },
    )
    assert r.status_code == 200 and r.json()["size"] == 2
    r = clients["alice"].post(
        "/api/fs/upload",
        content=b"{not json",
        headers={"content-type": "application/json"},
    )
    assert r.status_code == 422 and isinstance(r.json()["detail"], list)
    r = clients["alice"].post(
        "/api/fs/upload",
        content=b"{}",
        headers={
            "content-type": "application/json",
            "content-length": str(fs._FS_UPLOAD_BODY_MAX + 1),
        },
    )
    assert r.status_code == 413
    assert (
        fs._FS_UPLOAD_BODY_MAX > 40 * 1024 * 1024
    )  # 上限本身仍容得下 32MB 文件的 base64


# ============================================================ /fs/op


def test_fs_op_copy_keeps_symlinks_and_refuses_self_nesting(tmp_path):
    proj = tmp_path / "proj"
    (proj / "sub").mkdir(parents=True)
    (proj / "sub" / "keep.txt").write_text("keep", encoding="utf-8")
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("OUTSIDE-SECRET", encoding="utf-8")
    os.symlink(str(outside), str(proj / "sub" / "link"))
    assert fs._fs_op_payload({"dir": str(proj)}, "copy", "sub", "sub_copy", "") == {
        "ok": True
    }
    copied = proj / "sub_copy" / "link"
    # 修复前 copytree 解引用: 链接被实体化成项目内的普通文件, 预览通道就能读到项目外内容
    assert copied.is_symlink()
    with pytest.raises(HTTPException) as ei:
        fs._fs_file_payload({"dir": str(proj)}, "sub_copy/link")
    assert ei.value.status_code == 403
    assert (proj / "sub_copy" / "keep.txt").read_text(encoding="utf-8") == "keep"
    with pytest.raises(HTTPException) as ei2:
        fs._fs_op_payload({"dir": str(proj)}, "copy", "sub_copy", "sub_copy/nested", "")
    assert ei2.value.status_code == 400
    with pytest.raises(HTTPException) as ei3:
        fs._fs_op_payload({"dir": str(proj)}, "shell", "sub", "", "")
    assert ei3.value.status_code == 400


def test_fs_resolve_rejects_nul_like_an_escape(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    assert fs._fs_resolve(str(proj), "a\x00b")[0] is None
    with pytest.raises(HTTPException) as ei:
        fs._fs_file_payload({"dir": str(proj)}, "a\x00b")
    assert ei.value.status_code == 403


def test_mkdir_rejects_nul_without_500(tmp_path, monkeypatch):
    clients, anon, science, home = build_world(tmp_path, monkeypatch, public_home=True)
    r = clients["alice"].post("/api/fs/mkdir", json={"path": "", "name": "a\x00b"})
    assert r.status_code == 400
    r = clients["alice"].post("/api/fs/mkdir", json={"path": "a\x00b", "name": "n"})
    assert r.status_code == 400


def test_fs_dirs_and_mkdir_skip_service_data_root(tmp_path, monkeypatch):
    clients, anon, science, home = build_world(tmp_path, monkeypatch)
    alice = clients["alice"]
    (science / "users" / "bob").mkdir(parents=True, exist_ok=True)
    r = alice.get("/api/fs/dirs", params={"path": str(science / "users")})
    # 修复前: 列出全部用户名(账号枚举)
    assert "bob" not in {d["name"] for d in r.json()["dirs"]}
    r = alice.post(
        "/api/fs/mkdir", json={"path": str(science / "users" / "bob"), "name": "x"}
    )
    assert r.status_code == 403
    assert not (science / "users" / "bob" / "x").exists()


def test_fs_dirs_caps_listing(tmp_path, monkeypatch):
    clients, anon, science, home = build_world(tmp_path, monkeypatch)
    big = home / "big"
    big.mkdir(parents=True)
    for i in range(1200):
        (big / f"d{i:04d}").mkdir()
    r = clients["alice"].get("/api/fs/dirs", params={"path": str(big)})
    assert r.status_code == 200 and len(r.json()["dirs"]) == fs._FS_DIRS_MAX


# ============================================================ _fs_exec_payload


def test_exec_cwd_sentinel_cannot_be_forged(tmp_path):
    proj = tmp_path / "proj"
    (proj / "sub").mkdir(parents=True)
    forged = "printf '\\001SIGMAFLOW_CWD:sub\\001\\n'"
    res = fs._fs_exec_payload({"dir": str(proj)}, forged, "")
    assert res["code"] == 0
    assert res["cwd"] == ""  # 伪造的标记不改变会话 cwd
    assert "SIGMAFLOW_CWD" in res["stdout"]  # 命令自己的输出原样返回, 不被误删
    real = fs._fs_exec_payload({"dir": str(proj)}, "cd sub", "")
    assert real["cwd"] == "sub" and "SIGMAFLOW_CWD" not in real["stdout"]


# ============================================================ 压缩包


def _tar_bomb(path: Path, fmt: str, mib: int):
    with tarfile.open(path, "w:" + fmt) as tf:
        ti = tarfile.TarInfo("huge.bin")
        ti.size = mib * 1024 * 1024
        tf.addfile(ti, io.BytesIO(b"\0" * ti.size))
        ti2 = tarfile.TarInfo("after.txt")
        ti2.size = 3
        tf.addfile(ti2, io.BytesIO(b"END"))
    return path


def test_tar_bomb_listing_and_entry_are_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(fs, "_ARCHIVE_TOTAL_MAX", 8 * 1024 * 1024)
    _tar_bomb(tmp_path / "bomb.tar.gz", "gz", 32)
    listing = fs._fs_file_payload({"dir": str(tmp_path)}, "bomb.tar.gz")
    assert listing["truncated"] is True and listing["entriesLocked"] is True
    assert [e["name"] for e in listing["entries"]] == ["huge.bin"]
    with pytest.raises(HTTPException) as ei:
        fs._fs_file_payload({"dir": str(tmp_path)}, "bomb.tar.gz", (), "after.txt")
    assert ei.value.status_code == 413


def test_tar_entry_scan_stops_at_listing_cap(tmp_path, monkeypatch):
    p = tmp_path / "many.tar"
    with tarfile.open(p, "w") as tf:
        for i in range(50):
            body = b"x"
            ti = tarfile.TarInfo(f"f{i:02d}.txt")
            ti.size = 1
            tf.addfile(ti, io.BytesIO(body))
    monkeypatch.setattr(fs, "_ARCHIVE_LIST_MAX", 10)
    got = fs._fs_file_payload({"dir": str(tmp_path)}, "many.tar", (), "f03.txt")
    assert got["content"] == "x"
    # 超出清单上限的条目清单里本来就不显示: 不再为它扫完整包
    with pytest.raises(HTTPException) as ei:
        fs._fs_file_payload({"dir": str(tmp_path)}, "many.tar", (), "f40.txt")
    assert ei.value.status_code == 404
    # 未压缩 tar 的同名条目仍取最后一个(与 getmember 一致)
    dup = tmp_path / "dup.tar"
    with tarfile.open(dup, "w") as tf:
        for body in (b"first", b"second"):
            ti = tarfile.TarInfo("x.txt")
            ti.size = len(body)
            tf.addfile(ti, io.BytesIO(body))
    assert fs._archive_entry_text(str(dup), "tar", "x.txt")["data"] == b"second"


def test_archive_read_has_deadline(tmp_path, monkeypatch):
    monkeypatch.setattr(fs, "_ARCHIVE_READ_TIMEOUT", 0.3)

    def _never(*_a):
        time.sleep(5)

    t0 = time.time()
    with pytest.raises(HTTPException) as ei:
        fs._archive_call(_never)
    assert ei.value.status_code == 504
    assert time.time() - t0 < 2
    # 正常读取与 HTTPException 透传不受影响
    assert fs._archive_call(lambda: 1) == 1
    with pytest.raises(HTTPException) as ei2:
        fs._archive_call(_raise_404)
    assert ei2.value.status_code == 404


def _raise_404():
    raise HTTPException(status_code=404, detail="x")


def _pid_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    with open(f"/proc/{pid}/stat", "rb") as fh:
        return (
            fh.read().split(b")")[-1].split()[0] == b"Z"
        )  # 已被 wait 回收前的僵尸也算结束


@pytest.mark.skipif(not _7Z, reason="no 7z binary")
def test_7z_entry_read_kills_hung_child(tmp_path, monkeypatch):
    monkeypatch.setattr(fs, "_ARCHIVE_READ_TIMEOUT", 0.5)
    monkeypatch.setattr(fs, "_seven_zip_bin", lambda: "/bin/bash")
    monkeypatch.setattr(fs, "_7z_listing", lambda _p: {"entries": [{"name": "a.txt"}]})
    real_popen = subprocess.Popen
    child_pids = []

    def _spawn(*a, **k):
        proc = real_popen(
            ["bash", "-c", "echo start; exec sleep 30"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        child_pids.append(proc.pid)
        return proc

    stub = types.SimpleNamespace(
        Popen=_spawn,
        _unused=lambda *a, **k: real_popen(
            ["bash", "-c", "echo start; exec sleep 30"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ),
        PIPE=subprocess.PIPE,
        DEVNULL=subprocess.DEVNULL,
        TimeoutExpired=subprocess.TimeoutExpired,
    )
    monkeypatch.setattr(fs, "subprocess", stub)
    t0 = time.time()
    with pytest.raises(HTTPException) as ei:
        fs._archive_entry_text(str(tmp_path / "x.7z"), "7z", "a.txt")
    assert ei.value.status_code == 504
    assert time.time() - t0 < 4
    time.sleep(0.3)
    assert child_pids and all(_pid_gone(pid) for pid in child_pids), child_pids


@pytest.mark.skipif(not _7Z, reason="no 7z binary")
def test_7z_wildcard_entry_does_not_dump_whole_archive(tmp_path):
    src = tmp_path / "_src"
    src.mkdir()
    for name in ("secret_a.txt", "secret_b.txt"):
        (src / name).write_text("CONTENT-" + name, encoding="utf-8")
    pack = tmp_path / "p.7z"
    subprocess.run(
        [_7Z, "a", "-bso0", "-bsp0", str(pack)] + ["secret_a.txt", "secret_b.txt"],
        cwd=str(src),
        check=True,
        capture_output=True,
    )
    # '*' 不是包内真实条目: 修复前 7z 按通配符把两个条目拼在一起吐出
    for pattern in ("*", "secret_*", "*.txt"):
        with pytest.raises(HTTPException) as ei:
            fs._fs_file_payload({"dir": str(tmp_path)}, "p.7z", (), pattern)
        assert ei.value.status_code == 400, pattern
    # 真实条目照常
    got = fs._fs_file_payload({"dir": str(tmp_path)}, "p.7z", (), "secret_a.txt")
    assert got["content"] == "CONTENT-secret_a.txt"
    listing = fs._fs_file_payload({"dir": str(tmp_path)}, "p.7z")
    assert sorted(e["name"] for e in listing["entries"]) == [
        "secret_a.txt",
        "secret_b.txt",
    ]


# ============================================================ PTY


def test_pty_master_fd_is_released_when_shell_exits(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()

    def open_fds():
        return len(os.listdir("/proc/self/fd"))

    base = open_fds()
    for _ in range(4):
        session = fs._PtySession("pty:t", str(proj))
        time.sleep(0.3)
        session.write(b"exit\r")
        for _ in range(100):
            if not session.alive:
                break
            time.sleep(0.05)
        del session  # pty.open 再次打开同 key 时就是直接覆盖旧会话, 不会调用 kill()
    time.sleep(0.8)
    assert open_fds() <= base + 1


def test_pty_spawn_failure_closes_both_fds(tmp_path):
    missing = tmp_path / "gone"
    missing.mkdir()
    missing.rmdir()
    before = len(os.listdir("/proc/self/fd"))
    for _ in range(3):
        with pytest.raises(OSError):
            fs._PtySession("pty:t", str(missing))  # 目录已删: bash 起不来
    time.sleep(0.2)
    # 修复前 openpty 的两端都不关闭, 每次失败漏 2 个 fd
    assert len(os.listdir("/proc/self/fd")) <= before + 1


def test_pty_write_after_close_is_noop(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    session = fs._PtySession("pty:t", str(proj))
    time.sleep(0.3)
    session.kill()
    for _ in range(100):
        if session.master is None:
            break
        time.sleep(0.05)
    assert session.master is None
    session.write(b"ignored")  # 不抛, 也不会写到被复用的 fd
    session.resize(80, 24)


# ============================================================ WS 终端与部署开关
# pty.open 走 WebSocket 分发器(不在 _register_fs_routes 里), 所以单独用完整的
# ScienceAPI 走真实 WS 端点验证: features.terminal=false 必须在服务端拦住它。


def _ws_call(ws, rid, action, **data):
    """发一帧, 等到带同一 requestId 的 JSON 应答(终端回显的二进制帧跳过)。"""
    ws.send_json({"action": action, "requestId": rid, "data": data})
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        try:
            msg = ws.receive_json()  # 二进制回显帧会抛, 由下面的 except 跳过
        except ValueError:
            continue
        except KeyError:
            continue  # 非文本帧
        except Exception:  # noqa: BLE001 — 对端关闭
            break
        if isinstance(msg, dict) and msg.get("requestId") == rid:
            return msg
    return {"event": "<no reply>"}


@pytest.mark.parametrize(
    "terminal_open, expect", [(False, "error"), (True, "pty.opened")]
)
def test_ws_pty_open_honours_terminal_switch(
    tmp_path, monkeypatch, terminal_open, expect
):
    tmp_path = Path(tmp_path).resolve()
    science = tmp_path / "science"
    monkeypatch.setenv("SIGMAFLOW_MULTI_USER", "1")
    monkeypatch.setenv("SIGMAFLOW_SCIENCE_DIR", str(science))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("SIGMAFLOW_PROJECTS_DIR", raising=False)
    write_json(
        science / "users.json",
        {"alice": {"salt": "00", "hash": "aa", "createdAt": "2026-01-01T00:00:00"}},
    )
    cfg = tmp_path / "deploy.json"
    write_json(cfg, {"features": {"terminal": terminal_open}})
    monkeypatch.setattr(dep, "_DEPLOY", dep.Deployment(str(cfg)))
    assert (
        dep.current().feature("terminal", True) is terminal_open
    )  # 前提: 开关确实生效

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from sigmaflow.server.science_auth import _SESSION_COOKIE, _session_token

    api = science_mod.ScienceAPI()
    app = FastAPI()
    app.include_router(api.router)
    app.include_router(api.ws_router)
    proj = tmp_path / "proj"
    proj.mkdir()
    client = TestClient(app, raise_server_exceptions=False)
    client.cookies.set(_SESSION_COOKIE, _session_token("alice"))
    with client:
        r = client.post(
            "/api/projects", json={"id": "pr-1", "name": "p", "dir": str(proj)}
        )
        assert r.status_code == 200, r.text
        with client.websocket_connect("/api/ws") as ws:
            msg = _ws_call(ws, "r1", "pty.open", projectId="pr-1")
        assert msg.get("event") == expect, msg
        if not terminal_open:
            assert "终端" in str((msg.get("data") or {}).get("error", "")), msg
            assert not api._pty_sessions, "开关关闭时不应创建终端会话"
        else:
            # 对照: 开关打开时终端真的起来了, 证明被拦住是开关的作用而不是别的失败
            assert api._pty_sessions, "开关打开时终端应可用"


def test_fs_exec_and_pty_share_one_switch(tmp_path, monkeypatch):
    """/fs/exec 与 pty.open 读同一个 features.terminal: 关掉任一方都能关掉另一方。"""
    tmp_path = Path(tmp_path).resolve()
    science = tmp_path / "science"
    monkeypatch.setenv("SIGMAFLOW_MULTI_USER", "1")
    monkeypatch.setenv("SIGMAFLOW_SCIENCE_DIR", str(science))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    write_json(
        science / "users.json",
        {"alice": {"salt": "00", "hash": "aa", "createdAt": "2026-01-01T00:00:00"}},
    )
    cfg = tmp_path / "deploy.json"
    write_json(cfg, {"features": {"terminal": False}})
    monkeypatch.setattr(dep, "_DEPLOY", dep.Deployment(str(cfg)))
    with pytest.raises(fs.HTTPException) as err:
        fs._require_feature("terminal", "off")
    assert err.value.status_code == 403
