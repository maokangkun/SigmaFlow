"""管理后台(/api/admin)的行为契约。

覆盖: 白名单鉴权(未登录 401 / 非管理员 403 / 管理员 200)、数据看板聚合、
用户增删改、项目与会话跨用户浏览、系统信息。数据全部来自临时 science 目录,
不读真实 ~/.sigmaflow。
"""

import json
import time

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient

from sigmaflow.server.science_admin_api import admin_gate, register_admin_routes


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGMAFLOW_MULTI_USER", "1")
    monkeypatch.setenv("SIGMAFLOW_SCIENCE_DIR", str(tmp_path))
    monkeypatch.setenv("SIGMAFLOW_ADMIN_USERS", "boss")

    users = {
        "boss": {"salt": "00", "hash": "aa", "createdAt": "2026-01-01T00:00:00"},
        "alice": {"salt": "00", "hash": "bb", "createdAt": "2026-01-02T00:00:00"},
    }
    _write(tmp_path / "users.json", users)
    # alice 的数据: 一个项目 + 一个带 token 的会话
    now = int(time.time() * 1000)
    _write(
        tmp_path / "users" / "alice" / "projects.json",
        {
            "projects": {
                "pr-a": {
                    "id": "pr-a",
                    "name": "alice 项目",
                    "createdAt": now,
                    "updatedAt": now,
                }
            },
            "conversations": {
                "run-a": {
                    "id": "run-a",
                    "title": "alice 的会话",
                    "projectId": "pr-a",
                    "createdAt": now,
                    "updatedAt": now,
                    "content": [
                        {"role": "user", "content": "hi", "at": "2026-12-05T01:00:00Z"},
                        {
                            "role": "assistant",
                            "content": "yo",
                            "at": "2026-12-05T01:00:05Z",
                            "promptTokens": 100,
                            "tokens": 20,
                            "model": "m-1",
                            "tools": [{"name": "read_file"}],
                        },
                    ],
                }
            },
        },
    )
    _write(
        tmp_path / "users" / "alice" / "models.json",
        {
            "providers": {
                "pv1": {
                    "id": "pv1",
                    "name": "本地网关",
                    "baseUrl": "http://127.0.0.1:1/v1",
                }
            },
            "models": {},
        },
    )

    api = FastAPI()
    router = APIRouter(prefix="/api/admin", dependencies=[Depends(admin_gate)])
    register_admin_routes(router)
    api.include_router(router)
    return TestClient(api), tmp_path


def _login(client, name):
    from sigmaflow.server.science_auth import _SESSION_COOKIE, _session_token

    client.cookies.set(_SESSION_COOKIE, _session_token(name))
    return client


def test_requires_login(env):
    client, _ = env
    assert client.get("/api/admin/me").status_code == 401
    assert client.get("/api/admin/overview").status_code == 401
    assert client.get("/api/admin/users").status_code == 401


def test_non_admin_forbidden(env):
    client, _ = env
    _login(client, "alice")
    r = client.get("/api/admin/me")
    assert r.status_code == 403
    assert "不是管理员" in r.text
    for path in (
        "/api/admin/overview",
        "/api/admin/users",
        "/api/admin/projects",
        "/api/admin/conversations",
        "/api/admin/system",
    ):
        assert client.get(path).status_code == 403, path


def test_admin_me_and_overview(env):
    client, _ = env
    _login(client, "boss")
    me = client.get("/api/admin/me").json()
    assert me["admin"] is True and me["whitelist"] == ["boss"]

    o = client.get("/api/admin/overview").json()
    assert o["totals"]["users"] == 2
    assert o["totals"]["projects"] == 1
    assert o["totals"]["conversations"] == 1
    assert o["totals"]["tokensIn"] == 100 and o["totals"]["tokensOut"] == 20
    assert o["totals"]["toolCalls"] == 1
    # 时间序列里能落到 alice 的会话那一天
    hit = [d for d in o["series"] if d["messages"]]
    assert hit and hit[-1]["tokens"] == 120
    assert any(m["model"] == "m-1" for m in o["models"])


