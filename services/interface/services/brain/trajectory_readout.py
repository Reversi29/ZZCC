"""六槽时间轨迹读出（F1 固定公式 / F6 可学习线性读出器）。

── 为什么需要这个模块 ──────────────────────────────────────────────
ZZCC SNN 的判别力瓶颈**不在拓扑而在读出口径**。实测（221 个去类型槽的
唯一输入、5 类、5 折 CV、置换地板 bal≈0.20）：

    生产 _decode_output（末帧膜电位 + 一次性 drive）   bal 0.2086
    F1 连续峰值（10 步膜电位取峰值 + drive）           bal 0.2945
    F6 保留 6×10 轨迹 + 可学习线性读出                 bal 0.4196

生产读出的致命动作是 `argmax(单帧)`：六槽在 10 步里留下的 60 个膜电位值
被压成一个 6 维向量，再取 argmax。轨迹里的信息就此被扔掉。
`_ANALYSIS_l1_l2_loss.md` 用 I_cv 测得六槽 6×10 轨迹携带 1.758 bits，
比 L1 内部放电集（1.394）还多——**信息一直在，只是没被读出来**。

── 两个方案的定位 ────────────────────────────────────────────────
F1（`score_f1`）是**固定公式**，无参数、无训练、可立即上线。它只改
「末帧 vs 峰值」这一处口径，风险极低。
F6（`SlotReadout`）是**可学习读出器**，把 60 维轨迹投到 6 个决策分上。
它需要监督信号才能发挥 +0.211 的收益；无权重时**自动回退到 F1**，
所以上线 F6 的代码不会在未训练时让系统变差。

── 数字口径警告（务必看清）────────────────────────────────────────
上表 0.4196 是**样本内 5 折 CV**，不是对新输入的泛化。
`_ANALYSIS_l1_l2_loss.md:348` 明确写了这一点。
生产固定公式（F1，用 signal_type→EXP 映射的 3 类口径）实测只从
bal 0.3292 提到 0.3519——**+0.02 而不是 +0.09**。两个数字标签口径不同
（5 类 vs 3 类、去/留 unknown_type），不可混用。
"""
from __future__ import annotations

import json
import os
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

# 六槽固定顺序。必须是 tuple 而不是 frozenset：轨迹列顺序要与
# `_OUTPUT_DECISION` 的语义一一对应，集合无序会导致训练/推理列错位。
DECISION_SLOT_ORDER: Tuple[int, ...] = (32, 33, 34, 35, 36, 37)

# 生产默认步数（SNNRegion.INFERENCE_STEPS）。轨迹长度 = 步数。
DEFAULT_STEPS = 10

# F6 读出器权重文件名（与 baseline 同目录）
READOUT_FILENAME = "slot_readout.npz"

# 开关：BRAIN_READOUT = "legacy" | "f1" | "f6"
#   legacy 生产原行为（末帧膜 + drive）——默认，保证零回归
#   f1     连续峰值读出
#   f6     可学习线性读出（无权重时回退 f1）
_READOUT_MODE = os.environ.get("BRAIN_READOUT", "legacy").strip().lower()

# 轨迹采集开关：BRAIN_CAPTURE_TRAJECTORY=1 时才在 step_with_learning
# 里累积六槽膜电位。默认关——它每步只多读 6 个数，开销可忽略，
# 但默认关能保证未启用读出改造时存档/诊断行为逐位不变。
_CAPTURE_ENABLED = os.environ.get("BRAIN_CAPTURE_TRAJECTORY", "0") == "1"


def readout_mode() -> str:
    """当前读出模式（每次重读环境变量，便于测试与热切换）。"""
    return os.environ.get("BRAIN_READOUT", "legacy").strip().lower()


def capture_enabled() -> bool:
    """是否采集六槽时间轨迹。"""
    return os.environ.get("BRAIN_CAPTURE_TRAJECTORY", "0") == "1"


