"""本机 magpie 网关自动导入的行为契约。

发现(science_magpie.catalog): 读 gateway.json 拿地址 → 根路径自报 name == "magpie"
→ /v1/models 归一化(剔除非对话模型) → 进程内缓存; 导入(ScienceModelStore.sync_magpie):
首次建服务商并导入全部模型, 之后只补新增、给旧记录补缺失元数据, 用户删掉的不加回,
删掉整个服务商等于关闭自动导入。网关一律用桩, 不依赖本机是否跑着 magpie。
"""

import json
import time

import pytest

from sigmaflow.server import science, science_magpie
from sigmaflow.server.science import ScienceModelStore

ADDR = "http://127.0.0.1:3425"
RAW_MODELS = [
    {
        "id": "pjlab/glm-5.3",
        "display_name": "GLM-5.3",
        "type": "model",
        "context_length": 1000000,
        "max_input_tokens": 1000000,
        "max_output_tokens": 131072,
        "modalities": {"input": ["text"], "output": ["text"]},
        "pricing": {"prompt": "0.0000012", "completion": "0.000004"},
        "tool_call": True,
        "reasoning": True,
    },
    {
        "id": "auto/glm-5.3-flash",
        "magpie_label": "GLM-5.3-Flash · routing group",
        "type": "model",
        "context_length": 1000000,
        "modalities": {"input": ["text", "image"], "output": ["text"]},
        "tool_call": True,
    },
    {"id": "pjlab/embed-3", "type": "embedding", "context_length": 8192},
    {"id": "pjlab/vision-only", "type": "model", "modalities": {"input": ["image"]}},
]


def _catalog(model_ids=None, addr=ADDR, available=True):
    models = [m for m in RAW_MODELS if not model_ids or m["id"] in model_ids]
    kept = [science_magpie.normalize_model(m) for m in models]
    return {
        "available": available,
        "addr": addr,
        "version": "0.1.5575",
        "models": [m for m in kept if m] if available else [],
        "error": "" if available else "未找到 magpie 网关",
    }


@pytest.fixture()
def store(tmp_path, monkeypatch):
    """开启自动导入、网关目录用桩的全新模型库。"""
    monkeypatch.setenv("SIGMAFLOW_MAGPIE_AUTO", "1")
    monkeypatch.setattr(science, "_magpie_catalog", lambda force=False: _catalog())
    monkeypatch.setattr(science_magpie, "_CACHE", {"at": 0.0, "result": None})
    return ScienceModelStore(storage_dir=str(tmp_path))


def _persisted(store) -> dict:
    return json.loads(store.path.read_text(encoding="utf-8"))


# ------------------------------------------------------------------ 发现


def test_normalize_model_keeps_chat_models_only():
    kept = [science_magpie.normalize_model(m) for m in RAW_MODELS]
    kept = [m for m in kept if m]
    assert [m["id"] for m in kept] == ["pjlab/glm-5.3", "auto/glm-5.3-flash"]
    first = kept[0]
    assert first["contextWindow"] == 1000000 and first["maxOutputTokens"] == 131072
    assert first["priceIn"] == 1.2e-6 and first["priceOut"] == 4e-6
    assert first["label"] == "GLM-5.3" and first["tools"] and first["reasoning"]
    assert kept[1]["label"] == "GLM-5.3-Flash · routing group"
    assert kept[1]["maxOutputTokens"] is None and kept[1]["priceIn"] is None


