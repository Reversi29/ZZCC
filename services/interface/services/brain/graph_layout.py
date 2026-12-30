"""SNN 拓扑布局：按突触步长（step）决定神经元远近。

背景（2026-12-30）
------------------
4.4 万节点规模下，前端原来退回「网格矩阵」布局：神经元被钉死在矩阵格点上，
距离与边（突触步长）无关，违背 SNN 拓扑本意——正常神经元是根据边的长短
决定远近的。前端做不了大规模力导向（4.2 万节点 60 轮 46s，页面假死），
所以把布局挪到后端离线算，随 4 小时拓扑快照一起下发（见
snn_region.write_graph_snapshot）。前端只读预计算坐标，零成本。

算法
----
1. 连通分量分解（并查集）：边只在分量内有意义，分量之间没有约束。
2. 最大分量（线上 ~2.7 万节点 / ~19.8 万边）：
   · BFS 径向树初始化：半径按深度、角度按子树叶子数分配扇区；
   · 边弹簧（理想边长 ideal = A + B*step，step 越大越远，权重 1/ideal
     让短步长主导）；
   · 斥力两层：近场 3×3 网格质心近似（O(n)/轮）+ 远场 FFT 全对库仑斥力
     （对数核，O(G² log G)）。只有近场时均匀密排区合力≈0、压不住弹簧
     收缩，4.4 万节点会塌成实心圆盘（实测 900 轮仍 std 20）；远场给出
     随半径增大的向外压力，布局才撑得开；
   · 迭代 300 轮，步长上限随轮次降温。
3. 小分量（≤64 节点，4400+ 个）：把全部小分量拼进同一个数组并行跑同一套
   弹簧循环（彼此间隔 64，斥力不串台），再按包围圆做面积加权的向日葵
   （黄金角）装箱，围在大分量外围。
4. 孤立节点（无任何边）：接在装箱序列末尾，形成最外圈。
5. 归一化：step=1 的边平均长度 = 21 世界单位（与前端 TOPO_STEP_WORLD 一致），
   前端再据此换算「1 步长 ≈ N 像素」并反解最小缩放。
6. 密度曲线：大分量「离中心最近的 K 个节点」的每节点面积，供前端按目标
   神经元数查表反解最小缩放（力导向中心密、外围疏，单一平均值不准）。

已知特性
--------
· 线上 57%~85% 的 step 1~4 边与更小步长的边共用同一对端点（多步长平行
  边），同一对端点只有一个距离，所以这部分边无法满足「步长 ∝ 距离」，
  距离由最短步长那条边主导；step 5/6 多为长程边（唯一端点对），实测
  平均长度 141/145 世界单位 vs step=1 的 21（≈ 6.7 倍，接近 ideal 比例 7:2）。
· 大分量平均度 ~14、2.7 万节点挤在一个盘里：中心每节点占 ~4 世界²
  （间距 ~2）而 step=1 边长 21，核心区必然呈现为密团（力导向布局的
  固有形态，网格布局的「格子清晰」正是因为它丢掉了边信息）。

纯 numpy（容器里没有 scipy），27k 节点 300 轮 ~8s（容器内 ~13s）。
"""
from __future__ import annotations

import collections
import math
import time
from typing import Any, Dict, List, Optional

import numpy as np

LAYOUT_VERSION = 2
LAYOUT_STEP_WORLD = 21.0        # 归一化：step=1 平均边长（世界单位）
_IDEAL_A = 1.0                  # 理想边长 = A + B*step
_IDEAL_B = 1.0
_DEFAULT_ITERS = 300
_SMALL_ITERS = 120
_SMALL_COMP_MAX = 64            # 小于等于此规模的小分量走「合并并行」通道
_GOLDEN = 2.399963229728653
_PACK_FILL = 0.62


# ── 并查集 ──────────────────────────────────────────────────────────
def _components(n: int, src: np.ndarray, dst: np.ndarray) -> List[np.ndarray]:
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in zip(src.tolist(), dst.tolist()):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb
    groups: Dict[int, List[int]] = collections.defaultdict(list)
    for i in range(n):
        groups[find(i)].append(i)
    out = [np.asarray(v, dtype=np.int32) for v in groups.values()]
    out.sort(key=lambda a: -len(a))
    return out


