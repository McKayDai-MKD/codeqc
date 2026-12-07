"""推理后端抽象测试。

核心验证：
1. 抽象层真的解耦了 —— OCR 能力单元不再直接 import paddleocr
2. 换后端不影响 OCR 的结果结构
3. NullBackend 可以替代真实推理跑流程（用于压测和测试）
4. Paddle 路径没有被改坏（回归）
5. ONNX 后端在缺依赖/缺模型时报清晰的错，不是崩
6. 错误信息要翻译成人话（Illegal instruction 这类）
"""
from _helper import (ROOT, EXAMPLES, SAMPLE_BOX, SAMPLE_METAL,  # noqa: E402
                     image_or_skip)
import sys
from pathlib import Path

import numpy as np

RESULTS = []

def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  ✅ " if cond else "  ❌ ") + name + (f"   {detail}" if detail else ""))

print("=" * 70)
print("[1] 后端工厂与接口")
print("=" * 70)
from codeqc.inference.base import (BACKENDS, InferenceError, NullBackend,
                                   OcrEngine, TextBox, TextLine,
                                   create_backend)

check("有 paddle/onnx/null 三个后端", set(BACKENDS) == {"paddle", "onnx", "null"},
      str(sorted(BACKENDS)))

# Null 后端
nb = create_backend("null", delay_ms=0, fake_text="测试文本")
check("null 后端可创建", isinstance(nb, NullBackend))
check("null 后端是 OcrEngine", isinstance(nb, OcrEngine))
res = nb.run(np.zeros((100, 200, 3), dtype=np.uint8))
check("null 后端返回假文本", res and res[0].text == "测试文本", str(res))
nb.close()

# 延迟模式
nb2 = create_backend("null", delay_ms=50)
import time
t0 = time.perf_counter()
nb2.run(np.zeros((10, 10, 3), dtype=np.uint8))
dt = (time.perf_counter() - t0) * 1000
check("延迟模式生效", dt >= 45, f"{dt:.0f}ms")
nb2.close()

# 未知后端
try:
    create_backend("nonexistent")
    check("未知后端应报错", False, "未报错")
except InferenceError as e:
    check("未知后端报错清晰", "可选" in e.message, e.message[:50])

print()
print("=" * 70)
print("[2] OCR 能力单元不再直接依赖 paddleocr")
print("=" * 70)
import glob
ocr_src = open(f"{ROOT}/src/codeqc/capabilities/ocr.py", encoding="utf-8").read()
# 只看非注释行 —— 注释里提到 paddleocr 是正常的（说明为什么改）
code_lines = [ln for ln in ocr_src.split("\n")
              if not ln.strip().startswith("#")]
code_only = "\n".join(code_lines)
check("ocr.py 代码里不含 'from paddleocr'", "from paddleocr" not in code_only)
check("ocr.py 代码里不含 'import paddleocr'", "import paddleocr" not in code_only)
check("ocr.py 引用了推理接口", "create_backend" in ocr_src)
check("ocr.py 有 engine 参数", '"engine"' in ocr_src)

# 全项目检查：还有哪些地方直接 import paddle
hits = []
for f in glob.glob(f"{ROOT}/src/**/*.py", recursive=True):
    try:
        src = open(f, encoding="utf-8").read()
        code = "\n".join(ln for ln in src.split("\n")
                         if not ln.strip().startswith("#"))
        if ("from paddleocr" in code or "import paddleocr" in code) \
                and "inference/base.py" not in f:
            hits.append(f)
    except Exception:
        pass
check("只有推理后端里 import paddle", not hits, str(hits))

print()
print("=" * 70)
print("[3] OCR 用 null 后端能跑通（解耦验证）")
print("=" * 70)
from codeqc.capabilities.ocr import OCR

o = OCR()
o.setup({"engine": "null"})
out = o.run({"image": np.zeros((100, 200, 3), dtype=np.uint8)}, {})
check("null 引擎能跑", "lines" in out, str(list(out.keys())))
check("返回结构一致", all(k in out for k in ("lines", "text", "count", "avg_conf")),
      str(sorted(out.keys())))
