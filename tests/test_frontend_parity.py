"""前后端一致性测试。

## 为什么需要

`web/app.js` 里的 `DRIFT_TOL` 必须跟 `baseline.py` 里的 `DRIFT_TOLERANCE`
完全一致。不一致会出现两种矛盾，现场会直接不信任系统：

- 告警没响，但详情页标红了 → "到底有没有问题？"
- 告警响了，但详情页是绿的 → "你们自己都对不上"

这类"两处抄一份配置"的地方是 bug 温床，必须有测试守着。

## 怎么测

直接读 app.js 源码，正则提出 DRIFT_TOL 的键值，跟 Python 常量比。
不引 jsdom/node —— 这个仓库的原则是零依赖。
"""

import re
from pathlib import Path

import pytest

from codeqc.capabilities.baseline import DRIFT_TOLERANCE

APP_JS = Path(__file__).resolve().parent.parent / "web" / "app.js"


def _parse_js_tolerance() -> dict[str, float]:
    """从 app.js 里提取 DRIFT_TOL 对象。"""
    src = APP_JS.read_text(encoding="utf-8")
    m = re.search(r"const DRIFT_TOL = \{(.*?)\};", src, re.S)
    assert m, "app.js 里找不到 DRIFT_TOL —— 结构被改过？"
    body = m.group(1)
    out: dict[str, float] = {}
    for k, v in re.findall(r"(\w+)\s*:\s*([0-9.]+)", body):
        out[k] = float(v)
    return out


def test_app_js_exists():
    assert APP_JS.exists(), f"找不到 {APP_JS}"


def test_frontend_tolerance_matches_backend():
    """前端容差必须等于后端。"""
    js = _parse_js_tolerance()
    py = DRIFT_TOLERANCE
    assert set(js) == set(py), (
        f"指标集合不一致\n前端多：{set(js) - set(py)}\n后端多：{set(py) - set(js)}")
    for k in py:
        assert js[k] == pytest.approx(py[k]), (
            f"{k} 容差不一致：前端 {js[k]} vs 后端 {py[k]} "
            "—— 会导致「告警没响但详情标红」这类矛盾")


def test_frontend_grade_letter_matches_backend():
    """前端的等级字母分档必须跟后端 to_letter 一致。

    最容易错的是边界：3.5 是 A 还是 B、2.5 是 B 还是 C。
    后端按 ISO：A≥3.5 / B≥2.5 / C≥1.5 / D≥0.5
    """
    from codeqc.capabilities.quality import to_letter

    src = APP_JS.read_text(encoding="utf-8")
    m = re.search(r"function gradeLetter\(g\) \{(.*?)\n  \}", src, re.S)
    assert m, "app.js 里找不到 gradeLetter"
    body = m.group(1)

    # 抽前端的分界值
    cuts = [float(x) for x in re.findall(r">=\s*([0-9.]+)", body)]
    assert len(cuts) == 4, f"预期 4 个分界（3.5/2.5/1.5/0.5），实际 {cuts}"
    assert cuts == [3.5, 2.5, 1.5, 0.5], f"前端分界值错了：{cuts}"

    # 后端同一个值也要给出对应字母
    assert to_letter(3.5) == "A"
    assert to_letter(2.5) == "B"
    assert to_letter(1.5) == "C"
    assert to_letter(0.5) == "D"
    assert to_letter(0.4) == "F"


def test_frontend_metric_names_cover_backend_keys():
    """前端的中文名要覆盖后端所有指标 key，否则详情里会显示英文键名。"""
    from codeqc.capabilities.quality import evaluate
    import numpy as np

    # 造一张能算出大部分指标的图
    img = np.full((400, 600), 240, dtype=np.uint8)
    img[180:220, 100:500] = 15
    lines = [{"conf": 0.97,
              "box": [[100, 180], [500, 180], [500, 220], [100, 220]]}]
    rep = evaluate(gray=img, lines=lines,
                   ref_box={"x": 300, "y": 200, "tol_px": 20})
    backend_keys = {m.key for m in rep.metrics}

    src = APP_JS.read_text(encoding="utf-8")
    m = re.search(r"const METRIC_NAMES = \{(.*?)\};", src, re.S)
    assert m, "app.js 里找不到 METRIC_NAMES"
    front_keys = set(re.findall(r"(\w+)\s*:", m.group(1)))

    missing = backend_keys - front_keys
    assert not missing, f"这些指标在前端没有中文名，会显示成英文：{missing}"


def test_equipment_metrics_consistent():
    """前端标为「设备」的指标，后端也必须标 equipment_only。"""
    from codeqc.capabilities.quality import illumination_level
    import numpy as np

    src = APP_JS.read_text(encoding="utf-8")
    m = re.search(r"const EQUIPMENT_METRICS = \{(.*?)\};", src, re.S)
    assert m, "app.js 里找不到 EQUIPMENT_METRICS"
    front_equip = set(re.findall(r"(\w+)\s*:", m.group(1)))

    # 后端确认照明水平是设备项
    g = np.full((100, 100), 200, dtype=np.uint8)
    assert illumination_level(g).equipment_only is True
    assert "illumination_level" in front_equip, (
        "照明水平后端标了 equipment_only，前端却没标「设备」")
