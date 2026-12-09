"""Shared harness: mount the real Science fs routes (same assembly as the server:
``APIRouter(prefix="/api", dependencies=[Depends(_auth_http)])``) on a FastAPI
test app, with a temp science data dir, temp publicHome and logged-in cookies.
"""

import json
import os
import time
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient

from sigmaflow.server import science as S
from sigmaflow.server import science_deployment as dep
from sigmaflow.server.science_auth import _SESSION_COOKIE, _session_token


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def build_world(
    tmp_path,
    monkeypatch,
    *,
    multi=True,
    public_home=False,
    features=None,
    users=("alice", "bob"),
):
    """Returns (clients: {user: TestClient}, anon: TestClient, science_dir, home_dir)."""
    tmp_path = Path(tmp_path).resolve()  # pytest 的 tmp_path 可能是相对路径
    science = tmp_path / "science"
    monkeypatch.setenv("SIGMAFLOW_MULTI_USER", "1" if multi else "0")
    monkeypatch.setenv("SIGMAFLOW_SCIENCE_DIR", str(science))
    monkeypatch.delenv("SIGMAFLOW_PROJECTS_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # blacklist home = tmp
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
    write_json(
        science / "users.json",
        {u: {"salt": "00", "hash": "aa", "createdAt": stamp} for u in users},
    )
    home_dir = tmp_path / "public"
    cfg = {}
    if public_home:
        home_dir.mkdir(parents=True, exist_ok=True)
        cfg["files"] = {"publicHome": str(home_dir)}
    if features:
        cfg["features"] = features
    cfg_path = tmp_path / "deploy.json"
    write_json(cfg_path, cfg)
    monkeypatch.setattr(dep, "_DEPLOY", dep.Deployment(str(cfg_path)))

    api = object.__new__(S.ScienceAPI)
    api._store_cache = {}
    api.ws_router = APIRouter(prefix="/api")  # /wv/live ws route registers here
    router = APIRouter(prefix="/api", dependencies=[Depends(S._auth_http)])
    S.ScienceAPI._register_fs_routes(api, router)
    S.ScienceAPI._register_conversation_routes(api, router)
    app = FastAPI()
    app.include_router(router)
    clients = {}
    for u in users:
        c = TestClient(app, raise_server_exceptions=False)
        c.cookies.set(_SESSION_COOKIE, _session_token(u))
        clients[u] = c
    anon = TestClient(app, raise_server_exceptions=False)
    return clients, anon, science, home_dir


def give_project(science_dir, user, pid, name, dirpath, *, exists=True):
    """Seed a project row directly in the user's projects.json (simulates
    historical data / a row written before publicHome was configured)."""
    if exists:
        os.makedirs(dirpath, exist_ok=True)
    write_json(
        science_dir / "users" / user / "projects.json",
        {
            "projects": {
                pid: {
                    "id": pid,
                    "name": name,
                    "dir": str(dirpath),
                    "createdAt": 1,
                    "updatedAt": 1,
                }
            },
            "conversations": {},
        },
    )
