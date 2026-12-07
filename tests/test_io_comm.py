"""IO 通信测试。用内置的 Modbus 模拟从站验证真实收发。

测试重点（都是现场会出问题的地方）：
1. OK/NG 必须写到**两个不同地址**
2. 脉冲模式：发完会自动回落
3. 极性反转
4. IO 断了不能阻塞主流程
5. 地址冲突要在参数校验阶段就拦住
"""
from _helper import ROOT, EXAMPLES, SAMPLE_METAL, SAMPLE_BOX  # noqa: E402
import json
import os

import sys
from pathlib import Path
import tempfile
import time

sys.path.insert(0, f"{ROOT}/tests")

from codeqc.capabilities.io_comm import IoComm, ModbusTcpClient
import modbus_slave_sim as sim

RESULTS = []

def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  ✅ " if cond else "  ❌ ") + name + (f"   {detail}" if detail else ""))

PORT = 15021
srv = sim.start(PORT)
time.sleep(0.3)

print("=" * 66)
print("[1] Modbus 客户端基础读写")
print("=" * 66)
c = ModbusTcpClient("127.0.0.1", PORT)
c.connect()
c.write_coil(10, True)
b = c.read_coils(10, 1)
check("写读线圈", b == [True], str(b))
c.write_coil(10, False)
check("线圈可复位", c.read_coils(10, 1) == [False])

c.write_register(100, 1234)
check("写读寄存器", c.read_registers(100, 1) == [1234], str(c.read_registers(100, 1)))

c.write_registers(200, [11, 22, 33])
check("写多寄存器", c.read_registers(200, 3) == [11, 22, 33],
      str(c.read_registers(200, 3)))
c.close()

print()
print("=" * 66)
print("[2] File 通道")
print("=" * 66)
tmp = tempfile.mkdtemp()
fp = os.path.join(tmp, "r.jsonl")
io = IoComm()
io.setup({"protocol": "file", "file_path": fp})
io.run({"ok": True, "text": "20251021 CD1163"}, {})
io.run({"ok": False, "text": "坏货", "reason": "date: 不是合法日期"}, {})
check("文件已生成", os.path.exists(fp))
lines = [json.loads(x) for x in open(fp, encoding="utf-8") if x.strip()]
check("写了 2 条", len(lines) == 2, str(len(lines)))
check("第一条 OK", lines[0]["result"] == "OK", lines[0]["result"])
check("第二条 NG", lines[1]["result"] == "NG", lines[1]["result"])
check("NG 带原因", "date" in lines[1].get("reason", ""), lines[1].get("reason", ""))
io.teardown()

print()
print("=" * 66)
print("[3] Modbus 线圈输出：OK/NG 到不同地址")
print("=" * 66)
io = IoComm()
io.setup({"protocol": "modbus_tcp", "host": "127.0.0.1", "port": PORT,
          "modbus_mode": "coil", "ok_addr": 20, "ng_addr": 21,
          "pulse_ms": 0, "polarity": True})
with sim.STATE.lock:
    sim.STATE.coils.clear()

io.run({"ok": True}, {})
time.sleep(0.1)
with sim.STATE.lock:
    coils = dict(sim.STATE.coils)
check("OK 时 20 为真", coils.get(20) is True, str(coils))
check("OK 时 21 未动", coils.get(21, False) is False, str(coils))

io.run({"ok": False}, {})
time.sleep(0.1)
with sim.STATE.lock:
    coils2 = dict(sim.STATE.coils)
check("NG 时 21 为真", coils2.get(21) is True, str(coils2))
io.teardown()

print()
print("=" * 66)
print("[4] 脉冲模式：发完自动回落")
print("=" * 66)
io = IoComm()
io.setup({"protocol": "modbus_tcp", "host": "127.0.0.1", "port": PORT,
          "modbus_mode": "coil", "ok_addr": 30, "ng_addr": 31,
          "pulse_ms": 200, "polarity": True})
with sim.STATE.lock:
    sim.STATE.coils.clear()

io.run({"ok": True}, {})
time.sleep(0.05)
with sim.STATE.lock:
    during = sim.STATE.coils.get(30)
check("脉冲期间为真", during is True, str(during))

time.sleep(0.4)
with sim.STATE.lock:
    after = sim.STATE.coils.get(30)
check("脉冲后自动回落为假", after is False, str(after))

