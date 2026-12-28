"""test_neuro_registry_stable_hash.py — 稳定哈希回退修复。

背景：注册表槽位耗尽后，旧实现用内置 hash() 回退（受 PYTHONHASHSEED
随机化影响，重启后同一 action/type/concept 映射到不同神经元，注册表漂移）。
修复为 md5 固定种子 _stable_hash，跨进程稳定。
"""
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.brain.neuro_registry import (
    ConceptRegistry,
    InputRegistry,
    OutputRegistry,
    _CONCEPT_START,
    _DEFAULT_TYPE_SLOTS,
    _MAX_CONCEPT_SLOTS,
    _MAX_INPUT_SLOTS,
    _MAX_OUTPUT_SLOTS,
    _stable_hash,
)


class TestStableHash:
    def test_same_input_same_output(self):
        """同一字符串稳定映射。"""
        assert _stable_hash("batch_approve", 6) == _stable_hash("batch_approve", 6)

    def test_different_strings_can_differ(self):
        """不同字符串大概率映射不同（不强制，仅 sanity）。"""
        values = {_stable_hash(f"action_{i}", 6) for i in range(20)}
        assert len(values) > 1

    def test_within_modulo(self):
        """结果在 [0, modulo) 内。"""
        for i in range(50):
            v = _stable_hash(f"type_{i}", 6)
            assert 0 <= v < 6

    def test_not_python_hash(self):
        """确认不再用内置 hash()——PYTHONHASHSEED 下应稳定。"""
        # 用 md5 固定种子，两次子进程结果应一致（内置 hash 会因随机 seed 漂移）
        import hashlib
        expected = int(hashlib.md5(b"abc").hexdigest(), 16) % 6
        assert _stable_hash("abc", 6) == expected


class TestRegistryStableFallback:
    def _fresh(self, cls, tmp_path):
        return cls(registry_path=str(tmp_path / "registry.json"))

    def test_input_exhausted_stable(self, tmp_path, monkeypatch):
        """输入槽耗尽后回退槽稳定。"""
        reg = self._fresh(InputRegistry, tmp_path)
        reg._next_slot = _MAX_INPUT_SLOTS  # 强制耗尽
        a = reg.register("very_new_type")
        b = reg.register("very_new_type")
        assert a == b
        assert 0 <= a < _DEFAULT_TYPE_SLOTS

    def test_output_exhausted_stable(self, tmp_path):
        """输出槽耗尽后仍稳定（2026-12-26 P2：不再回退到业务决策区 32-37）。

        旧行为 `return 32 + _stable_hash(action, 6)` 把新动作映射到
        32-37 六个业务决策神经元（auto_approve/reject/escalate/flag/
        no_action/chat），`_ensure_dynamic_output_neuron` 会把它们的类型
        改成 OUTPUT → 业务决策被正面污染。

        新行为：从 `_output_floor`（region 设为 num_neurons）起分配新 ID。
        稳定性仍成立（同动作 → 同 nid），但 nid 不落在 32-37。
        """
        reg = self._fresh(OutputRegistry, tmp_path)
        reg._next_slot = _MAX_OUTPUT_SLOTS
        reg._output_floor = 30000
        a = reg.register("super_new_action")
        b = reg.register("super_new_action")
        assert a == b
        assert not (32 <= a <= 37), f"nid={a} 污染业务决策区 32-37"
        assert a >= 30000, f"nid={a} 应从 floor 起分配"

    def test_concept_exhausted_stable(self, tmp_path):
        """概念槽耗尽后回退槽稳定（220+ 区间）。"""
        reg = self._fresh(ConceptRegistry, tmp_path)
        reg._next_slot = _MAX_CONCEPT_SLOTS
        a = reg.register("brand_new_concept")
        b = reg.register("brand_new_concept")
        assert a == b
        assert _CONCEPT_START <= a < _MAX_CONCEPT_SLOTS

    def test_output_fallback_within_fixed(self, tmp_path):
        """输出槽耗尽后：新动作各自独立、都不落业务决策区 32-37。

        （旧测试断言「永远在 32-37」——那是被 P2 修掉的污染 bug。）
        """
        reg = self._fresh(OutputRegistry, tmp_path)
        reg._next_slot = _MAX_OUTPUT_SLOTS
        reg._output_floor = 30000
        seen = set()
        for action in ["a", "b", "c", "d", "e", "f", "g", "h", "i", "j"]:
            nid = reg.register(action)
            assert not (32 <= nid <= 37), f"{action} → nid={nid} 落在业务区"
            assert nid not in seen, f"nid={nid} 被重复分配"
            seen.add(nid)

    def test_cross_process_stable(self, tmp_path):
        """两个独立实例对同一动作回退槽一致（模拟重启）。"""
        r1 = self._fresh(OutputRegistry, tmp_path)
        r2 = self._fresh(OutputRegistry, tmp_path)
        r1._next_slot = r2._next_slot = _MAX_OUTPUT_SLOTS
        assert r1.register("persistent_action") == r2.register("persistent_action")
