"""V2→输出层空间分块直连（BRAIN_V2_TO_OUTPUT=1）单元测试。

覆盖：
- 开关默认关，零回归（不建边）
- 开启时 V2→输出层 32-37 建边
- o=33 孤岛消除（有 V2 入边）
- 空间分块映射：V2 网格行块 → 6 个输出层神经元
- 边数上限不暴涨
"""
import pytest

from services.brain import snn_region as sr


@pytest.fixture(autouse=True)
def _patch_tmp(tmp_path, monkeypatch):
    """统一临时存档路径，防污染生产存档。"""
    monkeypatch.setenv("BRAIN_CONFIG_DIR", str(tmp_path))
    yield


@pytest.fixture
def _force_v1(monkeypatch):
    """强制开启 V1 层构造。"""
    monkeypatch.setenv("BRAIN_V1_LAYER", "1")
    monkeypatch.setenv("BRAIN_V2_2D_TOPO", "1")
    yield


def test_default_off_no_output_edges(_force_v1):
    """开关默认关：不建 V2→输出层边。"""
    from services.brain.snn_region import SNNRegion
    import services.brain.snn_region as _sr

    monkeypatch_val = _sr._V2_TO_OUTPUT
    _sr._V2_TO_OUTPUT = False
    try:
        r = SNNRegion()
        # V2→输出层 边数应为 0
        edges = 0
        for n in r.snn.neurons:
            if 6000 <= n.id < 6052:
                edges += sum(1 for t in r.snn.out_edges.get(n.id, {}) if 32 <= t <= 37)
        assert edges == 0, f"默认关不应建 V2→输出层边，实测 {edges}"
    finally:
        _sr._V2_TO_OUTPUT = monkeypatch_val


def test_enabled_creates_output_edges(_force_v1):
    """开启时建 V2→输出层边，且 o=33 孤岛消除。"""
    from services.brain.snn_region import SNNRegion
    import services.brain.snn_region as _sr

    orig = _sr._V2_TO_OUTPUT
    _sr._V2_TO_OUTPUT = True
    try:
        r = SNNRegion()
        s = r.snn
        # 确保 V1/V2 层存在
        v2_ids = [n.id for n in s.neurons if 6000 <= n.id < 6052]
        if not v2_ids:
            pytest.skip("V2 层未构造")
        edges = {}
        for n in s.neurons:
            if 6000 <= n.id < 6052:
                for t, c in s.out_edges.get(n.id, {}).items():
                    if 32 <= t <= 37:
                        edges.setdefault(t, 0)
                        edges[t] += 1
        total = sum(edges.values())
        assert total > 0, "开启后应建 V2→输出层边"
        # o=33 孤岛消除
        assert 33 in edges, "o=33 应有 V2 入边（孤岛消除）"
        # 6 个输出层均应覆盖
        assert len(edges) == 6, f"6 个输出层神经元均应有边，实测 {sorted(edges)}"
        # 权重正确
        for n in s.neurons:
            if 6000 <= n.id < 6052:
                for t, c in s.out_edges.get(n.id, {}).items():
                    if 32 <= t <= 37:
                        assert abs(c.weight - _sr._V2_OUTPUT_W) < 1e-9
    finally:
        _sr._V2_TO_OUTPUT = orig


def test_spatial_block_mapping():
    """空间分块映射：V2 网格行块 → 6 个输出层神经元。

    7 行均分到 6 块：blk = min(r * 6 // 7, 5)。
    r=0,1 → 0；r=2,3 → 1,2；r=4,5 → 3,4；r=6 → 5。
    """
    rows, cols, out_n = sr._V2_ROWS, sr._V2_COLS, sr._V2_OUT_N
    assert rows == 7 and cols == 8 and out_n == 6
    # 验证分块公式覆盖 6 个块
    blocks = set()
    for r2 in range(rows):
        for c2 in range(cols):
            idx = r2 * cols + c2
            if idx < sr._V2_N:
                blk = min(r2 * out_n // rows, out_n - 1)
                blocks.add(blk)
    assert blocks == set(range(out_n)), f"应覆盖 6 个块，实测 {sorted(blocks)}"


def test_edge_budget_no_explosion(_force_v1):
    """开启后边数不暴涨（V2→输出层最多 _V2_N 条）。"""
    from services.brain.snn_region import SNNRegion
    import services.brain.snn_region as _sr

    orig = _sr._V2_TO_OUTPUT
    _sr._V2_TO_OUTPUT = True
    try:
        r = SNNRegion()
        s = r.snn
        edges = 0
        for n in s.neurons:
            if 6000 <= n.id < 6052:
                edges += sum(1 for t in s.out_edges.get(n.id, {}) if 32 <= t <= 37)
        # 每个 V2 最多 1 条出边到输出层
        assert edges <= sr._V2_N, f"V2→输出层边应 <= {sr._V2_N}，实测 {edges}"
    finally:
        _sr._V2_TO_OUTPUT = orig