class _Reply:
    def __init__(self, payload):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_catalog_discovers_gateway_and_caches(tmp_path, monkeypatch):
    home = tmp_path / "magpie"
    home.mkdir()
    (home / "gateway.json").write_text(
        json.dumps({"addr": "127.0.0.1:3425", "pid": 1, "serves": "web"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("MAGPIE_HOME", str(home))
    monkeypatch.delenv("SIGMAFLOW_MAGPIE_URL", raising=False)
    monkeypatch.setattr(science_magpie, "_CACHE", {"at": 0.0, "result": None})
    hits = []

    def fake_urlopen(req, timeout=None):
        hits.append(req.full_url)
        if req.full_url == ADDR + "/":
            return _Reply({"name": "magpie", "version": "0.1.5575", "models": 2})
        if req.full_url == ADDR + "/v1/models":
            return _Reply({"object": "list", "data": RAW_MODELS})
        raise AssertionError(req.full_url)

    monkeypatch.setattr(science_magpie.urllib.request, "urlopen", fake_urlopen)
    found = science_magpie.catalog()
    assert found["available"] and found["addr"] == ADDR
    assert found["version"] == "0.1.5575"
    assert [m["id"] for m in found["models"]] == ["pjlab/glm-5.3", "auto/glm-5.3-flash"]
    assert len(hits) == 2
    # 15s 内再取走缓存, 不敲网关; force 才重新请求
    assert science_magpie.catalog() is found and len(hits) == 2
    science_magpie.catalog(force=True)
    assert len(hits) == 4


def test_catalog_rejects_stale_gateway_file(tmp_path, monkeypatch):
    home = tmp_path / "magpie"
    home.mkdir()
    (home / "gateway.json").write_text(
        json.dumps({"addr": "127.0.0.1:3425"}), encoding="utf-8"
    )
    monkeypatch.setenv("MAGPIE_HOME", str(home))
    monkeypatch.setattr(science_magpie, "_CACHE", {"at": 0.0, "result": None})
    monkeypatch.setattr(
        science_magpie.urllib.request,
        "urlopen",
        lambda req, timeout=None: _Reply({"name": "something-else"}),
    )
    found = science_magpie.catalog(force=True)
    assert not found["available"] and "不是 magpie 网关" in found["error"]
    # 文件没了/读不到: 直接算未检测到, 不发请求
    monkeypatch.setenv("MAGPIE_HOME", str(tmp_path / "missing"))
    monkeypatch.setattr(
        science_magpie.urllib.request,
        "urlopen",
        lambda req, timeout=None: pytest.fail("不应发起请求"),
    )
    found = science_magpie.catalog(force=True)
    assert not found["available"] and "未找到 magpie 网关" in found["error"]
    # 显式地址优先于 gateway.json
    monkeypatch.setenv("SIGMAFLOW_MAGPIE_URL", "http://gw.example:9000/")
    assert science_magpie.gateway_addr() == "http://gw.example:9000"


def test_env_switch(monkeypatch):
    monkeypatch.delenv("SIGMAFLOW_MAGPIE_AUTO", raising=False)
    assert science_magpie.auto_enabled_by_env() is True
    for value in ("0", "false", "off", "no"):
        monkeypatch.setenv("SIGMAFLOW_MAGPIE_AUTO", value)
        assert science_magpie.auto_enabled_by_env() is False
    monkeypatch.setenv("SIGMAFLOW_MAGPIE_AUTO", "1")
    assert science_magpie.auto_enabled_by_env() is True


# ------------------------------------------------------------------ 导入


def test_first_sync_imports_provider_and_all_chat_models(store):
    status = store.sync_magpie()
    assert status["enabled"] and status["available"] and status["added"] == 2
    providers = store.list_providers()
    assert len(providers) == 1
    pv = providers[0]
    assert pv["source"] == "magpie"
    assert pv["baseUrl"] == ADDR + "/v1"
    assert pv["name"] == "magpie"
    models = store.list_models()
    assert [m["model"] for m in models] == ["pjlab/glm-5.3", "auto/glm-5.3-flash"]
    glm = models[0]
    # 用户原本没有模型: 目录里第一个成为默认
    assert glm["isDefault"] is True and models[1]["isDefault"] is False
    # 网关目录自带的元数据优先于 LiteLLM 目录(这些名字 LiteLLM 不认识)
    assert glm["contextWindow"] == 1000000 and glm["maxOutputTokens"] == 131072
    assert glm["priceInUsdPerM"] == 1.2 and glm["priceOutUsdPerM"] == 4.0
    assert glm["metaSource"] == "magpie" and glm["label"] == "GLM-5.3"
    assert models[1]["maxOutputTokens"] is None and models[1]["priceInUsdPerM"] is None
    # 落盘: 服务商带 source/magpie 元数据, 开关随库保存
    data = _persisted(store)
    assert data["autoImportMagpie"] is True
    raw = data["providers"][pv["id"]]
    assert raw["source"] == "magpie" and raw["magpie"]["addr"] == ADDR
    assert raw["magpie"]["imported"] == ["auto/glm-5.3-flash", "pjlab/glm-5.3"]
    assert raw["apiKey"] == ""  # 本机网关不需要密钥


def test_sync_is_idempotent_and_throttled(store, monkeypatch):
    assert store.sync_magpie()["added"] == 2
    # 60s 内的列表加载不再碰网关(节流), 结果不变
    monkeypatch.setattr(
        science,
        "_magpie_catalog",
        lambda force=False: pytest.fail("节流期内不应取目录"),
    )
    status = store.sync_magpie()
    assert status["available"] and "added" not in status
    # 节流过期后真正同步: 没有新模型就不重复加
    monkeypatch.setattr(science, "_magpie_catalog", lambda force=False: _catalog())
    store._magpie_synced_at = time.time() - 1000
    assert store.sync_magpie()["added"] == 0
    assert len(store.models) == 2


def test_sync_adds_new_models_but_respects_user_deletions(store, monkeypatch):
    store.sync_magpie()
    glm = next(m for m in store.models.values() if m["model"] == "pjlab/glm-5.3")
    # 用户改过的上下文窗口不被网关目录覆盖
    glm["contextWindow"] = 200000
    # 用户删掉一个模型, 同时 magpie 新增一个模型
    flash_id = next(
        m["id"] for m in store.models.values() if m["model"] == "auto/glm-5.3-flash"
    )
    assert store.delete_model(flash_id) is True
    grown = _catalog(["pjlab/glm-5.3"])
    grown["models"].append(
        science_magpie.normalize_model(
            dict(RAW_MODELS[1], id="zcode/GLM-5.4", display_name="GLM-5.4")
        )
    )
    monkeypatch.setattr(science, "_magpie_catalog", lambda force=False: grown)
    status = store.sync_magpie(force=True)
    assert status["added"] == 1
    names = sorted(m["model"] for m in store.models.values())
    assert names == ["pjlab/glm-5.3", "zcode/GLM-5.4"]  # 删掉的没有回来
    assert (
        next(m for m in store.models.values() if m["model"] == "pjlab/glm-5.3")[
            "contextWindow"
        ]
        == 200000
    )
    # 删除记录保留在 imported 里, 下次同步仍然跳过
    assert store.sync_magpie(force=True)["added"] == 0


def test_sync_does_not_touch_an_existing_default(store):
    manual = store.upsert_provider(
        science.ProviderIn(name="manual", baseUrl="http://x/v1")
    )
    mine = store.upsert_model(
        science.ModelIn(providerId=manual["id"], model="mine/model", isDefault=True)
    )
    assert mine["isDefault"]
    store.sync_magpie()
    defaults = [m["model"] for m in store.models.values() if m["isDefault"]]
    assert defaults == ["mine/model"]


def test_disabled_switch_persists_and_blocks_import(store):
    store.set_magpie_auto(False)
    assert _persisted(store)["autoImportMagpie"] is False
    status = store.sync_magpie(force=True)
    assert status["enabled"] is False and status["enabledByUser"] is False
    assert store.providers == {} and store.models == {}
    # 重新打开 → 立即可导入
    store.set_magpie_auto(True)
    assert store.sync_magpie(force=True)["added"] == 2


def test_env_switch_off_wins_over_user_setting(store, monkeypatch):
    monkeypatch.setenv("SIGMAFLOW_MAGPIE_AUTO", "0")
    status = store.sync_magpie(force=True)
    assert status["disabledByEnv"] is True and status["enabled"] is False
    assert status["enabledByUser"] is True
    assert store.providers == {}


def test_deleting_the_imported_provider_turns_auto_import_off(store):
    store.sync_magpie()
    pv = store.list_providers()[0]
    assert store.delete_provider(pv["id"]) is True
    assert store.auto_import_magpie is False
    assert _persisted(store)["autoImportMagpie"] is False
    assert store.sync_magpie(force=True)["enabled"] is False
    assert store.providers == {}


def test_status_reports_detection_without_importing(store, monkeypatch):
    monkeypatch.setattr(
        science, "_magpie_catalog", lambda force=False: _catalog(available=False)
    )
    status = store.magpie_status()
    assert status == {
        "enabled": True,
        "enabledByUser": True,
        "disabledByEnv": False,
        "available": False,
        "addr": ADDR,
        "version": "0.1.5575",
        "modelCount": 0,
        "imported": 0,
        "providerId": None,
        "error": "未找到 magpie 网关",
    }
    assert store.providers == {}


def test_import_respects_model_cap(store, monkeypatch):
    monkeypatch.setattr(science, "MAX_MODELS", 1)
    assert store.sync_magpie()["added"] == 1
    assert len(store.models) == 1


def test_remote_gateway_keeps_the_plain_name(store, monkeypatch):
    # 服务商名一律 magpie(地址由 baseUrl 体现), 不按网关位置加后缀
    monkeypatch.setattr(
        science,
        "_magpie_catalog",
        lambda force=False: _catalog(["pjlab/glm-5.3"], addr="http://gw.example:9000"),
    )
    store.sync_magpie()
    pv = store.list_providers()[0]
    assert pv["name"] == "magpie"
    assert pv["baseUrl"] == "http://gw.example:9000/v1"


def test_gateway_addr_rejects_non_http_schemes(tmp_path, monkeypatch):
    """网关地址只接受 http(s): urllib 按 scheme 分发, file:// 会去读本机文件。"""
    home = tmp_path / "magpie"
    home.mkdir()
    monkeypatch.setenv("MAGPIE_HOME", str(home))
    monkeypatch.delenv("SIGMAFLOW_MAGPIE_URL", raising=False)
    for bad in ("file:///etc/passwd", "ftp://127.0.0.1/x", "javascript:alert(1)"):
        (home / "gateway.json").write_text(json.dumps({"addr": bad}), encoding="utf-8")
        assert science_magpie.gateway_addr() == "", bad
    (home / "gateway.json").write_text(
        json.dumps({"addr": "127.0.0.1:3425"}), encoding="utf-8"
    )
    assert science_magpie.gateway_addr() == "http://127.0.0.1:3425"
    # 显式环境变量同样只接受 http(s); 非法值回落到 gateway.json, 绝不原样使用
    monkeypatch.setenv("SIGMAFLOW_MAGPIE_URL", "file:///etc/passwd")
    assert science_magpie.gateway_addr() == "http://127.0.0.1:3425"
    (home / "gateway.json").write_text(
        json.dumps({"addr": "file:///etc/passwd"}), encoding="utf-8"
    )
    assert science_magpie.gateway_addr() == ""
    # 非法 scheme 直接算未检测到, 不发起任何请求
    monkeypatch.setattr(
        science_magpie.urllib.request,
        "urlopen",
        lambda req, timeout=None: pytest.fail("不应发起请求"),
    )
    found = science_magpie.catalog(force=True)
    assert not found["available"] and "未找到 magpie 网关" in found["error"]


def test_gateway_json_requires_loopback_and_blocks_metadata(tmp_path, monkeypatch):
    """gateway.json 来自本机磁盘: 只接受回环地址, 拒绝远端与云元数据地址。"""
    home = tmp_path / "magpie"
    home.mkdir()
    monkeypatch.setenv("MAGPIE_HOME", str(home))
    monkeypatch.delenv("SIGMAFLOW_MAGPIE_URL", raising=False)
    for bad in (
        "http://169.254.169.254",
        "http://evil.example:9000",
        "http://100.100.100.200",
        "http://metadata.google.internal",
    ):
        (home / "gateway.json").write_text(json.dumps({"addr": bad}), encoding="utf-8")
        assert science_magpie.gateway_addr() == "", bad
    # 回环地址正常放行
    for ok in ("127.0.0.1:3425", "http://localhost:3425", "http://[::1]:3425"):
        (home / "gateway.json").write_text(json.dumps({"addr": ok}), encoding="utf-8")
        assert science_magpie.gateway_addr() != "", ok
    # 环境变量显式指定时允许远端合法网关, 但仍拒绝云元数据地址
    monkeypatch.setenv("SIGMAFLOW_MAGPIE_URL", "http://169.254.169.254")
    (home / "gateway.json").write_text(
        json.dumps({"addr": "http://evil.example:9"}), encoding="utf-8"
    )
    assert science_magpie.gateway_addr() == ""
    monkeypatch.setenv("SIGMAFLOW_MAGPIE_URL", "http://gw.example:9000/")
    assert science_magpie.gateway_addr() == "http://gw.example:9000"
