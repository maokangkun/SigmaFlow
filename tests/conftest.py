"""测试进程的全局隔离: 阻断 litellm 冷导入。

litellm 是重模块, 测试进程首次 import 可达分钟级(生产进程启动期已由
_litellm_warm 预热, 无此成本)。science/agent 侧模型信息查询统一走
litellm 后, 任何触发 _litellm_db() 的契约测试都会撞上冷导入; 这里注入
最小假模块并提供一个可命中的条目, 使查询走快路径且不落包内价格表文件。

注意必须是 ModuleType 实例: import 语句对 sys.modules 里的非 module
条目(SimpleNamespace 等)会退化走真实导入路径, 假注入随即失效。
"""

import os
import sys
import tempfile
import types

import pytest

# 本机若常驻 magpie 网关, 模型列表加载会自动导入它的模型(tests 跑在这台机器上
# 时就会发生)。测试进程一律关闭自动导入并把 magpie 配置目录指到不存在的位置,
# 让契约测试不依赖宿主机状态; 涉及该功能的测试自行打开并打桩。
os.environ.setdefault("SIGMAFLOW_MAGPIE_AUTO", "0")
os.environ.setdefault(
    "MAGPIE_HOME", os.path.join(tempfile.gettempdir(), "no-magpie-home-for-tests")
)

# 数据根也指到临时目录。测试进程以**宿主账号**运行, 而线上数据根(默认
# ~/.sigmaflow/science)在降权部署里属主是服务账号: session_secret 是 0600,
# 宿主账号读不出来 —— 不隔离的话, 任何碰到会话的用例都会撞上"密钥存在但读不
# 出来"的硬失败(这条硬失败是本意, 见 science_auth._probe_session_secret)。
# 用例需要自己的数据根时仍然自己 monkeypatch(优先级更高, 这里只是兜底)。
os.environ.setdefault(
    "SIGMAFLOW_SCIENCE_DIR",
    tempfile.mkdtemp(prefix="sigmaflow-test-science-"),
)


@pytest.fixture(autouse=True)
def _reset_auth_caches():
    """每个测试前清账号表缓存: 测试共用进程, 临时 users.json 会互相串。"""
    try:
        from sigmaflow.server import science_auth as auth

        auth._BASE_CACHE.update({"sig": None, "users": {}})
        auth._LOG_REPLAY.update({"sig": None, "offset": 0, "entries": []})
        # 键名随 _user_names 的缓存键走(现在是日志 stat 签名, 原先是进程内计数):
        # 清掉缓存必须把 sig 置回无效值, 否则残留的签名会遮住新数据目录。
        auth._NAME_INDEX.update({"sig": None, "names": set()})
        auth._REGISTRY_VERSION += 1
    except Exception:
        pass
    yield


@pytest.fixture(autouse=True)
def _fake_litellm(monkeypatch):
    mod = types.ModuleType("litellm")
    mod.model_cost = {
        "gpt-x": {"max_input_tokens": 258000, "input_cost_per_token": 1e-6}
    }
    monkeypatch.setitem(sys.modules, "litellm", mod)
