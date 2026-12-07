"""平台抽象层：定义「一块板子要提供什么」。

★ 这个文件存在的意义（以及它的局限）：

  它定义四个接口：取图、等触发、输出信号、推理。
  任何人拿一块新板子，实现这四个接口就能跑。

  **但必须承认一个现实**：现在这四类接口每类只有一个真实现（x86 + Ubuntu）。
  一个接口只有一个实现时，它的形状多半是错的 ——
  比如 grab() 现在假定"同步阻塞拿到图"，而工业相机普遍是回调推帧。
  接第二块板子时，改的很可能是接口本身，不是新增实现。

  这个风险写在 docs/PORTING.md 里，不在代码里假装不存在。

四个接口：

  capture   —— 取图。grab() 拿一帧，或 subscribe() 收回调帧
  trigger   —— 等触发。wait() 阻塞到产品到位，返回 True 才该检测
  output    —— 输出信号。set(channel, value)，给 PLC 或继电器
  inference —— 推理。infer(model, image) -> 结果

★ 为什么要分成四个而不是一个大接口：
  现场经常只换其中一样。比如相机不动、只换 PLC；或板子不动、只换 NPU 模型。
  分开之后每次只实现变动的那一块。
"""
from __future__ import annotations

import abc
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable


class PlatformError(Exception):
    """平台层错误。带 code 便于上层判断能不能恢复。"""
    def __init__(self, message: str, code: str = "E_PLATFORM"):
        super().__init__(message)
        self.message = message
        self.code = code


# ══ ① 取图 ═══════════════════════════════════════════
class CaptureBackend(abc.ABC):
    """取图后端。

    两种模式都要支持（这是被工业相机的现实逼出来的）：
      同步拉   grab()      —— USB 相机、视频文件
      异步推   on_frame()  —— 工业相机（海康/大恒）通常是回调推帧
    如果只支持前者，接工业相机时接口就得改。
    """

    @abc.abstractmethod
    def open(self) -> None: ...

    @abc.abstractmethod
    def grab(self, timeout_ms: int = 3000) -> Any | None:
        """同步取一帧。返回 numpy 数组或 None（超时/掉线）。"""
        ...

    def on_frame(self, callback: Callable[[Any], None]) -> bool:
        """异步推帧。默认不支持，工业相机后端才实现。

        返回 True 表示已切到推模式，调用方应停止调 grab()。
        """
        return False

    @abc.abstractmethod
    def close(self) -> None: ...

    # 可选能力：不支持就返回 False，别抛异常
    def set_exposure(self, value: float) -> bool:
        return False

    def set_gain(self, value: float) -> bool:
        return False

    def info(self) -> dict:
        return {"backend": type(self).__name__}


# ══ ② 触发 ═══════════════════════════════════════════
@dataclass
class TriggerEvent:
    """一次触发事件。

    seq 很重要：它是产品的唯一序号。
    产线上"这次 NG 对应哪个产品"要靠它串起来。
    """
    seq: int
    ts: float
    source: str = ""        # timer / modbus / file / manual / encoder
    pulse_count: int = 0    # 编码器模式下，这次触发对应多少脉冲


class TriggerBackend(abc.ABC):
    """触发源。

    ★ 为什么必须把触发抽出来：
      没有触发，Worker 只能连续跑。连续跑必然同时出现"重复计数"和"漏检"，
      因为检测频率和产品到达频率不可能天然对齐。

    所有实现必须保证：
      1. **每个物理事件只返回一次 True**（去抖）
      2. wait() 有超时，超时返回 False，不能永久阻塞
    """

    @abc.abstractmethod
    def open(self) -> None: ...

    @abc.abstractmethod
    def wait(self, timeout_ms: int = 10000) -> bool:
        """等一个触发。返回 True 表示可以检测了。

        超时返回 False。调用方据此判断"是不是光电开关坏了"。
        """
        ...

    @abc.abstractmethod
    def close(self) -> None: ...

    def last_event(self) -> TriggerEvent | None:
        return None


class TimerTrigger(TriggerBackend):
    """定时器触发（**测试用，不是产线方案**）。

    真实产线上用它 = 回到"连续识别"，会重复计数和漏检。
    保留它只是为了跑测试和演示。
    """

    def __init__(self, hz: float = 1.0):
        self.interval = 1.0 / max(hz, 0.01)
        self._next = 0.0
        self._seq = 0
        self._last: TriggerEvent | None = None

    def open(self) -> None:
        self._next = time.time() + self.interval

    def wait(self, timeout_ms: int = 10000) -> bool:
        now = time.time()
        remain = self._next - now
        if remain > timeout_ms / 1000.0:
            # 下一个触发在超时之后，说明这段时间没有"产品"
            time.sleep(timeout_ms / 1000.0)
            return False
        if remain > 0:
            time.sleep(remain)
        self._next = max(self._next + self.interval, time.time())
        self._seq += 1
        self._last = TriggerEvent(self._seq, time.time(), "timer")
        return True

    def close(self) -> None:
        pass

    def last_event(self) -> TriggerEvent | None:
        return self._last


