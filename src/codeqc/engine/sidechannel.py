"""旁路通道：MES 上报、统计落库、图片存证——**不能挡住产线**。

## 为什么必须旁路

产线节拍 100ms。下面这些事如果放进主链路，任何一个慢都会拖垮产线：

| 事情 | 典型耗时 | 放主链路的后果 |
|---|---|---|
| MES 上报（HTTP） | 50–2000ms，还可能超时 | **网络抖一下产线就卡** |
| 图片存证（写盘） | 5–50ms（eMMC 更慢） | 磁盘忙时抖 |
| 统计增量落库 | 1–5ms | 影响小，但没必要占主链路 |
| 数据库全量 flush | 可能 100ms+ | **绝对不能放主链路** |

所以这些都走**旁路**：主链路只往队列里塞一条就返回。

## ★ 与流水线队列的关键区别：旁路可以丢，但要分级

流水线队列满 → 丢件 → 产品质量数据缺失，这是**严重**问题。
旁路队列满 → 丢的可能是：
- MES 上报一条 → MES 上少一条记录，但**本地还有**，可以补传
- 图片一条 → 少一张存证图，判定结果还在
- 统计一条 → **不能丢**，这是统计准确性的根基

所以旁路队列**分级处理**：
- `critical`（统计、判定结果）：满了一律阻塞等待，宁可慢也不能丢
- `best_effort`（图片、MES）：满了就丢并计数

## 本地优先原则

MES 上报和图片存证都是"**先落本地，再传出去**"：

    判定完成 ──► 写本地记录（同步，很快）──► 旁路队列 ──► MES / 图片存档

断网时 MES 传不出去，但本地记录完整。网恢复后可以补传。
**绝不做"直接连 MES，失败就丢"** —— 那是把客户的生产数据寄托在网络上。
"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class SinkStats:
    """每个旁路通道的运行计数。"""

    name: str = ""
    accepted: int = 0
    done: int = 0
    dropped: int = 0
    failed: int = 0
    last_error: str = ""
    last_ok_at: float = 0.0

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "accepted": self.accepted,
            "done": self.done,
            "dropped": self.dropped,
            "failed": self.failed,
            "last_error": self.last_error,
            "last_ok_at": self.last_ok_at,
            "healthy": self.failed == 0 or self.done > 0,
        }


class Sink:
    """一个旁路通道。

    `critical=True` 的通道满了会**阻塞等待**（宁慢不丢）。
    非 critical 的满了直接丢并计数。
    """

    def __init__(self, name: str, handler: Callable[[Any], None],
                 maxsize: int = 1000, critical: bool = False,
                 put_timeout: float = 0.5):
        self.name = name
        self.handler = handler
        self.critical = critical
        self.put_timeout = put_timeout
        self.stats = SinkStats(name=name)
        self._q: queue.Queue = queue.Queue(maxsize=maxsize)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def put(self, item: Any) -> bool:
        """投递。

        critical：超时也塞不进去则返回 False 并计数（调用方自行决定是否重试）
        best_effort：立即失败即丢
        """
        try:
            if self.critical:
                self._q.put(item, timeout=self.put_timeout)
            else:
                self._q.put_nowait(item)
            self.stats.accepted += 1
            return True
        except queue.Full:
            self.stats.dropped += 1
            return False

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name=f"codeqc-sink-{self.name}")
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._q.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                break
            try:
                self.handler(item)
                self.stats.done += 1
                self.stats.last_ok_at = time.time()
            except Exception as e:
                # ★ 单条失败不能让这个通道死掉
                self.stats.failed += 1
                self.stats.last_error = f"{type(e).__name__}: {e}"

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)
        self._thread = None

    def depth(self) -> int:
        return self._q.qsize()


class SideChannel:
    """一组旁路通道的管理器。

    用法：

        sc = SideChannel()
        sc.add("mes", post_to_mes, critical=False, maxsize=500)
        sc.add("archive", save_image, critical=False, maxsize=50)
        sc.add("stats", incr_stats, critical=True, maxsize=2000)
        sc.start()

        # 主链路里，只需这一行
        sc.put("mes", record)
    """

    def __init__(self):
        self._sinks: dict[str, Sink] = {}

    def add(self, name: str, handler: Callable[[Any], None],
            maxsize: int = 1000, critical: bool = False) -> Sink:
        s = Sink(name, handler, maxsize=maxsize, critical=critical)
        self._sinks[name] = s
        return s

    def start(self) -> None:
        for s in self._sinks.values():
            s.start()

    def stop(self, timeout: float = 3.0) -> None:
        for s in self._sinks.values():
            s.stop(timeout)

    def put(self, name: str, item: Any) -> bool:
        """投递到某个通道。返回 False 表示被丢弃。

        ★ 调用方**不应该因为返回 False 而阻塞或重试** ——
          主链路的时间属于产线，不属于旁路。
          丢了就丢了，计数会体现在 stats 里，由告警去提醒。
        """
        s = self._sinks.get(name)
        if s is None:
            return False
        return s.put(item)

    def state(self) -> dict:
        return {
            name: {**s.stats.to_dict(), "depth": s.depth()}
            for name, s in self._sinks.items()
        }

    def unhealthy(self) -> list[str]:
        """哪些通道出问题了（给告警用）。"""
        out = []
        for name, s in self._sinks.items():
            st = s.stats
            # 有失败、或有积压、或丢过东西 → 不健康
            if st.failed > 0 or st.dropped > 0 or s.depth() > 0:
                out.append(name)
        return out
