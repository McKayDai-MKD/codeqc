"""触发接口测试。

核心验证（每一条都对应一个现场事故）：
1. 没触发时一帧都不检测（防重复计数）
2. 每次触发只检测一次（防一触多检）
3. Modbus 线圈去抖（防机械开关抖动导致多计）
4. 只认上升沿（线圈一直保持 1 不能连续触发）
5. 触发超时要告警（光电开关坏了不能无限等）
6. 平台层四个后端的接口一致性
"""
from _helper import ROOT, EXAMPLES, SAMPLE_METAL, SAMPLE_BOX  # noqa: E402
import sys
from pathlib import Path

import tempfile
import threading
import time

sys.path.insert(0, f"{ROOT}/tests")

import modbus_slave_sim as sim
from codeqc.platform.base import (CaptureBackend, FileTrigger, ManualTrigger,
                                  ModbusCoilTrigger, Platform, TimerTrigger)

RESULTS = []

def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  ✅ " if cond else "  ❌ ") + name + (f"   {detail}" if detail else ""))

print("=" * 68)
print("[1] ManualTrigger：手动触发的次数必须精确")
print("=" * 68)
t = ManualTrigger()
t.open()
check("没 fire 时 wait 超时返回 False", t.wait(100) is False)
t.fire()
check("fire 后 wait 立即返回 True", t.wait(100) is True)
check("一次 fire 只触发一次", t.wait(100) is False)
t.fire(); t.fire()
check("连续两次 fire 得到两次触发", t.wait(50) and t.wait(50))
check("第三次仍然没有", t.wait(50) is False)
check("seq 单调递增", t.last_event().seq >= 3, str(t.last_event().seq))
t.close()

print()
print("=" * 68)
print("[2] FileTrigger：外部 touch 一次 = 触发一次")
print("=" * 68)
tmpdir = tempfile.mkdtemp()
fp = f"{tmpdir}/trig"
open(fp, "w").close()
ft = FileTrigger(fp, poll_ms=5)
ft.open()
check("初始不触发", ft.wait(50) is False)
time.sleep(0.05)
open(fp, "w").write("x")     # touch
check("touch 后触发一次", ft.wait(300) is True)
check("不重复触发", ft.wait(150) is False)
time.sleep(0.05)
open(fp, "w").write("y")
check("再次 touch 再触发", ft.wait(300) is True)
ft.close()

print()
print("=" * 68)
print("[3] ModbusCoilTrigger：真实线圈 + 去抖 + 上升沿")
print("=" * 68)
PORT = 15071
srv = sim.start(PORT)
time.sleep(0.3)

mt = ModbusCoilTrigger("127.0.0.1", PORT, 1, coil_addr=5,
                        poll_ms=5, debounce_ms=50)
mt.open()

# 3.1 线圈不动时不应触发
with sim.STATE.lock:
    sim.STATE.coils[5] = False
check("线圈为 0 时不触发", mt.wait(200) is False)

# 3.2 上升沿触发
with sim.STATE.lock:
    sim.STATE.coils[5] = True
check("上升沿触发一次", mt.wait(500) is True)

# 3.3 线圈保持 1 时不能再触发（只认上升沿）
check("保持 1 不重复触发", mt.wait(300) is False)

# 3.4 拉低后要"让它看见"，再给上升沿
with sim.STATE.lock:
    sim.STATE.coils[5] = False
mt.wait(120)          # 让 wait 轮询到 False 并更新 _prev（超时返回没关系）
with sim.STATE.lock:
    sim.STATE.coils[5] = True
check("去抖期后再次上升沿触发", mt.wait(500) is True, f"seq={mt.last_event().seq}")

# 3.5 抖动：极短时间内的多次 0->1 只算一次
#     做法：先拉低让它看见，然后 10ms 内抖动两次
with sim.STATE.lock:
    sim.STATE.coils[5] = False
mt.wait(120)
with sim.STATE.lock:
    sim.STATE.coils[5] = True
    time.sleep(0.005)
    sim.STATE.coils[5] = False
    time.sleep(0.005)
    sim.STATE.coils[5] = True
r = mt.wait(400)
check("抖动产生的多次上升沿只触发一次", r is True, f"触发={r}")
# 紧接着不应再触发（去抖期内）
check("抖动之后不再重复触发", mt.wait(200) is False)
print(f"    被去抖吞掉的次数: {mt.debounced_count()}")

