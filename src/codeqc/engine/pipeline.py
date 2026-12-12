"""流水线调度：把"一件一件同步做"改成"多工位并行"。

## 为什么必须改

当前 `Worker.process_once()` 全程持一把锁，**一件做完才做下一件**：

    触发 ──► 取图 ──► 预处理 ──► OCR(860ms) ──► 判定 ──► 归档 ──► PLC
                                                              ↑
                                              下一个触发在干等这 860ms

600 件/分 = 每 100ms 一个触发。第一个触发还没算完，后面已经堆了 8 个。
结果是：要么漏检，要么计数全错。

改成流水线后，各工位同时处理**不同的件**：

    工位1(取图)    A    B    C    D
    工位2(预处理)       A    B    C
    工位3(OCR)              A    B    ← OCR 是瓶颈，决定整体节拍
    工位4(判定)                  A

节拍 = **最慢那一层**，不是相加。

## ★ 三条设计红线

### 1. 有界队列，满了必须丢，而且要丢得明白

产线不会因为软件忙就停下来。600 件/分时如果某层卡住，
队列会无限涨 → 内存吃光 → 进程被杀 → 整个检测停摆。

**宁可丢掉一件并计数上报，也不能让内存涨到进程死。**
丢掉的件会被明确记录（`dropped` 计数器 + 告警），不是静默消失。

### 2. 序号必须贯穿全程

并行之后，"A 的判定结果配到 B 的序列号上"是最容易犯的错，
而且**错得无声无息** —— 数据看着都对，就是张冠李戴。

所以每一件从进来到出去都带一个单调递增的 `seq`，
任何一层都不能重新排序或省略它。

### 3. 任何一层出错不能拖垮整条线

某件在 OCR 层抛异常：
- 这件标记失败（`ok=False, error=...`），继续往后走
- **不能让这一层的线程死掉** —— 那等于整条线停摆

## 为什么第一步不做得更"高级"

考虑过：消息队列（Redis/RabbitMQ）、协程、多进程池。
第一版都不用，理由：

| 方案 | 为什么现在不用 |
|---|---|
| Redis / RabbitMQ | 多一个必须常驻的依赖。客户现场的工控机装了它崩一次，谁都查不出来 |
| asyncio | OCR 是 CPU 密集的同步库，协程帮不上忙，反而增加理解成本 |
| 多进程 | 模型要在每个进程里各加载一份，内存翻倍；先做线程版，量不够再升级 |

**先用带界数量的线程队列。** 它满足三个条件：
零新增依赖、断电就是断电（没有额外状态要恢复）、出问题一眼看得懂。

真要上多进程或外部队列，接口已经留好（`PipelineRunner` 的实现可替换）。
"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable


# ── 一件货在流水线上的行程单 ──────────────────────────
@dataclass
class Item:
    """一件产品的完整行程。

    ★ `seq` 是唯一标识，贯穿所有层。并行后这是防止"张冠李戴"的唯一手段。
    """

    seq: int
    t_trigger: float                 # 触发时刻（算真节拍用）
    image: Any = None
    payload: dict = field(default_factory=dict)
    ok: bool = True
    error: str = ""
    t_done: float = 0.0

    def stage_ms(self, name: str, ms: float) -> None:
        self.payload.setdefault("_stage_ms", {})[name] = round(ms, 2)


@dataclass
class PipelineStats:
    """流水线的运行时计数。**必须暴露出去**，否则"丢了件"没人知道。"""

    in_total: int = 0
    out_total: int = 0
    dropped: dict[str, int] = field(default_factory=dict)   # 按层记
    stage_errors: dict[str, int] = field(default_factory=dict)
    last_drop_at: float = 0.0
    last_error: str = ""

    def drop(self, stage: str) -> None:
        self.dropped[stage] = self.dropped.get(stage, 0) + 1
        self.last_drop_at = time.time()

    def stage_error(self, stage: str, msg: str) -> None:
        self.stage_errors[stage] = self.stage_errors.get(stage, 0) + 1
        self.last_error = f"{stage}: {msg}"

    @property
    def dropped_total(self) -> int:
        return sum(self.dropped.values())

    def to_dict(self) -> dict:
        return {
            "in": self.in_total,
            "out": self.out_total,
            "dropped": dict(self.dropped),
            "dropped_total": self.dropped_total,
            "stage_errors": dict(self.stage_errors),
            "last_error": self.last_error,
            # 丢件率：>0 就说明这条线跟不上，需要降速或加资源
            "drop_rate": (round(self.dropped_total / self.in_total, 4)
                          if self.in_total else 0.0),
        }


# ── 单个工位 ────────────────────────────────────────────
class Stage:
    """流水线上的一个工位。

    每个 Stage 有自己的线程 + 输入队列 + 输出队列，
    **不共享锁**（除了下游队列本身是线程安全的）。
    """

    def __init__(self, name: str, fn: Callable[[Item], Item],
                 out_q: "queue.Queue | None", maxsize: int,
                 stats: PipelineStats, fail_open: bool = True):
        self.name = name
        self.fn = fn
        self.out_q = out_q
        self.in_q: queue.Queue = queue.Queue(maxsize=maxsize)
        self.stats = stats
        # fail_open=True：这件出错就标记失败继续往后走，不中断整条线
        self.fail_open = fail_open
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.processed = 0

    def submit(self, item: Item) -> bool:
        """投递一件。队列满返回 False（调用方负责计数丢弃）。"""
        try:
            self.in_q.put_nowait(item)
            return True
        except queue.Full:
            return False

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name=f"codeqc-stage-{self.name}")
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)
        self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                item = self.in_q.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                break

            t0 = time.perf_counter()
            try:
                item = self.fn(item) or item
            except Exception as e:
                # ★ 单个件出错不能让这个线程死掉 —— 那等于整条线停摆
                self.stats.stage_error(self.name, str(e))
                item.ok = False
                item.error = f"{self.name}: {e}"
                if not self.fail_open:
                    continue
            item.stage_ms(self.name, (time.perf_counter() - t0) * 1000)
            self.processed += 1

            if self.out_q is not None:
                try:
                    self.out_q.put_nowait(item)
                except queue.Full:
                    # 下游堵了：这件在下游被丢
                    self.stats.drop(self.name + "->下游")


# ── 整条流水线 ──────────────────────────────────────────
class PipelineRunner:
    """把一串 Stage 串起来。

    用法：

        stages = [("preprocess", f1), ("ocr", f2), ("judge", f3)]
        p = PipelineRunner(stages, on_done=callback, qsize=32)
        p.start()
        p.submit(item)      # 触发时调用，立即返回

    ★ submit 是**立即返回**的。这是与现状最本质的区别：
      触发处理不再阻塞等 OCR，下一个触发可以马上进来。
    """

    def __init__(self, stages: list[tuple[str, Callable[[Item], Item]]],
                 on_done: Callable[[Item], None] | None = None,
                 qsize: int = 32):
        self.stats = PipelineStats()
        self.qsize = qsize
        self.on_done = on_done
        self._seq = 0
        self._seq_lock = threading.Lock()
        self._stages: list[Stage] = []
        self._done_q: queue.Queue | None = (
            queue.Queue(maxsize=qsize) if on_done else None)

        # 建链：stage[i].out_q == stage[i+1].in_q
        prev_out: queue.Queue | None = None
        for i, (name, fn) in enumerate(stages):
            is_last = (i == len(stages) - 1)
            out_q = None if is_last else queue.Queue(maxsize=qsize)
            st = Stage(name, fn, out_q, qsize, self.stats)
            # 把上一层的输出接到这一层的输入
            if prev_out is not None:
                st.in_q = prev_out           # 共用同一个队列对象
            self._stages.append(st)
            prev_out = out_q
        # 最后一层的输出交给完成回调
        if self._stages and self._done_q is not None:
            self._stages[-1].out_q = self._done_q

        self._done_thread: threading.Thread | None = None
        self._stop = threading.Event()

    def next_seq(self) -> int:
        with self._seq_lock:
            self._seq += 1
            return self._seq

    def start(self) -> None:
        for st in self._stages:
            st.start()
        if self._done_q is not None and self.on_done is not None:
            self._done_thread = threading.Thread(
                target=self._drain_done, daemon=True,
                name="codeqc-pipeline-done")
            self._done_thread.start()

    def _drain_done(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._done_q.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                break
            self.stats.out_total += 1
            try:
                self.on_done(item)
            except Exception as e:
                self.stats.stage_error("on_done", str(e))

    def submit(self, item: Item) -> bool:
        """投一件进流水线。返回是否成功（False = 入口队列满，被丢弃）。"""
        if not self._stages:
            return False
        self.stats.in_total += 1
        ok = self._stages[0].submit(item)
        if not ok:
            self.stats.drop("入口")
        return ok

    def queue_depths(self) -> dict[str, int]:
        """各工位积压深度。**这是判断"哪一层跟不上"的唯一窗口**。"""
        return {st.name: st.in_q.qsize() for st in self._stages}

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        for st in self._stages:
            st.stop(timeout)
        if self._done_q is not None:
            try:
                self._done_q.put_nowait(None)
            except queue.Full:
                pass
        if self._done_thread:
            self._done_thread.join(timeout=timeout)

    def state(self) -> dict:
        return {
            "stages": [
                {"name": st.name, "queued": st.in_q.qsize(),
                 "processed": st.processed}
                for st in self._stages
            ],
            "stats": self.stats.to_dict(),
        }
