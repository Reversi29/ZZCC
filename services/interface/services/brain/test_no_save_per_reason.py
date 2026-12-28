"""测试「主路径不写盘」（2026-12-26）。

缺陷背景：
    SNNRegion.reason() 的主路径上有三个「ensure」函数，它们本身幂等
    （建过的神经元/连接已存在，第二次调用什么也不做），但末尾都无条件
    调 _auto_save() —— 写整网 32MB JSON。于是每轮推理都要写 2-3 次盘，
    实测 reason() 3.07s（冷 5.8s），coordinator 给 SNN 的预算是 500-800ms，
    必然超时降级 → llm_teach 拿 LLM 决策给 SNN 打标签 → 生产网络被污染。

    三个函数（都在 reason() 主路径上每轮必走）：
      _ensure_concept_channel      （_recall_struct_priors 调）
      _ensure_continuous_channels  （_continuous_weights 调）
      _ensure_sentience_channels   （_continuous_weights 调，实测 5.4s）

修复：三者都改成「只有真的新建了神经元/边才落盘」（_dirty 标志）。

测试项：
1. 三个 ensure 函数在「已就绪」的网络上不触发 _auto_save
2. 首次调用（需要新建）会触发 _auto_save
3. 幂等：连续调两次，第二次不触发
4. 修复后 reason() 主路径不写盘（端到端，走真实 reason）
5. semantic_domain 落盘节流：窗口内不写、force 写、dirty 标记正确

环境坑：必须
    cd services && PYTHONPATH=interface BRAIN_CONFIG_DIR=/tmp/brain_cfg_test \\
        python3 -m pytest interface/services/brain/test_no_save_per_reason.py -q
"""
import asyncio
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".."))

from services.brain.snn import SNN, Neuron, NeuronType  # noqa: E402
from services.brain.snn_region import SNNRegion  # noqa: E402
from services.brain import semantic_domain  # noqa: E402
from services.brain.semantic_domain import SemanticDomainLearner  # noqa: E402

_SENTIENCE_BASE = 202
_SENTIENCE_RELAY_BASE = 216
_MAG_NEURON = 200
_URGENCY_CONT_NEURON = 201


def _make_net(n=3000):
    """最小可用网络：足够容纳 sentience/continuous 通道与中继。"""
    net = SNN()
    for i in range(n):
        nt = NeuronType.INPUT if i < 200 else NeuronType.EXCITATORY
        net.neurons.append(Neuron(id=i, type=nt, threshold=1.0))
        net.out_edges[i] = []
    net.num_neurons = n
    return net


@pytest.fixture(scope="module")
def region():
    r = SNNRegion(save_path="/tmp/brain_no_save_test.json")
    r.auto_save = False
    r.probe_readonly = True
    return r


def _count_saves(region, monkeypatch):
    """把 _auto_save 换成计数器，返回 calls 列表。"""
    calls = []
    monkeypatch.setattr(region, "_auto_save", lambda *a, **k: calls.append(1))
    return calls


# ── 1/2/3. 三个 ensure 函数 ────────────────────────────────────

def test_ensure_continuous_channels_second_call_does_not_save(region, monkeypatch):
    """第一次建通道会落盘，第二次什么都不做 → 不落盘。"""
    calls = _count_saves(region, monkeypatch)
    region._ensure_continuous_channels()
    first = len(calls)
    region._ensure_continuous_channels()
    second = len(calls)
    assert first >= 1, "首次构建应落盘一次"
    assert second == first, "已就绪后再调用不应再落盘"


def test_ensure_sentience_channels_second_call_does_not_save(region, monkeypatch):
    calls = _count_saves(region, monkeypatch)
    region._ensure_sentience_channels()
    first = len(calls)
    region._ensure_sentience_channels()
    assert len(calls) == first, "已就绪后再调用不应再落盘"


def test_ensure_concept_channel_second_call_does_not_save(region, monkeypatch):
    calls = _count_saves(region, monkeypatch)
    nid1 = region._ensure_concept_channel("test_no_save_concept")
    first = len(calls)
    nid2 = region._ensure_concept_channel("test_no_save_concept")
    assert nid1 == nid2
    assert len(calls) == first, "已注册的概念再调不应再落盘"


# ── 4. 端到端：reason() 主路径不写盘 ──────────────────────────

def test_reason_main_path_does_not_auto_save(monkeypatch):
    """走真实 reason()，确认主路径（连续通道/感受通道/概念通道）不写盘。"""
    from services.brain.core import NeuralSignal

    r = SNNRegion(save_path="/tmp/brain_no_save_reason.json")
    r.auto_save = False
    r.probe_readonly = True
    sig = NeuralSignal(
        type="user_request", modality="text",
        payload={"text": "帮我算一下 1234 加 5678 等于几"},
        source="probe", urgency=50, context={},
    )
    calls = []
    orig = r._auto_save

    def _wrapped(*a, **k):
        calls.append(1)
        return orig(*a, **k)

    r._auto_save = _wrapped
    asyncio.run(r.reason(sig, {}))   # 预热：首次构建可能落盘
    calls.clear()
    asyncio.run(r.reason(sig, {}))   # 第二轮：主路径应完全不落盘
    asyncio.run(r.reason(sig, {}))
    assert calls == [], f"reason 主路径仍在写盘：{len(calls)} 次"


# ── 5. semantic_domain 落盘节流 ────────────────────────────────

def test_semantic_domain_save_throttled():
    sd = SemanticDomainLearner(None, persist_path="/tmp/sd_throttle_test.json")
    sd._struct_to_domain = {}
    sd._save_min_interval = 999.0     # 窗口很大，保证窗口内不写
    sd._last_save_ts = time.time()
    sd._save_dirty = False
    sd.save()
    assert sd._save_dirty is True, "窗口内应只置 dirty 不写盘"
    assert os.path.exists("/tmp/sd_throttle_test.json") is False, "窗口内不应真的写盘"


def test_semantic_domain_force_save_bypasses_throttle():
    sd = SemanticDomainLearner(None, persist_path="/tmp/sd_force_test.json")
    sd._save_min_interval = 999.0
    sd._last_save_ts = time.time()
    sd.save(force=True)
    assert sd._save_dirty is False
    assert os.path.exists("/tmp/sd_force_test.json"), "force=True 必须写盘"


def test_semantic_domain_save_respects_interval():
    """超过窗口后应正常写盘并清 dirty。"""
    sd = SemanticDomainLearner(None, persist_path="/tmp/sd_interval_test.json")
    sd._save_min_interval = 0.01
    sd._last_save_ts = time.time() - 10
    sd._save_dirty = True
    sd.save()
    assert sd._save_dirty is False
