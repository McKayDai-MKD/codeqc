"""UI 服务测试。

重点验证：
1. 所有接口能返回正确结构
2. 防目录穿越（静态文件不能被 ../../ 读到别的文件）
3. 安全边界：UI 不暴露升级/任意命令（只有 Agent 有）
4. 断线时前端有兜底数据（不返回 500 空响应）
5. 参数 schema 能直接驱动表单生成
"""
from _helper import ROOT, EXAMPLES, SAMPLE_METAL, SAMPLE_BOX  # noqa: E402
import json
import os

import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

RESULTS = []

def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  ✅ " if cond else "  ❌ ") + name + (f"   {detail}" if detail else ""))

TMP = Path(tempfile.mkdtemp(prefix="ui-"))
DBPATH = TMP / "ui.db"

WEB = TMP / "web"
WEB.mkdir()
(WEB / "index.html").write_text("<html><body>TEST</body></html>", encoding="utf-8")
(WEB / "app.css").write_text("body{color:red}", encoding="utf-8")

PIPE_YAML = """
name: ui-test
nodes:
  - id: cam
    type: camera
    params: {backend: simulator, source: __IMG__}
  - id: read
    type: ocr
    from: [cam.image]
    params: {det_limit_side_len: 640}
  - id: judge
    type: ocv
    from: [read.text]
    params: {rules: "sn=[A-Z0-9]{10,}:format"}
  - id: rec
    type: record
    from: [judge.ok, judge.reason]
    params: {db_path: __DB__, batch_size: 5, flush_ms: 300}
output: {from: judge}
""".replace("__DB__", str(DBPATH))

PIPE = TMP / "p.yaml"
PIPE.write_text(PIPE_YAML.replace("__IMG__", str(SAMPLE_METAL).replace(chr(92), "/")), encoding="utf-8")

from codeqc.engine.ui_server import start_ui_server
from codeqc.engine.worker import Worker

def req(port, path, method="GET", body=None, timeout=5):
    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method)
    if data:
        r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            raw = resp.read()
            try:
                return resp.status, json.loads(raw)
            except Exception:
                return resp.status, raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, raw.decode("utf-8", "replace")

PORT = 18080
w = Worker(str(PIPE), mode="free_running", interval_ms=100)
srv, state = start_ui_server(w, host="127.0.0.1", port=PORT, web_dir=WEB)
time.sleep(0.3)
w.start()

print("=" * 66)
print("[1] 静态文件服务")
print("=" * 66)
code, body = req(PORT, "/")
check("首页 200", code == 200, str(code))
check("返回 HTML 内容", "TEST" in str(body), str(body)[:40])

code, body = req(PORT, "/static/app.css")
check("CSS 200", code == 200, str(code))
check("CSS 内容正确", "red" in str(body), str(body)[:30])

# 目录穿越
code, body = req(PORT, "/static/../../../etc/passwd")
check("目录穿越被拒", code == 404, f"{code} {str(body)[:40]}")
code, body = req(PORT, "/static/..%2f..%2f..%2fetc%2fpasswd")
check("编码穿越被拒", code in (404, 400), str(code))

print()
print("=" * 66)
print("[2] 状态接口")
print("=" * 66)
time.sleep(1.2)
code, s = req(PORT, "/api/state")
check("state 200", code == 200, str(code))
for k in ("ts", "running", "paused", "pipeline", "stats", "verdict"):
    check(f"state 含 {k}", k in (s or {}), str(list((s or {}).keys()))[:60])
st = (s or {}).get("stats") or {}
check("stats 含 frames", "frames" in st, str(list(st.keys())[:6]))
check("stats 含 ng_rate", "ng_rate" in st)
check("stats 含 trigger_timeouts", "trigger_timeouts" in st, "这是光电开关坏了的关键指标")

print()
print("=" * 66)
print("[3] 暂停 / 继续")
print("=" * 66)
code, r = req(PORT, "/api/pause", "POST", {})
check("暂停 200", code == 200 and (r or {}).get("ok"), str(r))
time.sleep(0.3)
code, s2 = req(PORT, "/api/state")
check("状态已暂停", (s2 or {}).get("paused") is True, str((s2 or {}).get("paused")))

code, r = req(PORT, "/api/resume", "POST", {})
check("继续 200", code == 200, str(code))
code, s3 = req(PORT, "/api/state")
check("状态已恢复", (s3 or {}).get("paused") is False, str((s3 or {}).get("paused")))