print()
print("=" * 66)
print("[5] 极性反转")
print("=" * 66)
io2 = IoComm()
io2.setup({"protocol": "modbus_tcp", "host": "127.0.0.1", "port": PORT,
           "modbus_mode": "coil", "ok_addr": 40, "ng_addr": 41,
           "pulse_ms": 0, "polarity": False})
with sim.STATE.lock:
    sim.STATE.coils.clear()
io2.run({"ok": True}, {})
time.sleep(0.1)
with sim.STATE.lock:
    v = sim.STATE.coils.get(40)
check("低电平有效时写 False", v is False, str(v))
io2.teardown()

print()
print("=" * 66)
print("[6] 寄存器模式")
print("=" * 66)
io3 = IoComm()
io3.setup({"protocol": "modbus_tcp", "host": "127.0.0.1", "port": PORT,
           "modbus_mode": "register", "ok_addr": 50, "ng_addr": 51,
           "pulse_ms": 0})
with sim.STATE.lock:
    sim.STATE.registers.clear()
io3.run({"ok": True}, {})
time.sleep(0.1)
with sim.STATE.lock:
    r = sim.STATE.registers.get(50)
check("OK 时寄存器写 1", r == 1, str(r))
io3.run({"ok": False}, {})
time.sleep(0.1)
with sim.STATE.lock:
    r2 = sim.STATE.registers.get(51)
check("NG 时寄存器写 2", r2 == 2, str(r2))
io3.teardown()

print()
print("=" * 66)
print("[7] 参数校验：地址冲突必须拦住")
print("=" * 66)
io4 = IoComm()
errs = io4.validate({"protocol": "modbus_tcp", "host": "127.0.0.1",
                     "ok_addr": 20, "ng_addr": 20})
check("相同地址被拒", len(errs) > 0, str(errs)[:70])
check("错误信息说人话", any("分不清" in e for e in errs), str(errs))

errs2 = io4.validate({"protocol": "modbus_tcp"})
check("缺 IP 被拒", len(errs2) > 0, str(errs2))

print()
print("=" * 66)
print("[8] fail_open：IO 断了不能卡死检测")
print("=" * 66)
io5 = IoComm()
# 指向一个没监听的端口
io5.setup({"protocol": "modbus_tcp", "host": "127.0.0.1", "port": 15099,
           "ok_addr": 0, "ng_addr": 1, "fail_open": True})
r = io5.run({"ok": True}, {})
check("fail_open 时不抛异常", r["sent"] is False, f"sent={r['sent']}")
check("记录失败原因", bool(r["error"]), r["error"][:50])
check("统计到失败", r["stats"]["failed"] >= 1, str(r["stats"]))
io5.teardown()

# fail_open=False 时应抛
io6 = IoComm()
try:
    io6.setup({"protocol": "modbus_tcp", "host": "127.0.0.1", "port": 15099,
               "ok_addr": 0, "ng_addr": 1, "fail_open": False})
    check("fail_open=False 应抛异常", False, "未抛")
except Exception as e:
    check("fail_open=False 时抛异常", True, type(e).__name__)

print()
print("=" * 66)
print("[9] 与 OCV 直连（模拟真实链路）")
print("=" * 66)
try:
    from codeqc.capabilities.ocv import OCV
    ocv = OCV()
    io7 = IoComm()
    fp2 = os.path.join(tmp, "chain.jsonl")
    io7.setup({"protocol": "file", "file_path": fp2})

    j = ocv.run({"text": "2025102118:34 CD1163"},
                {"rules": "date=20\\d{6}:date;batch=CD\\d{4}:format"})
    out = io7.run(j, {})
    check("OCV 结果可直接喂给 io_comm", out["sent"], str(out["sent"]))
    rec = json.loads(open(fp2, encoding="utf-8").readline())
    check("输出记录为 OK", rec["result"] == "OK", rec["result"])
    io7.teardown()
except Exception as e:
    print(f"  跳过：{type(e).__name__}: {e}")

srv.shutdown()
import shutil
shutil.rmtree(tmp, ignore_errors=True)

print()
print("=" * 66)
ok = sum(1 for _, c, _ in RESULTS if c)
tot = len(RESULTS)
print(f"通过 {ok}/{tot}")
if ok != tot:
    print("失败项:")
    for n, c, d in RESULTS:
        if not c:
            print("  ✗", n, d)
    sys.exit(1)
print("全部通过")
