"""services/loop_watchdog.py — 事件循环滞后看门狗（2026-12-29）

用途：定位「async await 莫名变慢」的同步阻塞点。

背景：snn_reply 分段计时里 `log_decision=2~7s`，但 PG 实测 INSERT 只要 1ms；
说明不是数据库慢，而是**事件循环线程被某个同步调用堵住了**——await 醒来时
已经晚了几秒，于是每一段都被记成「慢」。同理 /health 空闲 12ms、有负载时
3~8s。

做法：一个普通线程每 200ms 检查一次「循环线程最近一次心跳距今多久」，
超过阈值就把**循环线程当前的调用栈**抓下来写日志。必须用独立线程采样，
因为阻塞期间循环线程自己跑不了代码。

开关：BRAIN_LOOP_WATCHDOG_MS（默认 1500，0=关闭）
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
import traceback

_log = logging.getLogger("brain.loop_watchdog")

_heartbeat = time.monotonic()
_stop = threading.Event()
_thread: threading.Thread | None = None


async def _beat(interval_s: float) -> None:
    """循环线程心跳：每 interval 更新一次时间戳。"""
    global _heartbeat
    while not _stop.is_set():
        _heartbeat = time.monotonic()
        await asyncio_sleep(interval_s)


async def asyncio_sleep(interval_s: float) -> None:
    import asyncio
    await asyncio.sleep(interval_s)


class _Watchdog(threading.Thread):
    def __init__(self, threshold_ms: float, sample_s: float = 0.2):
        super().__init__(name="loop-watchdog", daemon=True)
        self.threshold_ms = threshold_ms
        self.sample_s = sample_s
        self.loop_thread_id: int | None = None

    def run(self) -> None:
        global _heartbeat
        while not _stop.is_set():
            time.sleep(self.sample_s)
            if self.loop_thread_id is None:
                continue
            lag_ms = (time.monotonic() - _heartbeat) * 1000
            if lag_ms < self.threshold_ms:
                continue
            # 循环线程此刻被堵住：抓它的栈（在别的线程里读是安全的快照）
            frame = sys._current_frames().get(self.loop_thread_id)
            stack = "".join(traceback.format_stack(frame)[-8:]) if frame else "<no frame>"
            _log.warning("loop_lag %.0fms\n%s", lag_ms, stack)
            _heartbeat = time.monotonic()  # 避免同一次卡顿重复刷屏


def start(threshold_ms: float | None = None) -> bool:
    """启动看门狗（幂等）。返回是否实际启动。"""
    global _thread
    if _thread is not None and _thread.is_alive():
        return True
    if threshold_ms is None:
        try:
            threshold_ms = float(os.environ.get("BRAIN_LOOP_WATCHDOG_MS", "1500") or 1500)
        except Exception:
            threshold_ms = 1500.0
    if threshold_ms <= 0:
        return False
    _stop.clear()
    _thread = _Watchdog(threshold_ms)
    _thread.loop_thread_id = threading.get_ident()
    _thread.start()
    try:
        import asyncio
        asyncio.get_running_loop().create_task(_beat(0.1), name="loop-watchdog-beat")
    except RuntimeError:
        # 没有运行中的循环（同步调用场景）——只装线程采样，不装心跳
        pass
    _log.info("loop_watchdog_started threshold_ms=%.0f", threshold_ms)
    return True


def stop() -> None:
    _stop.set()
