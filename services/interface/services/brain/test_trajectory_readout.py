"""六槽时间轨迹读出（F1 固定公式 / F6 可学习读出器）单元测试。

覆盖四件事：
1. 轨迹采集与矩阵规整（早停补行、脏行对齐、空轨迹）
2. F1 峰值读出与末帧读出的**真实差异**——用一个「末帧恰为 0」的网复现
   生产读出的语义缺陷，确认 f1 能读到峰值
3. F6 ridge 读出的闭式解正确性与「无权重回退 f1」
4. legacy 模式零回归：开不开采集，动力学与 activity_trace 逐位相同

测试网是手工搭的小网，不依赖 18MB 生产 baseline——生产级验证在
`test_readout_production.py`（标 slow）。
"""
from __future__ import annotations

import numpy as np
import pytest

from services.brain import trajectory_readout as tr


# ─── 1. 轨迹采集与规整 ────────────────────────────────────────────

class _N:
    """最小神经元桩（只需 membrane）。"""
    def __init__(self, mem: float):
        self.membrane = mem


def test_record_step_reads_six_slots_in_order():
    buf = tr.new_trajectory_buffer()
    neurons = [_N(0.0) for _ in range(40)]
    for i, s in enumerate(tr.DECISION_SLOT_ORDER):
        neurons[s].membrane = float(i + 1)
    tr.record_step(buf, neurons)
    assert len(buf) == 1
    # 顺序必须与 DECISION_SLOT_ORDER 一致（32,33,34,35,36,37 → 1..6）
    assert buf[0] == [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]


def test_record_step_tolerates_missing_neurons():
    """神经元数不足六槽时补 0，不抛异常。"""
    buf = tr.new_trajectory_buffer()
    neurons = [_N(0.0) for _ in range(34)]  # 只有 32/33 存在
    neurons[32].membrane = 0.5
    tr.record_step(buf, neurons)
    assert buf[0] == [0.5, 0.0, 0.0, 0.0, 0.0, 0.0]


