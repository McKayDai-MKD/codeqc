"""常驻 Worker 测试。

核心验证：
1. 模型只加载一次（这是 Worker 存在的唯一理由，必须实测）
2. 流程热更新：改 YAML 不重启 Worker
3. 优雅停止：等当前帧处理完
4. 连续错误自动暂停（相机坏了不能空转烧 CPU）
5. 统计数字准确
"""
from _helper import ROOT, EXAMPLES, SAMPLE_METAL, SAMPLE_BOX  # noqa: E402
import os
import shutil

import sys
from pathlib import Path
import tempfile
import time

from codeqc.engine.worker import Stats, Worker

RESULTS = []

def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  ✅ " if cond else "  ❌ ") + name + (f"   {detail}" if detail else ""))

TMP = tempfile.mkdtemp(prefix="worker-")

PIPE = """
name: 测试流程
nodes:
  - id: cam
    type: camera
    params: {{backend: simulator, source: {src}}}
  - id: pre
    type: preprocess
    from: [cam.image]
    params: {{op: gray}}
  - id: read
    type: ocr
    from: [pre.image]
    params: {{det_limit_side_len: 640}}
  - id: judge
    type: ocv
    from: [read.text]
    params: {{rules: "{rules}"}}
output:
  from: judge
"""

def write_pipe(path, src=SAMPLE_METAL,
               rules="sn=[A-Z0-9]{10,}:format"):
    with open(path, "w", encoding="utf-8") as f:
        f.write(PIPE.format(src=src, rules=rules))

print("=" * 68)
print("[1] 单次处理（single_shot 模式）")
print("=" * 68)
p1 = os.path.join(TMP, "p1.yaml")
write_pipe(p1)

t0 = time.perf_counter()
w = Worker(p1)
r1 = w.process_once()
t_first = (time.perf_counter() - t0) * 1000
print(f"  第一次（含模型加载）: {t_first:.0f}ms  ok={r1['ok']}")

ts = []
for _ in range(3):
    a = time.perf_counter()
    r = w.process_once()
    ts.append((time.perf_counter() - a) * 1000)
print(f"  后续 3 次: {[f'{x:.0f}ms' for x in ts]}")
print(f"  平均 {sum(ts)/len(ts):.0f}ms")

check("第一次结果正确", r1["ok"], r1.get("reason", ""))
check("后续复用模型明显更快", sum(ts) / len(ts) < t_first * 0.6,
      f"{sum(ts)/len(ts):.0f} vs {t_first:.0f}")
check("统计帧数正确", w.stats.frames == 4, str(w.stats.frames))
check("统计 OK 数正确", w.stats.ok_count == 4, str(w.stats.ok_count))

s = w.stats.to_dict()
check("stats 含 avg_ms", "avg_ms" in s, str(s.get("avg_ms")))
check("stats 含 fps", "fps" in s, str(s.get("fps")))
check("stats 全是数值可上报", all(
    isinstance(v, (int, float, str, type(None))) for v in s.values()),
    str([k for k, v in s.items() if not isinstance(v, (int, float, str, type(None)))]))
w.stop()

print()
print("=" * 68)
print("[2] 流程热更新（不重启 Worker）")
print("=" * 68)
p2 = os.path.join(TMP, "p2.yaml")
# 先用一个能过的规则
write_pipe(p2, rules="sn=[A-Z0-9]{10,}:format")
w = Worker(p2)
r_before = w.process_once()
print(f"  改前: ok={r_before['ok']}  reason={r_before['reason'][:40]}")
check("改前判定 OK", r_before["ok"], r_before["reason"])
check("改前 reload_count=1", w.reload_count == 1, str(w.reload_count))

# 改成会失败的规则
time.sleep(0.05)
write_pipe(p2, rules="required_field=XYZNOTEXIST:format")
r_after = w.process_once()
print(f"  改后: ok={r_after['ok']}  reason={r_after['reason'][:40]}")
check("改后判定 NG", not r_after["ok"], r_after["reason"])
check("热更新生效 reload_count=2", w.reload_count == 2, str(w.reload_count))
check("未重启进程（stats 连续）", w.stats.frames == 2, str(w.stats.frames))
w.stop()

print()
print("=" * 68)
print("[3] 后台运行 + 优雅停止")
print("=" * 68)
p3 = os.path.join(TMP, "p3.yaml")
write_pipe(p3)
w = Worker(p3, mode="free_running", interval_ms=50)
w.start()
check("启动后 is_running", w.is_running(), str(w.is_running()))
# 首次要加载模型（约 2.8 秒），所以等足够久
time.sleep(6.0)
frames = w.stats.frames
print(f"  6 秒内处理 {frames} 帧（首次含模型加载约 3 秒）")
check("后台在跑", frames > 0, str(frames))

