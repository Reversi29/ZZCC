"""决策解码器两处缺陷的单元测试（缺陷 A / 缺陷 B / need_info 惩罚可配）。

缺陷 A：抑制源的符号反转
    动力学（snn.py step）：抑制性源的到达事件走
        `_inhibitory_inputs[tgt] += abs(weight)`，effective = membrane − inh
    → 抑制性源在**压制**目标。
    解码（_decode_output）：原 `score += conn.weight * drive` 把同一条
    正权边当成**支持**。开关 BRAIN_DECODE_INH_SIGN=1 后按抑制语义处理
    （neg：`score -= abs(w) * drive`；skip：抑制源不计入竞争分）。

缺陷 B：概念中继加成无上界
    `if src_nid >= _CONCEPT_RELAY_BASE` 命中 230..18504 共 98.8% 的 id 域，
    而真实概念中继区间只有 230..550（= _CONCEPT_RELAY_START +
    (_MAX_CONCEPT_SLOTS - _CONCEPT_START)，见 neuro_registry.py）。
    开关 BRAIN_CONCEPT_BOOST_BOUND=1 后加上界。

need_info 惩罚：_NEED_INFO_PENALTY（默认 0.4）改为可由
    BRAIN_NEED_INFO_PENALTY 覆盖。

全部开关默认关 → 零回归。

环境：
    cd services && PYTHONPATH=interface BRAIN_CONFIG_DIR=/tmp/brain_cfg_test \\
        python3 -m pytest interface/services/brain/test_decode_sign.py -q
"""
import os
import sys
import tempfile

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", ".."))
sys.path.insert(0, os.path.join(_HERE, "..", "..", ".."))

from services.brain import snn_region as SR  # noqa: E402
from services.brain.neuro_registry import (  # noqa: E402
    _CONCEPT_RELAY_START, _CONCEPT_START, _MAX_CONCEPT_SLOTS,
)
from services.brain.snn import NeuronType  # noqa: E402
from services.brain.snn_region import SNNRegion  # noqa: E402

REGISTRY_RELAY_MAX = _CONCEPT_RELAY_START + (_MAX_CONCEPT_SLOTS - _CONCEPT_START)
assert REGISTRY_RELAY_MAX == 550, REGISTRY_RELAY_MAX

# 合成网络里的槽位
SLOT_PLAIN = 32          # auto_approve：普通槽
SLOT_BOUND_TEST = 33     # reject：概念上界测试
SLOT_REAL_RELAY = 34     # escalate：真实概念中继区间内
SLOT_NEED_INFO = 35      # flag：need_info 惩罚测试（decision 被 monkeypatch）
SRC_EXC = 20
SRC_INH = 21
SRC_BODY_HIGH = 600      # >=230 但超出概念中继上界 550（body 区）
SRC_REAL_RELAY = 240     # 真实概念中继区间 230..550


# ── 夹具 ────────────────────────────────────────────────────

def _set_switches(monkeypatch, *, inh="0", mode="neg", bound="0",
                  max_id="", penalty=""):
    """运行期改写开关（模块常量 + 环境变量同步），默认全部关闭。"""
    monkeypatch.setenv("BRAIN_DECODE_INH_SIGN", inh)
    monkeypatch.setenv("BRAIN_DECODE_INH_SIGN_MODE", mode)
    monkeypatch.setenv("BRAIN_CONCEPT_BOOST_BOUND", bound)
    monkeypatch.setenv("BRAIN_CONCEPT_BOOST_MAX_ID", max_id)
    monkeypatch.setenv("BRAIN_NEED_INFO_PENALTY", penalty)
    monkeypatch.setattr(SR, "_DECODE_INH_SIGN", inh == "1", raising=False)
    monkeypatch.setattr(SR, "_DECODE_INH_SIGN_MODE", mode, raising=False)
    monkeypatch.setattr(SR, "_CONCEPT_BOOST_BOUND", bound == "1", raising=False)
    monkeypatch.setattr(SR, "_CONCEPT_BOOST_MAX_ID_ENV", max_id, raising=False)
    monkeypatch.setattr(SR, "_NEED_INFO_PENALTY_ENV", penalty, raising=False)


@pytest.fixture
def region(monkeypatch):
    tmp = tempfile.mkdtemp()
    r = SNNRegion(save_path=os.path.join(tmp, "snn_network.json"))
    r.probe_readonly = True
    r.auto_save = False
    snn = r.snn
    # 建合成神经元（id 足够大以覆盖概念区间外/内的测试源）
    for nid, ntype in (
        (SRC_EXC, NeuronType.EXCITATORY),
        (SRC_INH, NeuronType.INHIBITORY),
        (SRC_BODY_HIGH, NeuronType.EXCITATORY),
        (SRC_REAL_RELAY, NeuronType.EXCITATORY),
    ):
        if nid >= snn.num_neurons or snn.neurons[nid].neuron_type != ntype:
            snn.add_neuron(nid, ntype=ntype)
    for nid in (SLOT_PLAIN, SLOT_BOUND_TEST, SLOT_REAL_RELAY, SLOT_NEED_INFO):
        if nid >= snn.num_neurons or snn.neurons[nid].neuron_type != NeuronType.OUTPUT:
            snn.add_neuron(nid, ntype=NeuronType.OUTPUT)
    _set_switches(monkeypatch)
    return r