# ── BFS 径向树初始化 ────────────────────────────────────────────────
def _radial_init(k: int, s: np.ndarray, t: np.ndarray, mean_ideal: float) -> np.ndarray:
    if k <= 1:
        return np.zeros((k, 2), dtype=np.float64)
    adj: List[List[int]] = [[] for _ in range(k)]
    for a, b in zip(s.tolist(), t.tolist()):
        adj[a].append(b)
        adj[b].append(a)
    root = max(range(k), key=lambda i: len(adj[i]))
    depth = [-1] * k
    parent = [-1] * k
    order: List[int] = []
    depth[root] = 0
    dq = collections.deque([root])
    while dq:
        u = dq.popleft()
        order.append(u)
        for v in adj[u]:
            if depth[v] < 0:
                depth[v] = depth[u] + 1
                parent[v] = u
                dq.append(v)
    # 子树叶子数（叶子 = 无子节点），用于按比例分配角度扇区
    children: List[List[int]] = [[] for _ in range(k)]
    leaf = [1] * k
    for v in order:
        p = parent[v]
        if p >= 0:
            children[p].append(v)
    for v in reversed(order):
        p = parent[v]
        if p >= 0:
            leaf[p] += leaf[v]
    ang = [0.0] * k
    for u in order:
        ch = children[u]
        if not ch:
            continue
        tot = leaf[u]
        acc = 0
        a0 = ang[u]
        for c in ch:
            ang[c] = a0 + 2.0 * math.pi * (acc + leaf[c] / 2.0) / tot
            acc += leaf[c]
    maxd = max(depth) or 1
    rmax = math.sqrt(k / math.pi) * mean_ideal
    pos = np.empty((k, 2), dtype=np.float64)
    for i in range(k):
        d = depth[i] if depth[i] >= 0 else 0
        r = rmax * d / maxd
        pos[i, 0] = r * math.cos(ang[i])
        pos[i, 1] = r * math.sin(ang[i])
    return pos


# ── FFT 远场斥力（全对库仑，O(G² log G) 与节点数无关）────────────────
_LOG_KERNEL_CACHE: Dict[int, np.ndarray] = {}


def _log_kernel_hat(P: int) -> np.ndarray:
    """对数核 ln(r)（周期性距离，r=0 取 0）的 rfft2 谱，按 P 缓存。"""
    hit = _LOG_KERNEL_CACHE.get(P)
    if hit is not None:
        return hit
    i = np.arange(P, dtype=np.float64)
    i = np.minimum(i, P - i)
    X, Y = np.meshgrid(i, i)
    R = np.hypot(X, Y)
    K = np.log(np.maximum(R, 1.0))
    K[0, 0] = 0.0
    # 核原点本来就在 (0,0)（周期距离），不需要 ifftshift——否则原点会偏到 P/2
    hat = np.fft.rfft2(K)
    _LOG_KERNEL_CACHE[P] = hat
    return hat


