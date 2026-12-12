"""管理后台(/api/admin)的行为契约。

覆盖: 白名单鉴权(未登录 401 / 非管理员 403 / 管理员 200)、数据看板聚合、
用户增删改、项目与会话跨用户浏览、系统信息。数据全部来自临时 science 目录,
不读真实 ~/.sigmaflow。
"""

import json
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from sigmaflow.server.science_admin_api import (
    build_admin_open_router,
    build_admin_router,
)


def _reset_auth_caches():
    """清 science_auth 的进程内缓存(底座快照 / 日志重放 / 名字集合)。

    这些缓存按文件 stat 生效, 测试共用一个进程且频繁重建临时 users.json,
    不清会读到上一个测试的账号表。
    """
    from sigmaflow.server import science_auth as auth

    auth._BASE_CACHE.update({"sig": None, "users": {}})
    auth._LOG_REPLAY.update({"sig": None, "offset": 0, "entries": []})
    auth._NAME_INDEX.update({"base_sig": None, "log_sig": None, "names": set()})


def _effective_users(root):
    """有效账号集: users.json 底座 + users.json.log 追加记录。

    账号变更走追加日志(science_auth.append_user_record), 只读底座会读到旧值
    —— 例如刚建的账号根本不在底座里。
    """
    path = root / "users.json"
    try:
        users = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        users = {}
    try:
        lines = (root / "users.json.log").read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict) or "n" not in item:
            continue
        if item.get("r") is None:
            users.pop(str(item["n"]), None)
        else:
            users[str(item["n"])] = item["r"]
    return users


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
    _reset_auth_caches()  # 上一个测试的账号表缓存不能漏进来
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
    # 与服务端同一个装配点(白名单鉴权 + 用户名参数校验), 免得测试守的契约
    # 与真实部署的依赖集合不一致。origin 校验由 science.py 注入, 这里是纯测试
    # 客户端(无 Origin 头), 不挂。
    api.include_router(build_admin_open_router())
    api.include_router(build_admin_router())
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
    # /me 是身份探测端点: 非管理员也要拿到 200 + admin:false ——
    # 前端据此决定侧栏是否显示管理入口, 返回 403 会让前端只能靠 catch 猜,
    # 且白名单读不到时管理面会"无声消失"(见 build_admin_open_router)。
    r = client.get("/api/admin/me")
    assert r.status_code == 200
    assert r.json()["admin"] is False
    # 其余端点(数据/写操作)仍然对非管理员 403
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
    assert "bob" in _effective_users(env[1])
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
    users = _effective_users(env[1])
    assert users["bob"]["hash"] != users["bob"].get("old")
    # 管理员账号不能删
    assert client.delete("/api/admin/users/boss").status_code == 400
    # 删普通账号(保留数据目录)
    assert client.delete("/api/admin/users/bob").status_code == 200
    assert "bob" not in _effective_users(env[1])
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


def test_overview_cost_summary(env):
    client, _ = env
    _login(client, "boss")
    cost = client.get("/api/admin/overview").json()["cost"]
    assert cost["totalTokens"] > 0
    assert isinstance(cost["totalCostUsd"], float)
    assert cost["models"] and "model" in cost["models"][0]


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
    api.include_router(build_admin_open_router())
    api.include_router(build_admin_router())
    client = TestClient(api)

    _login(client, "boss")
    # 没有白名单: /me 仍可访问(200), 但 admin 为 false —— 前端据此不显示入口;
    # 真正的写/数据端点照旧被 403 拦住
    r = client.get("/api/admin/me")
    assert r.status_code == 200 and r.json()["admin"] is False
    assert client.get("/api/admin/overview").status_code == 403

    _write(tmp_path / "admin.json", {"users": ["boss"]})
    assert client.get("/api/admin/me").status_code == 200


# ---------------------------------------------------------------- 访问统计