def _silence_all(snn):
    """把所有神经元的放电标记清掉，保证 contributions 完全由测试指定。"""
    for n in snn.neurons:
        n.last_fire_time = -1
        n.membrane = 0.0
        n.is_firing = False


def _fire(snn, *nids):
    for nid in nids:
        snn.neurons[nid].last_fire_time = max(1, snn.time)
        snn.neurons[nid].membrane = 0.0


def _score(region, slot, fired_sources=(), outputs=None):
    """跑 _decode_output，返回 (decision, slot 竞争分)。"""
    snn = region.snn
    _silence_all(snn)
    _fire(snn, slot, *fired_sources)
    outs = outputs if outputs is not None else {slot: True}
    res = region._decode_output(outs, [slot], window_fires=None)
    assert res is not None, "decode 返回 None"
    comp = {c["output_neuron"]: c["score"]
            for c in res.memory_updates["snn_competition"]}
    return res.decision, comp.get(slot)


def _wire(snn, src, tgt, weight):
    assert snn.connect(src, tgt, weight=weight), f"connect {src}->{tgt} 失败"


# ── 缺陷 A：抑制源的符号反转 ─────────────────────────────────

def test_a_default_off_zero_regression(region, monkeypatch):
    """默认关：抑制源的正权边仍被当作加分（旧行为，零回归）。"""
    _set_switches(monkeypatch)  # 全默认
    snn = region.snn
    _wire(snn, SRC_EXC, SLOT_PLAIN, 1.0)
    without = _score(region, SLOT_PLAIN, (SRC_EXC,))[1]
    _wire(snn, SRC_INH, SLOT_PLAIN, 1.0)
    with_inh = _score(region, SLOT_PLAIN, (SRC_EXC, SRC_INH))[1]
    # 旧行为：抑制源 +1.0×2.0 = +2.0，竞争分反而升高
    assert with_inh > without, (with_inh, without)
    assert with_inh - without == pytest.approx(2.0), (with_inh, without)


def test_a_on_neg_penalises_inhibitory_source(region, monkeypatch):
    """A 开 + neg：抑制源按 -abs(w)×drive 计入（镜像动力学 membrane − inh）。"""
    _set_switches(monkeypatch, inh="1", mode="neg")
    snn = region.snn
    _wire(snn, SRC_EXC, SLOT_PLAIN, 1.0)
    without = _score(region, SLOT_PLAIN, (SRC_EXC,))[1]
    _wire(snn, SRC_INH, SLOT_PLAIN, 1.0)
    with_inh = _score(region, SLOT_PLAIN, (SRC_EXC, SRC_INH))[1]
    assert with_inh < without, (with_inh, without)
    assert with_inh - without == pytest.approx(-2.0), (with_inh, without)


def test_a_on_neg_uses_abs_weight(region, monkeypatch):
    """A 开 + neg：负权抑制边同样按 -abs(w) 计入（不会被负号翻成加分）。"""
    _set_switches(monkeypatch, inh="1", mode="neg")
    snn = region.snn
    _wire(snn, SRC_INH, SLOT_PLAIN, -1.5)
    _dec, score = _score(region, SLOT_PLAIN, (SRC_INH,))
    # 0.1 基座 - 1.5×2.0 = -2.9
    assert score == pytest.approx(0.1 - 3.0), score


def test_a_on_skip_ignores_inhibitory_source(region, monkeypatch):
    """A 开 + skip：抑制源完全不参与竞争分（等价于该边不存在）。"""
    _set_switches(monkeypatch, inh="1", mode="skip")
    snn = region.snn
    _wire(snn, SRC_EXC, SLOT_PLAIN, 1.0)
    without = _score(region, SLOT_PLAIN, (SRC_EXC,))[1]
    _wire(snn, SRC_INH, SLOT_PLAIN, 1.0)
    with_inh = _score(region, SLOT_PLAIN, (SRC_EXC, SRC_INH))[1]
    assert with_inh == pytest.approx(without), (with_inh, without)


def test_a_on_does_not_touch_excitatory_sources(region, monkeypatch):
    """A 开：兴奋性源的边照旧加分（只改抑制源的符号处理）。"""
    _set_switches(monkeypatch, inh="1", mode="neg")
    snn = region.snn
    _wire(snn, SRC_EXC, SLOT_PLAIN, 1.0)
    _dec, score = _score(region, SLOT_PLAIN, (SRC_EXC,))
    assert score == pytest.approx(0.1 + 2.0), score


