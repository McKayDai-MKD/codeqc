"""最小 Modbus TCP 从站模拟器，用于测试 IO 通信。

★ 为什么自己写而不装 pymodbus：
  1. 只要能响应 0x05/0x06/0x10/0x01/0x03 这几个功能码
  2. 少一个依赖，测试在任何机器上都能跑
  3. 同时它也是「给客户的 PLC 联调参考」—— 你可以把它给客户的电气工程师看，
     告诉他"我们的设备会这样写你的寄存器"

用法：
  python tests/modbus_slave_sim.py 15020
  # 另开一个终端：
  python tests/test_io_comm.py
"""
from __future__ import annotations

import socket
import socketserver
import struct
import sys
import threading
import time


class State:
    def __init__(self):
        self.coils: dict[int, bool] = {}
        self.registers: dict[int, int] = {}
        self.writes: list[dict] = []      # 记录所有写操作，供断言
        self.lock = threading.Lock()

    def log_write(self, kind: str, addr: int, value) -> None:
        with self.lock:
            self.writes.append({"kind": kind, "addr": addr, "value": value,
                                "ts": time.time()})


STATE = State()


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            while True:
                head = self._recv(7)
                if not head:
                    break
                tid, pid, length, unit = struct.unpack(">HHHB", head)
                pdu = self._recv(max(0, length - 1))
                if not pdu:
                    break
                resp = self._process(pdu, unit)
                if resp is None:
                    continue
                self.request.sendall(struct.pack(">HHHB", tid, 0, len(resp) + 1, unit) + resp)
        except (ConnectionResetError, BrokenPipeError, OSError):
            pass

    def _recv(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            try:
                c = self.request.recv(n - len(buf))
            except OSError:
                return b""
            if not c:
                return b""
            buf += c
        return buf

    def _process(self, pdu: bytes, unit: int) -> bytes | None:
        fc = pdu[0]
        if fc == 0x05:                     # 写单线圈
            addr, raw = struct.unpack(">HH", pdu[1:5])
            val = raw == 0xFF00
            with STATE.lock:
                STATE.coils[addr] = val
            STATE.log_write("coil", addr, val)
            return pdu[:5]
        if fc == 0x06:                     # 写单寄存器
            addr, val = struct.unpack(">HH", pdu[1:5])
            with STATE.lock:
                STATE.registers[addr] = val
            STATE.log_write("register", addr, val)
            return pdu[:5]
        if fc == 0x10:                     # 写多寄存器
            addr, cnt, nb = struct.unpack(">HHB", pdu[1:6])
            vals = [struct.unpack(">H", pdu[6 + i * 2:8 + i * 2])[0] for i in range(cnt)]
            with STATE.lock:
                for i, v in enumerate(vals):
                    STATE.registers[addr + i] = v
            for i, v in enumerate(vals):
                STATE.log_write("register", addr + i, v)
            return struct.pack(">BHH", 0x10, addr, cnt)
        if fc == 0x01:                     # 读线圈
            addr, cnt = struct.unpack(">HH", pdu[1:5])
            nbytes = (cnt + 7) // 8
            data = bytearray(nbytes)
            with STATE.lock:
                for i in range(cnt):
                    if STATE.coils.get(addr + i, False):
                        data[i // 8] |= 1 << (i % 8)
            return struct.pack(">BB", 0x01, nbytes) + bytes(data)
        if fc == 0x03:                     # 读寄存器
            addr, cnt = struct.unpack(">HH", pdu[1:5])
            out = b""
            with STATE.lock:
                for i in range(cnt):
                    out += struct.pack(">H", STATE.registers.get(addr + i, 0))
            return struct.pack(">BB", 0x03, cnt * 2) + out
        # 不支持的功能码 -> 异常响应
        return struct.pack(">BB", fc | 0x80, 0x01)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def start(port: int = 15020) -> Server:
    srv = Server(("127.0.0.1", port), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 15020
    srv = Server(("0.0.0.0", port), Handler)
    print(f"Modbus 模拟从站已启动 0.0.0.0:{port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("停止")
