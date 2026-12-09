"""回归测试: Science 对话/运行/WS/虚拟环境聊天的多租户隔离与事件循环非阻塞。"""

from __future__ import annotations

import json
import socket
import threading
import time

import pytest
import requests
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from sigmaflow.server import science as S
from sigmaflow.server.mods import MODS, EnvSpec
from sigmaflow.server.patenv import (
    HUB as PAT_HUB,
    PATIENT_PROJECT_ID,
    PATIENT_PROJECT_NAME,
    patient_agent_prompt,
)
from sigmaflow.server.science_auth import (
    _SESSION_COOKIE,
    _hash_password,
    _session_token,
    _user_names,
    append_user_record,
)
from sigmaflow.server.science_common import _current_user, _multi_user


def _seed_user(root, user, *, projects=None, conversations=None, models=None):
    udir = root / "users" / user
    udir.mkdir(parents=True, exist_ok=True)
    if projects is not None or conversations is not None:
        (udir / "projects.json").write_text(
            json.dumps(
                {"projects": projects or {}, "conversations": conversations or {}},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    if models is not None:
        (udir / "models.json").write_text(
            json.dumps(models, ensure_ascii=False), encoding="utf-8"
        )
    (udir / ".ready").write_text("ok", encoding="utf-8")


@pytest.fixture()
def multi_app(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGMAFLOW_SCIENCE_DIR", str(tmp_path))
    monkeypatch.setenv("SIGMAFLOW_MULTI_USER", "1")
    monkeypatch.delenv("SIGMAFLOW_ADMIN_USERS", raising=False)
    if MODS.envs.get("patenv") is None:
        MODS.envs.register(
            EnvSpec(
                hub=PAT_HUB,
                prefix="patenv",
                page_title="虚拟患者",
                project_id=PATIENT_PROJECT_ID,
                project_name=PATIENT_PROJECT_NAME,
                project_description="d",
                project_tags=[],
                project_icon="patient",
                prompt_fn=patient_agent_prompt,
                owner="core",
            )
        )
    api = S.ScienceAPI()
    app = FastAPI()
    app.include_router(api.router)
    app.include_router(api.ws_router)
    app.include_router(api.mcp_router)
    return api, app, tmp_path


def _token(user: str) -> str:
    """已登录用户的会话令牌。

    会话校验现在还要求"账号仍然存在"(被删除账号的旧令牌必须失效), 所以先把这个
    用户写进账号表再签令牌 —— 否则令牌会被当作已删除账号而拒绝(401)。
    """
    if user not in _user_names():
        salt = b"\x00" * 16
        append_user_record(
            user, {"salt": salt.hex(), "hash": _hash_password("pw-" + user, salt)}
        )
    return _session_token(user)


def _client(app, user=None):
    c = TestClient(app)
    if user:
        c.cookies.set(_SESSION_COOKIE, _token(user))
    return c


def test_ws_run_control_and_get_enforce_owner_without_dropping_socket(multi_app):
    """V1: 多用户模式下 WS run.control 不能控制他人 run; run.get/subscribe 返回 error 帧而非断连。"""
    _api, app, _tmp = multi_app
    alice = _client(app, "alice")
    bob = _client(app, "bob")

    r = alice.post(
        "/api/runs", json={"prompt": "alice demo", "steps": [{"title": "s1"}]}
    )
    assert r.status_code == 200
    rid = r.json()["id"]

    with bob.websocket_connect("/api/ws") as ws:
        ws.send_json(
            {
                "action": "run.control",
                "requestId": 1,
                "data": {"id": rid, "control": "cancel"},
            }
        )
        resp_ctl = ws.receive_json()
        assert resp_ctl["event"] == "error"
        assert resp_ctl["requestId"] == 1

        # 连接仍存活, run.get / run.subscribe 同样返回 error 帧而不是抛 HTTPException 断连
        ws.send_json({"action": "run.get", "requestId": 2, "data": {"id": rid}})
        resp_get = ws.receive_json()
        assert resp_get["event"] == "error"
        assert resp_get["requestId"] == 2

        ws.send_json({"action": "run.subscribe", "requestId": 3, "data": {"id": rid}})
        resp_sub = ws.receive_json()
        assert resp_sub["event"] == "error"
        assert resp_sub["requestId"] == 3

        # 合法动作仍可继续
        ws.send_json({"action": "ping", "requestId": 4})
        assert ws.receive_json()["event"] == "pong"

    # alice 的 run 未被 bob 取消
    assert alice.get(f"/api/runs/{rid}").json()["status"] == "running"


def test_env_chat_worker_thread_preserves_current_user(multi_app, monkeypatch):
    """V2: /{prefix}/chat 后台线程必须继承请求用户 ContextVar, 不能回落到服务 OS 账号。"""
    _api, app, tmp_path = multi_app
    _seed_user(
        tmp_path,
        "bob",
        models={
            "providers": {
                "pv1": {
                    "id": "pv1",
                    "name": "fake",
                    "baseUrl": "http://127.0.0.1:1/v1",
                    "apiKey": "sk-test-fake",
                }
            },
            "models": {
                "m1": {
                    "id": "m1",
                    "providerId": "pv1",
                    "model": "fake-model",
                    "isDefault": True,
                }
            },
        },
    )
    seen = {}

    def _fake_run(*_args, **_kwargs):
        seen["user"] = _current_user()
        seen["multi"] = _multi_user()
        return "ok", {}

    monkeypatch.setattr(S, "_run_agent_chat", _fake_run)
    bob = _client(app, "bob")
    r = bob.post("/api/patenv/chat", json={"conversationId": "", "text": "hello"})
    assert r.status_code == 200
    assert seen == {"user": "bob", "multi": True}


def test_save_conversation_does_not_block_event_loop(multi_app, monkeypatch):
    """V3: POST /api/conversations 写盘必须在工作线程执行, 不能阻塞事件循环。"""
    api, app, tmp_path = multi_app
    _seed_user(tmp_path, "alice")
    _seed_user(tmp_path, "bob")

    # 模拟重存储写盘耗时 0.4s
    orig_save = S.ScienceProjectStore._save

    entered_save = threading.Event()

    def _slow_save(self):
        entered_save.set()
        time.sleep(0.4)
        return orig_save(self)

    monkeypatch.setattr(S.ScienceProjectStore, "_save", _slow_save)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(50):
            try:
                if requests.get(base + "/api/health", timeout=1).status_code == 200:
                    break
            except Exception:
                time.sleep(0.05)

        alice_s = requests.Session()
        alice_s.cookies.set(_SESSION_COOKIE, _token("alice"))

        save_done = threading.Event()

        def _do_save():
            r = alice_s.post(
                base + "/api/conversations", json={"title": "slow"}, timeout=10
            )
            assert r.status_code == 200
            save_done.set()

        t_save = threading.Thread(target=_do_save)
        t_save.start()
        assert entered_save.wait(timeout=5), "save did not enter _slow_save"

        t0 = time.perf_counter()
        r_health = requests.get(base + "/api/health", timeout=5)
        elapsed = time.perf_counter() - t0
        assert r_health.status_code == 200
        # 若 save 阻塞事件循环, health 至少会等满 ~0.35s; 移到线程后应在 150ms 内返回
        assert elapsed < 0.2, f"event loop blocked: /api/health took {elapsed:.3f}s"
        t_save.join(timeout=5)
        assert save_done.is_set()
    finally:
        server.should_exit = True
        th.join(timeout=5)
