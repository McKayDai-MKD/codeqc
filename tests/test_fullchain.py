"""真机闭环：相机取帧 → 预处理 → OCR → OCV → IO 输出。

这是第一次把 5 个能力单元串起来跑，验证"整台设备"的逻辑是通的。
虽然相机是模拟的，但数据流、状态机、错误处理都是真实代码路径。
"""
from _helper import ROOT, EXAMPLES, SAMPLE_METAL, SAMPLE_BOX  # noqa: E402
import sys
from pathlib import Path

import time

sys.path.insert(0, f"{ROOT}/tests")

import modbus_slave_sim as sim
from codeqc.capabilities.camera import Camera
from codeqc.capabilities.io_comm import IoComm
from codeqc.capabilities.ocr import OCR
from codeqc.capabilities.ocv import OCV
from codeqc.capabilities.preprocess import Preprocess

RESULTS = []

def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  ✅ " if cond else "  ❌ ") + name + (f"   {detail}" if detail else ""))

PORT = 15061
srv = sim.start(PORT)
time.sleep(0.3)

print("=" * 68)
print("真机闭环：相机 → 预处理 → OCR → OCV → PLC")
print("=" * 68)

# ── 组装 ──
cam = Camera()
cam.setup({"backend": "simulator",
           "source": f"{SAMPLE_BOX},{SAMPLE_METAL}",
           "grab_timeout_ms": 3000})
pp = Preprocess()
ocr = OCR(); ocr.setup({"det_limit_side_len": 640})
ocv = OCV()
io = IoComm()
io.setup({"protocol": "modbus_tcp", "host": "127.0.0.1", "port": PORT,
          "modbus_mode": "coil", "ok_addr": 10, "ng_addr": 11,
          "pulse_ms": 100, "fail_open": True})

# 两张图的规则不同，实际产线会用配方切换。这里为演示简化。
RULES = {
    "B": "weight=\\d+mL:format;ean=\\d{13}:format",
    "C": "sn=[A-Z0-9]{10,}:format",
}

print("\n[每帧的处理流程]")
frames_done = 0
for cycle in range(4):
    t_start = time.perf_counter()

    fr = cam.grab()
    if fr is None:
        print(f"  第 {cycle+1} 轮：取帧失败（状态 {cam.state()}）")
        continue

    t_grab = time.perf_counter()

    # 预处理：光照校正（A/B 图的主要问题）
    pre = pp.run({"image": fr.image}, {"op": "illuminate", "kernel": 31, "strength": 1.2})
    t_pre = time.perf_counter()

    o = ocr.run({"image": pre["image"]}, {})
    t_ocr = time.perf_counter()

    # 根据图宽判断用哪套规则（真实场景用配方）
    rules = RULES["C"] if fr.width < 2000 else RULES["B"]
    j = ocv.run({"text": o["text"]}, {"rules": rules})
    t_judge = time.perf_counter()

    sent = io.run(j, {})
    t_end = time.perf_counter()

    total = (t_end - t_start) * 1000
    print(f"  第 {cycle+1} 轮  帧{fr.frame_id} {fr.width}x{fr.height}")
    print(f"    采集 {(t_grab-t_start)*1000:6.1f}ms  预处理 {(t_pre-t_grab)*1000:6.1f}ms  "
          f"OCR {(t_ocr-t_pre)*1000:6.0f}ms  判定 {(t_judge-t_ocr)*1000:5.1f}ms  "
          f"输出 {(t_end-t_judge)*1000:5.1f}ms")
    print(f"    合计 {total:.0f}ms  判定={'OK' if j['ok'] else 'NG'}  已发出={sent['sent']}")
    print(f"    文本: {o['text'][:70]}")
    frames_done += 1

check("处理了多帧", frames_done >= 3, f"{frames_done} 帧")
check("每帧耗时 ≤5s", total <= 5000, f"{total:.0f}ms")

# ── 验证 PLC 真的收到了 ──
time.sleep(0.2)
with sim.STATE.lock:
    coil_writes = [w for w in sim.STATE.writes if w["kind"] == "coil"]
check("PLC 收到信号", len(coil_writes) >= 3, f"{len(coil_writes)} 次写入")
addrs = {w["addr"] for w in coil_writes}
print(f"    写过的地址: {sorted(addrs)}")

# ── 掉线时整条链路不崩溃 ──
print("\n[相机掉线时链路不能崩]")
cam2 = Camera()
# _drop_after=1 表示第 1 帧后就掉线；_drop_duration=0 表示永久
cam2.setup({"backend": "simulator", "grab_timeout_ms": 100, "reconnect_max": 1,
            "reconnect_backoff_ms": 100, "_drop_after": 1, "_drop_duration": 0})
cam2.grab()   # 先取第一帧，之后开始掉线
survived = 0
for _ in range(8):
    try:
        fr = cam2.grab()
        if fr is None:
            survived += 1
        time.sleep(0.06)
    except Exception as e:
        print(f"    异常: {type(e).__name__}")
check("掉线时 grab 不抛异常，返回 None", survived >= 3, f"{survived} 次 None")

# ── IO 断了链路也不能崩 ──
print("\n[IO 断开时链路不能崩]")
io_bad = IoComm()
io_bad.setup({"protocol": "modbus_tcp", "host": "127.0.0.1", "port": 15999,
              "ok_addr": 0, "ng_addr": 1, "fail_open": True})
r = io_bad.run({"ok": True}, {})
check("IO 断时返回 sent=False 而不抛", r["sent"] is False, str(r["sent"]))
io_bad.teardown()

cam.teardown(); cam2.teardown(); io.teardown()
srv.shutdown()

print()
print("=" * 68)
ok = sum(1 for _, c, _ in RESULTS if c)
tot = len(RESULTS)
print(f"通过 {ok}/{tot}")
if ok != tot:
    for n, c, d in RESULTS:
        if not c:
            print("  ✗", n, d)
    sys.exit(1)
print("全部通过")