def test_a_inh_source_detectable_from_hidden_source_ids(region, monkeypatch):
    """hidden_source_ids 里的抑制源能查到 neuron_type（开关依赖此前提）。"""
    _set_switches(monkeypatch, inh="1", mode="neg")
    snn = region.snn
    _fire(snn, SRC_INH)
    hidden = {n.id for n in snn.neurons
              if n.last_fire_time >= 0
              and n.neuron_type not in (NeuronType.INPUT, NeuronType.OUTPUT)}
    assert SRC_INH in hidden
    assert snn.neurons[SRC_INH].neuron_type == NeuronType.INHIBITORY


# ── 缺陷 B：概念中继加成上界 ─────────────────────────────────

def test_b_default_off_no_bound(region, monkeypatch):
    """默认关：id=600（远超概念中继上界 550）仍拿 2.2× 加成（旧行为）。"""
    _set_switches(monkeypatch)
    assert region._concept_boost_max_id() is None
    snn = region.snn
    _wire(snn, SRC_BODY_HIGH, SLOT_BOUND_TEST, 0.5)
    _dec, score = _score(region, SLOT_BOUND_TEST, (SRC_BODY_HIGH,))
    assert score == pytest.approx(0.1 + 0.5 * 2.0 * 2.2), score


def test_b_on_bound_from_registry(region, monkeypatch):
    """B 开：上界从 neuro_registry 常量推导 = 550（不硬编码 260）。"""
    _set_switches(monkeypatch, bound="1")
    assert region._concept_boost_max_id() == REGISTRY_RELAY_MAX == 550


def test_b_on_non_concept_region_loses_boost(region, monkeypatch):
    """B 开：id 超出概念中继区间的源失去 2.2× 加成。"""
    _set_switches(monkeypatch, bound="1")
    snn = region.snn
    _wire(snn, SRC_BODY_HIGH, SLOT_BOUND_TEST, 0.5)
    _dec, score = _score(region, SLOT_BOUND_TEST, (SRC_BODY_HIGH,))
    assert score == pytest.approx(0.1 + 0.5 * 2.0), score


def test_b_on_real_relay_keeps_boost(region, monkeypatch):
    """B 开：真实概念中继区间内（240）仍保留 2.2× 加成。"""
    _set_switches(monkeypatch, bound="1")
    snn = region.snn
    _wire(snn, SRC_REAL_RELAY, SLOT_REAL_RELAY, 0.5)
    _dec, score = _score(region, SLOT_REAL_RELAY, (SRC_REAL_RELAY,))
    assert score == pytest.approx(0.1 + 0.5 * 2.0 * 2.2), score


def test_b_on_learned_bonus_only_within_bound(region, monkeypatch):
    """B 开：学习加成（×1.6）也只在上界内生效；区间外连 2.2× 都没有。"""
    _set_switches(monkeypatch, bound="1")
    snn = region.snn
    _wire(snn, SRC_REAL_RELAY, SLOT_REAL_RELAY, 2.0)   # >1.0 → 学习加成
    _dec, in_bound = _score(region, SLOT_REAL_RELAY, (SRC_REAL_RELAY,))
    assert in_bound == pytest.approx(0.1 + 2.0 * 2.0 * 2.2 * 1.6), in_bound
    _wire(snn, SRC_BODY_HIGH, SLOT_BOUND_TEST, 2.0)
    _dec, out_bound = _score(region, SLOT_BOUND_TEST, (SRC_BODY_HIGH,))
    assert out_bound == pytest.approx(0.1 + 2.0 * 2.0), out_bound


def test_b_max_id_env_override(region, monkeypatch):
    """BRAIN_CONCEPT_BOOST_MAX_ID 显式覆盖上界（离线扫参用）。"""
    _set_switches(monkeypatch, bound="1", max_id="300")
    assert region._concept_boost_max_id() == 300
    snn = region.snn
    _wire(snn, SRC_REAL_RELAY, SLOT_REAL_RELAY, 0.5)   # 240 <= 300 → 有加成
    _dec, score = _score(region, SLOT_REAL_RELAY, (SRC_REAL_RELAY,))
    assert score == pytest.approx(0.1 + 0.5 * 2.0 * 2.2), score


def test_b_invalid_max_id_falls_back_to_registry(region, monkeypatch):
    """非法 BRAIN_CONCEPT_BOOST_MAX_ID → 回退到 registry 推导上界。"""
    _set_switches(monkeypatch, bound="1", max_id="not-an-int")
    assert region._concept_boost_max_id() == REGISTRY_RELAY_MAX


