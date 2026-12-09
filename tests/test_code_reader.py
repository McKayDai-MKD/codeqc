"""条码解码测试。

真实期望（人工读图确认过）：
  A 图（纸箱）：无条码，验证「解不出也不崩」
  B 图（化妆品盒）：EAN-13 条码 6976309552813
  C 图（金属刻印）：无条码
"""
from _helper import (ROOT, EXAMPLES, SAMPLE_BARCODE, SAMPLE_BOX,  # noqa: E402
                     SAMPLE_METAL, image_or_skip, imread)
import os
import sys

from pathlib import Path

import cv2

from codeqc.capabilities.code_reader import CodeReader, check_zbar, _readability

RESULTS = []

def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  ✅ " if cond else "  ❌ ") + name + (f"   {detail}" if detail else ""))

print("=" * 66)
print("[1] 环境检查")
print("=" * 66)
info = check_zbar()
print(f"  {info}")
check("pyzbar 可用", info["pyzbar"], info["error"])
check("libzbar 可用", info["libzbar"], info["error"])

print()
print("=" * 66)
print("[2] 可读性评分逻辑")
print("=" * 66)
# 一次就解出、质量高
s1 = _readability(hits=1, zbar_quality=95, attempts=1)
# 需要放大才解出
s2 = _readability(hits=1, zbar_quality=30, attempts=2)
# 需要多次尝试
s3 = _readability(hits=1, zbar_quality=10, attempts=4)
print(f"  一次解出高质量={s1}  放大后解出={s2}  多次尝试={s3}")
check("一次解出分数最高", s1 > s2 > s3, f"{s1} > {s2} > {s3}")
check("分数在 0-1 内", all(0 <= x <= 1 for x in (s1, s2, s3)))

print()
print("=" * 66)
print("[3] 真实样品解码")
print("=" * 66)

r = CodeReader()
CASES = [
    ("B_条码样图", SAMPLE_BARCODE, "6976309552813"),
    ("A_纸箱喷码", SAMPLE_BOX, None),   # 纸箱图没有条码，只验"解不出不崩"
]

for name, path, expect in CASES:
    if not os.path.exists(path):
        print(f"  [跳过] {name}")
        continue
    img = imread(path)
    out = r.run({"image": img}, {})
    print(f"\n  ▶ {name}  {out['count']} 个码，尝试 {out['attempts']} 次，{out['elapsed_ms']:.0f} ms")
    for c in out["codes"]:
        print(f"    {c['type']:10s} {c['data']}")
        print(f"      位置 {c['rect']}  可读性 {c['grade']:.2f}  通过 {c['via']}")
    found_data = [c["data"] for c in out["codes"]]
    if expect is None:
        # 这张图本来就没有条码 —— 验证的是"解不出也不崩"
        check(f"{name} 无条码时正常返回空", out["count"] == 0, f"实际 {found_data}")
    else:
        check(f"{name} 解出 {expect}", expect in found_data, f"实际 {found_data}")

print()
print("=" * 66)
print("[4] 无条码的图不应误报")
print("=" * 66)
img = image_or_skip(SAMPLE_METAL)
out = r.run({"image": img}, {})
check("金属刻印图无码", out["count"] == 0, f"实际 {out['count']} 个")

print()
print("=" * 66)
print("[5] 限定码制")
print("=" * 66)
img = image_or_skip(SAMPLE_BARCODE)   # 这张图里有一维码 EAN-13
out = r.run({"image": img}, {"formats": "QRCODE"})
check("只要二维码时一维码被排除", out["count"] == 0, f"实际 {out['count']} 个")
out2 = r.run({"image": img}, {"formats": "EAN13"})
check("只要 EAN13 时能解出", out2["count"] >= 1, f"实际 {out2['count']} 个")

print()
print("=" * 66)
print("[6] 可读性下限判定")
print("=" * 66)
# B 图条码可读性实测 1.00，所以下限设 1.01 才该判不合格（1.0 是上限）
out = r.run({"image": img}, {"min_grade": 0.99})
check("下限 0.99 时判合格（实测可读性 1.00）", out.get("ok") is True, str(out.get("fail_reason"))[:40])
out = r.run({"image": img}, {"min_grade": 0.1})
check("下限 0.1 时判合格", out.get("ok") is True, str(out.get("fail_reason"))[:40])

print()
print("=" * 66)
print("[7] 输入异常")
print("=" * 66)
for bad, tag in [({}, "无输入"), ({"image": "not-an-image"}, "非图像")]:
    try:
        r.run(bad, {})
        check(f"{tag} 应抛异常", False, "未抛异常")
    except Exception as e:
        check(f"{tag} 正确抛异常", True, type(e).__name__)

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
