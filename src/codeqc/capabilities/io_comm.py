"""IO 通信：把判定结果送出去。

为什么这个模块决定了"能不能装进产线"：
  检测出 OK/NG 只是自己知道。产线要知道 —— 要么给 PLC 一个电平信号（走或停），
  要么给上层系统一个寄存器值（MES 记录）。
  没有这一步，设备就只是个"看图软件"。

设计依据（同类产品 OutputSettings.xml 实测参数）：
  Channel="1" Judgement="OK"      OK 走 1 号通道
  Channel="2" Judgement="NG"      NG 走 2 号通道
  IOPulseWidth="100"              脉冲宽度 100ms
  IOPolarity="true"               极性可反转
  IODelay="0"                     输出延时

  RegScanRate="500"               Modbus 寄存器扫描周期 500ms

★ 三条关键设计决定：

1. **OK/NG 必须是两个独立通道，不是一个信号的电平高低。**
   同类产品这么做是对的。原因：PLC 侧如果第一次漏读，单通道只能等下一次；
   双通道可以让 PLC 分别接不同输入点，配合脉冲宽度确保不丢。

2. **必须有"脉冲"模式，不能只有"保持"。**
   保持电平会让 PLC 以为一直有信号；脉冲（如 100ms）才是一次事件。

3. **通信失败不能阻塞检测主流程。**
   IO 断了，检测还得继续跑并记录结果，不能因为发不出去就卡死。

★ 协议实现策略：
  核心写一个抽象的 IoChannel，然后各协议适配。
  第一版只做两个最短路径：Modbus TCP（最通用）+ 文件/命令行（用于测试和无 PLC 场景）。
  真实 DI/DO 卡（研华等）需要硬件 + 厂商 SDK，没有硬件没法测，留接口不实现。
"""
from __future__ import annotations

import os
import socket
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .base import BaseCapability, CapabilityError, Param