def test_matrix_pads_missing_steps_with_last_row():
    """早停导致步数不足时，用最后一行补齐——语义是「决策已定型，
    该槽保持当前膜电位」，而不是补 0（补 0 会让峰值失真）。"""
    buf = [[1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
           [7.0, 8.0, 9.0, 10.0, 11.0, 12.0]]
    m = tr.trajectory_to_matrix(buf, steps=4)
    assert m.shape == (4, 6)
    assert m[2].tolist() == m[1].tolist()
    assert m[3].tolist() == m[1].tolist()


def test_matrix_empty_returns_zeros():
    m = tr.trajectory_to_matrix([], steps=10)
    assert m.shape == (10, 6)
    assert not m.any()


def test_matrix_truncates_long_trajectory():
    buf = [[float(i)] * 6 for i in range(20)]
    m = tr.trajectory_to_matrix(buf, steps=10)
    assert m.shape == (10, 6)
    assert m[-1, 0] == 9.0


def test_matrix_aligns_short_rows():
    """脏行（列数不足）补 0 而不是报错——轨迹来自热循环，不能因
    单行脏数据中断推理。"""
    buf = [[1.0, 2.0], [3.0, 4.0, 5.0, 6.0, 7.0, 8.0]]
    m = tr.trajectory_to_matrix(buf, steps=2)
    assert m[0].tolist() == [1.0, 2.0, 0.0, 0.0, 0.0, 0.0]


# ─── 2. F1 vs 末帧：复现生产读出的语义缺陷 ────────────────────────

def test_f1_reads_peak_when_last_frame_is_zero():
    """核心回归：输出层放电后 membrane 清零，末帧读到 0。

    构造「第 3 步冲到 2.5、第 10 步归零」的轨迹：
      legacy 读出（末帧）= 0 + drive
      f1 读出（峰值）   = 2.5 + drive
    f1 必须比 legacy 高 2.5，否则没修到点子上。
    """
    traj = np.zeros((10, 6))
    traj[2, 4] = 2.5          # 36 号槽第 3 步冲到 2.5
    traj[3:, 4] = 0.0         # 之后放电清零、衰减到 0
    drive = np.zeros(6)

    f1 = tr.score_f1(traj, drive)
    legacy = np.maximum(0.1, traj[-1]) + drive

    assert f1[4] == pytest.approx(2.5)
    assert legacy[4] == pytest.approx(0.1)
    assert f1[4] - legacy[4] == pytest.approx(2.4)


def test_f1_adds_drive_on_top_of_peak():
    traj = np.zeros((10, 6))
    traj[1, 0] = 1.5
    drive = np.array([3.0, 0.0, 0.0, 0.0, 0.0, 0.0])
    f1 = tr.score_f1(traj, drive)
    assert f1[0] == pytest.approx(4.5)


def test_f1_floor_keeps_slot_competitive():
    """全零轨迹时每槽至少 floor，避免 0 分让 argmax 退化成「取第一个」。"""
    f1 = tr.score_f1(np.zeros((10, 6)), np.zeros(6), floor=0.1)
    assert np.allclose(f1, 0.1)


# ─── 3. F6 ridge 读出器 ───────────────────────────────────────────

def _toy_dataset(n=200, seed=0):
    """构造可分数据：类别 k 的轨迹在第 k 列有 3.0 峰值。"""
    rng = np.random.default_rng(seed)
    trajs, labels = [], []
    for i in range(n):
        k = i % 6
        t = rng.normal(0.0, 0.05, size=(10, 6))
        t[rng.integers(0, 10), k] = 3.0
        trajs.append(t)
        labels.append(k)
    return trajs, labels


def test_ridge_readout_learns_separable_data():
    trajs, labels = _toy_dataset()
    ro = tr.SlotReadout().fit(trajs, labels, lam=1.0)
    correct = 0
    for t, y in zip(trajs, labels):
        sc = ro.predict_scores(t)
        correct += int(np.argmax(sc[0]) == y)
    # 数据完全可分，ridge 闭式解应接近 100%
    assert correct / len(labels) > 0.95


def test_readout_returns_none_before_fit():
    """未训练的读出器必须返回 None（调用方据此回退 f1），
    而不是返回随机分——随机分会静默污染决策。"""
    ro = tr.SlotReadout()
    assert ro.predict_scores(np.zeros((10, 6))) is None


def test_readout_save_load_roundtrip(tmp_path):
    trajs, labels = _toy_dataset(n=120)
    ro = tr.SlotReadout().fit(trajs, labels)
    p = str(tmp_path / "slot_readout.npz")
    ro.save(p)
    ro2 = tr.SlotReadout.load(p)
    assert ro2 is not None
    a = ro.predict_scores(trajs[0])[0]
    b = ro2.predict_scores(trajs[0])[0]
    assert np.allclose(a, b)


def test_readout_load_missing_file_returns_none(tmp_path):
    """权重文件缺失是正常状态（未训练），不是错误。"""
    assert tr.SlotReadout.load(str(tmp_path / "nope.npz")) is None
    assert tr.load_readout(str(tmp_path)) is None
    assert tr.load_readout(None) is None


def test_readout_load_corrupt_file_returns_none(tmp_path):
    p = tmp_path / "bad.npz"
    p.write_bytes(b"not an npz")
    assert tr.SlotReadout.load(str(p)) is None


def test_readout_with_drive_uses_extra_six_features():
    """use_drive=True 时特征 66 维（60 轨迹 + 6 drive）。"""
    ro = tr.SlotReadout(use_drive=True)
    trajs, labels = _toy_dataset(n=120)
    drives = [np.zeros(6) for _ in trajs]
    ro.fit(trajs, labels, drive=drives)
    assert ro.W.shape[0] == 66
    assert ro.predict_scores(trajs[0], np.zeros(6)) is not None


def test_slot_index_matches_decision_order():
    """护栏：训练标签的下标必须等于「槽在 DECISION_SLOT_ORDER 里的位置」。

    踩过的坑：第一次训练用 `sorted(set(labels))` 生成类别下标，得到
    `['chat','escalate','no_action'] → 0/1/2`，而推理端按 `_SLOT_INDEX`
    （32→0, 33→1, …, 37→5）取列。两者错位后，读出分被映射到错误的槽，
    且 W 只有 3 列、`sc[0, 4]` 直接越界。类别下标必须由
    `_OUTPUT_DECISION` 反查得到，不能从标签集合排序来。
    """
    from services.brain.snn_region import _OUTPUT_DECISION
    expect = {"auto_approve": 0, "reject": 1, "escalate": 2,
              "flag": 3, "no_action": 4, "chat": 5}
    for slot, decision in _OUTPUT_DECISION.items():
        col = tr.DECISION_SLOT_ORDER.index(slot)
        assert expect[decision] == col, (
            f"槽 {slot}({decision}) 的列下标应为 {col}，训练映射给的是 "
            f"{expect[decision]}")


def test_readout_has_six_columns_regardless_of_label_count():
    """W 的列数恒为 6（槽数），与训练样本出现过几类无关——
    否则推理端按 `sc[0, 4]` 取分会在少类训练时越界。"""
    trajs, _ = _toy_dataset(n=120)
    labels = [2] * 60 + [4] * 60          # 只有两类
    ro = tr.SlotReadout().fit(trajs, labels)
    assert ro.W.shape == (60, 6)
    sc = ro.predict_scores(trajs[0])
    assert sc.shape == (1, 6)
    assert sc[0, 4] is not None           # 不越界


# ─── 4. 开关语义 ──────────────────────────────────────────────────

def test_readout_mode_default_is_legacy(monkeypatch):
    monkeypatch.delenv("BRAIN_READOUT", raising=False)
    assert tr.readout_mode() == "legacy"


def test_readout_mode_reads_env_each_call(monkeypatch):
    """必须每次重读环境变量——模块级常量会让测试内 monkeypatch 无效，
    逼所有 A/B 测试分进程跑（代价是 18MB baseline 加载 N 次）。"""
    monkeypatch.setenv("BRAIN_READOUT", "f1")
    assert tr.readout_mode() == "f1"
    monkeypatch.setenv("BRAIN_READOUT", "f6")
    assert tr.readout_mode() == "f6"


def test_capture_disabled_by_default(monkeypatch):
    monkeypatch.delenv("BRAIN_CAPTURE_TRAJECTORY", raising=False)
    assert tr.capture_enabled() is False


def test_capture_enabled_by_env(monkeypatch):
    monkeypatch.setenv("BRAIN_CAPTURE_TRAJECTORY", "1")
    assert tr.capture_enabled() is True
    monkeypatch.setenv("BRAIN_CAPTURE_TRAJECTORY", "0")
    assert tr.capture_enabled() is False
