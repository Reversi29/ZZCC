"""事件队列：用 numpy 数组替代 heapq 元组堆（事件数组化）。

原实现
------
`self._pending_events` 是 list，元素是 `(arrive, src, tgt, weight)` 元组，
每步 `while heap[0][0] <= t: heappop()`。实测（201k 边 / 43.7k 神经元，
400 输入）：每步 6930 次 heappop 占 4.8ms（0.7µs/次：Python 堆操作 +
元组字典序比较），入堆是 6930 次 heappush。

本实现
------
四列定长 numpy 数组 + 游标 `_n`：
- 入队：整批一次写入（C 层拷贝），没有元组分配、没有堆维护；
- 出队：`arrive <= t` 向量化筛选 + `lexsort((tgt, src, arrive))` 保序，
  再 `.tolist()` 交给 Python 循环。

为什么必须保序
--------------
到达循环按顺序做膜电位累加，浮点加法不满足结合律，顺序变了末位就会差。
堆的弹出顺序 = 元组字典序 `(arrive, src, tgt, weight)`。在同时刻挂起的事件
里 `(arrive, src, tgt)` 是唯一的——同一条边 `(src,tgt)` 每个时间步最多入队
一次，且 `arrive = t + step` 随 t 单调递增，所以 `weight` 永远不参与比较。
因此 `lexsort` 出的顺序与堆弹出顺序严格一致（实测逐位一致）。
"""
from __future__ import annotations

import numpy as np


class EventQueue:
    """定长 numpy 事件缓冲（替代 heapq 元组堆）。"""

    __slots__ = ("_arrive", "_src", "_tgt", "_w", "_n", "_cap")

    def __init__(self, cap: int = 8192):
        self._cap = int(cap)
        self._arrive = np.zeros(self._cap, np.int64)
        self._src = np.zeros(self._cap, np.int32)
        self._tgt = np.zeros(self._cap, np.int32)
        self._w = np.zeros(self._cap, np.float64)
        self._n = 0

    # ── 兼容 list 的接口（reset / reset_learning_state 调 .clear()）──

    def clear(self) -> None:
        self._n = 0

    def __len__(self) -> int:
        return self._n

    def __bool__(self) -> bool:
        return self._n > 0

    def _grow(self, need: int) -> None:
        cap = self._cap
        while cap < need:
            cap *= 2
        for name, dt in (("_arrive", np.int64), ("_src", np.int32),
                         ("_tgt", np.int32), ("_w", np.float64)):
            old = getattr(self, name)
            new = np.zeros(cap, dt)
            new[:old.shape[0]] = old
            setattr(self, name, new)
        self._cap = cap

    # ── 入队 ────────────────────────────────────────────────

    def push_bulk(self, arrive, src, tgt, w) -> None:
        """整批入队（四个参数等长，可为 list 或 ndarray）。"""
        m = len(arrive)
        if m == 0:
            return
        n = self._n
        if n + m > self._cap:
            self._grow(n + m)
        self._arrive[n:n + m] = arrive
        self._src[n:n + m] = src
        self._tgt[n:n + m] = tgt
        self._w[n:n + m] = w
        self._n = n + m

    # ── 按源过滤（persist 子网的在途脉冲，2026-12-31）──────

    def keep_sources(self, keep) -> int:
        """只保留「源在 keep 集合里」的事件，返回被丢弃条数。

        persist 子网的在途脉冲（源在子网内）在 reset_learning_state 里要保留；
        其余事件丢弃。相对顺序不变（pop_due 本身按 lexsort 重排，顺序无关）。
        """
        n = self._n
        if n == 0:
            return 0
        arr = np.fromiter(keep, np.int32, len(keep))
        mask = np.isin(self._src[:n], arr)
        m = int(mask.sum())
        if m == n:
            return 0
        if m:
            self._arrive[:m] = self._arrive[:n][mask]
            self._src[:m] = self._src[:n][mask]
            self._tgt[:m] = self._tgt[:n][mask]
            self._w[:m] = self._w[:n][mask]
        self._n = m
        return n - m

    def count_sources(self, ids) -> tuple:
        """返回 (源不在 ids 的在途事件数, 源在 ids 的在途事件数)。"""
        n = self._n
        if n == 0:
            return 0, 0
        arr = np.fromiter(ids, np.int32, len(ids))
        k = int(np.isin(self._src[:n], arr).sum())
        return n - k, k

    # ── 出队 ────────────────────────────────────────────────

    def pop_due(self, t: int):
        """取出所有 arrive <= t 的事件，按堆弹出顺序返回 (srcs, tgts, ws)。"""
        n = self._n
        if n == 0:
            return [], [], []
        arr = self._arrive[:n]
        sel = np.flatnonzero(arr <= t)
        if sel.size == 0:
            return [], [], []
        if sel.size > 1:
            sel = sel[np.lexsort((self._tgt[sel], self._src[sel], arr[sel]))]
        srcs = self._src[sel].tolist()
        tgts = self._tgt[sel].tolist()
        ws = self._w[sel].tolist()
        m = n - int(sel.size)
        if m:
            keep = np.ones(n, dtype=bool)
            keep[sel] = False
            self._arrive[:m] = arr[keep]
            self._src[:m] = self._src[:n][keep]
            self._tgt[:m] = self._tgt[:n][keep]
            self._w[:m] = self._w[:n][keep]
        self._n = m
        return srcs, tgts, ws
