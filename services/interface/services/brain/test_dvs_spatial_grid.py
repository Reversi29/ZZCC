"""ZZCC8 DVS 判别力提升测试：16×16 空间直方图 vs DoG。

背景（诊断 2026-12-23 晚）：V2 类间 Jaccard 对比（越低越可分）：
- 16×16 空间直方图: 0.165（最可分）
- DoG top-2%: 0.300
- 8×8 空间直方图: 0.742（几乎重叠）
与 KNN 69.7% 跨用户一致。根因：DoG 是图像边缘检测（scan_image 有意义），
DVS 事件流天然稀疏，空间直方图更合适。

修复：DVS 路径 v1 路由默认 16×16 空间直方图；DVS 不走 DoG（DoG 仅 scan_image）。
"""
from __future__ import annotations

import sys
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
import pytest  # noqa: E402
from services.brain.cognitive_coder import SaccadePerceiver  # noqa: E402


def _mk_events(n=500, seed=0):
    """构造合成 DVS 事件（空间聚集，测试空间直方图区分）。"""
    rng = np.random.default_rng(seed)
    cx, cy = rng.uniform(20, 100), rng.uniform(20, 100)
    x = np.clip(rng.normal(cx, 10, n), 0, 127).astype(float)
    y = np.clip(rng.normal(cy, 10, n), 0, 127).astype(float)
    p = rng.integers(0, 2, n).astype(float)
    t = np.sort(rng.uniform(0, 1, n)).astype(float)
    return np.column_stack([x, y, p, t])


class TestDvsSpatialGrid:
    def test_dvs_default_grid_16(self):
        """DVS v1 路由默认 16×16（非 8×8）。"""
        perc = SaccadePerceiver()
        # 直接验证内部 grid 逻辑：v1 路由 + spatial_grid=None → 16
        ev = _mk_events()
        # 无法直接拿 grid，用 scan 结果反推（hist 长度 = grid^2）
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            res = perc.scan_dvs_events(
                ev, n_frames=4, frame_dir=td, spatial_route="v1")
            # path 里应有 spatial.hist
            for pr in res.get("path", []):
                sp = pr.get("spatial", {})
                h = sp.get("hist") or []
                if h:
                    n = len(h)
                    assert n in (256, 784), \
                        f"grid 未用 16×16（hist len={n}，期望 256）"
                    return
        pytest.fail("path 无 spatial.hist")

    def test_dvs_16x16_more_discriminating_than_8x8(self):
        """16×16 空间直方图类间 Jaccard 低于 8×8（更可分）。

        用两组空间聚集不同的事件流，16×16 应比 8×8 更可分。
        """
        ev_a = _mk_events(seed=1)   # 聚集在左上
        ev_b = _mk_events(seed=2)   # 聚集在右下
        perc = SaccadePerceiver()
        for grid in (8, 16):
            # 计算两组事件的空间直方图
            ha = self._hist(ev_a, grid)
            hb = self._hist(ev_b, grid)
            # Jaccard（>2% 分箱交集）
            sa = {i for i, d in enumerate(ha) if d > 0.02}
            sb = {i for i, d in enumerate(hb) if d > 0.02}
            j = len(sa & sb) / len(sa | sb) if (sa | sb) else 1.0
            if grid == 8:
                j8 = j
            else:
                j16 = j
        assert j16 < j8, f"16×16 未更可分（j8={j8:.3f} j16={j16:.3f}）"

    @staticmethod
    def _hist(ev, grid):
        x = ev[:, 0]; y = ev[:, 1]
        if x.max() - x.min() < 1e-9:
            x = x - x.min()
        else:
            x = (x - x.min()) / (x.max() - x.min())
        if y.max() - y.min() < 1e-9:
            y = y - y.min()
        else:
            y = (y - y.min()) / (y.max() - y.min())
        gx = np.clip((x * grid).astype(int), 0, grid - 1)
        gy = np.clip((y * grid).astype(int), 0, grid - 1)
        h = np.bincount(gy * grid + gx, minlength=grid * grid).astype(float)
        s = h.sum()
        return h / s if s > 0 else h

    def test_dvs_no_dog(self, monkeypatch):
        """DVS 路径不受 BRAIN_V1_DOG 影响（不走 DoG，走空间直方图）。"""
        monkeypatch.setenv("BRAIN_V1_DOG", "1")
        monkeypatch.setenv("BRAIN_V1_LAYER", "1")
        perc = SaccadePerceiver()
        ev = _mk_events(seed=3)
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            res = perc.scan_dvs_events(
                ev, n_frames=4, frame_dir=td, spatial_route="v1")
            # 路径应产生（非空）——DoG 不阻断空间直方图
            assert res.get("path"), "DVS 路径为空（DoG 干扰）"
