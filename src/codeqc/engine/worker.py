"""常驻 Worker：产线连续过件的运行形态。

★ 为什么必须有这个（实测依据）：
  命令行模式每跑一次都要重新 setup 模型：
    首次 setup 2846ms
    之后每个新实例仍要 720ms
    实测：每次新建实例跑一次 1693ms vs 复用实例 910ms —— 每次白扔 766ms

  产线连续过件时这是不可接受的。所以模型必须只加载一次，常驻复用。

★ 三种运行模式：

  1. free_running（自由运行）
     不停取帧、不停检测。适合调试和录像回放。
     缺点：产线停了你还在跑，会浪费算力。

  2. triggered（触发式）—— 产线标准模式
     等外部触发信号（光电开关）。每次触发处理一帧。
     触发源可以是：
       - 内部定时器（测试用）
       - IO 输入（Modbus 线圈，真实产线）
       - 手动 HTTP 请求（调试）
     没触发就不检测，不浪费算力。

  3. single_shot（单次）
     由外部调用一次跑一帧，用于调试。

★ 关键技术点：

  **流程热加载**：改了 YAML 不用重启 Worker。
  换产品时操作工改配方，不能要求他重启服务。

  **优雅退出**：收到 SIGTERM 时先处理完当前帧，再退出。
  不能正在发 PLC 信号时被砍掉。

  **统计要实时**：OK/NG 数、平均耗时、故障次数。
  这些是"设备在正常干活"的唯一证据。
"""
from __future__ import annotations

import json
import os
import signal
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..platform.base import (FileTrigger, ManualTrigger, ModbusCoilTrigger,
                             TimerTrigger, TriggerBackend, TriggerEvent)
from .executor import Executor, PipelineSpec, load_yaml


def _warn(msg: str) -> None:
    """告警输出。写成一行，便于被日志采集到。"""
    print(f"[WARN] {msg}", flush=True)


@dataclass
class Stats:
    """运行统计。所有字段都必须是纯数值（可安全上报）。"""
    started_at: float = field(default_factory=time.time)
    frames: int = 0
    ok_count: int = 0
    ng_count: int = 0
    error_count: int = 0
    trigger_count: int = 0
    trigger_timeouts: int = 0      # 触发超时次数（光电开关可能坏了）
    duplicate_skips: int = 0       # 因"还没有新触发"跳过的次数
    last_frame_ts: float = 0.0
    last_error: str = ""
    total_ms: float = 0.0
    max_ms: float = 0.0

    def record(self, ok: bool, ms: float, err: str = "") -> None:
        self.frames += 1
        self.total_ms += ms
        self.max_ms = max(self.max_ms, ms)
        self.last_frame_ts = time.time()
        if err:
            self.error_count += 1
            self.last_error = err[:200]
        elif ok:
            self.ok_count += 1
        else:
            self.ng_count += 1

    def to_dict(self) -> dict:
        avg = self.total_ms / self.frames if self.frames else 0.0
        runtime = time.time() - self.started_at
        return {
            "uptime_sec": round(runtime),
            "frames": self.frames,
            "ok": self.ok_count,
            "ng": self.ng_count,
            "errors": self.error_count,
            "triggers": self.trigger_count,
            "trigger_timeouts": self.trigger_timeouts,
            "ng_rate": round(self.ng_count / self.frames, 4) if self.frames else 0.0,
            "avg_ms": round(avg, 1),
            "max_ms": round(self.max_ms, 1),
            "fps": round(self.frames / runtime, 3) if runtime > 0 else 0.0,
            "last_error": self.last_error or None,
            "last_frame_age_sec": (round(time.time() - self.last_frame_ts, 1)
                                   if self.last_frame_ts else None),
        }