t0 = time.perf_counter()
w.stop()
dt = (time.perf_counter() - t0) * 1000
check("停止成功", not w.is_running(), str(w.is_running()))
check("停止耗时 < 15s", dt < 15000, f"{dt:.0f}ms")
frames_after = w.stats.frames
time.sleep(0.3)
check("停止后不再处理新帧", w.stats.frames == frames_after,
      f"{frames_after} -> {w.stats.frames}")

print()
print("=" * 68)
print("[4] 连续错误自动暂停")
print("=" * 68)
p4 = os.path.join(TMP, "p4.yaml")
# 用一个不存在的图源，必然连续失败
write_pipe(p4, src="/no/such/image.jpg")
w = Worker(p4, max_consecutive_errors=3)
outs = []
for _ in range(5):
    outs.append(w.process_once())
print(f"  5 次结果: {[o['ok'] for o in outs]}")
check("全部失败", not any(o["ok"] for o in outs), str([o["ok"] for o in outs]))
check("记录错误次数", w.stats.error_count == 5, str(w.stats.error_count))
check("错误信息非空", bool(w.stats.last_error), w.stats.last_error[:50])

# 后台模式下应自动暂停
w2 = Worker(p4, max_consecutive_errors=3)
w2.start()
time.sleep(2.0)
paused = w2._paused
err = w2.stats.last_error
w2.stop()
check("后台模式自动暂停（真故障）", paused, f"paused={paused}")
check("暂停原因写明", "自动暂停" in (err or ""), (err or "")[:60])
print(f"  暂停原因: {err[:80]}")

print()
print("=" * 68)
print("[4.1] 关键：判 NG 不能让设备自动暂停")
print("=" * 68)
p41 = os.path.join(TMP, "p41.yaml")
# 规则永远不会匹配 -> 每帧都判 NG，但这是正常业务结果
write_pipe(p41, rules="nevermatch=ZZZZNOTEXIST:format")
w41 = Worker(p41, max_consecutive_errors=3)
w41.start()
time.sleep(7.0)
paused_ng = w41._paused
ng_count = w41.stats.ng_count
w41.stop()
print(f"  连续判 NG {ng_count} 次，paused={paused_ng}")
check("大量判 NG 后仍未暂停", not paused_ng, f"paused={paused_ng}")
check("确实产生了 NG", ng_count >= 3, str(ng_count))

print()
print("=" * 68)
print("[5] 触发式模式统计")
print("=" * 68)
p5 = os.path.join(TMP, "p5.yaml")
write_pipe(p5)
w = Worker(p5, mode="triggered", trigger_hz=5.0)
w.start()
time.sleep(1.2)
w.stop()
st = w.stats.to_dict()
print(f"  触发 {w.stats.trigger_count} 次，实际处理 {st['frames']} 帧")
check("触发式有触发计数", w.stats.trigger_count > 0, str(w.stats.trigger_count))
check("触发式有处理帧", st["frames"] > 0, str(st["frames"]))

print()
print("=" * 68)
print("[6] state() 输出可用于远程监控")
print("=" * 68)
w = Worker(p1) if os.path.exists(p1) else Worker(p5)
w.process_once()
st = w.state()
w.stop()
check("state 含 running", "running" in st)
check("state 含 mode", "mode" in st)
check("state 含 pipeline", "pipeline" in st)
check("state 含 stats", "stats" in st)
check("state 含 last_result", "last_result" in st)
import json
try:
    json.dumps(st, ensure_ascii=False)
    check("state 可安全序列化为 JSON", True)
except Exception as e:
    check("state 可安全序列化为 JSON", False, str(e))

print()
print("=" * 68)
print("[7] 统计口径")
print("=" * 68)
s = Stats()
s.record(True, 100)
s.record(True, 200)
s.record(False, 300)
s.record(False, 400, "某错误")
d = s.to_dict()
check("帧数 4", d["frames"] == 4, str(d["frames"]))
check("OK 2", d["ok"] == 2, str(d["ok"]))
# 口径说明：把「判 NG」和「出错」分开统计。
#   record(False, 300)          —— 无错误信息 -> NG
#   record(False, 400, "某错误") —— 有错误信息 -> errors
check("NG 1（不含有错误的）", d["ng"] == 1, str(d["ng"]))
check("错误 1", d["errors"] == 1, str(d["errors"]))
check("NG率 0.25（1/4）", d["ng_rate"] == 0.25, str(d["ng_rate"]))
check("OK+NG+错误 = 总帧数", d["ok"] + d["ng"] + d["errors"] == d["frames"],
      f'{d["ok"]}+{d["ng"]}+{d["errors"]} vs {d["frames"]}')
check("平均 250ms", d["avg_ms"] == 250.0, str(d["avg_ms"]))
check("最大 400ms", d["max_ms"] == 400.0, str(d["max_ms"]))

shutil.rmtree(TMP, ignore_errors=True)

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