# ─── 轨迹采集（挂在 SNN.step_with_learning 的步进循环里）──────────────

def new_trajectory_buffer() -> List[List[float]]:
    """新建一个空的轨迹缓冲（list of per-step 6 维膜电位）。"""
    return []


def record_step(buffer: List[List[float]], neurons, slots=DECISION_SLOT_ORDER) -> None:
    """把一个时间步的六槽膜电位追加到轨迹缓冲。

    语义：调用点必须在 `snn.step()` **之后**。此时膜电位已经历
    衰减 → 输入累加 → update_firing（放电者清零）。所以放电槽该步记 0，
    未放电槽记衰减后的残值。这与离线诊断脚本 `_diag_*` 的口径一致。
    """
    row: List[float] = []
    n = len(neurons)
    for s in slots:
        if s < n:
            try:
                row.append(round(float(neurons[s].membrane or 0.0), 4))
            except Exception:
                row.append(0.0)
        else:
            row.append(0.0)
    buffer.append(row)


def trajectory_to_matrix(buffer: Sequence[Sequence[float]],
                         steps: int = DEFAULT_STEPS) -> np.ndarray:
    """把轨迹缓冲规整成 (steps, 6) 矩阵。

    早停会让实际步数 < steps：缺失的步补最后一行（决策已定型，
    等价于「该槽保持当前膜电位」）。空轨迹返回全 0 矩阵。
    """
    n_slots = len(DECISION_SLOT_ORDER)
    if not buffer:
        return np.zeros((steps, n_slots), dtype=np.float64)
    rows = [list(map(float, r)) for r in buffer]
    # 行宽对齐（理论上恒等于 n_slots，防御性处理脏数据）
    for r in rows:
        if len(r) < n_slots:
            r.extend([0.0] * (n_slots - len(r)))
    if len(rows) < steps:
        rows.extend([rows[-1]] * (steps - len(rows)))
    return np.asarray(rows[:steps], dtype=np.float64)


# ─── F1：固定公式读出 ──────────────────────────────────────────────

def score_f1(membrane_traj: np.ndarray, drive: np.ndarray,
             floor: float = 0.1) -> np.ndarray:
    """F1 连续峰值读出：`max_t(membrane) + drive`。

    与生产读出的唯一差别是 `membrane[-1]`（末帧）换成 `membrane.max(0)`
    （10 步峰值）。理由：输出层是单次脉冲，放电后膜电位清零，末帧读到的
    是「刚放电完的 0」——恰恰在决策最确定的时刻把信号抹掉了。
    峰值保留「曾经冲到多高」，即决策的确定程度。

    drive 的口径与 `_decode_output` 完全一致（前驱放电 × 权重 × 2.0），
    由调用方算好后传入，本函数不碰拓扑。
    """
    peak = np.max(membrane_traj, axis=0) if membrane_traj.size else np.zeros_like(drive)
    return np.maximum(float(floor), peak) + drive


# ─── F6：可学习线性读出器 ──────────────────────────────────────────