# ── need_info 惩罚可配 ──────────────────────────────────────

def test_need_info_penalty_default(region, monkeypatch):
    """默认：_NEED_INFO_PENALTY = 0.4 原样生效。"""
    _set_switches(monkeypatch)
    assert region._need_info_penalty() == pytest.approx(SR._NEED_INFO_PENALTY) == 0.4


@pytest.mark.parametrize("raw,expected", [
    ("0.4", 0.4), ("1.0", 1.0), ("0.8", 0.8), ("1.2", 1.2),
])
def test_need_info_penalty_configurable(region, monkeypatch, raw, expected):
    """BRAIN_NEED_INFO_PENALTY 覆盖生效。"""
    _set_switches(monkeypatch, penalty=raw)
    assert region._need_info_penalty() == pytest.approx(expected)


@pytest.mark.parametrize("raw", ["", "0", "-1", "abc", "9"])
def test_need_info_penalty_invalid_falls_back(region, monkeypatch, raw):
    """非法/越界值 → 回退默认 0.4（不崩、不静默变成 0）。"""
    _set_switches(monkeypatch, penalty=raw)
    assert region._need_info_penalty() == pytest.approx(0.4)


def test_need_info_penalty_applied_in_decode(region, monkeypatch):
    """惩罚系数真的作用在 need_info 槽的竞争分上。"""
    snn = region.snn
    _wire(snn, SRC_EXC, SLOT_NEED_INFO, 1.0)
    monkeypatch.setattr(
        region, "_decision_for_output",
        lambda nid: "need_info" if nid == SLOT_NEED_INFO else None)

    _set_switches(monkeypatch, penalty="1.0")
    _dec, raw = _score(region, SLOT_NEED_INFO, (SRC_EXC,))
    _set_switches(monkeypatch, penalty="0.4")
    _dec, penalised = _score(region, SLOT_NEED_INFO, (SRC_EXC,))
    assert raw == pytest.approx(0.1 + 2.0), raw
    assert penalised == pytest.approx(raw * 0.4), (raw, penalised)


# ── 组合：A+B 同时开 ────────────────────────────────────────

def test_ab_combined(region, monkeypatch):
    """A+B 同开：抑制源扣分 + 区间外源失去加成，互不干扰。"""
    _set_switches(monkeypatch, inh="1", mode="neg", bound="1")
    snn = region.snn
    _wire(snn, SRC_EXC, SLOT_PLAIN, 1.0)
    _wire(snn, SRC_INH, SLOT_PLAIN, 1.0)
    _wire(snn, SRC_BODY_HIGH, SLOT_PLAIN, 0.5)
    _dec, score = _score(region, SLOT_PLAIN, (SRC_EXC, SRC_INH, SRC_BODY_HIGH))
    # 0.1 + 1.0×2.0 (exc) - 1.0×2.0 (inh) + 0.5×2.0 (无加成) = 1.1
    assert score == pytest.approx(1.1), score


# ── 缺陷 B 第二处判据：_fired_lexeme_ids ────────────────────

def test_b_lexeme_competition_respects_bound(region, monkeypatch):
    """`_fired_lexeme_ids` 的竞争分也必须受上界约束（2026-12-26）。

    原实现（snn_region.py:2702）只判 `src_nid >= 230`，与 `_legacy_drive`
    是两处独立代码。若只修一处，语块竞争仍会被 ≥551 的神经元按 2.2×
    计分（全网 99.5% 的 nid 都 ≥230，真中继只有 11 个）。
    """
    snn = region.snn
    # 两个语块槽：一个只有区间内源，一个只有区间外源
    lex_in = 9001
    lex_out = 9002
    for nid in (lex_in, lex_out):
        if nid >= snn.num_neurons:
            snn.add_neuron(nid, ntype=NeuronType.OUTPUT)
    region.output_registry.register("lexeme:区间内源")
    region.output_registry.register("lexeme:区间外源")
    # 注册后拿到真实 nid
    a_in = region.output_registry.get("lexeme:区间内源")
    a_out = region.output_registry.get("lexeme:区间外源")
    _wire(snn, SRC_REAL_RELAY, a_in, 0.5)     # 240 → 区间内，有 2.2×
    _wire(snn, SRC_BODY_HIGH, a_out, 0.5)     # 600 → 区间外，无加成
    _fire(snn, a_in, a_out, SRC_REAL_RELAY, SRC_BODY_HIGH)
    outs = {a_in: True, a_out: True, SRC_REAL_RELAY: True, SRC_BODY_HIGH: True}

    _set_switches(monkeypatch, bound="1")
    on = region._fired_lexeme_ids(outs, intent=None)
    # 区间内源拿 0.5×2.0×2.2=2.2 > 区间外 0.5×2.0=1.0 → 区间内源优先
    assert on and on[0].endswith("区间内源"), on
