"""方向1 输出槽满 fallback 修复测试。

OutputRegistry 槽满时 register() 返回 32+stable_hash（业务决策区 32-37），
会污染 auto_approve 等业务神经元。修复后 _ensure_dynamic_output_slot
检测 nid < 100 改分配 num_neurons 起的新 ID，避开业务冲突。
"""
import os, sys
import tempfile
import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)) + "/../..")
from services.brain.snn_region import SNNRegion
from services.brain.neuro_registry import OutputRegistry, _NEW_OUTPUT_START


@pytest.fixture
def region():
    tmp = tempfile.mkdtemp()
    # 小网络加速；probe 模式不写盘
    r = SNNRegion(save_path=os.path.join(tmp, "snn_network.json"))
    r.probe_readonly = True
    r.auto_save = False
    return r


def test_dynamic_output_slot_business_zone_conflict(region):
    """槽满 fallback 到业务区(32-37) 时改分配新 ID。"""
    r = region
    # 把 registry 槽塞满：next_slot 设上限，register 将 fallback
    r.output_registry._next_slot = 196  # _MAX_OUTPUT_SLOTS
    # 确保业务区神经元 32 存在（生产有）
    if 32 >= r.snn.num_neurons:
        r.snn.add_neuron(32)
    before_num = r.snn.num_neurons
    nid = r._ensure_dynamic_output_slot("batch_approve_test")
    assert nid is not None
    # 修复后：不再落在业务区 32-37
    assert not (32 <= nid <= 37), f"nid={nid} 仍落业务区"
    # 新 ID >= num_neurons（新建）
    assert nid >= before_num, f"nid={nid} < num_neurons={before_num}"
    # 神经元类型 OUTPUT
    assert r.snn.neurons[nid].neuron_type.value == "output"
    # registry 映射已覆盖
    assert r.output_registry.get("batch_approve_test") == nid


def test_dynamic_output_slot_normal_register(region):
    """槽未满时正常注册（不触发 fallback 修复）。"""
    r = region
    nid = r._ensure_dynamic_output_slot("test_action_xyz")
    assert nid is not None
    # 正常路径：从 _NEW_OUTPUT_START 起（>=100）
    assert nid >= _NEW_OUTPUT_START
    assert r.snn.neurons[nid].neuron_type.value == "output"


def test_dynamic_output_slot_idempotent(region):
    """同 action 重复调用返回同一 nid（幂等）。"""
    r = region
    nid1 = r._ensure_dynamic_output_slot("test_action_idem")
    nid2 = r._ensure_dynamic_output_slot("test_action_idem")
    assert nid1 == nid2


def test_dynamic_output_slot_existing_business_untouched(region):
    """业务决策神经元 32-37 不被改类型（fallback 修复后）。"""
    r = region
    # 槽满触发 fallback
    r.output_registry._next_slot = 196
    orig_types = {}
    for i in range(32, 38):
        if i < r.snn.num_neurons:
            orig_types[i] = r.snn.neurons[i].neuron_type
    nid = r._ensure_dynamic_output_slot("batch_approve_test2")
    assert nid is not None
    assert not (32 <= nid <= 37)
    # 业务区类型未变（除新分配 ID 外）
    for i, t in orig_types.items():
        assert r.snn.neurons[i].neuron_type == t, f"业务区 {i} 类型被改"