class SlotReadout:
    """把 6×10 轨迹投到 6 个决策分的线性读出器。

    训练用 ridge 闭式解（纯 numpy，不引入 sklearn 生产依赖）：

        W = (XᵀX + λI)⁻¹ XᵀY

    X 是展平的 60 维轨迹（可附加 drive 6 维，共 66 维），Y 是 one-hot 标签。
    推理取 `argmax(X @ W)`。

    为什么用 ridge 而不是 softmax 回归：闭式解无需迭代、无学习率、
    结果确定可复现，且 n≈200-2000 的样本量下与 LR 的差异在噪声内
    （离线对比：LR bal 0.4196，ridge 同量级）。生产不需要梯度下降。
    """

    def __init__(self, n_features: int = DEFAULT_STEPS * len(DECISION_SLOT_ORDER),
                 n_classes: int = len(DECISION_SLOT_ORDER),
                 use_drive: bool = False):
        self.n_features = int(n_features)
        self.n_classes = int(n_classes)
        self.use_drive = bool(use_drive)
        # W: (n_features + 6 if use_drive else n_features, n_classes)
        self.W: Optional[np.ndarray] = None

    # ── 特征构造 ──
    def _feat(self, traj: np.ndarray, drive: Optional[np.ndarray] = None) -> np.ndarray:
        v = np.asarray(traj, dtype=np.float64).reshape(-1)
        if self.use_drive:
            d = np.zeros(len(DECISION_SLOT_ORDER), dtype=np.float64) if drive is None \
                else np.asarray(drive, dtype=np.float64).reshape(-1)
            v = np.concatenate([v, d])
        return v

    def fit(self, trajs: Sequence[np.ndarray], labels: Sequence[int],
            drive: Optional[Sequence[np.ndarray]] = None,
            lam: float = 1.0) -> "SlotReadout":
        """闭式 ridge 拟合。labels 是 0..n_classes-1 的类别下标。"""
        X = np.stack([
            self._feat(t, drive[i] if drive is not None else None)
            for i, t in enumerate(trajs)
        ])
        y = np.asarray(labels, dtype=np.int64)
        Y = np.zeros((len(y), self.n_classes), dtype=np.float64)
        Y[np.arange(len(y)), y] = 1.0
        # 特征标准化：轨迹值域 0~10、drive 值域 0~20，不缩放会让 ridge
        # 的 λ 对两半特征惩罚不均（drive 主导解）。
        self._mu = X.mean(axis=0)
        self._sd = X.std(axis=0)
        self._sd[self._sd < 1e-8] = 1.0
        Xs = (X - self._mu) / self._sd
        d = Xs.shape[1]
        A = Xs.T @ Xs + float(lam) * np.eye(d)
        self.W = np.linalg.solve(A, Xs.T @ Y)
        return self

    def predict_scores(self, traj: np.ndarray,
                       drive: Optional[np.ndarray] = None) -> Optional[np.ndarray]:
        """返回 (1, n_classes) 的决策分；无权重时返回 None（调用方回退 F1）。

        形状固定为 2-D 而不是 1-D：调用方统一按 `sc[0, col]` 取分。
        曾经返回 1-D `(6,)`，调用方 `sc[0, col]` 就退化成对首个元素做
        ndarray 索引 → 抛错或被读成标量，实测表现为「预测恒为类别 0」，
        200 个可分样本只对 34 个（= 类别 0 的样本数），静默塌陷。
        """
        if self.W is None:
            return None
        x = self._feat(traj, drive)
        xs = (x - self._mu) / self._sd
        return (xs @ self.W).reshape(1, -1)

    # ── 持久化 ──
    def save(self, path: str) -> None:
        if self.W is None:
            raise ValueError("readout not fitted")
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        np.savez(path, W=self.W, mu=self._mu, sd=self._sd,
                 use_drive=np.asarray([1 if self.use_drive else 0]))

    @classmethod
    def load(cls, path: str) -> Optional["SlotReadout"]:
        """加载权重；文件不存在/损坏返回 None（调用方回退 F1）。"""
        if not os.path.exists(path):
            return None
        try:
            z = np.load(path)
            obj = cls(use_drive=bool(int(z["use_drive"][0])))
            obj.W = z["W"]
            obj._mu = z["mu"]
            obj._sd = z["sd"]
            obj.n_features = obj.W.shape[0] - (len(DECISION_SLOT_ORDER) if obj.use_drive else 0)
            return obj
        except Exception:
            return None


def readout_path(config_dir: str) -> str:
    """读出权重的规范路径（与 snn_network_baseline.json 同目录）。"""
    return os.path.join(config_dir, READOUT_FILENAME)


def load_readout(config_dir: Optional[str]) -> Optional[SlotReadout]:
    """按目录加载读出器；目录为 None 或文件缺失返回 None。"""
    if not config_dir:
        return None
    return SlotReadout.load(readout_path(config_dir))