class Worker:
    """常驻检测 Worker。

    生命周期：
      w = Worker("pipelines/x.yaml")
      w.start()        # 后台线程开始跑，立即返回
      ...              # 可随时 w.stats() / w.state()
      w.stop()         # 优雅停止（等当前帧处理完）
    """

    def __init__(self, pipeline_path: str | Path,
                 mode: str = "free_running",
                 interval_ms: int = 0,
                 trigger_hz: float = 1.0,
                 max_consecutive_errors: int = 10,
                 trigger: TriggerBackend | None = None,
                 trigger_timeout_ms: int = 10000):
        self.pipeline_path = Path(pipeline_path)
        self.mode = mode
        self.interval_ms = interval_ms
        self.trigger_hz = trigger_hz
        self.max_consecutive_errors = max_consecutive_errors
        # ★ triggered 模式必须给一个真触发源。
        #   不给的话会退化成定时器 —— 那就是"连续识别"，会重复计数和漏检。
        #   这里保留 timer 只是为了跑测试，真实部署要传 ModbusCoilTrigger。
        self._trigger = trigger
        self.trigger_timeout_ms = trigger_timeout_ms
        self._trigger_warned = False

        self.stats = Stats()
        self._executor: Executor | None = None
        self._spec_mtime: float = 0.0
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._lock = threading.RLock()
        self._consecutive_errors = 0
        self._last_fatal = False
        self._running = False
        self._paused = False
        self._last_result: dict = {}
        self._reload_count = 0

    # ── 流程加载与热更新 ────────────────────────────
    def _ensure_executor(self) -> Executor:
        """加载流程；文件变了就重新加载（热更新）。"""
        mtime = self.pipeline_path.stat().st_mtime
        if self._executor is None or mtime != self._spec_mtime:
            old = self._executor
            spec = load_yaml(str(self.pipeline_path))
            new_ex = Executor(spec)
            # 先建新的再换，避免"关旧的之后、开新的之前"这段空窗出错
            self._executor = new_ex
            self._spec_mtime = mtime
            self._reload_count += 1
            if old is not None:
                try:
                    old.close()
                except Exception:
                    pass
        return self._executor

    @property
    def reload_count(self) -> int:
        return self._reload_count

    # ── 处理一帧 ────────────────────────────────────
    def process_once(self) -> dict:
        """跑一次流程。返回结果摘要（可安全序列化）。"""
        with self._lock:
            ex = self._ensure_executor()
            t0 = time.perf_counter()
            try:
                r = ex.run({})
                ms = (time.perf_counter() - t0) * 1000
                out = r.outputs or {}
                ok = bool(out.get("ok", r.ok))
                err = "" if r.ok else (r.error or "流程有节点失败")
                self.stats.record(ok, ms, err)
                if r.ok:
                    self._consecutive_errors = 0
                    self._last_fatal = False
                else:
                    self._consecutive_errors += 1
                    # 只有"节点真挂了"才算致命；判 NG 不算
                    self._last_fatal = any(
                        (nr.error_code in self.FATAL_CODES)
                        for nr in r.results if not nr.ok)
                brief = {
                    "ok": ok,
                    "reason": out.get("reason") or err,
                    "ng_fields": out.get("ng_fields") or [],
                    "elapsed_ms": round(ms, 1),
                    "total_ms": round(r.total_ms, 1),
                }
                self._last_result = brief
                return brief
            except Exception as e:
                ms = (time.perf_counter() - t0) * 1000
                msg = f"{type(e).__name__}: {e}"
                self.stats.record(False, ms, msg)
                self._consecutive_errors += 1
                self._last_fatal = True     # 未捕获异常肯定是真问题
                brief = {"ok": False, "reason": msg, "ng_fields": [],
                         "elapsed_ms": round(ms, 1), "total_ms": round(ms, 1)}
                self._last_result = brief
                return brief

    # ── 主循环 ──────────────────────────────────────
    def _loop(self) -> None:
        """主循环。

        ★ 两种模式的行为差别（这是这次修改的核心）：

          free_running  连续跑。**只适合调试**：产线上会重复计数和漏检。
          triggered     等触发才跑。**产线标准**。没触发就什么都别做。

          第一版的 triggered 用定时器冒充触发，等于还是连续跑。
          现在改成真的等 TriggerBackend.wait()。
        """
        self._running = True
        interval_s = max(self.interval_ms, 0) / 1000.0

        # triggered 模式初始化触发源
        trig = self._trigger
        if self.mode == "triggered":
            if trig is None:
                # 没给真触发源 -> 明确告警，不能静默退化成定时器
                _warn("triggered 模式未提供触发源，退化为定时器。"
                      "**这不是产线可用的配置**，会重复计数和漏检。")
                trig = TimerTrigger(self.trigger_hz)
                self._trigger = trig
            trig.open()

        try:
            while not self._stop_event.is_set():
                if self._paused:
                    self._stop_event.wait(0.1)
                    continue

                if self.mode == "triggered":
                    # 等真实触发。没触发就什么都不做。
                    fired = trig.wait(self.trigger_timeout_ms)
                    if not fired:
                        self.stats.trigger_timeouts += 1
                        _warn(f"等待触发超时（{self.trigger_timeout_ms}ms）。"
                              f"可能原因：光电开关坏了 / 线松了 / PLC 没给信号。"
                              f"累计 {self.stats.trigger_timeouts} 次")
                        continue
                    self.stats.trigger_count += 1

                self.process_once()

                # 连续错误过多 -> 暂停，只针对真故障
                if (self._consecutive_errors >= self.max_consecutive_errors
                        and self._last_error_is_fatal()):
                    self._paused = True
                    self.stats.last_error = (
                        f"连续失败 {self._consecutive_errors} 次，已自动暂停。"
                        f"最后一次：{self.stats.last_error}")
                    self._stop_event.wait(1.0)
                    self._consecutive_errors = 0
                    continue

                if self.mode != "triggered" and interval_s > 0:
                    self._stop_event.wait(interval_s)
        finally:
            if self.mode == "triggered" and trig is not None:
                try:
                    trig.close()
                except Exception:
                    pass
            self._running = False

    def last_trigger(self) -> TriggerEvent | None:
        if self._trigger is None:
            return None
        return self._trigger.last_event()

    @property
    def trigger_source(self) -> str:
        if self._trigger is None:
            return "none"
        return type(self._trigger).__name__

    # 这些错误码代表硬件/配置真出问题，需要暂停等人处理
    FATAL_CODES = frozenset({
        "E_CAM_NO_SOURCE", "E_CAM_OPEN_FAILED", "E_CAM_NO_FRAME",
        "E_BAD_PARAM", "E_BAD_BACKEND", "E_NO_OCR_ENGINE",
    })

    def _last_error_is_fatal(self) -> bool:
        """最近一次错误是否是「真故障」。

        注意：判 NG **不是**故障。产线上大量产品不合格是正常的，
        设备不该因此暂停。
        """
        return getattr(self, "_last_fatal", False)

    # ── 控制接口 ────────────────────────────────────
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._ensure_executor()      # 启动就加载，别等第一帧
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="codeqc-worker")
        self._thread.start()
        # 等循环真的开始
        for _ in range(100):
            if self._running:
                break
            time.sleep(0.01)

    def stop(self, timeout: float = 10.0) -> None:
        """优雅停止：等当前帧处理完。"""
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=timeout)
        with self._lock:
            if self._executor:
                try:
                    self._executor.close()
                except Exception:
                    pass
                self._executor = None

    def pause(self) -> None:
        self._paused = True

    def resume(self) -> None:
        self._paused = False
        self._consecutive_errors = 0

    # ── 状态查询 ────────────────────────────────────
    def is_running(self) -> bool:
        return self._running and not self._stop_event.is_set()

    def state(self) -> dict:
        return {
            "running": self.is_running(),
            "paused": self._paused,
            "mode": self.mode,
            "pipeline": self.pipeline_path.name,
            "reload_count": self._reload_count,
            "trigger_source": self.trigger_source,
            "stats": self.stats.to_dict(),
            "last_result": self._last_result or None,
        }