def _fft_repulsion(pos: np.ndarray, kr: float, grid: int = 256,
                   pad: int = 2) -> np.ndarray:
    """全对库仑斥力：F_i = kr · Σ_j (p_i - p_j)/|p_i - p_j|²。

    局部 3×3 网格斥力在均匀密排区合力≈0，压不住弹簧收缩（实测 900 轮
    仍塌成实心圆盘）。这里用对数核 FFT 卷积求全对斥力——均匀圆盘内部
    会得到向外、随半径增大的压力（实测 r 0→50 径向力 12→90），布局才
    撑得开。网格间距 h 取 bbox/256，平滑掉的自斥力由局部 3×3 补回。
    """
    k = pos.shape[0]
    if k < 2:
        return np.zeros((k, 2), dtype=np.float64)
    lo = pos.min(0)
    hi = pos.max(0)
    size = float(max(hi[0] - lo[0], hi[1] - lo[1])) * 1.05 + 1e-6
    h = size / grid
    cx = 0.5 * (lo[0] + hi[0])
    cy = 0.5 * (lo[1] + hi[1])
    P = grid * pad
    u = (pos[:, 0] - cx) / h + grid / 2.0
    v = (pos[:, 1] - cy) / h + grid / 2.0
    u = np.clip(u, 0.0, grid - 1e-6)
    v = np.clip(v, 0.0, grid - 1e-6)
    ui = np.floor(u).astype(np.int64)
    vi = np.floor(v).astype(np.int64)
    du = u - ui
    dv = v - vi
    off = (P - grid) // 2
    rho = np.zeros((P, P), dtype=np.float64)
    np.add.at(rho, (vi + off, ui + off), (1 - du) * (1 - dv))
    np.add.at(rho, (vi + off, ui + off + 1), du * (1 - dv))
    np.add.at(rho, (vi + off + 1, ui + off), (1 - du) * dv)
    np.add.at(rho, (vi + off + 1, ui + off + 1), du * dv)
    psi = np.fft.irfft2(np.fft.rfft2(rho) * _log_kernel_hat(P), s=(P, P))
    gx = (np.roll(psi, -1, 1) - np.roll(psi, 1, 1)) * 0.5 / h
    gy = (np.roll(psi, -1, 0) - np.roll(psi, 1, 0)) * 0.5 / h
    idx00 = (vi + off, ui + off)
    idx01 = (vi + off, ui + off + 1)
    idx10 = (vi + off + 1, ui + off)
    idx11 = (vi + off + 1, ui + off + 1)
    w00 = (1 - du) * (1 - dv)
    w01 = du * (1 - dv)
    w10 = (1 - du) * dv
    w11 = du * dv
    fx = gx[idx00] * w00 + gx[idx01] * w01 + gx[idx10] * w10 + gx[idx11] * w11
    fy = gy[idx00] * w00 + gy[idx01] * w01 + gy[idx10] * w10 + gy[idx11] * w11
    return np.stack([fx, fy], 1) * kr


# ── 多尺度斥力（网格质心近似，O(n)/层/轮）──────────────────────────
def _repulsion(pos: np.ndarray, cell: float, levels: int, kr: float,
               eps: float) -> np.ndarray:
    """库仑斥力：Σ_levels Σ_{3×3 邻域} kr*count*(p-c)/|p-c|²。

    只有 3×3 局部邻域时，均匀密排区域的斥力互相抵消（合力≈0），压不住
    弹簧收缩，4.4 万节点会塌成一个实心圆盘（实测）。这里再叠 2^L 倍粗的
    网格层，每层覆盖更大尺度的邻域，等效于多尺度 monopole 近似——远场
    重新给出向外的「压力」，布局才撑得开。
    """
    k = pos.shape[0]
    F = np.zeros((k, 2), dtype=np.float64)
    for L in range(max(1, int(levels))):
        s = cell * (2.0 ** L)
        ix = np.floor(pos[:, 0] / s).astype(np.int64)
        iy = np.floor(pos[:, 1] / s).astype(np.int64)
        ix -= ix.min()
        iy -= iy.min()
        W = int(ix.max()) + 1
        H = int(iy.max()) + 1
        if W * H > 4_000_000:      # 极端稀疏（装箱通道）保护
            continue
        idx = ix * H + iy
        ncell = W * H
        cnt = np.bincount(idx, minlength=ncell)
        sx = np.bincount(idx, weights=pos[:, 0], minlength=ncell)
        sy = np.bincount(idx, weights=pos[:, 1], minlength=ncell)
        safe = np.maximum(cnt, 1)
        cx = sx / safe
        cy = sy / safe
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                nx = np.clip(ix + dx, 0, W - 1)
                ny = np.clip(iy + dy, 0, H - 1)
                nidx = nx * H + ny
                c = cnt[nidx].astype(np.float64)
                if dx == 0 and dy == 0:
                    c = c - 1.0
                ddx = pos[:, 0] - cx[nidx]
                ddy = pos[:, 1] - cy[nidx]
                dd = ddx * ddx + ddy * ddy + eps * eps
                ff = kr * c / dd
                F[:, 0] += ff * ddx
                F[:, 1] += ff * ddy
    return F


