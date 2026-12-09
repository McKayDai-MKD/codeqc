"""测试公共设施：路径解析、样图定位、断言。

## 为什么需要这个文件

原来 14 个测试文件都硬编码 `/opt/codeqc/...`。
那只在**我自己的开发机**上成立 —— 别人 `git clone` 到任何别的位置，
一跑测试就全部 FileNotFoundError。

这不是"测试写得糙"，这是**开源项目的致命伤**：
陌生人第一次跑测试就失败，他就不会再往下看了。

所以所有路径必须从**代码位置**推导，不许写死。
"""

import os
import sys
from pathlib import Path

# ── 项目根目录：tests/ 的上一级 ──
# 无论 clone 到哪，只要 src/ 和 tests/ 的相对关系不变，这里就是对的
ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
EXAMPLES = ROOT / "examples"
PIPELINES = ROOT / "pipelines"

# 让 `import codeqc` 生效（不必先 pip install）
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


# ── 样图 ──
# 开源仓库只带两张自造样例图（无版权、无隐私风险）。
# 真实工况样图走 Issue 提交，不进仓库 —— 那些图有客户信息。
SAMPLE_METAL = EXAMPLES / "sample-metal.jpg"   # 金属刻印，序列号
SAMPLE_BOX = EXAMPLES / "sample-box.jpg"       # 纸箱喷码，日期+批号+数量
SAMPLE_BARCODE = EXAMPLES / "sample-barcode.jpg"  # EAN-13 条码 6976309552813


def imread(path):
    """读图，支持中文路径。

    ★ 全项目统一走这里，不要直接用 cv2.imread：
      Windows 上中文路径（如 `D:\\C盘分流\\...`）会让 imread 静默返回 None，
      表现为"样图读取失败/文件损坏"，排查方向直接跑偏。
    """
    import cv2
    import numpy as np
    from pathlib import Path
    p = Path(path)
    if not p.exists():
        return None
    try:
        return cv2.imdecode(np.frombuffer(p.read_bytes(), np.uint8),
                            cv2.IMREAD_COLOR)
    except Exception:
        return None


def image_or_skip(path, label=""):
    """取样图。不存在就跳过整个测试，而不是报错。

    理由：clone 下来的人可能只想要代码，不想跑全量测试。
    缺图应该"跳过并说明原因"，不该"红一片"。
    """
    p = Path(path)
    if not p.exists():
        print(f"  ⏭  缺少样图 {p.name}{(' ('+label+')') if label else ''}，跳过相关用例")
        return None
    img = imread(p)
    if img is None:
        print(f"  ⏭  样图 {p.name} 读取失败（文件损坏？），跳过")
        return None
    return img


def require_deps(*names):
    """检查可选依赖。缺了就跳过，并说清装什么。

    例：require_deps(("paddleocr", "pip install -e '.[full]'"))
    """
    import importlib
    missing = []
    for spec in names:
        mod = spec if isinstance(spec, str) else spec[0]
        hint = "pip install -e '.[full]'" if isinstance(spec, str) else spec[1]
        try:
            importlib.import_module(mod)
        except ImportError:
            missing.append((mod, hint))
    if missing:
        for mod, hint in missing:
            print(f"  ⏭  缺少 {mod}，跳过。安装：{hint}")
        return False
    return True


# ── 极简断言框架 ──
# 不用 pytest：现场设备常常连 pip 都受限，
# 一个零依赖的 check() 能保证"有 python 就能跑"。
_PASS = 0
_FAIL = 0
_FAILED = []


def check(name, cond, detail=""):
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  ✅ {name}")
    else:
        _FAIL += 1
        _FAILED.append(name)
        print(f"  ❌ {name}   {detail}")
    return bool(cond)


def summary(name=""):
    """打印结果并返回退出码。全部通过返回 0。"""
    total = _PASS + _FAIL
    print()
    print("─" * 60)
    if _FAIL == 0:
        print(f"  {name} 通过 {_PASS}/{total} ✅")
        print("─" * 60)
        return 0
    print(f"  {name} 失败 {_FAIL}/{total} ❌")
    for f in _FAILED:
        print(f"     - {f}")
    print("─" * 60)
    return 1


def tmpdir(prefix="codeqc-test-"):
    """临时目录。用完调用方自己删。"""
    import tempfile
    return tempfile.mkdtemp(prefix=prefix)
