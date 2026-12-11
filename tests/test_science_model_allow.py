"""models.allow 白名单的三场景(补齐 cd33405 提交信息声称但缺失的单测)。

钉住的行为:
  1. 名单过滤 —— list_models 只下发名单内; magpie 导入名单外既不入库也不记 imported;
  2. 未配置(空数组视为未配置)—— 全量下发;
  3. 存量保留 —— 已入库的名单外记录不删, 移除配置即恢复全量(可逆设计)。

另钉一个已知边界: _resolve_chat 按显式 modelId 取模型**不受白名单约束**
(白名单是"收敛可见性/导入", 不是运行时强制) —— 该行为若有变, 这里会红。
"""

import json
from sigmaflow.server.science import ScienceModelStore


def _seed_magpie(found_models):
    return {
        "addr": "http://127.0.0.1:3425",
        "version": "test",
        "models": [
            {"id": name, "contextWindow": 131072, "priceIn": 1e-7}
            for name in found_models
        ],
    }


def _ids(store):
    return sorted(m["model"] for m in store.list_models())


def test_allow_list_filters_listing_and_import(tmp_path):
    store = ScienceModelStore(
        storage_dir=str(tmp_path), model_allow={"pjlab/glm-5.3", "pjlab/glm-5.3-flash"}
    )
    store._apply_magpie(
        _seed_magpie(["pjlab/glm-5.3", "pjlab/glm-5.3-flash", "auto/glm-5.3"])
    )
    # 只下发名单内
    assert _ids(store) == ["pjlab/glm-5.3", "pjlab/glm-5.3-flash"]
    # 名单外的既不入库, 也不记 imported —— 放宽名单再同步时仍是"新模型"
    stored = {m["model"] for m in store.models.values()}
    assert stored == {"pjlab/glm-5.3", "pjlab/glm-5.3-flash"}


def test_empty_allow_list_means_unconfigured(tmp_path):
    """空数组视为未配置(写错不至于清空列表): 部署层已把空折成 None, 全量。"""
    from sigmaflow.server.science_deployment import Deployment

    # 部署配置侧(吃配置文件路径): allow=[] -> None(未配置); 非空列表 -> 集合
    def _dep(cfg):
        f = tmp_path / "dep.json"
        f.write_text(json.dumps(cfg), encoding="utf-8")
        return Deployment(str(f))

    assert _dep({"models": {"allow": []}}).model_allow() is None
    assert _dep({"models": {"allow": ["a/m1"]}}).model_allow() == {"a/m1"}
    # store 侧: 未配置(默认)不过滤
    store = ScienceModelStore(storage_dir=str(tmp_path))
    assert store.model_allow is None
    store._apply_magpie(_seed_magpie(["a/m1", "b/m2"]))
    assert _ids(store) == ["a/m1", "b/m2"]


def test_stored_out_of_list_records_survive(tmp_path):
    """存量记录不删: 同一存储目录, 收紧后再放宽, 名单外模型回到列表。"""
    plain = ScienceModelStore(storage_dir=str(tmp_path))
    plain._apply_magpie(_seed_magpie(["a/m1", "b/m2"]))
    assert _ids(plain) == ["a/m1", "b/m2"]

    restricted = ScienceModelStore(storage_dir=str(tmp_path), model_allow={"a/m1"})
    assert _ids(restricted) == ["a/m1"]
    # 库里的 b/m2 仍在(可逆设计)
    assert {m["model"] for m in restricted.models.values()} == {"a/m1", "b/m2"}

    relaxed = ScienceModelStore(storage_dir=str(tmp_path))
    assert _ids(relaxed) == ["a/m1", "b/m2"]


def test_resolve_chat_by_explicit_id_is_not_filtered(tmp_path):
    """已知边界(设计取舍): 显式 modelId 绕过白名单(收敛的是可见性/导入)。

    场景是"存量记录" —— 配置收紧前已入库的 b/m2。magpie 导入被名单挡住,
    所以这里手动落一条存量记录(绕开导入), 模拟收紧前的库。"""
    from sigmaflow.server.science import _resolve_chat

    plain = ScienceModelStore(storage_dir=str(tmp_path))
    plain._apply_magpie(_seed_magpie(["a/m1", "b/m2"]))
    restricted = ScienceModelStore(storage_dir=str(tmp_path), model_allow={"a/m1"})
    out_id = next(m["id"] for m in restricted.models.values() if m["model"] == "b/m2")
    _base, _key, name = _resolve_chat(restricted, out_id)
    assert name == "b/m2"