# ── Modbus TCP 客户端（最小实现，不依赖第三方库）──────────
class ModbusTcpClient:
    """最小的 Modbus TCP 客户端。

    ★ 为什么手写而不装 pymodbus：
      1. 只需要写单个线圈/寄存器，功能极少
      2. 少一个依赖就少一个在客户机器上装不上来的风险
      3. 代码量不到 100 行，可控

    支持的功能码：
      0x05 写单个线圈（Write Single Coil）
      0x06 写单个寄存器（Write Single Register）
      0x0F 写多个线圈
      0x10 写多个寄存器
      0x01/0x03 读（用于回读验证）
    """

    def __init__(self, host: str, port: int = 502, unit: int = 1,
                 timeout: float = 1.0, reconnect_backoff: float = 2.0):
        self.host = host
        self.port = port
        self.unit = unit
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._tid = 0
        self._lock = threading.Lock()
        # 重连退避：断网后不要每次都阻塞去连，
        # 否则产线连续过件时每次都要等 1 秒超时，越积越多
        self._reconnect_backoff = reconnect_backoff
        self._last_fail_at = 0.0

    def connect(self) -> None:
        if self._sock is not None:
            return
        # 退避期内不再尝试，直接失败（快速返回，不阻塞主流程）
        now = time.time()
        if self._last_fail_at and (now - self._last_fail_at) < self._reconnect_backoff:
            remain = self._reconnect_backoff - (now - self._last_fail_at)
            raise CapabilityError(
                f"PLC 连接不可用，{remain:.1f} 秒后重试（地址 {self.host}:{self.port}）",
                "E_IO_BACKOFF")
        try:
            s = socket.create_connection((self.host, self.port), timeout=self.timeout)
            s.settimeout(self.timeout)
            self._sock = s
            self._last_fail_at = 0.0
        except Exception:
            self._last_fail_at = now
            raise

    def close(self) -> None:
        if self._sock:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None

    def _next_tid(self) -> int:
        self._tid = (self._tid + 1) & 0xFFFF
        return self._tid

    def _request(self, pdu: bytes) -> bytes:
        """发送 PDU，返回响应 PDU（去掉 MBAP 头）"""
        if self._sock is None:
            self.connect()
        tid = self._next_tid()
        # MBAP: tid(2) pid(2) len(2) unit(1)
        mbap = struct.pack(">HHHB", tid, 0, len(pdu) + 1, self.unit)
        with self._lock:
            self._sock.sendall(mbap + pdu)
            head = self._recv_exact(7)
            _tid, _pid, length, _unit = struct.unpack(">HHHB", head)
            body = self._recv_exact(length - 1)
        if body and body[0] & 0x80:
            code = body[1] if len(body) > 1 else 0
            raise CapabilityError(f"Modbus 异常响应，功能码 0x{body[0]:02X} 错误码 {code}",
                                  "E_MODBUS_EXCEPTION")
        return body

    def _recv_exact(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self._sock.recv(n - len(buf))
            if not chunk:
                raise CapabilityError("Modbus 连接被对端关闭", "E_MODBUS_CLOSED")
            buf += chunk
        return buf

    def write_coil(self, addr: int, value: bool) -> None:
        """0x05 写单个线圈。value=True -> 0xFF00，False -> 0x0000"""
        pdu = struct.pack(">BHH", 0x05, addr & 0xFFFF, 0xFF00 if value else 0x0000)
        self._request(pdu)

    def write_register(self, addr: int, value: int) -> None:
        """0x06 写单个保持寄存器（16 位有符号范围）"""
        v = int(value) & 0xFFFF
        pdu = struct.pack(">BHH", 0x06, addr & 0xFFFF, v)
        self._request(pdu)

    def write_registers(self, addr: int, values: list[int]) -> None:
        """0x10 写多个保持寄存器"""
        vals = [int(v) & 0xFFFF for v in values]
        pdu = struct.pack(">BHHB", 0x10, addr & 0xFFFF, len(vals), len(vals) * 2)
        pdu += b"".join(struct.pack(">H", v) for v in vals)
        self._request(pdu)

    def read_coils(self, addr: int, count: int) -> list[bool]:
        """0x01 读线圈"""
        pdu = struct.pack(">BHH", 0x01, addr & 0xFFFF, count)
        body = self._request(pdu)
        nbytes = body[1]
        bits = []
        for i in range(count):
            byte = body[2 + i // 8]
            bits.append(bool(byte & (1 << (i % 8))))
        return bits

    def read_registers(self, addr: int, count: int) -> list[int]:
        """0x03 读保持寄存器"""
        pdu = struct.pack(">BHH", 0x03, addr & 0xFFFF, count)
        body = self._request(pdu)
        return [struct.unpack(">H", body[2 + i * 2:4 + i * 2])[0] for i in range(count)]


# ── 输出通道抽象 ────────────────────────────────────────
class Channel:
    """一个输出通道。负责"发出去"，不关心发什么。"""

    def send(self, ok: bool, text: str, extra: dict) -> None:
        raise NotImplementedError

    def close(self) -> None:
        pass


class FileChannel(Channel):
    """写到文件/管道。用于没有 PLC 的测试，也用于接自定义脚本。

    ★ 这个不是玩具：现场调试时，先用文件通道确认判定逻辑对，
      再接 PLC。这样能区分「判错了」和「发不出去」两类问题。
    """

    def __init__(self, path: str, mode: str = "append"):
        # 相对路径统一放到 <root>/logs 下，避免"写到哪里取决于当前目录"
        if not os.path.isabs(path):
            from ..config import PATHS
            path = str(PATHS.logs / path)
        self.path = path
        self.mode = mode
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)

    def send(self, ok: bool, text: str, extra: dict) -> None:
        import json
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
               "result": "OK" if ok else "NG",
               "text": text[:200],
               **{k: v for k, v in extra.items() if isinstance(v, (int, float, str, bool))}}
        line = json.dumps(rec, ensure_ascii=False)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line + "\n")


class ModbusChannel(Channel):
    """Modbus TCP 输出。

    两种模式：
      coil    —— 写线圈（离散量）。OK/NG 各一个地址。
      register —— 写寄存器（可用数值，如 1=OK / 2=NG）
    """

    def __init__(self, host: str, port: int, unit: int,
                 mode: str, ok_addr: int, ng_addr: int,
                 pulse_ms: int, polarity: bool, delay_ms: int):
        self.client = ModbusTcpClient(host, port, unit)
        self.mode = mode
        self.ok_addr = ok_addr
        self.ng_addr = ng_addr
        self.pulse_ms = pulse_ms
        self.polarity = polarity
        self.delay_ms = delay_ms
        self._timers: list[threading.Timer] = []

    def _active(self) -> bool:
        return True if self.polarity else False

    def _idle(self) -> bool:
        return False if self.polarity else True

    def send(self, ok: bool, text: str, extra: dict) -> None:
        if self.delay_ms:
            time.sleep(self.delay_ms / 1000.0)
        addr = self.ok_addr if ok else self.ng_addr
        try:
            if self.mode == "coil":
                self.client.write_coil(addr, self._active())
                if self.pulse_ms > 0:
                    t = threading.Timer(self.pulse_ms / 1000.0,
                                        self._reset_coil, args=(addr,))
                    t.daemon = True
                    t.start()
                    self._timers.append(t)
            else:
                self.client.write_register(addr, 1 if ok else 2)
                if self.pulse_ms > 0:
                    t = threading.Timer(self.pulse_ms / 1000.0,
                                        self._reset_reg, args=(addr,))
                    t.daemon = True
                    t.start()
                    self._timers.append(t)
        except Exception as e:
            raise CapabilityError(f"Modbus 输出失败：{e}", "E_IO_SEND_FAILED")

    def _reset_coil(self, addr: int) -> None:
        try:
            self.client.write_coil(addr, self._idle())
        except Exception:
            pass

    def _reset_reg(self, addr: int) -> None:
        try:
            self.client.write_register(addr, 0)
        except Exception:
            pass

    def close(self) -> None:
        for t in self._timers:
            t.cancel()
        self.client.close()


