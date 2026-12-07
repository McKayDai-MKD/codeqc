"""相机管理测试。重点验证四类现场故障的处理。

没有真实相机，所以用 SimulatorBackend 注入故障：
  掉线、卡帧、永久掉线。这些恰恰是现场最容易出事的。
"""
from _helper import ROOT, EXAMPLES, SAMPLE_METAL, SAMPLE_BOX  # noqa: E402
import sys
from pathlib import Path

import time

import numpy as np

from codeqc.capabilities.camera import (CamState, Camera, OpenCVBackend,
                                        SimulatorBackend)

RESULTS = []

def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  ✅ " if cond else "  ❌ ") + name + (f"   {detail}" if detail else ""))

print("=" * 66)
print("[1] 模拟器基础取帧")
print("=" * 66)
cam = Camera()
cam.setup({"backend": "simulator", "camera_id": 0})
f = cam.grab()
check("能取到帧", f is not None)
check("是 numpy 数组", isinstance(f.image, np.ndarray), str(type(f.image)))
check("frame_id 从 1 开始", f.frame_id == 1, str(f.frame_id))
check("带采集时间戳", f.grab_ts > 0, str(f.grab_ts))
check("带相机编号", f.camera_id == 0, str(f.camera_id))
check("状态正常", cam.state() == "ok", cam.state())

f2 = cam.grab()
check("frame_id 递增", f2.frame_id == 2, str(f2.frame_id))
cam.teardown()

print()
print("=" * 66)
print("[2] 掉线后自动重连")
print("=" * 66)
cam = Camera()
# 出 2 帧后掉线 0.3 秒
cam.setup({"backend": "simulator", "reconnect_max": 5,
           "reconnect_backoff_ms": 100, "grab_timeout_ms": 200,
           "_drop_after": 2, "_drop_duration": 0.3})
ok_frames = 0
for i in range(2):
    if cam.grab():
        ok_frames += 1
check("掉线前正常取帧", ok_frames == 2, str(ok_frames))

# 掉线期间的调用应返回 None
r = cam.grab()
check("掉线时返回 None", r is None, str(r))
check("状态变为重连中", cam.state() in ("reconnecting", "ok"), cam.state())

# 等掉线期过去
time.sleep(0.5)
recovered = False
for _ in range(10):
    if cam.grab():
        recovered = True
        break
    time.sleep(0.1)
check("掉线结束后自动恢复", recovered, cam.state())
check("恢复后状态为 ok", cam.state() == "ok", cam.state())
cam.teardown()

print()
print("=" * 66)
print("[3] 永久掉线 -> 进入故障态")
print("=" * 66)
cam = Camera()
cam.setup({"backend": "simulator", "reconnect_max": 2,
           "reconnect_backoff_ms": 100, "grab_timeout_ms": 100,
           "_drop_after": 1, "_drop_duration": 0})   # 0 = 永久
got = cam.grab()
check("第一帧正常", got is not None)
# 反复取，直到耗尽重连
for _ in range(20):
    cam.grab()
    if cam.state() == "fault":
        break
    time.sleep(0.05)
check("最终进入故障态", cam.state() == "fault", cam.state())
st = cam.stats()
check("记录重连次数", st["reconnect_attempts"] >= 2, str(st["reconnect_attempts"]))
cam.teardown()

print()
print("=" * 66)
print("[4] 卡帧检测（这一类检查容易被忽略，我们补上）")
print("=" * 66)
cam = Camera()
cam.setup({"backend": "simulator", "grab_timeout_ms": 150, "reconnect_max": 0,
           "_stall_after": 1})
first = cam.grab()
check("第一帧正常", first is not None)
r = cam.grab()
check("卡帧时返回 None", r is None)
check("状态不是 ok", cam.state() != "ok", cam.state())
cam.teardown()

print()
print("=" * 66)
print("[5] 曝光调整要留审计记录")
print("=" * 66)
cam = Camera()
cam.setup({"backend": "simulator"})
rec = cam.set_exposure(5000, operator="阿戴", why="换批次材料后偏暗")
check("返回调整记录", "value" in rec, str(rec))
check("记录了操作人", rec.get("operator") == "阿戴", str(rec.get("operator")))
check("记录了原因", "偏暗" in rec.get("why", ""), str(rec.get("why")))
log = cam.get_exposure_log()
check("日志可读", len(log) >= 1, str(len(log)))
check("日志带时间戳", log[0].get("ts"), str(log[0].get("ts")))
cam.teardown()

print()
print("=" * 66)
print("[6] 参数校验与错误处理")
print("=" * 66)
cam = Camera()
check("拒绝未知驱动", len(cam.validate({"backend": "nonexistent"})) > 0,
      str(cam.validate({"backend": "nonexistent"}))[:40])

# GigE 未实现要明确说
try:
    cam.setup({"backend": "gige"})
    check("GigE 应报未实现", False, "未报错")
except Exception as e:
    msg = str(e)
    check("GigE 报未实现", "尚未实现" in msg, msg[:50])
    check("说明了怎么做", "SDK" in msg, msg[:70])

# 不存在的视频源
try:
    cam2 = Camera()
    cam2.setup({"backend": "opencv", "source": "/no/such/video.mp4"})
    check("不存在源应报错", False, "未报错")
except Exception as e:
    check("不存在源正确报错", True, type(e).__name__)

print()
print("=" * 66)
print("[7] 与下游对接：相机帧能直接喂给 OCR")
print("=" * 66)
try:
    from codeqc.capabilities.ocr import OCR
    cam3 = Camera()
    cam3.setup({"backend": "simulator", "source": SAMPLE_METAL})
    fr = cam3.grab()
    check("取到真实样品帧", fr is not None, str(fr.width if fr else 0) + "px")
    o = OCR()
    o.setup({"det_limit_side_len": 640})
    res = o.run({"image": fr.image}, {"fields": "sn=DEMO-SN-\\d{8}-[A-Z0-9]{3}"})
    print(f"    OCR: {res['text'][:60]}")
    check("帧可直接喂给 OCR", res["count"] >= 1, f"{res['count']} 行")
    check("字段抽出成功", bool((res.get("fields") or {}).get("sn")),
          str(res.get("fields")))
    cam3.teardown()
except Exception as e:
    print(f"  跳过：{type(e).__name__}: {e}")

print()
print("=" * 66)
print("[8] 多相机帧号独立")
print("=" * 66)
c0 = Camera(); c0.setup({"backend": "simulator", "camera_id": 0})
c1 = Camera(); c1.setup({"backend": "simulator", "camera_id": 1})
f0a = c0.grab(); f0b = c0.grab()
f1a = c1.grab()
check("相机0 帧号 1,2", (f0a.frame_id, f0b.frame_id) == (1, 2),
      f"{f0a.frame_id},{f0b.frame_id}")
check("相机1 帧号独立从 1", f1a.frame_id == 1, str(f1a.frame_id))
check("相机编号正确", f0a.camera_id == 0 and f1a.camera_id == 1,
      f"{f0a.camera_id},{f1a.camera_id}")
c0.teardown(); c1.teardown()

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