print()
print("=" * 66)
print("[4] 手动测试：只在暂停时允许（防干扰生产计数）")
print("=" * 66)
code, r = req(PORT, "/api/test", "POST", {})
check("运行中拒绝手动测试", code == 409, f"{code} {str(r)[:50]}")

req(PORT, "/api/pause", "POST", {})
time.sleep(0.2)
code, r = req(PORT, "/api/test", "POST", {})
check("暂停时允许测试", code == 200, str(code))
check("返回结果", "result" in (r or {}), str(list((r or {}).keys())))
req(PORT, "/api/resume", "POST", {})

print()
print("=" * 66)
print("[5] 事件流")
print("=" * 66)
time.sleep(1.5)
code, ev = req(PORT, "/api/events?limit=10")
check("events 200", code == 200, str(code))
check("有事件记录", len((ev or {}).get("events", [])) > 0,
      str(len((ev or {}).get("events", []))))
one = ((ev or {}).get("events") or [{}])[0]
check("事件含 ok/ts/reason", all(k in one for k in ("ok", "ts", "reason")),
      str(sorted(one.keys())))

print()
print("=" * 66)
print("[6] 参数 schema（驱动表单自动生成）")
print("=" * 66)
code, sch = req(PORT, "/api/schema")
check("schema 200", code == 200, str(code))
check("含 ocr 单元", "ocr" in (sch or {}), str(list((sch or {}).keys())[:5]))
ocr_params = (sch or {}).get("ocr") or []
check("ocr 参数是列表", isinstance(ocr_params, list), str(type(ocr_params)))
check("参数有 label", any("label" in p for p in ocr_params),
      str(ocr_params[0] if ocr_params else {}))
check("参数有 help", any("help" in p for p in ocr_params),
      "help 是给 UI 显的人话说明")
# 找一个 enum 参数验证 options 存在
enums = [p for p in ocr_params if p.get("type") == "enum"]
check("enum 参数带 options", enums and "options" in enums[0],
      str(enums[0] if enums else {})[:60])

print()
print("=" * 66)
print("[7] 流程列表")
print("=" * 66)
code, pl = req(PORT, "/api/pipelines")
check("pipelines 200", code == 200, str(code))
check("含 current", "current" in (pl or {}), str((pl or {}).get("current")))
check("current 是 p.yaml", (pl or {}).get("current") == "p.yaml",
      str((pl or {}).get("current")))

print()
print("=" * 66)
print("[8] 安全边界：UI 不能碰危险操作")
print("=" * 66)
# UI 服务不应有升级/重启/任意命令接口
for bad in ("/api/upgrade", "/api/reboot", "/api/exec", "/api/restart"):
    code, _ = req(PORT, bad, "POST", {})
    check(f"{bad} 不存在（应 404）", code == 404, str(code))

print()
print("=" * 66)
print("[8.5] 统计接口（依赖 record 节点）")
print("=" * 66)
time.sleep(1.5)
code, summ = req(PORT, "/api/summary")
check("summary 200", code == 200, str(code))
check("统计数据可用", (summ or {}).get("available") is True, str(summ)[:80])
check("有总数", (summ or {}).get("total", 0) > 0, str((summ or {}).get("total")))

code, rec = req(PORT, "/api/recent?limit=5")
check("recent 200", code == 200, str(code))
check("有明细", len((rec or {}).get("rows", [])) > 0,
      str(len((rec or {}).get("rows", []))))

code, hr = req(PORT, "/api/hourly?hours=24")
check("hourly 200", code == 200, str(code))
check("趋势是列表", isinstance((hr or {}).get("hours"), list), str(type((hr or {}).get("hours"))))

print()
print("=" * 66)
print("[9] 未知路径")
print("=" * 66)
code, _ = req(PORT, "/api/nonexistent")
check("未知 API 404", code == 404, str(code))
code, _ = req(PORT, "/whatever.html")
check("未知文件 404", code == 404, str(code))

w.stop()
srv.shutdown()
import shutil
shutil.rmtree(TMP, ignore_errors=True)

print()
print("=" * 66)
ok = sum(1 for _, c, _ in RESULTS if c)
tot = len(RESULTS)
print(f"通过 {ok}/{tot}")
if ok != tot:
    for n, c, d in RESULTS:
        if not c:
            print("  ✗", n, d)
    sys.exit(1)
print("全部通过")