# 3.5 seq 递增
check("seq 正确递增到 3", mt.last_event().seq == 3, str(mt.last_event().seq))
mt.close()

print()
print("=" * 68)
print("[4] Worker 集成：没触发一帧都不检测（核心验证）")
print("=" * 68)
from codeqc.engine.worker import Worker

PIPE = """
name: trig-test
nodes:
  - id: cam
    type: camera
    params: {backend: simulator, source: __IMG__}
  - id: judge
    type: ocv
    from: [cam.image]
    params: {rules: "a=.+"}
output: {from: judge}
"""
pp = f"{tmpdir}/trig.yaml"
open(pp, "w").write(PIPE.replace("__IMG__", str(SAMPLE_METAL).replace(chr(92), "/")).replace("__IMG2__", str(SAMPLE_BOX).replace(chr(92), "/")))

mt2 = ManualTrigger()
w = Worker(pp, mode="triggered", trigger=mt2, trigger_timeout_ms=500)
w.start()
time.sleep(1.5)
check("没有触发时帧数为 0", w.stats.frames == 0, str(w.stats.frames))
check("但记录了触发超时", w.stats.trigger_timeouts > 0, str(w.stats.trigger_timeouts))

# 手动触发一次
mt2.fire()
time.sleep(1.5)
check("触发一次后帧数为 1", w.stats.frames == 1, str(w.stats.frames))
check("触发计数为 1", w.stats.trigger_count == 1, str(w.stats.trigger_count))

# 再触发两次
mt2.fire()
time.sleep(0.8)
mt2.fire()
time.sleep(1.2)
check("三次触发对应三帧", w.stats.frames == 3,
      f"帧={w.stats.frames} 触发={w.stats.trigger_count}")
check("帧数严格等于触发数", w.stats.frames == w.stats.trigger_count,
      f"{w.stats.frames} vs {w.stats.trigger_count}")
check("触发源是 ManualTrigger", w.trigger_source == "ManualTrigger", w.trigger_source)
w.stop()

print()
print("=" * 68)
print("[5] 交叉验证：连续模式 vs 触发模式（证明差距）")
print("=" * 68)
# 连续模式：同样时间内帧数远大于触发数
w2 = Worker(pp, mode="free_running", interval_ms=0)
w2.start()
time.sleep(2.0)
cont_frames = w2.stats.frames
w2.stop()
print(f"  连续模式 2 秒内跑了 {cont_frames} 帧")
check("连续模式会大量重复检测", cont_frames > 3, str(cont_frames))
print(f"  → 这就是连续识别的问题：产线上一个产品会被检测 {cont_frames} 次")

print()
print("=" * 68)
print("[6] Platform 抽象层")
print("=" * 68)
p = Platform("x86-test", arch="x86_64")
miss = p.missing()
check("空平台报告 4 个缺失", len(miss) == 4, str(miss))
check("缺失描述是人话", any("取图" in m for m in miss), str(miss))

p2 = Platform("full", arch="x86_64", trigger=ManualTrigger())
check("填了一个后缺失变 3", len(p2.missing()) == 3, str(p2.missing()))
d = p2.describe()
check("describe 可序列化", isinstance(d, dict) and "name" in d, str(d)[:50])

print()
print("=" * 68)
print("[7] 平台接口必须支持异步推帧（工业相机的现实）")
print("=" * 68)
# 检查 CaptureBackend 有 on_frame 方法（默认返回 False）
import inspect
check("CaptureBackend 定义了 on_frame", hasattr(CaptureBackend, "on_frame"))
sig = inspect.signature(CaptureBackend.on_frame)
check("on_frame 有 callback 参数", "callback" in sig.parameters, str(list(sig.parameters)))
# 默认实现应返回 False（不支持）
try:
    class Dummy(CaptureBackend):
        def open(self): pass
        def grab(self, timeout_ms=3000): return None
        def close(self): pass
    d2 = Dummy()
    check("默认不支持异步推帧", d2.on_frame(lambda f: None) is False)
except Exception as e:
    check("默认不支持异步推帧", False, str(e))

srv.shutdown()
import shutil
shutil.rmtree(tmpdir, ignore_errors=True)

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