# ── 弹簧迭代（边弹簧 + 多尺度斥力）──────────────────────────────────
def _spring_loop(pos: np.ndarray, s: np.ndarray, t: np.ndarray,
                 ideal: np.ndarray, iters: int, mean_ideal: float,
                 *, cell_k: float = 0.8, kr: float = 0.5,
                 eps_k: float = 0.15, weights: Optional[np.ndarray] = None,
                 levels: int = 1, far_kr: float = 0.35) -> np.ndarray:
    k = int(pos.shape[0])
    if k == 0 or len(s) == 0 or iters <= 0:
        return pos
    cell = cell_k * mean_ideal
    eps = eps_k * mean_ideal
    w = np.ones(len(s), dtype=np.float64) if weights is None else weights
    F = np.zeros((k, 2), dtype=np.float64)
    for it in range(iters):
        F[:] = 0.0
        # 边弹簧：f = w * (dist - ideal) / dist * d
        d = pos[t] - pos[s]
        dist = np.sqrt((d * d).sum(1) + 1e-12)
        f = (w * (dist - ideal) / dist)[:, None] * d
        F[:, 0] += np.bincount(s, weights=f[:, 0], minlength=k) - np.bincount(t, weights=f[:, 0], minlength=k)
        F[:, 1] += np.bincount(s, weights=f[:, 1], minlength=k) - np.bincount(t, weights=f[:, 1], minlength=k)
        F += _repulsion(pos, cell, levels, kr, eps)
        if far_kr:
            F += _fft_repulsion(pos, far_kr)
        cap = mean_ideal * (0.30 * (1.0 - it / iters) + 0.01)
        norm = np.sqrt((F * F).sum(1)) + 1e-12
        sc = np.minimum(1.0, cap / norm)
        pos = pos + F * sc[:, None]
    return pos


def _layout_one(k: int, s: np.ndarray, t: np.ndarray, ideal: np.ndarray,
                iters: int, w: Optional[np.ndarray] = None,
                cell_k: float = 0.8, kr: float = 0.5,
                eps_k: float = 0.15, far_kr: float = 0.35) -> np.ndarray:
    if k <= 1:
        return np.zeros((k, 2), dtype=np.float64)
    mean_ideal = float(ideal.mean()) if len(ideal) else 1.0
    pos = _radial_init(k, s, t, mean_ideal)
    pos = _spring_loop(pos, s, t, ideal, iters, mean_ideal, weights=w,
                       cell_k=cell_k, kr=kr, eps_k=eps_k, far_kr=far_kr)
    return pos - pos.mean(0)


# ── 装箱（面积加权向日葵 / 黄金角）──────────────────────────────────
def _pack(areas: List[float], radii: List[float], first_center: bool = True) -> np.ndarray:
    """按累计面积决定半径、黄金角决定方向，把一批包围圆铺在一个盘里。"""
    n = len(areas)
    out = np.zeros((n, 2), dtype=np.float64)
    cum = 0.0
    for i in range(n):
        a = areas[i]
        if i == 0 and first_center:
            out[i] = (0.0, 0.0)
            cum = a
            continue
        mid = cum + a / 2.0
        r = math.sqrt(mid / (math.pi * _PACK_FILL))
        r = max(r, radii[i] + 1e-6)
        th = i * _GOLDEN
        out[i, 0] = r * math.cos(th)
        out[i, 1] = r * math.sin(th)
        cum += a
    return out


