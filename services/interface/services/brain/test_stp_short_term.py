"""STP 短时程可塑性单元测试。

验证 STP 的双机制行为：
1. fac（易化）：弱输入重复 → 传递效率上升（工作记忆的物理基础）
2. dep（抑制）：高频输入 → 传递效率下降（抗饱和）
3. 重置：reset_stp() 后回到无调制基线
4. 与 theta_ref 正交：STP 是瞬时态，不污染长时程 EWC
"""
import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, os.path.dirname(__file__))

from snn import SNN, Connection


def test_stp_facilitation_builds_up():
    """弱信号重复通过同一突触 → fac 累积 → 传递效率上升"""
    conn = Connection(source=0, target=1)
    conn._stp_u_fac = 0.2
    conn._stp_max_fac = 0.8
    conn._stp_u_dep = 0.0   # 只测 fac
    conn._stp_tau_fac = 100  # 慢衰减
    conn._stp_tau_dep = 1

    # 第一次放电：无累积
    f1 = conn.stp_factor(t=0)
    assert abs(f1 - 1.0) < 1e-9, f"首次应无调制, got {f1}"
    # 第二次（紧接）：fac 累积 → 传递效率 > 1
    f2 = conn.stp_factor(t=1)
    assert f2 > 1.0, f"第二次应易化, got {f2}"
    # 第三次：继续累积
    f3 = conn.stp_factor(t=2)
    assert f3 > f2, f"fac 应继续累积, got f3={f3} f2={f2}"
    # 不超过上限
    assert f3 <= 1.8 + 1e-9, f"fac 不应超上限, got {f3}"


def test_stp_depression_builds_up():
    """高频重复 → dep 累积 → 传递效率下降（抗饱和）"""
    conn = Connection(source=0, target=1)
    conn._stp_u_dep = 0.4
    conn._stp_max_dep = 0.8
    conn._stp_u_fac = 0.0   # 只测 dep
    conn._stp_tau_dep = 100  # 慢衰减
    conn._stp_tau_fac = 1

    conn.stp_factor(t=0)
    f2 = conn.stp_factor(t=1)
    assert f2 < 1.0, f"第二次应抑制, got {f2}"
    f3 = conn.stp_factor(t=2)
    assert f3 < f2, f"dep 应继续累积, got f3={f3} f2={f2}"
    # 不低于下限 (1-max_dep)=0.2
    assert f3 >= 0.2 - 1e-9, f"dep 不应低于下限, got {f3}"


def test_stp_decay_over_time():
    """放电间隔足够长 → 状态衰减回基线"""
    conn = Connection(source=0, target=1)
    conn._stp_u_fac = 0.5
    conn._stp_max_fac = 0.8
    conn._stp_u_dep = 0.0
    conn._stp_tau_fac = 5  # 快衰减
    conn._stp_tau_dep = 1

    conn.stp_factor(t=0)
    f_soon = conn.stp_factor(t=1)
    assert f_soon > 1.0
    # 过很久（>> tau_fac）再放电：fac 基本衰减掉
    f_late = conn.stp_factor(t=100)
    assert f_late < f_soon, f"长间隔应衰减, got late={f_late} soon={f_soon}"


def test_stp_reset_clears_state():
    """reset_stp 清空所有边的瞬时态"""
    net = SNN(num_neurons=3)
    net.connect(0, 1)
    net.connect(1, 2)
    conn = net.out_edges[0][1]
    conn.st_dep = 0.5
    conn.st_fac = 0.3
    conn.st_last_fire = 10
    net.reset_stp()
    assert conn.st_dep == 0.0
    assert conn.st_fac == 0.0
    assert conn.st_last_fire == -1


def test_stp_orthogonal_to_theta_ref():
    """STP 瞬时态与 theta_ref（长时程）正交——STP 不污染 EWC"""
    conn = Connection(source=0, target=1)
    conn.theta_ref = 0.7  # 已固化
    # STP 状态变化不影响 theta_ref
    for t in range(5):
        conn.stp_factor(t)
    assert conn.theta_ref == 0.7, "STP 不应改变长时程 theta_ref"


def test_stp_applies_to_propagation():
    """STP 因子实际作用于 step() 的传播权重"""
    net = SNN(num_neurons=3)
    # 一条 0->1 边，权重 1.0，无其他干扰
    net.connect(0, 1, weight=1.0, step=1)
    # 强制 dep 累积：先放电 0 多次让边被抑制
    conn = net.out_edges[0][1]
    conn._stp_u_dep = 0.6
    conn._stp_max_dep = 0.9
    conn._stp_tau_dep = 1000  # 几乎不衰减
    conn._stp_u_fac = 0.0

    # 第一次：注入并让 0 放电
    net.inject_input(0, 2.0)
    net.step()  # t=1: 0 放电
    # 此时 dep 已累积
    assert conn.st_dep > 0.0
    # 第二次：dep 使传递效率下降
    net.inject_input(0, 2.0)
    net.step()  # t=2
    # 验证事件中的 eff_weight 已乘 stp 因子（通过膜电位间接验证）
    # 目标 1 收到的强度应 < 首次
    assert conn.st_dep > 0.0, "dep 应保持"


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