class ManualTrigger(TriggerBackend):
    """手动触发。给调试和"点一下测一件"用。

    ★ 这里修过一个真 bug：第一版用布尔标志 `_flag`，
      连续 fire 两次时第二次会覆盖第一次，**丢掉一个事件**。
      现场对应：操作工快速点两下，只检测了一件。

      改成计数器：fire 几次就计数几次，wait 消耗一次减一。
    """

    def __init__(self):
        self._pending = 0
        self._lock = threading.Lock()
        self._seq = 0
        self._last: TriggerEvent | None = None

    def fire(self) -> None:
        """外部调用一次 = 触发一次。多次调用会累积，不会丢。"""
        with self._lock:
            self._pending += 1

    def pending(self) -> int:
        with self._lock:
            return self._pending

    def open(self) -> None:
        with self._lock:
            self._pending = 0

    def wait(self, timeout_ms: int = 10000) -> bool:
        deadline = time.time() + timeout_ms / 1000.0
        while time.time() < deadline:
            with self._lock:
                if self._pending > 0:
                    self._pending -= 1
                    self._seq += 1
                    self._last = TriggerEvent(self._seq, time.time(), "manual")
                    return True
            time.sleep(0.005)
        return False

    def close(self) -> None:
        pass

    def last_event(self) -> TriggerEvent | None:
        return self._last


class FileTrigger(TriggerBackend):
    """文件信号触发。给"没有 IO 硬件但要测流程"的场合。

    外部脚本 touch 一下文件 = 触发一次。
    实测用途：现场调试时手动喂触发，比改代码快。
    """

    def __init__(self, path: str, poll_ms: int = 10):
        self.path = path
        self.poll = poll_ms / 1000.0
        self._seq = 0
        self._last: TriggerEvent | None = None
        self._mtime = 0.0

    def open(self) -> None:
        import os
        self._mtime = os.path.getmtime(self.path) if os.path.exists(self.path) else 0.0

    def wait(self, timeout_ms: int = 10000) -> bool:
        import os
        deadline = time.time() + timeout_ms / 1000.0
        while time.time() < deadline:
            try:
                if os.path.exists(self.path):
                    mt = os.path.getmtime(self.path)
                    if mt > self._mtime:
                        self._mtime = mt
                        self._seq += 1
                        self._last = TriggerEvent(self._seq, time.time(), "file")
                        return True
            except OSError:
                pass
            time.sleep(self.poll)
        return False

    def close(self) -> None:
        pass

    def last_event(self) -> TriggerEvent | None:
        return self._last


