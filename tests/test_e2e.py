"""端到端串联：图像 → OCR → 字段抽取 → OCV 判定。

这是第一次完整走通「一张图进去，OK/NG 出来」。
验证三件事：
1. 整条链路能跑通
2. 总耗时在低速预算内（目标 ≤5 秒）
3. 判定结果和人工看图的结论一致
"""
from _helper import (ROOT, EXAMPLES, SAMPLE_BARCODE,  # noqa: E402
                     SAMPLE_BOX, SAMPLE_METAL, imread)
import json
import os

import sys
from pathlib import Path
import time

import cv2

from codeqc.capabilities.ocr import OCR
from codeqc.capabilities.ocv import OCV

# 每个样品的：期望判定 + 规则
# 规则来自对样品的真实观察（人工读过图）
CASES = [
    {
        "name": "A_纸箱喷码",
        "path": SAMPLE_BOX,
        "rules": "date=20\\d{6}:date;batch=CD\\d{4}:format;nw=\\d+PCS:format",
        "expect_ok": True,
        "why": "日期、批号、数量都在，且日期合法",
    },
    {
        "name": "B_条码",
        "path": SAMPLE_BARCODE,
        "rules": "ean=\\d{13}:format",
        "expect_ok": True,
        "why": "EAN-13 完整可读",
    },
    {
        "name": "C_金属刻印",
        "path": SAMPLE_METAL,
        "rules": "sn=DEMO-SN-\\d{8}-[A-Z0-9]{3}:format",
        "expect_ok": True,
        "why": "序列号完整",
    },
    {
        "name": "A_反例_查不存在的货号",
        "path": SAMPLE_BOX,
        "rules": "date=20\\d{6}:date;goods=D\\d{6}:format",
        "expect_ok": False,
        "why": "图上根本没有货号，应判 NG",
    },
    {
        "name": "C_反例_条码号不符",
        "path": SAMPLE_BARCODE,
        "rules": "ean=\\d{13}:equal:1234567890123",
        "expect_ok": False,
        "why": "实际是 6976309552813，与期望不符，应判 NG",
    },
]

RESULTS = []

def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  ✅ " if cond else "  ❌ ") + name + (f"   {detail}" if detail else ""))

ocr = OCR()
ocr.setup({"det_limit_side_len": 640, "lang": "ch"})
ocv = OCV()

print("=" * 70)
print("端到端串联测试：图像 → OCR → 字段 → OCV 判定")
print("=" * 70)

summary = []
for c in CASES:
    if not os.path.exists(c["path"]):
        print(f"\n[跳过] {c['name']}")
        continue
    print(f"\n▶ {c['name']}")
    print(f"  预期: {'OK' if c['expect_ok'] else 'NG'}  （{c['why']}）")

    img = imread(c["path"])

    t0 = time.perf_counter()
    ocr_out = ocr.run({"image": img}, {})
    ms_ocr = (time.perf_counter() - t0) * 1000

    t0 = time.perf_counter()
    ocv_out = ocv.run({"text": ocr_out["text"]}, {"rules": c["rules"]})
    ms_ocv = (time.perf_counter() - t0) * 1000

    total = ms_ocr + ms_ocv
    print(f"  OCR {ms_ocr:7.0f} ms → OCV {ms_ocv:6.1f} ms → 合计 {total:7.0f} ms")
    print(f"  判定: {'OK' if ocv_out['ok'] else 'NG'}   {ocv_out['reason']}")
    for f in ocv_out["fields"]:
        mark = "✓" if f["ok"] else "✗"
        print(f"    {mark} {f['name']:8s} found={f['found']}  {f['reason']}")

    check(f"{c['name']} 判定符合预期", ocv_out["ok"] == c["expect_ok"],
          f"实际={'OK' if ocv_out['ok'] else 'NG'}")
    check(f"{c['name']} 总耗时 ≤5s（低速预算）", total <= 5000, f"{total:.0f}ms")

    summary.append({"name": c["name"], "ms_ocr": round(ms_ocr, 1),
                    "ms_ocv": round(ms_ocv, 2), "total": round(total, 1),
                    "ok": ocv_out["ok"], "reason": ocv_out["reason"]})

print()
print("=" * 70)
print("耗时汇总（低速假设：≤30 件/分钟，预算 5 秒/帧）")
print("%-26s %10s %8s %10s %6s" % ("用例", "OCR", "OCV", "合计", "判定"))
for s in summary:
    print("%-26s %8.0fms %6.1fms %8.0fms %6s" % (
        s["name"], s["ms_ocr"], s["ms_ocv"], s["total"],
        "OK" if s["ok"] else "NG"))

import tempfile, os
_bench = tempfile.mkdtemp(prefix="codeqc-e2e-")
with open(os.path.join(_bench, "e2e.json"), "w", encoding="utf-8") as f:
    json.dump(summary, f, ensure_ascii=False, indent=1)

print()
print("=" * 70)
ok = sum(1 for _, c, _ in RESULTS if c)
tot = len(RESULTS)
print(f"通过 {ok}/{tot}")
if ok != tot:
    print("失败项:")
    for n, cc, d in RESULTS:
        if not cc:
            print("  ✗", n, d)
    sys.exit(1)
print("全部通过")