def test_access_log_aggregates_by_day(monkeypatch, tmp_path):
    """同一天多次访问: 命中数/独立 IP/状态分组/UA 分类都要累计。"""
    monkeypatch.setenv("SIGMAFLOW_SCIENCE_DIR", str(tmp_path))
    monkeypatch.setenv("SIGMAFLOW_ACCESS_LOG", "1")
    from sigmaflow.server import science_metrics as m

    log = m.AccessLog()
    log.record(
        "10.1.2.3", "/api/projects", 200, user="alice", ua="Mozilla/5.0 Chrome/120"
    )
    log.record(
        "10.1.2.3", "/api/projects", 500, user="alice", ua="Mozilla/5.0 Chrome/120"
    )
    log.record("10.9.9.9", "/science/", 200, user="", ua="curl/8.0")
    agg = log.summary(30)
    assert agg["enabled"] is True
    assert agg["totals"]["hits"] == 3
    assert agg["totals"]["ips"] == 2
    assert agg["status"]["5xx"] == 1
    assert agg["kinds"]["api"] == 2 and agg["kinds"]["page"] == 1
    top = {r["ip"]: r for r in agg["topIps"]}
    assert top["10.1.2.3"]["hits"] == 2 and top["10.1.2.3"]["errs"] == 1
    assert top["10.1.2.3"]["kind"] == "lan"
    assert sum(agg["hours"]) == 3
    assert any(u["family"] == "Chrome" for u in agg["ua"])
    # 错误路径要能被列出来(排查端点异常用)
    assert any(
        "500" in e["path"] and e["path"].endswith("/api/projects")
        for e in agg["topErrors"]
    )
    assert agg["storage"] and agg["storage"]["access.json"] >= 0
    # 落盘后能重新读回
    on_disk = json.loads((tmp_path / "access.json").read_text(encoding="utf-8"))
    assert on_disk["days"]
    assert any(d["hits"] == 3 for d in log.summary(30)["series"])