def test_users_list_and_lifecycle(env):
    client, _ = env
    _login(client, "boss")
    rows = client.get("/api/admin/users").json()["users"]
    alice = next(r for r in rows if r["name"] == "alice")
    assert alice["projects"] == 1 and alice["conversations"] == 1
    assert alice["admin"] is False
    assert next(r for r in rows if r["name"] == "boss")["admin"] is True

    # 新建
    r = client.post(
        "/api/admin/users", json={"username": "bob", "password": "secret123"}
    )
    assert r.status_code == 200, r.text
    assert "bob" in json.loads((env[1] / "users.json").read_text(encoding="utf-8"))
    # 重名
    assert (
        client.post(
            "/api/admin/users", json={"username": "bob", "password": "secret123"}
        ).status_code
        == 409
    )
    # 非法
    assert (
        client.post(
            "/api/admin/users", json={"username": "x", "password": "secret123"}
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/admin/users", json={"username": "bob2", "password": "12"}
        ).status_code
        == 400
    )
    # 改密
    assert (
        client.post(
            "/api/admin/users/bob/password", json={"password": "another123"}
        ).status_code
        == 200
    )
    users = json.loads((env[1] / "users.json").read_text(encoding="utf-8"))
    assert users["bob"]["hash"] != users["bob"].get("old")
    # 管理员账号不能删
    assert client.delete("/api/admin/users/boss").status_code == 400
    # 删普通账号(保留数据目录)
    assert client.delete("/api/admin/users/bob").status_code == 200
    assert "bob" not in json.loads((env[1] / "users.json").read_text(encoding="utf-8"))
    assert (env[1] / "users" / "alice").is_dir()


def test_projects_and_conversations_browse(env):
    client, _ = env
    _login(client, "boss")
    projects = client.get("/api/admin/projects").json()["projects"]
    assert [p["id"] for p in projects] == ["pr-a"]
    assert projects[0]["user"] == "alice" and projects[0]["conversations"] == 1
    assert (
        client.get("/api/admin/projects", params={"q": "不存在"}).json()["projects"]
        == []
    )

    convs = client.get("/api/admin/conversations").json()
    assert convs["total"] == 1
    row = convs["conversations"][0]
    assert (
        row["user"] == "alice"
        and row["projectName"] == "alice 项目"
        and row["messages"] == 2
    )

    # 删除项目: 会话保留并转为未归属
    assert client.delete("/api/admin/projects/alice/pr-a").status_code == 200
    store = json.loads(
        (env[1] / "users" / "alice" / "projects.json").read_text(encoding="utf-8")
    )
    assert store["projects"] == {}
    assert store["conversations"]["run-a"]["projectId"] is None
    assert client.delete("/api/admin/projects/alice/pr-a").status_code == 404


def test_system_reports_storage_and_models(env):
    client, _ = env
    _login(client, "boss")
    s = client.get("/api/admin/system").json()
    assert s["accounts"] == 2 and s["multiUser"] is True
    assert s["adminUsers"] == ["boss"]
    assert s["storageBytes"] > 0 and s["storageFiles"] > 0
    mine = next(row for row in s["modelStores"] if row["user"] == "alice")
    assert mine["providers"][0]["name"] == "本地网关"


def test_whitelist_from_config_file(monkeypatch, tmp_path):
    """没配环境变量时读 admin.json; 都没有时多用户下谁都不能进。"""
    monkeypatch.setenv("SIGMAFLOW_MULTI_USER", "1")
    monkeypatch.setenv("SIGMAFLOW_SCIENCE_DIR", str(tmp_path))
    monkeypatch.delenv("SIGMAFLOW_ADMIN_USERS", raising=False)
    _write(tmp_path / "users.json", {"boss": {"salt": "00", "hash": "aa"}})

    api = FastAPI()
    router = APIRouter(prefix="/api/admin", dependencies=[Depends(admin_gate)])
    register_admin_routes(router)
    api.include_router(router)
    client = TestClient(api)

    _login(client, "boss")
    assert client.get("/api/admin/me").status_code == 403  # 没有白名单

    _write(tmp_path / "admin.json", {"users": ["boss"]})
    assert client.get("/api/admin/me").status_code == 200
