"""测试 scan_image V1 直连（ZZCC8 方向2：生产主链路空间表征）。

验证 scan_image spatial_route="v1" 时窗口中心位置直连 V1 层
（int 键），且 auto 跟随 BRAIN_V1_LAYER。
"""
import os
import pytest


@pytest.fixture
def sample_image(tmp_path):
    """生成一张带亮块的测试图像。"""
    from PIL import Image
    img = Image.new("L", (64, 64), 30)
    # 左上亮块 + 右下暗块
    for y in range(10, 25):
        for x in range(10, 25):
            img.putpixel((x, y), 220)
    p = tmp_path / "test_img.png"
    img.save(p)
    return str(p)


def test_scan_image_v1_route(sample_image):
    """spatial_route='v1' 时窗口内边缘空间分布直连 V1（int 键）。"""
    from services.brain.cognitive_coder import SaccadePerceiver
    perc = SaccadePerceiver(visual_encoder=None)
    res = perc.scan_image(sample_image, n_windows=3, spatial_route="v1")
    assert res.get("spatial_route") == "v1"
    path = res.get("path") or []
    assert path, "应返回路径"
    v1_found = False
    for wp in path:
        concepts = wp.get("concepts") or {}
        for k in concepts:
            if isinstance(k, int) and k >= 5000:  # V1 base=5000
                v1_found = True
    assert v1_found, "v1 路由应含 int 键 V1 nid"


def test_window_edge_bins_content_related(tmp_path):
    """_window_edge_bins 内容相关：亮块图与纯图产生不同边缘分布。"""
    from PIL import Image
    from services.brain.cognitive_coder import SaccadePerceiver
    perc = SaccadePerceiver(visual_encoder=None)
    # 亮块图（左上）
    img = Image.new("L", (64, 64), 30)
    for y in range(10, 25):
        for x in range(10, 25):
            img.putpixel((x, y), 220)
    p1 = tmp_path / "block.png"
    img.save(p1)
    # 纯图（无边缘）
    img2 = Image.new("L", (64, 64), 128)
    p2 = tmp_path / "flat.png"
    img2.save(p2)
    win = {"center_x": 0.5, "center_y": 0.5, "radius": 0.35}
    b1 = perc._window_edge_bins(str(p1), win, 8)
    b2 = perc._window_edge_bins(str(p2), win, 8)
    assert len(b1) == 64
    assert sum(b1) > 0, "亮块图应有边缘分布"
    assert sum(b2) == 0, "纯图应无边缘"
    # 分布不同（内容相关）
    assert b1 != b2


def test_scan_image_v1_auto(sample_image, monkeypatch):
    """auto 跟随 BRAIN_V1_LAYER=1 → v1 路由。"""
    monkeypatch.setenv("BRAIN_V1_LAYER", "1")
    from services.brain.cognitive_coder import SaccadePerceiver
    perc = SaccadePerceiver(visual_encoder=None)
    res = perc.scan_image(sample_image, n_windows=2, spatial_route="auto")
    assert res.get("spatial_route") == "v1"


def test_scan_image_concept_route(sample_image):
    """spatial_route='concept'（默认兼容）不含 v1_nids。"""
    from services.brain.cognitive_coder import SaccadePerceiver
    perc = SaccadePerceiver(visual_encoder=None)
    res = perc.scan_image(sample_image, n_windows=2, spatial_route="concept")
    assert res.get("spatial_route") == "concept"
    for wp in res.get("path") or []:
        assert "v1_nids" not in wp or not wp["v1_nids"]
