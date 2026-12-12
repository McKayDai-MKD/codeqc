"""流水线调度：并行要真并行、丢件要能看见、序号不能乱。

## 为什么这组测试非写不可

流水线是**唯一一个"看起来在工作、实际在丢数据"的组件**。

同步版本出错会直接报错，你马上就知道了。
并行版本出错是：产量数字照涨、界面照绿、但实际有三成件没被检 ——
这种问题在现场可能要几个月才被发现，而那时已经出了几万件错货。

所以这里重点测三件事：
1. **真并行**（不是假并发，耗时确实降下来）
2. **丢件必须计数**（不能静默消失）
3. **序号不乱**（不能张冠李戴）
"""

import threading
import time

import pytest

from codeqc.engine.pipeline import Item, PipelineRunner, PipelineStats


def _sleep_stage(ms: float):
    def fn(item: Item) -> Item:
        time.sleep(ms / 1000.0)
        return item
    return fn


def _tag_stage(tag: str):
    def fn(item: Item) -> Item:
        item.payload.setdefault("tags", []).append(tag)
        return item
    return fn


# ── 真并行 ──────────────────────────────────────────────
def test_pipeline_is_actually_parallel():
    """★ 三层各 50ms，串行要 150ms/件；流水线应接近 50ms/件。

    这是整个改动的核心价值。如果这条不过，说明还是在串行。
    """
    done = []
    lock = threading.Lock()

    def on_done(it):
        with lock:
            done.append(it)

    p = PipelineRunner(
        [("a", _sleep_stage(50)), ("b", _sleep_stage(50)),
         ("c", _sleep_stage(50))],
        on_done=on_done, qsize=32)
    p.start()
    t0 = time.perf_counter()
    for i in range(12):
        p.submit(Item(seq=i, t_trigger=time.time()))
    # 等全部完成
    for _ in range(300):
        if len(done) >= 12:
            break
        time.sleep(0.02)
    elapsed = (time.perf_counter() - t0) * 1000
    p.stop()

    assert len(done) == 12, f"只完成了 {len(done)}/12"
    # 串行 12*150=1800ms；流水线理论 12*50+100=700ms
    assert elapsed < 1000, f"耗时 {elapsed:.0f}ms，看着像串行（应 <1000ms）"


def test_slowest_stage_determines_rate():
    """节拍由最慢那层决定 —— 验证瓶颈识别。"""
    done = []
    p = PipelineRunner(
        [("fast", _sleep_stage(5)), ("slow", _sleep_stage(40))],
        on_done=lambda it: done.append(it), qsize=64)
    p.start()
    t0 = time.perf_counter()
    for i in range(20):
        p.submit(Item(seq=i, t_trigger=time.time()))
    for _ in range(400):
        if len(done) >= 20:
            break
        time.sleep(0.01)
    elapsed = (time.perf_counter() - t0) * 1000
    p.stop()
    # 20 件 * 40ms = 800ms 左右（不算启动开销）
    assert 700 < elapsed < 1200, f"耗时 {elapsed:.0f}ms 与瓶颈 40ms 不符"


# ── 序号不能乱 ──────────────────────────────────────────
def test_seq_never_scrambled():
    """★ 并行后结果顺序会乱，但 seq 必须一一对应。

    这是"张冠李戴"防线的核心测试。
    """
    done = []
    lock = threading.Lock()

    def slow_random(it):
        # 故意让每件耗时不同，制造乱序
        time.sleep((it.seq % 5) * 0.004)
        it.payload["echo"] = it.seq
        return it

    def on_done(it):
        with lock:
            done.append(it)

    p = PipelineRunner([("shuffle", slow_random)], on_done=on_done, qsize=64)
    p.start()
    for i in range(30):
        p.submit(Item(seq=i, t_trigger=time.time()))
    for _ in range(400):
        if len(done) >= 30:
            break
        time.sleep(0.01)
    p.stop()

    assert len(done) == 30
    for it in done:
        assert it.payload["echo"] == it.seq, (
            f"seq={it.seq} 但 payload 里回显 {it.payload['echo']} —— 张冠李戴")