def test_access_log_disabled_switch(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGMAFLOW_SCIENCE_DIR", str(tmp_path))
    monkeypatch.setenv("SIGMAFLOW_ACCESS_LOG", "0")
    from sigmaflow.server import science_metrics as m

    log = m.AccessLog()
    log.record("10.0.0.1", "/api/x", 200)
    assert not (tmp_path / "access.json").exists()
    assert log.summary(30)["enabled"] is False


def test_client_ip_prefers_xff_only_from_local_peer():
    """直连对端是本机(反代)时信任 XFF; 公网对端伪造的 XFF 一律忽略。"""
    from sigmaflow.server import science_metrics as m

    class Req:
        def __init__(self, peer, xff=None):
            self.client = type("C", (), {"host": peer})()
            self.headers = {"x-forwarded-for": xff} if xff else {}

    assert m.client_ip(Req("127.0.0.1", "203.0.113.7, 10.0.0.1")) == "203.0.113.7"
    assert m.client_ip(Req("8.8.8.8", "1.2.3.4")) == "8.8.8.8"
    assert m.client_ip(Req("::ffff:127.0.0.1")) == "127.0.0.1"
    assert m.ip_kind("10.1.2.3") == "lan" and m.ip_kind("8.8.8.8") == "public"
    assert m.ip_kind("127.0.0.1") == "loopback"


def test_audit_appends_and_reads(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGMAFLOW_SCIENCE_DIR", str(tmp_path))
    from sigmaflow.server import science_metrics as m

    m.audit("user.create", actor="boss", target="bob")
    m.audit("project.delete", actor="boss", target="bob/pr-1", detail="x")
    events = m.audit_read(10)
    assert [e["event"] for e in events] == ["project.delete", "user.create"]
    assert events[0]["actor"] == "boss"


def test_admin_traffic_and_ops_endpoints(env):
    client, _ = env
    _login(client, "boss")
    t = client.get("/api/admin/traffic").json()
    assert "totals" in t and "series" in t
    ops = client.get("/api/admin/health").json()
    assert ops["pid"] > 0 and "disk" in ops
    assert client.get("/api/admin/audit").json()["events"] == []
    assert client.post("/api/admin/maintenance/orphans").json()["orphans"] == []
    # 首页概览把访问统计一并带出
    o = client.get("/api/admin/overview").json()
    assert "traffic" in o


# ---------------------------------------------------------------- 地理与注册曲线


def test_geo_lookup_degrades_without_db(monkeypatch, tmp_path):
    """没有 mmdb 时不报错, 只是查不到地理信息。"""
    monkeypatch.setenv("SIGMAFLOW_SCIENCE_DIR", str(tmp_path))
    monkeypatch.delenv("SIGMAFLOW_GEOIP_DB", raising=False)
    from sigmaflow.server import science_metrics as m

    m._GEO_READER = None
    m._GEO_FAILED = False
    m._GEO_CACHE.clear()
    assert m.geo_lookup("8.8.8.8") == {}
    assert m.geo_status()["available"] is False
    # 内网/本机地址不去查库
    assert m.geo_lookup("10.1.2.3") == {}
    assert m.geo_lookup("127.0.0.1") == {}


def test_registration_series_counts_by_day(env):
    client, _ = env
    _login(client, "boss")
    reg = client.get("/api/admin/overview").json()["registrations"]
    assert reg["total"] == 2
    assert len(reg["series"]) == 30
    # 两个账号写在 2026-01-01 / 01-02, 不在近 30 天内 → 窗口内为 0
    assert reg["newInWindow"] == 0
    assert all(r["count"] == 0 for r in reg["series"])
    # 累计应单调不降
    cum = [r["cumulative"] for r in reg["series"]]
    assert cum == sorted(cum)


def test_registration_series_today(tmp_path, monkeypatch):
    """今天注册的账号要落在最后一个桶里。"""
    import time as _t

    monkeypatch.setenv("SIGMAFLOW_SCIENCE_DIR", str(tmp_path))
    monkeypatch.setenv("SIGMAFLOW_ADMIN_USERS", "boss")
    stamp = _t.strftime("%Y-%m-%dT%H:%M:%S")
    _write(
        tmp_path / "users.json",
        {"boss": {"salt": "00", "hash": "aa", "createdAt": stamp}},
    )
    from sigmaflow.server.science_admin_api import _registration_series

    reg = _registration_series(30)
    assert reg["series"][-1]["count"] == 1
    assert reg["newInWindow"] == 1 and reg["peak"] == 1


def test_username_path_param_cannot_escape_users_dir(env):
    """{user} 来自 URL 路径, 编码后的 .. 不能越出 users/ 改写管理端数据。

    Starlette 的 {user} 是 str 转换器: 实测 /projects/..%2Fp1/... 解码后 user="..",
    早先 _user_root 直接 join, 读写的就成了 data_root 下的 projects.json。
    """
    client, tmp = env
    _login(client, "boss")
    # 管理端自己的 projects.json(不在 users/ 下), 穿越会改到它
    root_store = tmp / "projects.json"
    _write(
        root_store,
        {"projects": {"keep": {"id": "keep", "name": "根项目"}}, "conversations": {}},
    )
    before = root_store.read_text(encoding="utf-8")

    statuses = set()
    for evil in ("..%2F", "%2E%2E%2F", "..%2F..%2F"):
        r = client.delete(f"/api/admin/projects/{evil}keep")
        # 单段的 .. 由入口校验拒(400); 解码后带斜杠的多段由路由拒(404)。
        assert r.status_code in (400, 404), r.text[:120]
        statuses.add(r.status_code)

    assert root_store.read_text(encoding="utf-8") == before, (
        "越界请求改写了管理端 projects.json"
    )

    # 合法账号名仍按原名映射(不能被"安全化"改址, 否则找不到既有数据)
    from sigmaflow.server.science_admin_api import _user_root

    assert _user_root("alice") == str(tmp / "users" / "alice")
    assert _user_root("aGArxo_") == str(tmp / "users" / "aGArxo_")


def test_bad_user_param_rejected_at_the_route(env):
    """用户名参数在路由入口就拒掉(路径与查询两条路), 不落到拼路径的地方。

    上游校验的意义: 端点就算忘了转义, 越界名也到不了 _user_root。这里既要
    确认拒绝, 也要确认合法名照常工作 —— 校验放宽/收紧都会在这里显形。
    """
    client, tmp = env
    _login(client, "boss")
    root_store = tmp / "projects.json"
    _write(
        root_store,
        {"projects": {"keep": {"id": "keep", "name": "根项目"}}, "conversations": {}},
    )
    before = root_store.read_text(encoding="utf-8")

    # 路径参数: 编码后的 ../ 与点开头。单段由入口校验拦(400), 解码后带斜杠的
    # 多段由路由匹配拒绝(404) —— 两条路都不会到拼路径的地方。
    path_statuses = set()
    for evil in ("..%2F", "%2E%2E%2F", "..%2F..%2F", ".%2F"):
        r = client.delete(f"/api/admin/projects/{evil}keep")
        assert r.status_code in (400, 404), (evil, r.status_code, r.text[:120])
        path_statuses.add(r.status_code)
    assert 400 in path_statuses, "入口校验没有生效(全靠路由 404 挡不算)"
    # 查询参数
    for evil in ("..", "../..", "/etc", "a/../b"):
        r = client.get("/api/admin/conversations", params={"user": evil})
        assert r.status_code == 400, (evil, r.status_code, r.text[:120])
    # 用户管理端点的 {name}(单段 .. 才会进到校验; 带斜杠的形态被路由/客户端
    # 归一化后连端点都到不了)
    assert client.delete("/api/admin/users/%2E%2E").status_code == 400
    r = client.post("/api/admin/users/%2E%2E/password", json={"password": "abcdef"})
    assert r.status_code == 400, r.text[:120]

    assert root_store.read_text(encoding="utf-8") == before, "越界请求改写了管理端数据"

    # 合法名字不受影响(含尾随下划线与短横线)
    assert (
        client.get("/api/admin/conversations", params={"user": "alice"}).status_code
        == 200
    )
    assert (
        client.get("/api/admin/conversations", params={"user": "alice"}).json()["total"]
        == 1
    )
    assert client.delete("/api/admin/projects/alice/pr-a").status_code == 200


# ---------------------------------------------------------------- 边界与回显(安全回归)


def test_client_ip_trusts_xff_only_from_private_peer_ranges():
    """XFF 只在直连对端是回环/RFC1918 私网时可信: 172.32.0.0/11 等是公网段。

    原先按 "172.2"/"172.3" 前缀匹配, 把公网的 172.20-172.63 也当成反代, 这些
    地址的直连客户端伪造 X-Forwarded-For 就能改写访问统计里的来源 IP。
    """
    from sigmaflow.server import science_metrics as m

    class Req:
        def __init__(self, peer, xff=None):
            self.client = type("C", (), {"host": peer})()
            self.headers = {"x-forwarded-for": xff} if xff else {}

    for private in ("172.16.0.1", "172.20.1.5", "172.31.255.1", "::ffff:172.20.1.5"):
        assert m.client_ip(Req(private, "1.2.3.4")) == "1.2.3.4", private
    for public in ("172.15.0.1", "172.32.1.5", "172.63.0.1", "8.8.8.8"):
        assert m.client_ip(Req(public, "1.2.3.4")) == public.replace("::ffff:", ""), (
            public
        )


def test_client_ip_drops_markup_from_forwarded_for():
    """XFF 的值是对端给的任意字符串: 落盘前只留 IP 字符集, 管理页回显不带标记。"""
    from sigmaflow.server import science_metrics as m

    class Req:
        client = type("C", (), {"host": "127.0.0.1"})()
        headers = {"x-forwarded-for": "<script>alert(1)</script>"}

    out = m.client_ip(Req)
    assert out and "<" not in out and ">" not in out and "(" not in out
    assert len(out) <= 64


def test_purge_boundary_is_path_segment_based(tmp_path):
    """rmtree 前的边界判定按路径段: 同级的 users_backup 不算在 users/ 之下。"""
    from sigmaflow.server.science_admin_api import _is_under_dir

    users = tmp_path / "users"
    assert _is_under_dir(str(users / "alice"), str(users))
    assert _is_under_dir(str(tmp_path / "users_backup" / "alice"), str(users)) == ""
    assert _is_under_dir(str(users), str(users)) == ""


def test_token_listing_never_returns_short_keys_in_plaintext(monkeypatch, tmp_path):
    """列表接口的 keyHint 只给掩码: 短密钥(<=8 位)原先整串原样回显。"""
    from sigmaflow.server import science_admin as admin

    monkeypatch.setenv("SIGMAFLOW_SCIENCE_DIR", str(tmp_path))
    monkeypatch.delenv("SIGMAFLOW_MULTI_USER", raising=False)
    monkeypatch.setenv("ANYSEARCH_API_KEY", "sk-short1")  # 8 位, 原先明文回显
    # 内置 MCP 指向远端: 这里只需要 tools 模块的 env 回落值, 不联网
    (tmp_path / "mcp.json").write_text(json.dumps({"servers": {}}), encoding="utf-8")
    admin._atomic_write_json(
        admin._tokens_config_path(), {"tokens": {"sciverse": "sk-123456789"}}
    )
    rows = {r["id"]: r for r in admin._token_listing()}
    assert rows["anysearch"]["configured"] is True
    assert rows["anysearch"]["keyHint"] == "****"
    assert rows["sciverse"]["keyHint"] == "sk-1****6789"


def test_concurrent_project_deletes_keep_store_intact(env):
    """并发删除同一用户的不同项目: 各写各的临时文件, 存储永远是完整 JSON。

    原先临时文件名是固定的 projects.json.tmp, 两路并发写互相截断, 落盘可能是
    半截内容或其中一路 500。
    """
    import threading

    client, tmp = env
    _login(client, "boss")
    for round_no in range(3):
        projects = {f"pr-{i}": {"id": f"pr-{i}", "name": f"p{i}"} for i in range(6)}
        _write(
            tmp / "users" / "alice" / "projects.json",
            {"projects": projects, "conversations": {}},
        )
        statuses, errors = [], []

        def deleter(i):
            c = TestClient(client.app)
            _login(c, "boss")
            try:
                r = c.delete(f"/api/admin/projects/alice/pr-{i}")
                statuses.append((i, r.status_code))
            except Exception as err:  # noqa: BLE001
                errors.append(repr(err))

        threads = [threading.Thread(target=deleter, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == [], errors[:2]
        assert [s for _, s in sorted(statuses)] == [200] * 6, (round_no, statuses)
        store = json.loads(
            (tmp / "users" / "alice" / "projects.json").read_text(encoding="utf-8")
        )
        assert store["projects"] == {} and store["conversations"] == {}
