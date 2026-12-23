"""测试 ZZCC8 候选4：numpy DoG 稀疏注入（无 scipy 依赖）。

验证：
1. _v1_dog_filter numpy 实现与 scipy 一致（宿主有 scipy 时）
2. _v1_dog_sparse_frame 稀疏注入：top-k% 位置、固定强度全放电
3. BRAIN_V1_DOG=1 时 scan_dvs_events 走 DoG 注入（V1 放电）
4. BRAIN_V1_DOG=1 时 scan_image 走 DoG 注入（V1 放电）
"""
import os
import numpy as np
import pytest

os.environ.setdefault("BRAIN_CONFIG_DIR", "/tmp/brain_cfg_test")
os.environ.setdefault("BRAIN_V1_LAYER", "1")


def _make_perceiver():
    from services.brain.cognitive_coder import SaccadePerceiver
    return SaccadePerceiver.__new__(SaccadePerceiver)


def test_v1_dog_filter_numpy_matches_scipy():
    """numpy DoG 与 scipy 数值一致（宿主有 scipy 时）。"""
    p = _make_perceiver()
    img = np.random.RandomState(42).rand(28, 28)
    r_np = p._v1_dog_filter(img, 1.5)
    try:
        from scipy import ndimage
        r_sp = np.abs(ndimage.gaussian_filter(img, 1.5)
                      - ndimage.gaussian_filter(img, 1.5 * 1.6))
        mx = r_sp.max()
        r_sp = r_sp / mx if mx > 1e-9 else r_sp
        assert np.abs(r_np - r_sp).max() < 1e-6
    except ImportError:
        # 无 scipy 时 numpy 路径独立可用
        assert r_np.shape == img.shape
        assert np.isfinite(r_np).all()


def test_v1_dog_sparse_frame_topk():
    """_v1_dog_sparse_frame 返回 top-k% 位置，固定强度全放电。"""
    p = _make_perceiver()
    img = np.random.RandomState(7).rand(28, 28)
    frame = p._v1_dog_sparse_frame(img, grid=28, strength=0.6, k=2)
    assert len(frame) > 0
    # top-2% ≈ 15-16 个（784×0.02）
    assert 8 <= len(frame) <= 24
    # 固定强度全 > 阈值/decay（0.526）
    assert all(v > 0.526 for v in frame.values())
    # 位置在 V1 网格内
    assert all(0 <= k < 784 for k in frame.keys())


def test_v1_dog_sparse_frame_downsample():
    """非 28×28 输入下采样到 28×28。"""
    p = _make_perceiver()
    img = np.random.RandomState(3).rand(64, 64)
    frame = p._v1_dog_sparse_frame(img, grid=28, strength=0.6, k=5)
    assert len(frame) > 0
    assert all(0 <= k < 784 for k in frame.keys())


def test_v1_dog_scan_dvs_events_fires(tmp_path, monkeypatch):
    """DVS 路径走空间直方图注入（非 DoG），V1 放电。

    ZZCC8 判别力提升：DVS 事件流天然稀疏，16×16 空间直方图比 DoG
    （图像边缘检测）更可分。BRAIN_V1_DOG 只作用于 scan_image。
    """
    monkeypatch.setenv("BRAIN_V1_DOG", "1")
    monkeypatch.setenv("BRAIN_PROBE_READONLY", "1")
    from services.brain.snn_region import SNNRegion
    from services.brain import snn_region as sr
    from services.brain.cognitive_coder import SaccadePerceiver

    r = SNNRegion()
    r.auto_save = False
    r.probe_readonly = True
    perc = SaccadePerceiver()

    # 构造 DVS 事件（空间聚集运动——模拟手势，有 >2% 密度分箱）
    rng = np.random.RandomState(0)
    n = 2000
    events = np.zeros((n, 4))
    # 事件聚在 4 个运动热点（模拟手势轨迹）
    hotspots = [(30, 30), (80, 40), (50, 90), (100, 100)]
    for i in range(n):
        hx, hy = hotspots[i % 4]
        events[i, 0] = np.clip(rng.normal(hx, 8), 0, 127)
        events[i, 1] = np.clip(rng.normal(hy, 8), 0, 127)
        events[i, 2] = rng.randint(0, 2)
        events[i, 3] = rng.randint(0, 1000)
    events[:, 3] = np.sort(events[:, 3])

    res = perc.scan_dvs_events(events, n_frames=4, spatial_route="v1")
    assert "error" not in res
    # 至少一帧有 V1 注入（int 键）
    has_v1 = False
    for pr in res.get("path", []):
        c = pr.get("concepts") or {}
        if any(isinstance(k, int) and k >= sr._V1_BASE for k in c):
            has_v1 = True
    assert has_v1


def test_v1_dog_scan_image_fires(tmp_path, monkeypatch):
    """BRAIN_V1_DOG=1 时 scan_image 走 DoG 注入，V1 放电。"""
    monkeypatch.setenv("BRAIN_V1_DOG", "1")
    monkeypatch.setenv("BRAIN_PROBE_READONLY", "1")
    from services.brain import snn_region as sr
    from services.brain.cognitive_coder import SaccadePerceiver

    # 生成简单图像（亮块）
    from PIL import Image
    img = Image.new("L", (64, 64), 0)
    for x in range(20, 44):
        for y in range(20, 44):
            img.putpixel((x, y), 200)
    path = str(tmp_path / "test_img.png")
    img.save(path)

    perc = SaccadePerceiver()
    res = perc.scan_image(path, n_windows=2, spatial_route="v1")
    assert "error" not in res
    has_v1 = False
    for pr in res.get("path", []):
        c = pr.get("concepts") or {}
        if any(isinstance(k, int) and k >= sr._V1_BASE for k in c):
            has_v1 = True
    assert has_v1