def test_next_seq_is_monotonic():
    """序号必须单调递增且唯一（多线程下不能重复）。"""
    p = PipelineRunner([("noop", lambda it: it)], qsize=8)
    got = []
    lock = threading.Lock()

    def grab():
        for _ in range(200):
            s = p.next_seq()
            with lock:
                got.append(s)

    ts = [threading.Thread(target=grab) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    assert len(set(got)) == len(got), "序号出现重复"
    assert max(got) == len(got), "序号不是连续的"


# ── 丢件必须可见 ────────────────────────────────────────
def test_drop_is_counted_not_silent():
    """★ 入口队列满时必须计数。

    产线不会因为软件忙就停。队列满了只能丢，
    但**丢掉必须能被看见** —— 否则产量数字对不上，没人查得出来。
    """
    p = PipelineRunner([("slow", _sleep_stage(200))], qsize=2)
    # 故意不启动消费线程 → 队列很快满
    dropped = 0
    for i in range(10):
        if not p.submit(Item(seq=i, t_trigger=time.time())):
            dropped += 1
    st = p.stats.to_dict()
    assert dropped > 0, "队列满了却没触发丢弃"
    assert st["dropped_total"] == dropped, "丢了但没计数"
    assert st["dropped"].get("入口", 0) == dropped
    assert st["drop_rate"] > 0


def test_drop_rate_zero_when_healthy():
    """正常消费时丢件率必须是 0 —— 否则说明容量设太小。"""
    done = []
    p = PipelineRunner([("fast", _sleep_stage(1))],
                       on_done=lambda it: done.append(it), qsize=64)
    p.start()
    for i in range(50):
        p.submit(Item(seq=i, t_trigger=time.time()))
        time.sleep(0.003)
    for _ in range(300):
        if len(done) >= 50:
            break
        time.sleep(0.01)
    p.stop()
    assert p.stats.dropped_total == 0, "健康状态下不该丢件"


# ── 单件出错不能拖垮整条线 ───────────────────────────────
def test_stage_error_does_not_kill_pipeline():
    """★ 某件在某层抛异常，只能让那件失败，不能让线程死掉。

    如果这层线程死了，后面所有件都堆在队列里 → 全线停摆。
    """
    seen = []

    def flaky(it):
        if it.seq == 2:
            raise ValueError("模拟 OCR 崩溃")
        seen.append(it.seq)
        return it

    done = []
    p = PipelineRunner([("flaky", flaky)], on_done=lambda it: done.append(it),
                       qsize=32)
    p.start()
    for i in range(6):
        p.submit(Item(seq=i, t_trigger=time.time()))
    for _ in range(300):
        if len(done) >= 6:
            break
        time.sleep(0.01)
    p.stop()

    assert len(done) == 6, f"只出来 {len(done)} 件，流水线被打断了"
    bad = [it for it in done if it.seq == 2]
    assert bad and not bad[0].ok, "失败的那件没被标记"
    assert "OCR" in bad[0].error or "模拟" in bad[0].error
    assert set(seen) == {0, 1, 3, 4, 5}, "其它件受了牵连"
    assert p.stats.stage_errors, "错误没计数"


def test_stage_error_counted():
    """错误必须计数，不能只是打印一行日志。"""
    def always_fail(it):
        raise RuntimeError("boom")

    p = PipelineRunner([("bad", always_fail)],
                       on_done=lambda it: None, qsize=16)
    p.start()
    for i in range(3):
        p.submit(Item(seq=i, t_trigger=time.time()))
    time.sleep(0.5)
    p.stop()
    st = p.stats.to_dict()
    assert st["stage_errors"].get("bad", 0) == 3


# ── 可观测性 ────────────────────────────────────────────
def test_queue_depths_exposed():
    """必须能看到每层积压深度。

    这是判断"哪一层跟不上"的唯一窗口。
    没有它，现场只能看到"整体变慢"，不知道该加什么资源。
    """
    p = PipelineRunner([("a", _sleep_stage(100)), ("b", _sleep_stage(5))],
                       qsize=16)
    # 不启动，直接看结构
    depths = p.queue_depths()
    assert "a" in depths and "b" in depths
    assert all(v == 0 for v in depths.values())


def test_stage_timing_recorded():
    """每件每层耗时都要记下来，便于事后定位。"""
    done = []
    p = PipelineRunner([("t1", _sleep_stage(10)), ("t2", _sleep_stage(10))],
                       on_done=lambda it: done.append(it), qsize=16)
    p.start()
    p.submit(Item(seq=0, t_trigger=time.time()))
    for _ in range(200):
        if done:
            break
        time.sleep(0.01)
    p.stop()
    stages = done[0].payload.get("_stage_ms", {})
    assert "t1" in stages and "t2" in stages
    assert stages["t1"] >= 9, "耗时记录不准"


# ── 生命周期 ────────────────────────────────────────────
def test_stop_is_clean():
    """停止要能干净退出，不留悬挂线程。"""
    before = threading.active_count()
    p = PipelineRunner([("a", lambda it: it)], qsize=8)
    p.start()
    p.stop()
    time.sleep(0.3)
    after = threading.active_count()
    assert after <= before + 1, f"线程泄漏：{before} → {after}"


def test_submit_before_start_is_safe():
    """没启动就投递不能崩（会堆在队列里，启动后处理）。"""
    p = PipelineRunner([("a", lambda it: it)], qsize=8)
    assert p.submit(Item(seq=0, t_trigger=time.time())) is True


def test_empty_pipeline_submit_returns_false():
    """没有工位时投递应返回 False，不能静默接受。"""
    p = PipelineRunner([], qsize=8)
    assert p.submit(Item(seq=0, t_trigger=time.time())) is False


# ── 与统计对接 ──────────────────────────────────────────
def test_stats_dict_shape():
    """stats 输出字段要稳定（界面和告警都依赖它）。"""
    st = PipelineStats()
    st.drop("入口")
    st.stage_error("ocr", "x")
    d = st.to_dict()
    for k in ("in", "out", "dropped", "dropped_total",
              "stage_errors", "last_error", "drop_rate"):
        assert k in d, f"缺字段 {k}"