# ── 进程信号处理（用于 systemd 管理）────────────────
class SignalGuard:
    """把 SIGTERM/SIGINT 转成优雅停止。

    ★ 为什么重要：升级或重启时 systemd 发 SIGTERM，
      如果正在给 PLC 发信号时被硬砍，可能留下一个半截的信号，
      PLC 那边会等不到回落。必须先处理完当前帧再退。
    """

    def __init__(self, worker: Worker):
        self.worker = worker
        self._orig: dict[int, Any] = {}

    def __enter__(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                self._orig[sig] = signal.getsignal(sig)
                signal.signal(sig, self._handle)
            except (ValueError, OSError):
                pass    # 非主线程无法注册信号，忽略
        return self

    def _handle(self, signum, frame):
        print(f"\n收到信号 {signum}，正在优雅停止（等当前帧处理完）...", flush=True)
        self.worker.stop(timeout=15.0)
        print("已停止", flush=True)

    def __exit__(self, *a):
        for sig, h in self._orig.items():
            try:
                signal.signal(sig, h)
            except (ValueError, OSError):
                pass


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="codeqc-worker",
                                 description="常驻检测 Worker")
    ap.add_argument("pipeline", help="流程 YAML 路径")
    ap.add_argument("--mode", default="free_running",
                    choices=["free_running", "triggered", "single_shot"])
    ap.add_argument("--interval-ms", type=int, default=0,
                    help="free_running 模式下两帧之间的间隔；0=不停跑")
    ap.add_argument("--trigger-hz", type=float, default=1.0,
                    help="定时器触发的频率（仅测试用）")
    ap.add_argument("--trigger", default="",
                    choices=["", "timer", "manual", "file", "modbus"],
                    help="触发源。triggered 模式下强烈建议用 modbus（真实产线）")
    ap.add_argument("--trigger-file", default="/tmp/codeqc-trigger",
                    help="file 触发源监听的文件路径")
    ap.add_argument("--plc-host", default="127.0.0.1", help="PLC 地址")
    ap.add_argument("--plc-port", type=int, default=502, help="PLC 端口")
    ap.add_argument("--plc-unit", type=int, default=1, help="PLC 站号")
    ap.add_argument("--plc-coil", type=int, default=0, help="触发信号线圈地址")
    ap.add_argument("--debounce-ms", type=int, default=30, help="去抖时间")
    ap.add_argument("--trigger-timeout-ms", type=int, default=10000,
                    help="等触发超时（超时报警，防光电开关坏了无限等）")
    args = ap.parse_args(argv)

    trig = None
    if args.trigger == "timer":
        trig = TimerTrigger(args.trigger_hz)
    elif args.trigger == "manual":
        trig = ManualTrigger()
    elif args.trigger == "file":
        trig = FileTrigger(args.trigger_file)
    elif args.trigger == "modbus":
        trig = ModbusCoilTrigger(args.plc_host, args.plc_port, args.plc_unit,
                                 args.plc_coil, debounce_ms=args.debounce_ms)

    w = Worker(args.pipeline, mode=args.mode,
               interval_ms=args.interval_ms, trigger_hz=args.trigger_hz,
               trigger=trig, trigger_timeout_ms=args.trigger_timeout_ms)

    if args.mode == "single_shot":
        r = w.process_once()
        print(json.dumps(r, ensure_ascii=False, indent=1))
        return 0 if r["ok"] else 2

    src = w.trigger_source if args.mode == "triggered" else "（连续模式）"
    print(f"启动 Worker  流程={args.pipeline}  模式={args.mode}  触发源={src}")
    if args.mode == "triggered" and args.trigger in ("", "timer"):
        print("  ⚠️  警告：当前触发源不是真实 IO。产线上会重复计数和漏检，"
              "仅限调试使用。真实部署请用 --trigger modbus")
    with SignalGuard(w):
        w.start()
        print("已启动，Ctrl+C 停止", flush=True)
        try:
            last_print = 0.0
            while w.is_running():
                time.sleep(0.5)
                # 每 5 秒打印一次统计，便于观察
                if time.time() - last_print >= 5.0:
                    s = w.stats.to_dict()
                    print(f"  帧={s['frames']} OK={s['ok']} NG={s['ng']} "
                          f"错误={s['errors']} 触发={s['triggers']} "
                          f"触发超时={s['trigger_timeouts']} "
                          f"平均={s['avg_ms']}ms 触发源={w.trigger_source}", flush=True)
                    last_print = time.time()
                    if w._paused:
                        print(f"  ⚠️ 已暂停：{s['last_error']}", flush=True)
        except KeyboardInterrupt:
            pass
        finally:
            w.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
