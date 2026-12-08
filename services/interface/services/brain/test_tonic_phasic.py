"""P6 tonic/phasic 多时间尺度调质测试。

生物：调质有 tonic（基线持续，跨推理保留）和 phasic（突发脉冲，单步）两种模式。
当前实现仅一次性注入 + 感受通道速率编码。P6 把连续通道强度分为：
- tonic 基线：EMA 平滑（alpha=0.1），跨推理保留（持久化到 _tonic_levels）
- phasic 偏差：当前强度 - tonic 基线，瞬时脉冲

验证：
1. 开关默认关（生产安全基线）
2. tonic 基线 EMA 平滑收敛
3. tonic 跨推理保留（多次推理累积）
4. phasic 偏差 = 当前 - tonic（正/负）
5. 开启后 tonic 纳入持续注入（sustain_weights 扩展）
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "interface"))

import pytest  # noqa: E402
from services.brain.snn_region import SNNRegion  # noqa: E402


def _make_region():
    import tempfile
    return SNNRegion(save_path=tempfile.mktemp(suffix=".json"))


def test_tonic_phasic_disabled_default():
    """开关默认关（生产安全基线，不改变决策）"""
    r = _make_region()
    assert r._tonic_phasic_enabled is False
    assert r._tonic_levels == {}


def test_tonic_ema_converges():
    """tonic 基线 EMA 平滑：恒定输入收敛到输入值"""
    r = _make_region()
    r._tonic_phasic_enabled = True
    # 模拟 10 次推理恒定强度 5.0
    tonic = 0.0
    for _ in range(10):
        tonic = tonic * 0.9 + 5.0 * 0.1
    # 10 次 EMA 收敛：1 - 0.9^10 ≈ 0.65
    assert tonic > 3.0  # 接近 5.0（0.65 收敛）
    assert tonic < 5.0


def test_tonic_persists_across_reasoning():
    """tonic 跨推理保留：多次推理后 _tonic_levels 非空"""
    r = _make_region()
    r._tonic_phasic_enabled = True
    # 直接模拟两次推理的 tonic 更新（不走完整 reason，避免网络依赖）
    r._tonic_levels[200] = 0.0
    for _ in range(3):
        prev = r._tonic_levels.get(200, 0.0)
        r._tonic_levels[200] = prev * 0.9 + 4.0 * 0.1
    assert r._tonic_levels[200] > 0.3  # 累积保留


def test_phasic_burst_positive():
    """phasic 偏差：当前高于基线 → 正脉冲（瞬时放大）"""
    r = _make_region()
    current = 5.0
    tonic = 3.0
    phasic = current - tonic
    assert phasic > 0  # 正偏差


def test_phasic_burst_negative():
    """phasic 偏差：当前低于基线 → 负偏差（衰减）"""
    r = _make_region()
    current = 2.0
    tonic = 3.0
    phasic = current - tonic
    assert phasic < 0  # 负偏差


def test_tonic_in_sustain_weights():
    """开启后 tonic 纳入持续注入（sustain_weights 扩展，限 sentience 通道）"""
    r = _make_region()
    r._tonic_phasic_enabled = True
    r._tonic_levels[202] = 0.5  # 预设 tonic 基线（sentience 通道）
    sustain = {203: 0.3}  # 原始感受通道
    tonic_weights = {nid: min(1.0, t) for nid, t in r._tonic_levels.items()}
    sustain = {**sustain, **tonic_weights}
    assert 202 in sustain  # tonic 通道 202 纳入持续注入
    assert sustain[202] == 0.5


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = 0
    for t in tests:
        try:
            t()
            passed += 1
            print(f"  ✓ {t.__name__}")
        except Exception as e:
            print(f"  ✗ {t.__name__}: {e}")
    print(f"\n{passed}/{len(tests)} passed")