# ── 入口 ────────────────────────────────────────────────────────────
def compute_layout(nodes: List[Any], edges: List[Any], *,
                   iters: int = _DEFAULT_ITERS,
                   step_world: float = LAYOUT_STEP_WORLD,
                   cell_k: float = 0.8, kr: float = 0.5, eps_k: float = 0.15,
                   weight_mode: str = "inv", far_kr: float = 0.35) -> Dict[str, Any]:
    """返回 {"coords": [[x, y], ...], "meta": {...}}，coords 与 nodes 顺序一一对应。"""
    t0 = time.time()
    n = len(nodes)
    m = len(edges)
    if n == 0:
        return {"coords": [], "meta": {"nodes": 0, "edges": 0, "ms": 0.0,
                                       "version": LAYOUT_VERSION}}

    id_index = {}
    for i, nd in enumerate(nodes):
        id_index[nd[0]] = i
    si = np.fromiter((id_index.get(e[0], -1) for e in edges), dtype=np.int32, count=m)
    ti = np.fromiter((id_index.get(e[1], -1) for e in edges), dtype=np.int32, count=m)
    ok = (si >= 0) & (ti >= 0)
    si, ti = si[ok], ti[ok]
    stp = np.fromiter((float(e[3]) for e in edges), dtype=np.float32, count=m)[ok]
    ideal_all = (_IDEAL_A + _IDEAL_B * stp).astype(np.float64)
    # 弹簧权重：短步长边主导（保证 距离比例 ≈ 步长比例）
    if weight_mode == "inv":
        w_all = (1.0 / ideal_all).astype(np.float64)
    elif weight_mode == "inv2":
        w_all = (1.0 / (ideal_all * ideal_all)).astype(np.float64)
    else:
        w_all = np.ones(len(ideal_all), dtype=np.float64)

    comps = _components(n, si, ti)
    coords = np.zeros((n, 2), dtype=np.float64)

    big = comps[0] if (comps and len(comps[0]) > _SMALL_COMP_MAX) else None
    smalls = [c for c in comps if c is not big]
    # 小分量内部边
    order = np.argsort(si, kind="stable")
    si_s, ti_s, ideal_s, w_s = si[order], ti[order], ideal_all[order], w_all[order]

    # 1) 大分量：单独布局
    if big is not None:
        in_big = np.zeros(n, dtype=bool)
        in_big[big] = True
        bm = in_big[si_s] & in_big[ti_s]
        remap = np.full(n, -1, dtype=np.int32)
        remap[big] = np.arange(len(big), dtype=np.int32)
        bs, bt = remap[si_s[bm]], remap[ti_s[bm]]
        pos_big = _layout_one(len(big), bs, bt, ideal_s[bm], iters, w=w_s[bm],
                              cell_k=cell_k, kr=kr, eps_k=eps_k, far_kr=far_kr)
        coords[big] = pos_big

    # 2) 小分量：拼进一个数组并行跑（彼此间隔 4000 世界单位，斥力不串台）
    multi = [c for c in smalls if len(c) > 1]
    iso = [c[0] for c in smalls if len(c) == 1]
    small_coords: Dict[int, np.ndarray] = {}
    if multi:
        # 分量彼此间隔 64 世界单位（斥力作用半径只有 3 个 cell ≈ 8），
        # 按 sqrt 方阵排布：67×67×64 = 4288，斥力网格 (4288/2.8)² ≈ 2.3M 格，
        # 在 _repulsion 的 4M 格保护线以内（间距 4000 会让整块斥力被跳过）。
        cols = int(math.ceil(math.sqrt(len(multi)))) or 1
        SPACING = 64.0
        _mean_i = float(ideal_s[si_s >= 0].mean()) if len(ideal_s) else 1.0
        blocks = []
        idx_of = np.full(n, -1, dtype=np.int32)
        g = 0
        comp_center: List[np.ndarray] = []
        for ci, c in enumerate(multi):
            cx = SPACING * (ci % cols)
            cy = SPACING * (ci // cols)
            comp_center.append(np.array([cx, cy]))
            kk = len(c)
            for j, v in enumerate(c):
                idx_of[v] = g
                ang = 2.0 * math.pi * j / max(1, kk)
                blocks.append((g, cx + 0.5 * _mean_i * math.cos(ang),
                               cy + 0.5 * _mean_i * math.sin(ang)))
                g += 1
        gpos = np.empty((g, 2), dtype=np.float64)
        for gi, cx, cy in blocks:
            gpos[gi] = (cx, cy)
        sm = (idx_of[si_s] >= 0) & (idx_of[ti_s] >= 0)
        gs, gt = idx_of[si_s[sm]], idx_of[ti_s[sm]]
        gideal, gw = ideal_s[sm], w_s[sm]
        gpos = _spring_loop(gpos, gs, gt, gideal, _SMALL_ITERS,
                            float(gideal.mean()) if len(gideal) else 1.0,
                            weights=gw, cell_k=cell_k, kr=kr, eps_k=eps_k)
        # 拆回各分量局部坐标
        for ci, c in enumerate(multi):
            local = gpos[idx_of[c]] - comp_center[ci]
            local -= local.mean(0)
            small_coords[ci] = local
    t_layout = time.time() - t0

    # 3) 归一化：step=1 平均边长 → step_world（全局统一比例）
    #    小分量此刻还是局部坐标，但与分量同一套弹簧参数、尺度一致；
    #    没有大分量（小图）时也用全图定标，保证「1 步长 = 21 世界单位」。
    raw = coords.copy()
    for ci, loc in small_coords.items():
        raw[multi[ci]] = loc
    scale = 1.0
    stp_s = stp[order]
    one = np.abs(stp_s - 1.0) < 1e-6
    if one.any():
        dd = np.sqrt(((raw[ti_s[one]] - raw[si_s[one]]) ** 2).sum(1))
        mean1 = float(dd.mean())
        if mean1 > 1e-9:
            scale = step_world / mean1
    coords *= scale
    for ci in list(small_coords):
        small_coords[ci] = small_coords[ci] * scale

    # 4) 装箱：大分量居中，小分量 + 孤立节点围在外圈
    placed: List[int] = []
    areas: List[float] = []
    radii: List[float] = []
    centers = [(0.0, 0.0)]
    density = 0.0
    density_curve: List[List[float]] = []
    if big is not None:
        bb = coords[big]
        _rr = np.sqrt(((bb - bb.mean(0)) ** 2).sum(1))
        r_big = float(np.percentile(_rr, 90)) if len(_rr) > 10 else float(_rr.max())
        areas.append(math.pi * r_big * r_big)
        radii.append(r_big)
        # 每节点占的世界面积（前端据此反解最小缩放：视口最多 TARGET 个节点）。
        # 力导向布局「中心密、外围疏」（实测中心 1000 个节点 0.9 面积/节点，
        # 外围 90 分位 18.7），单一平均值会让最小缩放多显示 2~3 倍节点。
        # 所以给出「离中心最近的 K 个节点」的密度曲线，前端按目标神经元数查表。
        _rs = np.sort(_rr)
        nb = len(big)
        for K in (1000, 2000, 4000, 8000, 16000):
            kk = min(K, nb)
            if kk < 16:
                continue
            rk = float(_rs[kk - 1])
            density_curve.append([int(kk), round(math.pi * rk * rk / kk, 3)])
        # 默认取 K=8000（与前端 TOPO_MIN_NODES_DEFAULT 一致）
        density = next((v for k, v in density_curve if k >= 8000),
                       density_curve[-1][1] if density_curve else 0.0)
    for ci in range(len(multi)):
        local = small_coords[ci]
        r = float(np.sqrt((local ** 2).sum(1)).max()) if len(local) else 1.0
        r = max(r, 0.5 * step_world)
        areas.append(math.pi * r * r)
        radii.append(r)
    # 孤立节点：按 0.5*step_world 半径的小圆排在外圈
    iso_r = 0.3 * step_world
    iso_area = math.pi * iso_r * iso_r
    for _ in iso:
        areas.append(iso_area)
        radii.append(iso_r)
    pack_pos = _pack(areas, radii)

    slot = 0
    if big is not None:
        slot = 1
    for ci in range(len(multi)):
        off = pack_pos[slot]
        coords[multi[ci]] = small_coords[ci] + off
        slot += 1
    for vi in iso:
        coords[vi] = pack_pos[slot]
        slot += 1

    meta = {
        "version": LAYOUT_VERSION,
        "nodes": int(n),
        "edges": int(len(si)),
        "components": int(len(comps)),
        "big_component": int(len(big)) if big is not None else 0,
        "isolated": int(len(iso)),
        "scale": round(float(scale), 6),
        "density": round(float(density), 3),
        "density_curve": density_curve,
        "step_world": float(step_world),
        "ms": int(round((time.time() - t0) * 1000)),
        "layout_ms": int(round(t_layout * 1000)),
    }
    return {
        "coords": [[round(float(x), 2), round(float(y), 2)] for x, y in coords],
        "meta": meta,
    }
