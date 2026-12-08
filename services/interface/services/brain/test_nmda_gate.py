"""NMDA 电压门控单元测试（Phase 2）。

验证 NMDA 门控的核心语义：
1. 目标充分去极化（膜电位高）→ LTP 窗口宽（准同步也 LTP）
2. 目标静息（膜电位低）→ LTP 窗口窄（仅传播延迟，完全同步才 LTP）
3. 窗口是涌现的——由目标膜电位决定，非硬编码魔数
4. 完全同步（gap == conn.step）始终 LTP（不管膜电位）
5. eval 关键决策不回归（由 test_snn_eval_regression 覆盖）
"""
import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, os.path.dirname(__file__))

from snn import SNN, Connection


def _make_net():
    net = SNN(num_neurons=3)
    # 0 -> 1 边，传播延迟 1 步
    net.connect(0, 1, weight=0.5, step=1)
    return net


def test_nmda_window_depends_on_depolarization():
    """目标膜电位越高，NMDA 窗口越宽（涌现而非魔数）"""
    net = _make_net()
    conn = net.out_edges[0][1]
    tgt = net.neurons[1]
    tgt.threshold = 1.0

    # 静息（膜电位 0）→ 窗口 0
    net._nmda_arrivals[(0, 1)] = 0.0
    w_rest = net._nmda_window_for(0, 1, conn)
    assert w_rest == 0, f"静息应无额外窗口, got {w_rest}"

    # 半去极化（膜电位 0.5）→ 窗口 ≈ nmda_tau * 0.5
    net._nmda_arrivals[(0, 1)] = 0.5
    w_half = net._nmda_window_for(0, 1, conn)
    assert w_half == net.nmda_tau * 0.5, f"半去极化窗口应≈tau/2, got {w_half}"

    # 充分去极化（膜电位 >= threshold）→ 窗口 = nmda_tau（最宽）
    net._nmda_arrivals[(0, 1)] = 1.0
    w_full = net._nmda_window_for(0, 1, conn)
    assert w_full == net.nmda_tau, f"充分去极化应=nmda_tau, got {w_full}"

    # 单调性：窗口随去极化递增
    assert w_rest < w_half < w_full


def test_nmda_no_arrival_conservative():
    """目标未收到信号（无到达记录）→ 保守默认窗口 0"""
    net = _make_net()
    conn = net.out_edges[0][1]
    # 不设置 _nmda_arrivals
    w = net._nmda_window_for(0, 1, conn)
    assert w == 0, f"无记录应保守窗口 0, got {w}"


def test_nmda_clamps_depolarization():
    """去极化比例钳制在 [0,1]"""
    net = _make_net()
    conn = net.out_edges[0][1]
    tgt = net.neurons[1]
    tgt.threshold = 1.0
    # 膜电位远超阈值 → 钳制到 1.0，窗口 = nmda_tau
    net._nmda_arrivals[(0, 1)] = 5.0
    w = net._nmda_window_for(0, 1, conn)
    assert w == net.nmda_tau, f"超阈值应钳制到 tau, got {w}"
    # 膜电位为负（抑制）→ 钳制到 0，窗口 0
    net._nmda_arrivals[(0, 1)] = -2.0
    w = net._nmda_window_for(0, 1, conn)
    assert w == 0, f"负膜电位应钳制到 0, got {w}"


def test_nmda_complete_sync_always_ltp():
    """完全同步（gap == conn.step）始终触发 LTP，不论膜电位"""
    net = _make_net()
    conn = net.out_edges[0][1]
    tgt = net.neurons[1]

    # 手动模拟：src 在 t=10 放电，tgt 在 t=11 放电（step=1，gap=1=step）
    net.enable_hebbian = True
    net._inference_ltp = False
    net.eta_plus = 0.2
    net._nmda_arrivals[(0, 1)] = 0.0  # 静息，NMDA 关闭

    src = net.neurons[0]
    src.last_fire_time = 10
    tgt.last_fire_time = 11
    w_before = conn.weight
    net._hebbian_update(11, {1})
    # gap=1, step=1, nmda_window=0 → 1<=1+0 → LTP 触发
    assert conn.weight > w_before, "完全同步应 LTP 即使 NMDA 窗口为 0"


def test_nmda_quasi_sync_ltp_when_depolarized():
    """准同步（gap 略大于 step）+ 目标去极化 → LTP（NMDA 打开）"""
    net = _make_net()
    conn = net.out_edges[0][1]
    tgt = net.neurons[1]
    tgt.threshold = 1.0
    net.enable_hebbian = True
    net._inference_ltp = False
    net.eta_plus = 0.2

    # gap=2, step=1 → 基础窗口 0（gap > step+0），需 NMDA 打开才 LTP
    src = net.neurons[0]
    src.last_fire_time = 10
    tgt.last_fire_time = 12
    # 目标充分去极化（膜电位=1.0=threshold）→ nmda_window=nmda_tau=2
    net._nmda_arrivals[(0, 1)] = 1.0
    w_before = conn.weight
    net._hebbian_update(12, {1})
    # gap=2, step=1, nmda_window=2 → 2<=3 → LTP 触发
    assert conn.weight > w_before, "去极化准同步应 LTP（NMDA 打开）"


def test_nmda_quasi_sync_no_ltp_when_resting():
    """准同步（gap 略大于 step）+ 目标静息 → 不 LTP（NMDA 关闭）"""
    net = _make_net()
    conn = net.out_edges[0][1]
    tgt = net.neurons[1]
    tgt.threshold = 1.0
    net.enable_hebbian = True
    net._inference_ltp = False
    net.eta_plus = 0.2

    # gap=2, step=1，目标静息（膜电位=0）→ nmda_window=0
    src = net.neurons[0]
    src.last_fire_time = 10
    tgt.last_fire_time = 12
    net._nmda_arrivals[(0, 1)] = 0.0
    w_before = conn.weight
    net._hebbian_update(12, {1})
    # gap=2 > step+0=1 → 不 LTP（走 LTD 或保持）
    assert conn.weight <= w_before, "静息准同步不应 LTP（NMDA 关闭）"


if __name__ == '__main__':
    import traceback
    tests = [v for k, v in sorted(globals().items()) if k.startswith('test_')]
    passed = 0
    for t in tests:
        try:
            t()
            passed += 1
            print(f"  ✓ {t.__name__}")
        except Exception as e:
            print(f"  ✗ {t.__name__}: {e}")
            traceback.print_exc()
    print(f"\n{passed}/{len(tests)} passed")
    sys.exit(0 if passed == len(tests) else 1)
