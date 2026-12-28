"""测试决策稳定早停（BRAIN_EARLY_STOP_STABLE_N）。

缺陷背景（已实测确诊，不在此重复论证）：
    snn.py 旧条件 `fired_outputs and step >= 3` 只看「有没有任何输出槽放电」，
    不看「是不是正确的槽」也不看决策是否稳定。63 条真实 len20 输入下，
    36 号槽命中率从跑满 10 步的 63/63 掉到 39/63（61.9%），
    而只注入 1 个神经元（nid=7，恰好在 step 3 放电）反而 100/100。

修复：同一 top 输出槽连续 N 步不变才早停。
    BRAIN_EARLY_STOP_STABLE_N = "2"（默认，稳定 2 步）
                              = "0"（禁用早停，跑满 n_steps）
                              = "-1"（旧行为回退，step >= 3 就 break）

测试项：
1. 默认 N=2：早停被延后，步数 > 4（旧行为是 4）
2. N=-1：恢复旧行为，步数与 HEAD 完全一致（同一网络 4 步）
3. N=0：跑满 10 步
4. N=2 正控：top 槽连续 2 步不变时确实早停（判据能触发，不是永久禁用）
5. 时序帧存在时不早停（原有 temporal 保护不能丢，任何 N 都要成立）
6. 环境变量解析：默认 2 / 0 / -1 / 非法值回退 2
7. _top_fired_output：只在本步放电的槽里选、无放电返回 None

运行：
    cd services && PYTHONPATH=interface BRAIN_CONFIG_DIR=/tmp/brain_cfg_test \\
        python3 -m pytest interface/services/brain/test_early_stop.py -q
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".."))

from services.brain.snn import SNN, Neuron, NeuronType  # noqa: E402

ENV_KEY = "BRAIN_EARLY_STOP_STABLE_N"
OUTPUT_NEURONS = (32, 33, 34, 35, 36, 37)


# ── 合成网络 ─────────────────────────────────────────────────
# decay=1.0 + 权重 5.0：单跳即可过阈（threshold=1.0），每跳固定 1 步延迟。
# 这样放电步完全由拓扑决定，不依赖随机数，测试可复现。

def _base_net() -> SNN:
    net = SNN(64)
    for nid in range(64):
        net.neurons[nid] = Neuron(id=nid)
    for nid in OUTPUT_NEURONS:
        net.neurons[nid].neuron_type = NeuronType.OUTPUT
    for n in net.neurons:
        n.decay = 1.0
    net._exploration_rate = 0.0
    net.enable_hebbian = False
    return net


def _chain(net: SNN, src: int, mid: int, dst: int) -> None:
    """src → mid → dst（两跳，每跳 1 步）。"""
    net.connect(src, mid, 5.0, step=1)
    net.connect(mid, dst, 5.0, step=1)


def _late_correct_slot_net() -> SNN:
    """噪声槽 37 在 step 4 放电（旧早停的触发点），正确槽 36 在 step 6 放电。

    旧早停：step 4 见到 37 放电且 step>=3 → 立刻 break，36 永远抓不到。
    新早停：37 只放一次，攒不满「连续 2 步」→ 继续跑到 36 出现。
    """
    net = _base_net()
    # 快路径：0 → 1 → 2 → 37（37 在 step 4 放电，正好触发旧早停）
    for a, b in ((0, 1), (1, 2), (2, 37)):
        net.connect(a, b, 5.0, step=1)
    # 慢路径：0 → 16 → 20 → 24 → 40 → 36（36 在 step 6 放电，晚 2 步）
    for a, b in ((0, 16), (16, 20), (20, 24), (24, 40), (40, 36)):
        net.connect(a, b, 5.0, step=1)
    return net


def _stable_top_net() -> SNN:
    """top 槽稳定：sustain 每步注入 20，36 从 step 2 起连续放电。"""
    net = _base_net()
    net.connect(0, 16, 5.0, step=1)
    net.connect(16, 20, 5.0, step=1)
    net.connect(20, 36, 5.0, step=1)
    net.neurons[36].refractory = 0  # 允许连续放电
    return net


STABLE_SUSTAIN = {20: 5.0}  # 每步重新注入 20，让 36 持续放电


def _run(net: SNN, temporal=None, sustain=None):
    outs, boundary, wf, trace = net.step_with_learning(
        [0], 5.0, sustain_weights=sustain, temporal_weights=temporal
    )
    return outs, wf, net._last_early_stop_info


# ── 1. 默认 N=2：早停被延后，步数 > 4 ──────────────────────

def test_default_n2_delays_early_stop(monkeypatch):
    monkeypatch.delenv(ENV_KEY, raising=False)
    net = _late_correct_slot_net()
    assert net.early_stop_stable_n == 2, "默认必须是 2"
    outs, wf, info = _run(net)
    assert info["step"] > 4, f"新早停步数应 > 4（旧行为是 4），实际 {info['step']}"
    # 关键：晚放电的正确槽 36 这次赶上了
    assert 36 in wf, "36 号槽（step 6 放电）必须被捕获，这正是旧早停漏掉的那个"


# ── 2. N=-1：恢复旧行为，步数与 HEAD 一致 ──────────────────

def test_legacy_mode_matches_head(monkeypatch):
    monkeypatch.setenv(ENV_KEY, "-1")
    net = _late_correct_slot_net()
    assert net.early_stop_stable_n == -1
    outs, wf, info = _run(net)
    # HEAD 行为：step 3 首次出现输出放电（37），step>=3 → 在第 4 步退出
    assert info["step"] == 4, f"旧行为必须 4 步退出，实际 {info['step']}"
    assert 36 not in wf, "旧行为必须漏掉 36（这就是缺陷本体）"


# ── 3. N=0：跑满 10 步 ────────────────────────────────────

def test_disabled_runs_full_steps(monkeypatch):
    monkeypatch.setenv(ENV_KEY, "0")
    net = _late_correct_slot_net()
    assert net.early_stop_stable_n == 0
    outs, wf, info = _run(net)
    assert info["step"] == 10, f"N=0 必须跑满 10 步，实际 {info['step']}"


# ── 4. N=2 正控：判据确实能触发 ───────────────────────────

def test_n2_fires_when_top_is_stable(monkeypatch):
    monkeypatch.delenv(ENV_KEY, raising=False)
    net = _stable_top_net()
    outs, wf, info = _run(net, sustain=STABLE_SUSTAIN)
    assert info["top"] == 36, f"top 应为 36，实际 {info['top']}"
    assert info["stable"] >= 2
    # 36 在 step 3/6/9 放电，连续计数在第 9 步攒满 2 → 早停在 step 9
    assert info["step"] < 10, f"稳定后必须提前退出（不能跑到 10 步），实际 {info['step']}"


# ── 5. 时序帧存在时不早停（原保护不能丢）────────────────────

@pytest.mark.parametrize("mode", ["-1", "2", "0"])
def test_temporal_frames_block_early_stop(monkeypatch, mode):
    """时序帧未跑完（step < n_temporal）时，任何 N 都不早停。"""
    monkeypatch.setenv(ENV_KEY, mode)
    net = _stable_top_net()
    frames = [{0: 5.0}] * 12  # 12 帧 → n_temporal=12 > 10 步
    outs, wf, info = _run(net, temporal=frames)
    assert info["step"] == 12, f"时序帧 12 帧必须跑满 12 步，实际 {info['step']}"


# ── 6. 环境变量解析 ───────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    (None, 2), ("2", 2), ("3", 3), ("0", 0), ("-1", -1), ("", 2), ("abc", 2),
])
def test_env_parsing(raw, expected):
    got = SNN._parse_early_stop_stable_n(raw)
    assert got == expected


def test_env_applied_at_init(monkeypatch):
    monkeypatch.setenv(ENV_KEY, "3")
    net = _base_net()
    assert net.early_stop_stable_n == 3


# ── 7. _top_fired_output ─────────────────────────────────

def test_top_fired_output_picks_highest_drive_among_fired():
    net = _base_net()
    net.connect(16, 32, 3.0, step=1)
    net.connect(17, 36, 1.0, step=1)
    outputs = {32: True, 36: True, 33: False}
    top = net._top_fired_output(outputs, {16, 17})
    assert top == 32, f"32 驱动分更高（w=3.0 > 1.0），实际 {top}"


def test_top_fired_output_none_when_nothing_fires():
    net = _base_net()
    outputs = {nid: False for nid in OUTPUT_NEURONS}
    assert net._top_fired_output(outputs, set()) is None


def test_top_fired_output_ignores_silent_slots():
    """全槽最高分若不在本步放电集合里，不得被选中（这是判据成立的前提）。"""
    net = _base_net()
    net.connect(16, 33, 9.0, step=1)   # 33 驱动分最高但本步不放电
    net.connect(17, 36, 1.0, step=1)
    outputs = {33: False, 36: True}
    assert net._top_fired_output(outputs, {16, 17}) == 36