class TcpChannel(Channel):
    """裸 TCP 文本输出。给自有系统对接用：每行一条 JSON。"""

    def __init__(self, host: str, port: int, timeout: float = 2.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self._sock = None

    def _ensure(self):
        if self._sock is None:
            self._sock = socket.create_connection((self.host, self.port),
                                                  timeout=self.timeout)
        return self._sock

    def send(self, ok: bool, text: str, extra: dict) -> None:
        import json
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
               "result": "OK" if ok else "NG", "text": text[:200]}
        data = (json.dumps(rec, ensure_ascii=False) + "\n").encode()
        try:
            self._ensure().sendall(data)
        except Exception as e:
            self._sock = None
            raise CapabilityError(f"TCP 输出失败：{e}", "E_IO_SEND_FAILED")

    def close(self) -> None:
        if self._sock:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None


class IoComm(BaseCapability):
    name = "io_comm"
    version = "0.1.0"

    def __init__(self):
        super().__init__()
        self._channel: Channel | None = None
        self._fail_count = 0
        self._ok_count = 0
        self._ng_count = 0

    def schema(self) -> list[Param]:
        return [
            Param("protocol", "enum", "file",
                  options=["file", "modbus_tcp", "tcp"],
                  label="输出方式",
                  help="file=写文件（调试用）；modbus_tcp=接 PLC；tcp=接自有系统",
                  group="连接"),
            # file
            Param("file_path", "string", "results.jsonl",
                  label="结果文件",
                  help="protocol=file 时写到这里，每行一条 JSON。"
                       "相对路径会放到运行目录的 logs/ 下",
                  group="连接"),
            # modbus / tcp 共用
            Param("host", "string", "127.0.0.1",
                  label="对方地址",
                  help="PLC 或上层系统的 IP",
                  group="连接"),
            Param("port", "number", 502, 1, 65535, 1, "",
                  label="端口",
                  help="Modbus TCP 标准端口是 502",
                  group="连接"),
            Param("unit", "number", 1, 1, 255, 1, "",
                  label="站号",
                  help="Modbus 从站地址，PLC 里能看到，一般是 1",
                  group="连接"),
            # modbus 专用
            Param("modbus_mode", "enum", "coil",
                  options=["coil", "register"],
                  label="写入方式",
                  help="coil=写线圈（开关量，最常用）；register=写寄存器（可传数值）",
                  group="输出"),
            Param("ok_addr", "number", 0, 0, 65535, 1, "",
                  label="OK 地址",
                  help="合格信号的线圈/寄存器地址。**OK 和 NG 必须是两个不同地址**",
                  group="输出"),
            Param("ng_addr", "number", 1, 0, 65535, 1, "",
                  label="NG 地址",
                  help="不合格信号的地址。用两个独立地址，不要用同一个地址的高低电平",
                  group="输出"),
            Param("pulse_ms", "number", 100, 0, 5000, 10, "ms",
                  label="脉冲宽度",
                  help="信号保持多久。0=一直保持到下一次结果。"
                       "**建议用脉冲**（100ms）：保持会让 PLC 以为一直有信号",
                  group="输出"),
            Param("polarity", "bool", True,
                  label="高电平有效",
                  help="开着=高电平代表 OK/NG（多数情况）；关掉=低电平有效",
                  group="输出"),
            Param("delay_ms", "number", 0, 0, 5000, 10, "ms",
                  label="输出延时",
                  help="判定完成后等多久再输出。用于等产品走到剔除位置",
                  group="输出"),
            Param("verify", "bool", False,
                  label="回读验证",
                  help="发送后读回来确认。多花一次通信但能确认真的写进去了",
                  group="输出"),
            Param("fail_open", "bool", True,
                  label="通信失败时继续",
                  help="开着=IO 断了检测继续跑（结果记日志）；"
                       "关掉=IO 断了立即报错停止。**产线上建议开着**，"
                       "不能因为网线松了就让整台设备停机",
                  group="容错"),
        ]

    def validate(self, params: dict) -> list[str]:
        errs = super().validate(params)
        proto = params.get("protocol", "file")
        if proto in ("modbus_tcp", "tcp"):
            if not params.get("host"):
                errs.append("用 Modbus/TCP 时必须填「对方地址」")
        if proto == "modbus_tcp":
            ok_a = params.get("ok_addr")
            ng_a = params.get("ng_addr")
            if ok_a is not None and ng_a is not None and int(ok_a) == int(ng_a):
                errs.append(
                    f"「OK 地址」和「NG 地址」不能相同（都是 {ok_a}）。"
                    "相同地址会导致 PLC 分不清合格还是不合格")
        return errs

    def setup(self, params: dict, ctx: dict | None = None) -> None:
        errs = self.validate(params)
        if errs:
            raise CapabilityError("参数不合法：" + "；".join(errs), "E_BAD_PARAM")
        p = {**{k.key: k.default for k in self.schema()}, **params}
        self._params = p
        proto = p["protocol"]

        if proto == "file":
            self._channel = FileChannel(p["file_path"])
        elif proto == "modbus_tcp":
            self._channel = ModbusChannel(
                host=p["host"], port=int(p["port"]), unit=int(p["unit"]),
                mode=p["modbus_mode"], ok_addr=int(p["ok_addr"]),
                ng_addr=int(p["ng_addr"]), pulse_ms=int(p["pulse_ms"]),
                polarity=bool(p["polarity"]), delay_ms=int(p["delay_ms"]))
            try:
                self._channel.client.connect()
                if p.get("verify"):
                    self._channel.client.read_coils(int(p["ok_addr"]), 1)
            except Exception as e:
                if not p.get("fail_open", True):
                    raise CapabilityError(f"无法连接 PLC {p['host']}:{p['port']}：{e}",
                                          "E_IO_CONNECT_FAILED")
                # fail_open：不抛，让它运行时再试
                self._fail_count += 1
        elif proto == "tcp":
            self._channel = TcpChannel(p["host"], int(p["port"]))
        else:
            raise CapabilityError(f"不支持的方式 {proto}", "E_BAD_PROTOCOL")

        self._ready = True

    def run(self, inputs: dict, params: dict, ctx: dict | None = None) -> dict:
        """输入：ok（布尔）或 ocv 的输出；输出：是否发送成功"""
        p = {**{k.key: k.default for k in self.schema()}, **self._params, **params}
        if self._channel is None:
            self.setup(p)

        # 兼容三种输入方式
        if "ok" in inputs:
            ok = bool(inputs["ok"])
            text = str(inputs.get("text", ""))
            reason = str(inputs.get("reason", ""))
        elif "ng_fields" in inputs:
            ok = not bool(inputs["ng_fields"])
            text = str(inputs.get("text", ""))
            reason = str(inputs.get("reason", ""))
        else:
            raise CapabilityError("缺少输入：需要 ok（布尔）或 ocv 的结果", "E_NO_INPUT")

        extra = {"reason": reason}
        t0 = time.perf_counter()
        try:
            self._channel.send(ok, text, extra)
            if p.get("verify") and isinstance(self._channel, ModbusChannel):
                addr = int(p["ok_addr"] if ok else p["ng_addr"])
                if self._channel.mode == "register":
                    v = self._channel.client.read_registers(addr, 1)[0]
                    if v == 0:
                        raise CapabilityError(
                            f"回读验证失败：地址 {addr} 写入后读到 0", "E_IO_VERIFY_FAILED")
            self._ok_count += 1
            sent = True
            err = ""
        except Exception as e:
            self._fail_count += 1
            sent = False
            err = str(e)
            if not p.get("fail_open", True):
                raise CapabilityError(f"IO 发送失败：{e}", "E_IO_SEND_FAILED")

        if ok:
            self._ng_count += 0
        ms = (time.perf_counter() - t0) * 1000
        return {
            "sent": sent,
            "ok": ok,
            "error": err,
            "elapsed_ms": round(ms, 2),
            "stats": self.stats(),
        }

    def stats(self) -> dict:
        tot = self._ok_count + self._fail_count
        return {
            "succeeded": self._ok_count,
            "failed": self._fail_count,
            "success_rate": round(self._ok_count / tot, 3) if tot else 0.0,
        }

    def teardown(self) -> None:
        if self._channel:
            self._channel.close()
            self._channel = None
        self._ready = False