class ModbusCoilTrigger(TriggerBackend):
    """Modbus 线圈触发（**真实产线的标准做法**）。

    PLC 侧：光电开关一动作，PLC 把某个线圈置 1。
    Worker 侧：轮询这个线圈，检测上升沿（0→1）。

    ★ 必须做去抖：机械开关和长线会抖，一次动作可能产生多个 0→1。
      做法：检测到上升沿后，在 debounce_ms 内忽略后续变化。

    ★ 必须做下降沿判定：只认 0→1，不认 1→1。
      否则线圈一直保持 1 时会连续触发，等于没有触发。
    """

    def __init__(self, host: str, port: int, unit: int, coil_addr: int,
                 poll_ms: int = 10, debounce_ms: int = 30):
        self.host = host
        self.port = port
        self.unit = unit
        self.coil_addr = coil_addr
        self.poll = poll_ms / 1000.0
        self.debounce = debounce_ms / 1000.0
        self._client = None
        self._prev = False
        self._last_rise = 0.0
        self._seq = 0
        self._last: TriggerEvent | None = None

    def open(self) -> None:
        from ..capabilities.io_comm import ModbusTcpClient
        self._client = ModbusTcpClient(self.host, self.port, self.unit)
        self._client.connect()
        self._prev = False

    def _poll_once(self) -> bool | None:
        """读一次线圈。失败返回 None（网络问题），成功返回布尔。"""
        try:
            return self._client.read_coils(self.coil_addr, 1)[0]
        except Exception:
            return None

    def wait(self, timeout_ms: int = 10000) -> bool:
        """等一次上升沿。

        ★ 这里修过一个会让设备"第 2 个产品就再也不触发"的 bug：

          第一版的 _prev 只在"检测到上升沿"时更新，
          wait() 超时直接 return，跳过了 _prev 的更新。
          后果：线圈 1→0 的变化若发生在超时返回那一刻，_prev 仍是 True，
          之后永远检测不到下一次上升沿 —— 必须重启服务才能恢复。

          修法：**每一轮轮询都更新 _prev**，不管是否触发、是否超时。
          这个状态更新的位置比判定逻辑更重要。
        """
        deadline = time.time() + timeout_ms / 1000.0
        while time.time() < deadline:
            cur = self._poll_once()
            if cur is None:
                time.sleep(self.poll)
                continue

            now = time.time()
            prev_snapshot = self._prev
            # 每轮先更新状态，再判定。顺序不能反。
            self._prev = cur

            # 上升沿判定：只认 0->1，不认 1->1
            if cur and not prev_snapshot:
                # ★ 去抖的正确语义（第一版搞错了）：
                #   去抖期内再来一次上升沿，**不是抖动，是新的一个产品**。
                #   抖动表现为"极短时间内多次 0->1"，那本身就是多次上升沿。
                #   正确做法：只在"信号还没稳定下来"时忽略，
                #   也就是要求两次上升沿之间至少隔 debounce 时间才算新事件。
                #   而抖动产生的上升沿间隔远小于 debounce，自然被滤掉。
                if now - self._last_rise >= self.debounce:
                    self._last_rise = now
                    self._seq += 1
                    self._last = TriggerEvent(self._seq, now, "modbus")
                    return True
                # 去抖期内：吞掉这次，但记下来便于诊断
                self._debounced = getattr(self, "_debounced", 0) + 1
            time.sleep(self.poll)
        return False

    def debounced_count(self) -> int:
        """被去抖吞掉的上升沿次数。用于诊断抖动有多严重。"""
        return getattr(self, "_debounced", 0)

    def close(self) -> None:
        if self._client:
            self._client.close()
            self._client = None

    def last_event(self) -> TriggerEvent | None:
        return self._last


# ══ ③ 输出 ═══════════════════════════════════════════
class OutputBackend(abc.ABC):
    """输出后端。set() 是唯一的动作接口。

    channel 的语义由实现定义，但要稳定：
      modbus 实现里 channel 是线圈地址
      gpio 实现里 channel 是引脚号
    """

    @abc.abstractmethod
    def open(self) -> None: ...

    @abc.abstractmethod
    def set(self, channel: int | str, value: bool | int) -> None: ...

    @abc.abstractmethod
    def close(self) -> None: ...


# ══ ④ 推理 ═══════════════════════════════════════════
class InferenceBackend(abc.ABC):
    """推理后端。

    ★ 为什么现在要定义它：Paddle 直接写在 ocr.py 里，换 RKNN 就得改能力单元。
      抽出来之后，ocr 只依赖这个接口，换后端不影响识别逻辑。
    """

    @abc.abstractmethod
    def load(self, model_path: str, **opts) -> None: ...

    @abc.abstractmethod
    def run(self, inputs: dict) -> dict: ...

    def close(self) -> None:
        pass

    def info(self) -> dict:
        return {"backend": type(self).__name__}


# ══ 平台描述 ═════════════════════════════════════════
@dataclass
class Platform:
    """一个具体平台的四个后端集合。

    新板子要做的就是构造一个 Platform，把四个后端填上。
    填不了的留 None，由调用方决定降级还是报错。
    """
    name: str
    arch: str = ""
    capture: CaptureBackend | None = None
    trigger: TriggerBackend | None = None
    output: OutputBackend | None = None
    inference: InferenceBackend | None = None
    notes: list[str] = field(default_factory=list)

    def describe(self) -> dict:
        return {
            "name": self.name,
            "arch": self.arch,
            "capture": self.capture.info() if self.capture else None,
            "trigger": type(self.trigger).__name__ if self.trigger else None,
            "output": type(self.output).__name__ if self.output else None,
            "inference": self.inference.info() if self.inference else None,
            "notes": self.notes,
        }

    def missing(self) -> list[str]:
        """哪些后端没提供。移植时必须先看这个。"""
        miss = []
        if self.capture is None:
            miss.append("capture（取图）")
        if self.trigger is None:
            miss.append("trigger（触发）")
        if self.output is None:
            miss.append("output（输出）")
        if self.inference is None:
            miss.append("inference（推理）")
        return miss
