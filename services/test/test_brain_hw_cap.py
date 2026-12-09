"""test/test_brain_hw_cap.py — 硬件算力绑定测试（方案 B）

用户 2026-12-09：max_proliferate 不写死，动态绑定设备算力上限百分比（默认 70%）。

核心验证点：
1. compute_max_proliferate 纯函数：硬件算力 → 神经元上限映射
2. 70% 分配比例生效（基线 8核/8GB → 200 神经元 × 0.7 = 140）
3. _sync_hw_cap：探测硬件后热调整 max_proliferate
4. set_max_proliferate：下限保护 + 取整到 10
5. 算力变化时热调整（load 高→收缩，资源足→放宽）
6. 用户可调百分比（环境变量覆盖）
"""
import os
import tempfile
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

import pytest

from services.brain.snn import SNN
from services.brain.development import (
    DevelopmentDriver,
    compute_max_proliferate,
    detect_hardware,
    _HW_MIN_MAX_PROLIFERATE,
)


# ── 确定性硬件样本（模拟不同算力）──
HW_BASELINE = {"cpu_cores": 8, "mem_available_mb": 8192.0, "load_avg": 1.0}
HW_WEAK = {"cpu_cores": 2, "mem_available_mb": 2048.0, "load_avg": 4.0}
HW_STRONG = {"cpu_cores": 16, "mem_available_mb": 16384.0, "load_avg": 0.5}


def test_compute_baseline_70pct():
    """基线 8核/8GB × 70%，负载因子 0.9375 → 200×0.7×0.9375=131 → 130。"""
    cap = compute_max_proliferate(HW_BASELINE, cpu_ratio=0.7, mem_ratio=0.7)
    # 200 × 0.7 × max(0.5, 1-0.5×min(1,1/8)) = 200 × 0.7 × 0.9375 = 131.25 → 130
    assert cap == 130, f"基线 70% 应=130, got {cap}"


def test_compute_baseline_100pct():
    """基线 8核/8GB × 100%，负载因子 0.9375 → 200×0.9375=187 → 180。"""
    cap = compute_max_proliferate(HW_BASELINE, cpu_ratio=1.0, mem_ratio=1.0)
    # 200 × 1.0 × 0.9375 = 187.5 → 180
    assert cap == 180, f"基线 100% 应=180, got {cap}"


def test_compute_weak_hardware_shrinks():
    """弱硬件（2核/2GB/load4）→ 上限收缩到下限（护栏防无度膨胀）。"""
    cap = compute_max_proliferate(HW_WEAK, cpu_ratio=0.7, mem_ratio=0.7)
    # 200 × 0.175 × max(0.5, 1-0.5×min(1,4/2)) = 200 × 0.175 × 0.5 = 17.5 → 下限 40
    assert cap == _HW_MIN_MAX_PROLIFERATE, f"弱硬件应收缩到下限, got {cap}"


def test_compute_strong_hardware_expands():
    """强硬件（16核/16GB/load0.5）→ 上限放宽。"""
    cap = compute_max_proliferate(HW_STRONG, cpu_ratio=0.7, mem_ratio=0.7)
    # 200 × 1.4 × max(0.5, 1-0.5×min(1,0.5/16)) = 200 × 1.4 × 0.984 = 275.5 → 270
    assert cap == 270, f"强硬件应放宽到 270, got {cap}"


def test_compute_shortest_board_wins():
    """短板约束：CPU 富余但内存紧 → 内存决定上限。"""
    hw = {"cpu_cores": 16, "mem_available_mb": 4096.0, "load_avg": 1.0}
    cap = compute_max_proliferate(hw, cpu_ratio=0.7, mem_ratio=0.7)
    # 200 × min(1.4, 0.35) × load_factor(1/16=0.0625→0.969) = 200 × 0.35 × 0.969 = 67.8 → 60
    assert cap == 60, f"内存短板应决定上限=60, got {cap}"


def test_ratio_user_controllable():
    """用户可调百分比：70%→100% 提高上限。"""
    cap70 = compute_max_proliferate(HW_BASELINE, cpu_ratio=0.7, mem_ratio=0.7)
    cap100 = compute_max_proliferate(HW_BASELINE, cpu_ratio=1.0, mem_ratio=1.0)
    assert cap100 > cap70, "100% 应大于 70%"


def test_set_max_proliferate_floor_and_round():
    """set_max_proliferate：下限保护 + 取整到 10。"""
    snn = SNN(num_neurons=40)
    d = DevelopmentDriver(snn)
    # 低于下限 → 保底到下限
    assert d.set_max_proliferate(5) == _HW_MIN_MAX_PROLIFERATE
    # 取整到 10
    assert d.set_max_proliferate(123) == 120
    assert d.set_max_proliferate(200) == 200


def test_sync_hw_cap_hot_adjust(monkeypatch):
    """_sync_hw_cap：探测硬件后热调整 max_proliferate。"""
    snn = SNN(num_neurons=40)
    d = DevelopmentDriver(snn)
    # 强制首轮探测（mock detect_hardware 返回基线）
    monkeypatch.setattr(
        "services.brain.development.detect_hardware", lambda: dict(HW_BASELINE))
    cap = d._sync_hw_cap(force=True)
    # 基线 70% + 负载因子 = 200 × 0.7 × 0.9375 = 131.25 → 130
    assert cap == 130, f"基线70%应=130, got {cap}"
    assert d.p["max_proliferate"] == 130, "max_proliferate 应热调整为 130"
    # 再次调用（间隔内）不重复探测，上限保持
    cap2 = d._sync_hw_cap()
    assert cap2 == 130


def test_sync_hw_cap_changes_with_hw(monkeypatch):
    """硬件变化 → 上限热调整（弱硬件收缩，强硬件放宽）。"""
    snn = SNN(num_neurons=40)
    d = DevelopmentDriver(snn)
    # 先强硬件
    monkeypatch.setattr(
        "services.brain.development.detect_hardware", lambda: dict(HW_STRONG))
    cap_strong = d._sync_hw_cap(force=True)
    # 后弱硬件（模拟负载升高资源紧张）
    monkeypatch.setattr(
        "services.brain.development.detect_hardware", lambda: dict(HW_WEAK))
    cap_weak = d._sync_hw_cap(force=True)
    assert cap_strong > cap_weak, "强硬件上限应大于弱硬件"


def test_env_ratio_override(monkeypatch):
    """环境变量覆盖百分比（用户可控，不硬编码 70%）。"""
    monkeypatch.setenv("BRAIN_SNN_HW_CPU_RATIO", "0.5")
    monkeypatch.setenv("BRAIN_SNN_HW_MEM_RATIO", "0.5")
    snn = SNN(num_neurons=40)
    d = DevelopmentDriver(snn)
    assert d._hw_ratio_cpu == 0.5
    assert d._hw_ratio_mem == 0.5


def test_hw_status_observable(monkeypatch):
    """hw_status 返回可观测状态（含上限/比例/探测时间）。"""
    snn = SNN(num_neurons=40)
    d = DevelopmentDriver(snn)
    monkeypatch.setattr(
        "services.brain.development.detect_hardware", lambda: dict(HW_BASELINE))
    d._sync_hw_cap(force=True)
    st = d.hw_status()
    assert "hw_cap" in st
    assert "hw_ratio_cpu" in st
    assert "hw_ratio_mem" in st
    assert "hw_info" in st
    assert st["hw_cap"] == 130