check("空结果时 count=0", out["count"] == 0, str(out["count"]))
check("空结果时 text 为空串", out["text"] == "", repr(out["text"]))
info = o.engine_info()
check("engine_info 可用", info.get("backend") == "NullBackend", str(info))
o.teardown()

print()
print("=" * 70)
print("[4] Paddle 路径回归（确认没改坏）")
print("=" * 70)
import cv2
o2 = OCR()
o2.setup({"engine": "paddle", "det_limit_side_len": 640})
info2 = o2.engine_info()
print(f"  {info2}")
check("Paddle 后端加载成功", info2.get("backend") == "PaddleBackend", str(info2))
check("info 标明了已验证", info2.get("verified") is True, str(info2.get("verified")))

img = image_or_skip(SAMPLE_METAL)
if img is not None:
    t0 = time.perf_counter()
    r = o2.run({"image": img, "fields": "sn=[A-Z0-9]{10,}"} if False else {"image": img}, {})
    dt = (time.perf_counter() - t0) * 1000
    print(f"  识别: {r['text'][:50]}  ({dt:.0f}ms)")
    check("Paddle 识别正常", r["count"] >= 1, f"{r['count']} 行")
    check("速度未退化", dt < 8000, f"{dt:.0f}ms")
    check("是 TextLine 转换后的 dict",
          isinstance(r["lines"][0], dict) and "text" in r["lines"][0],
          str(type(r["lines"][0])))
else:
    print("  [跳过] 样品图不存在")
o2.teardown()

print()
print("=" * 70)
print("[5] ONNX 后端：缺依赖/缺模型要报清晰的错")
print("=" * 70)
try:
    create_backend("onnx")
    # 如果装了 onnxruntime 但没给模型，应该报缺模型
    check("onnx 后端应报错", False, "居然成功了")
except InferenceError as e:
    msg = e.message
    print(f"  错误码 {e.code}: {msg[:70]}")
    ok_code = e.code in ("E_NO_ONNX", "E_ONNX_NO_MODEL")
    check("错误码正确", ok_code, e.code)
    check("错误信息可操作",
          "pip install" in msg or "路径" in msg or "PORTING" in msg, msg[:60])

print()
print("=" * 70)
print("[6] 数据类型契约")
print("=" * 70)
tb = TextBox(points=[[10, 20], [110, 20], [110, 60], [10, 60]], score=0.95)
bb = tb.bbox()
check("TextBox.bbox 正确", bb == (10, 20, 100, 40), str(bb))
d = tb.to_dict()
check("TextBox 可序列化", "points" in d and "score" in d, str(d))

tl = TextLine(text="ABC", conf=0.88, box=[[0, 0], [10, 0], [10, 10], [0, 10]])
dl = tl.to_dict()
check("TextLine 可序列化", dl["text"] == "ABC" and "conf" in dl, str(dl))

print()
print("=" * 70)
print("[7] 抽象层不泄漏后端类型（fitness check）")
print("=" * 70)
# 用 null 后端时，上层拿到的应是统一的 TextLine，不是 Paddle 的 tuple
o3 = OCR()
o3.setup({"engine": "null"})
import unittest.mock as mock
# 让 null 返回一行
o3._ocr.fake_text = "统一格式"
out3 = o3.run({"image": np.zeros((50, 50, 3), dtype=np.uint8)}, {})
line0 = out3["lines"][0] if out3["lines"] else {}
check("输出是 dict 不是 tuple", isinstance(line0, dict), str(type(line0)))
check("有 text/conf/box 三个键", set(line0) == {"text", "conf", "box"},
      str(sorted(line0.keys())))
o3.teardown()

print()
print("=" * 70)
ok = sum(1 for _, c, _ in RESULTS if c)
tot = len(RESULTS)
print(f"通过 {ok}/{tot}")
if ok != tot:
    for n, c, d in RESULTS:
        if not c:
            print("  ✗", n, d)
    sys.exit(1)
print("全部通过")
