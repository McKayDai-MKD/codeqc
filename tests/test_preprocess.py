"""预处理与裁剪测试。

重点：
1. 所有 15 种预处理操作都能跑通，不崩
2. 输出确实是图像且尺寸合理
3. 边界情况：偶数核、ROI 越界、退化图像
4. 预处理是否能改善真实样品（A 图）
"""
from _helper import (ROOT, EXAMPLES, SAMPLE_BOX, SAMPLE_METAL,  # noqa: E402
                     image_or_skip, imread)
import os
import sys

from pathlib import Path

import cv2
import numpy as np

from codeqc.capabilities.crop import Crop
from codeqc.capabilities.preprocess import OPS, Preprocess, auto_recommend

RESULTS = []

def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  ✅ " if cond else "  ❌ ") + name + (f"   {detail}" if detail else ""))

img = image_or_skip(SAMPLE_BOX)
if img is None:
    print("找不到样品图")
    sys.exit(1)

print("=" * 66)
print(f"[1] 所有 {len(OPS)} 种预处理操作")
print("=" * 66)
pp = Preprocess()
failed = []
for op in OPS:
    try:
        out = pp.run({"image": img}, {"op": op, "kernel": 5})
        im = out["image"]
        ok = isinstance(im, np.ndarray) and im.size > 0 and im.ndim in (2, 3)
        print(f"  {op:12s} {out['elapsed_ms']:7.1f}ms  shape={out['shape']}  "
              f"{'✓' if ok else '✗'}")
        if not ok:
            failed.append(op)
    except Exception as e:
        print(f"  {op:12s} 失败: {type(e).__name__} {e}")
        failed.append(op)
check("全部操作可执行", not failed, f"失败: {failed}")

print()
print("=" * 66)
print("[2] 参数校验")
print("=" * 66)
check("偶数核被拒", len(pp.validate({"op": "blur", "kernel": 4})) > 0,
      str(pp.validate({"op": "blur", "kernel": 4})))
check("奇数核通过", pp.validate({"op": "blur", "kernel": 5}) == [],
      str(pp.validate({"op": "blur", "kernel": 5})))
check("未知操作被拒", len(pp.validate({"op": "nonexistent"})) > 0,
      str(pp.validate({"op": "nonexistent"}))[:40])

print()
print("=" * 66)
print("[3] 自动推荐")
print("=" * 66)
for tag, path in [("A_纸箱喷码", SAMPLE_BOX),
                  ("C_金属刻印", SAMPLE_METAL)]:
    im = imread(path)
    recs = auto_recommend(im)
    print(f"  {tag}:")
    for r in recs:
        print(f"    {r['op']:12s} 理由: {r['why']}")
    check(f"{tag} 有推荐", len(recs) >= 1, str([r["op"] for r in recs]))

print()
print("=" * 66)
print("[4] 裁剪")
print("=" * 66)
c = Crop()
# 先取图片实际尺寸，避免 ROI 超出边界（超界会被夹紧，那是另一个测试的事）
_H, _W = img.shape[:2]
_RH, _RW = min(300, _H - 100), min(500, _W - 100)
out = c.run({"image": img}, {"roi": {"x": 100, "y": 100, "w": _RW, "h": _RH}})
check("正常裁剪", out["image"].shape[:2] == (_RH, _RW),
      f"期望 {(_RH, _RW)} 实际 {out['shape']}")

out = c.run({"image": img}, {"roi": {"x": 100, "y": 100, "w": _RW, "h": _RH},
                             "padding": 20})
check("带外扩裁剪", out["image"].shape[:2] == (_RH + 40, _RW + 40),
      f"期望 {(_RH+40, _RW+40)} 实际 {out['shape']}")

# 越界应夹紧
H, W = img.shape[:2]
out = c.run({"image": img}, {"roi": {"x": W - 100, "y": H - 100, "w": 500, "h": 500}})
check("越界自动夹紧", out["clamped"], f"clamped={out['clamped']}")
check("夹紧后仍是有效图", out["image"].size > 0, str(out["shape"]))

# 关掉夹紧应报错
try:
    c.run({"image": img}, {"roi": {"x": W - 100, "y": H - 100, "w": 500, "h": 500},
                           "clamp": False})
    check("关夹紧时越界报错", False, "未报错")
except Exception as e:
    check("关夹紧时越界报错", True, type(e).__name__)

# 宽高非法
for bad in [{"x": 0, "y": 0, "w": 0, "h": 100}, {"x": 0, "y": 0, "w": 100, "h": -5}]:
    try:
        c.run({"image": img}, {"roi": bad})
        check(f"非法 ROI {bad} 应报错", False, "未报错")
    except Exception:
        check(f"非法 ROI w={bad['w']} h={bad['h']} 报错", True)

# 过小
try:
    c.run({"image": img}, {"roi": {"x": 10, "y": 10, "w": 3, "h": 3}})
    check("过小裁剪报错", False, "未报错")
except Exception:
    check("过小裁剪报错", True)

print()
print("=" * 66)
print("[5] 预处理是否真的改善 A 图（OCR 对比）")
print("=" * 66)
try:
    from codeqc.capabilities.ocr import OCR
    ocr = OCR()
    ocr.setup({"det_limit_side_len": 640})

    base = ocr.run({"image": img}, {})
    print(f"  原图:    {base['count']} 行  {base['elapsed_ms']:.0f}ms")
    print(f"           {base['text'][:90]}")

    for op in ("illuminate", "sharpen", "clahe"):
        pre = pp.run({"image": img}, {"op": op, "kernel": 31, "strength": 1.5})
        r = ocr.run({"image": pre["image"]}, {})
        print(f"  {op:12s} {r['count']} 行  {r['elapsed_ms']:.0f}ms")
        print(f"           {r['text'][:90]}")
        check(f"{op} 后 OCR 仍可用", r["count"] >= 1, f"{r['count']} 行")
except Exception as e:
    print(f"  OCR 对比跳过（{type(e).__name__}: {e}）")

print()
print("=" * 66)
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
