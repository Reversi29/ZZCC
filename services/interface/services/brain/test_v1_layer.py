"""test_v1_layer.py - V1 视觉层（路径A）测试。

验证目标：
1. 默认关闭（BRAIN_V1_LAYER 未设置 → _v1_enable=False，不构造 V1）
2. 启用时构造 V1(784) + V2(52)，V1→V2 局部连接
3. _v1_dog_response 返回归一化 28×28 边缘响应
4. _v1_sparse_inject 只注入 top-k% 位置（稀疏）
5. V1 神经元 ID 超出 num_neurons（不覆盖现有连接）
"""
import os
import numpy as np

from services.brain.snn_region import (
    SNNRegion, _V1_BASE, _V2_BASE, _V2_N,
    _V1_GRID, _V1_SPARSE_K,
)


def _mk_img(digit=5):
    """构造简单数字样图像（28×28）。"""
    img = np.zeros((28, 28))
    # 简单圆形/线条
    if digit == 0:
        for i in range(28):
            for j in range(28):
                r = np.sqrt((i - 14) ** 2 + (j - 14) ** 2)
                if 8 < r < 12:
                    img[i, j] = 1.0
    elif digit == 1:
        img[4:24, 13:15] = 1.0
    else:
        img[4:24, 6:8] = 1.0
        img[4:24, 20:22] = 1.0
        img[12:14, 6:22] = 1.0
    return img


class TestV1DefaultOff:
    def test_v1_disabled_by_default(self):
        # 环境变量未设置 → 关闭
        os.environ.pop("BRAIN_V1_LAYER", None)
        r = SNNRegion(save_path="/tmp/test_v1_off.json")
        assert r._v1_enable is False

    def test_no_v1_neurons_when_disabled(self):
        os.environ.pop("BRAIN_V1_LAYER", None)
        r = SNNRegion(save_path="/tmp/test_v1_off2.json")
        assert r._v1_initialized is False
        # V1 起点未创建（V1 区没有任何连接；2026-12-26 plan 区迁到 22234 后
        # num_neurons 不再 < _V1_BASE，改查 V1 起点是否有出边）
        assert not r.snn.out_edges.get(_V1_BASE)


class TestV1Enabled:
    def test_v1_constructed(self, monkeypatch):
        monkeypatch.setenv("BRAIN_V1_LAYER", "1")
        r = SNNRegion(save_path="/tmp/test_v1_on.json")
        assert r._v1_enable is True
        assert r._v1_initialized is True
        # V1 784 + V2 52 已建
        assert r.snn.num_neurons >= _V2_BASE + _V2_N
        # V1 神经元存在
        assert r.snn.neurons[_V1_BASE].neuron_type.value == "exc"
        # V1→V2 连接存在
        v1_out = r.snn.out_edges.get(_V1_BASE, {})
        assert len(v1_out) > 0

    def test_v1_to_v2_local(self, monkeypatch):
        monkeypatch.setenv("BRAIN_V1_LAYER", "1")
        r = SNNRegion(save_path="/tmp/test_v1_v2.json")
        # 每 V1 位置连到 V2（邻域±1，至少 1 条）
        for pos in range(0, _V1_GRID * _V1_GRID, 50):
            v1 = _V1_BASE + pos
            out = r.snn.out_edges.get(v1, {})
            targets = [t for t in out if _V2_BASE <= t < _V2_BASE + _V2_N]
            assert len(targets) >= 1


class TestDogResponse:
    def test_dog_normalized(self):
        os.environ.pop("BRAIN_V1_LAYER", None)
        r = SNNRegion(save_path="/tmp/test_v1_dog.json")
        img = _mk_img(0)
        resp = r._v1_dog_response(img)
        assert resp.shape == (_V1_GRID, _V1_GRID)
        # 归一化 0-1
        assert resp.max() <= 1.0 + 1e-9
        assert resp.min() >= 0.0

    def test_dog_edge_detects(self):
        os.environ.pop("BRAIN_V1_LAYER", None)
        r = SNNRegion(save_path="/tmp/test_v1_dog2.json")
        img = _mk_img(1)  # 竖线
        resp = r._v1_dog_response(img)
        # 边缘响应在竖线两侧（非零）
        assert resp.max() > 0.1


class TestSparseInject:
    def test_sparse_topk(self):
        os.environ.pop("BRAIN_V1_LAYER", None)
        r = SNNRegion(save_path="/tmp/test_v1_sparse.json")
        img = _mk_img(0)
        frame = r._v1_sparse_inject(img)
        assert len(frame) > 0
        # top-k% 稀疏（784*k/100 ≈ 16 个）
        max_inject = int(_V1_GRID * _V1_GRID * _V1_SPARSE_K / 100) + 2
        assert len(frame) <= max_inject
        # 所有注入点都是 V1 神经元
        for nid in frame:
            assert _V1_BASE <= nid < _V1_BASE + _V1_GRID * _V1_GRID

    def test_inject_strength_subthreshold(self):
        os.environ.pop("BRAIN_V1_LAYER", None)
        r = SNNRegion(save_path="/tmp/test_v1_sparse2.json")
        img = _mk_img(5)
        frame = r._v1_sparse_inject(img)
        # 亚阈值强度（<1.0，不广泛放电）
        for v in frame.values():
            assert v < 1.0
