"""OCR 模块测试：验证速度、准确率、字段抽取。

核心验证点：
1. det_limit_side_len=640 下速度是否真的快
2. 字段抽取能否从「2025102118:34 CD1163」里正确切出日期和批号
3. 字段抽取的正则异常不会崩溃
"""
from _helper import (ROOT, EXAMPLES, SAMPLE_BARCODE, SAMPLE_BOX,  # noqa: E402
                     SAMPLE_METAL, image_or_skip, imread)
import os
import sys

from pathlib import Path
import time

import cv2

from codeqc.capabilities.ocr import OCR, extract_fields

RESULTS = []

def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  ✅ " if cond else "  ❌ ") + name + (f"   {detail}" if detail else ""))

print("=" * 64)
print("[1] 字段抽取纯逻辑测试（不依赖 OCR）")
print("=" * 64)

# 这是实测识别出的真实粘连串
glued = "2025102118:34 CD1163"
fields = extract_fields(glued, "date=20\\d{6};time=\\d{2}:\\d{2};batch=CD\\d{4}")
print(f"  输入: {glued}")
print(f"  输出: {fields}")
check("抽出日期", fields.get("date") == "20251021", str(fields.get("date")))
check("抽出时间", fields.get("time") == "18:34", str(fields.get("time")))
check("抽出批号", fields.get("batch") == "CD1163", str(fields.get("batch")))

# 正常有空格的情况
fields2 = extract_fields("净含量：100mL 条码 6976309552813",
                         "weight=\\d+mL;ean=\\d{13}")
check("抽净含量", fields2.get("weight") == "100mL", str(fields2.get("weight")))
check("抽条码", fields2.get("ean") == "6976309552813", str(fields2.get("ean")))

# 字段不存在时返回 None，不抛异常
fields3 = extract_fields("只有文字", "date=20\\d{6}")
check("缺失字段返回 None", fields3.get("date") is None, str(fields3.get("date")))

# 非法正则不崩溃
fields4 = extract_fields("abc", "bad=[unclosed")
check("非法正则不崩溃", "error" in (fields4.get("bad") or {}), str(fields4.get("bad")))

# 空规则
check("空规则返回空", extract_fields("abc", "") == {}, "")

print()
print("=" * 64)
print("[2] 参数校验")
print("=" * 64)
o = OCR()
check("默认参数合法", o.validate({}) == [], str(o.validate({})))
check("拒绝非法 lang", len(o.validate({"lang": "fr"})) > 0)
check("拒绝超范围 limit", len(o.validate({"det_limit_side_len": 99999})) > 0)
check("拒绝未知参数", len(o.validate({"nonsense": 1})) > 0)

print()
print("=" * 64)
print("[3] 真实 OCR（det_limit_side_len=640）")
print("=" * 64)

oc = OCR()
oc.setup({"det_limit_side_len": 640, "lang": "ch"})

CASES = [
    # 期望值取自 examples/ 里实际生成的三张图（见 tests/_helper.py）
    ("A_纸箱喷码", SAMPLE_BOX,
     "date=20\\d{6};time=\\d{2}:\\d{2};batch=CD\\d{4};nw=\\d+PCS",
     {"date": "20251207", "batch": "CD1163", "nw": "80PCS"}),
    ("B_条码样图", SAMPLE_BARCODE,
     "ean=\\d{13}",
     {"ean": "6976309552813"}),
    # 注意：图上印的是 DEMO，但 OCR 会认成 DEM0（实测）。
    # 我们**返回原文**，不替它改成 DEMO ——
    # 否则真正的打印错误（该印 O 却印了 0）会被悄悄掩盖。
    # 规则能匹配上（形近字容错），字段值保持原样。
    ("C_金属刻印", SAMPLE_METAL,
     "sn=DEMO-SN-\\d{8}-[A-Z0-9]{3}",
     {"sn": "DEM0-SN-20261207-A01"}),
]

for name, path, expr, expect in CASES:
    if not os.path.exists(path):
        print(f"  [跳过] {name} 不存在")
        continue
    img = imread(path)
    H, W = img.shape[:2]
    t0 = time.perf_counter()
    out = oc.run({"image": img}, {"fields": expr})
    ms = (time.perf_counter() - t0) * 1000
    print(f"\n  ▶ {name}  {W}x{H}")
    print(f"    耗时 {ms:.0f} ms，{out['count']} 行，均置信 {out['avg_conf']:.3f}")
    print(f"    字段: {out.get('fields')}")
    check(f"{name} 速度 < 5 秒", ms < 5000, f"{ms:.0f}ms")
    for k, v in expect.items():
        got = (out.get("fields") or {}).get(k)
        check(f"{name} 字段 {k}={v}", got == v, f"实际={got}")

print()
print("=" * 64)
print("[3.5] 形近字容错（实测踩出来的）")
print("=" * 64)
# 背景：样例图上的 DEMO 被 PP-OCR 识别成 DEM0（字母 O → 数字 0），
# 规则 DEMO-SN-... 直接抽不出来。点阵喷码里这种混淆是常态。
#
# 设计边界（很重要）：
#   ✅ 放宽「字面字符」—— DEMO 也接受 DEM0
#   ❌ 不放宽 \\d 的语义 —— "2025l207" 里的 l 不是数字，就该判不合格
from codeqc.capabilities.ocr import extract_fields, _loosen

check("放宽 DEMO -> [DEM0]", "[O0]" in _loosen("DEMO"), _loosen("DEMO"))

_r = extract_fields("DEM0-SN-20261207-A01", "sn=DEMO-SN-\\d{8}-[A-Z0-9]{3}")
check("DEM0 能抽出（返回原文不修正）",
      _r.get("sn") == "DEM0-SN-20261207-A01", str(_r.get("sn")))

_r = extract_fields("DEMO-SN-20261207-A01", "sn=DEMO-SN-\\d{8}-[A-Z0-9]{3}")
check("DEMO 正常抽出", _r.get("sn") == "DEMO-SN-20261207-A01", str(_r.get("sn")))

# 负向：数量词里的数字不能被放宽
check("量词 {8} 保持原样", "{8}" in _loosen("\\d{8}"), _loosen("\\d{8}"))
# 负向：字符类整体保留
check("字符类 [A-Z0-9] 保持原样",
      "[A-Z0-9]" in _loosen("[A-Z0-9]"), _loosen("[A-Z0-9]"))
# 负向：\d 不放宽（字母 l 不该被当成数字）
_r = extract_fields("2025l207", "date=20\\d{6}")
check("2025l207 不应被判为合法日期（\\d 语义不放宽）",
      _r.get("date") is None, str(_r.get("date")))

print()
print("=" * 64)
print("[4] 不同 det_limit_side_len 的对比（同一张图）")
print("=" * 64)
img = image_or_skip(SAMPLE_METAL)
for limit in (640, 960):
    o2 = OCR()
    o2.setup({"det_limit_side_len": limit})
    t0 = time.perf_counter()
    out = o2.run({"image": img}, {})
    ms = (time.perf_counter() - t0) * 1000
    print(f"  limit={limit:5d}  {ms:8.0f} ms  {out['count']} 行")
    o2.teardown()

print()
print("=" * 64)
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
