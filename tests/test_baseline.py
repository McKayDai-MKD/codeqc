"""基线模块测试。

锁住的核心承诺：
- 建立基线必须用良品，样本太少要明说
- 漂移判定用相对偏移，且必须能区分"轻微偏移"和"要停机"
- 告警必须给出**先查哪里**，而不只是给个数字
"""

import numpy as np
import pytest

from codeqc.capabilities.baseline import (
    DRIFT_TOLERANCE, Baseline, MetricBaseline, _hint,
)
from codeqc.capabilities.quality import Metric, QualityReport


def _rep(pcs: float, cont: float = 0.99, offset: float = 0.0) -> QualityReport:
    """造一份报告。"""
    r = QualityReport()
    r.add(Metric("contrast_pcs", "对比度", pcs, warn=0.45, fail=0.25, grade=4.0))
    r.add(Metric("stroke_continuity", "连续性", cont, warn=0.85, fail=0.70))
    if offset:
        r.add(Metric("position_offset", "偏移", offset, "px",
                     warn=12, fail=24, lower_is_better=True))
    return r


# ── 建立基线 ────────────────────────────────────────────
def test_build_from_reports():
    reps = [_rep(0.80 + i * 0.005) for i in range(10)]
    b = Baseline.build(reps)
    assert b.sample_count == 10
    assert "contrast_pcs" in b.items
    base = b.items["contrast_pcs"]
    assert 0.79 <= base.p50 <= 0.83
    assert base.n == 10
    assert base.p10 <= base.p50 <= base.p90


def test_too_few_samples_is_flagged():
    """样本少于 5 个要明说，不能给个看着正常的基线。"""
    reps = [_rep(0.8) for _ in range(3)]
    b = Baseline.build(reps)
    assert b.sample_count == 3
    assert b.note, "样本不足必须留说明"
    assert "5" in b.note


def test_metric_needs_five_samples_for_baseline():
    """单个指标样本不足 5 个就不给基线 —— 分位数算不准还不如不设。"""
    reps = [_rep(0.8), _rep(0.81), _rep(0.82)]   # 只有 3 个
    b = Baseline.build(reps)
    assert "contrast_pcs" not in b.items


# ── 漂移判定 ────────────────────────────────────────────
def test_no_alert_when_within_tolerance():
    b = Baseline.build([_rep(0.80 + i * 0.002) for i in range(10)])
    # 基线 p50 约 0.809，给个 0.805（跌 0.5%）
    drift = b.check({"contrast_pcs": 0.805})
    assert drift == []


def test_alert_when_contrast_drops_beyond_tolerance():
    """对比度从 0.83 掉到 0.72（跌 13%）必须报。

    这就是文档里说的那个场景：阈值 warn=0.45 永远不会报，
    但系统其实已经漂了 13%。
    """
    b = Baseline.build([_rep(0.83 + i * 0.001) for i in range(10)])
    drift = b.check({"contrast_pcs": 0.72})
    assert drift, "掉了 13% 必须告警"
    d = drift[0]
    assert d["key"] == "contrast_pcs"
    assert d["drift"] < -0.10
    assert d["hint"], "必须告诉现场先查什么"


def test_severity_escalates():
    """超过容差 1 倍以内是 medium，超过 2 倍是 high。

    基线 0.83，容差 0.12（12%）：
      0.71 → 跌 14.5%  → 刚超容差，medium
      0.55 → 跌 33.7%  → 超容差 2.8 倍，high
    """
    b = Baseline.build([_rep(0.83) for _ in range(6)])
    mild = b.check({"contrast_pcs": 0.71})
    heavy = b.check({"contrast_pcs": 0.55})
    assert mild, "跌 14.5% 应超过 12% 容差"
    assert mild[0]["severity"] == "medium", mild[0]
    assert heavy and heavy[0]["severity"] == "high"


def test_results_sorted_by_magnitude():
    b = Baseline.build([_rep(0.83, 0.99) for _ in range(6)])
    out = b.check({"contrast_pcs": 0.80, "stroke_continuity": 0.80})
    if len(out) >= 2:
        assert abs(out[0]["drift"]) >= abs(out[1]["drift"])


def test_missing_current_metric_is_skipped():
    b = Baseline.build([_rep(0.83) for _ in range(6)])
    assert b.check({}) == []


def test_offset_drifting_is_flagged_as_mechanical():
    """位置偏移漂了，hint 必须指向机械问题 —— 现场最容易查错方向。"""
    b = Baseline.build([_rep(0.83, 0.99, offset=5.0) for _ in range(6)])
    out = b.check({"position_offset": 20.0})
    assert out
    hint = out[0]["hint"]
    assert ("机械" in hint) or ("螺丝" in hint) or ("移位" in hint), hint


# ── 存取 ────────────────────────────────────────────────
def test_save_and_load_roundtrip(tmp_path):
    b = Baseline.build([_rep(0.80 + i * 0.002) for i in range(8)])
    p = tmp_path / "base.json"
    b.save(p)
    assert p.exists()

    b2 = Baseline.load(p)
    assert b2 is not None
    assert b2.sample_count == b.sample_count
    assert set(b2.items) == set(b.items)
    assert b2.items["contrast_pcs"].p50 == pytest.approx(b.items["contrast_pcs"].p50)


def test_load_missing_returns_none(tmp_path):
    assert Baseline.load(tmp_path / "nope.json") is None


# ── 容差与提示 ──────────────────────────────────────────
def test_tolerances_are_documented_initials_not_standards():
    """容差是初始建议值，不是标准值。这条防止有人当标准引用。"""
    assert DRIFT_TOLERANCE["contrast_pcs"] > 0
    # 连续性应该比锐度更严 —— 它本身很稳，动一点就有事
    assert DRIFT_TOLERANCE["stroke_continuity"] < DRIFT_TOLERANCE["edge_sharpness"]


@pytest.mark.parametrize("key", list(DRIFT_TOLERANCE))
def test_every_metric_has_a_hint(key):
    """每个指标都得有"先查什么"，不能只给一个百分比。"""
    h = _hint(key, -0.3)
    assert h and len(h) > 5
    assert h != _hint(key, 0.3) or key in ("char_height_cv",), \
        f"{key} 上升和下降的提示应该不同"


# ── 照明水平：唯一能抓光源老化的指标 ──────────────────────
def _img(level: int, size=(200, 300)):
    """造一张背景亮度为 level 的图（带一点字符）。"""
    g = np.full(size, level, dtype=np.uint8)
    g[80:120, 60:240] = max(0, level - 150)      # 一块"字"
    return g


def test_illumination_catches_dimming():
    """整体压暗 25% 必须被这条抓住。

    ★ 2026-12-09 实测背景：把良品压暗 25%（均值 196.9→147.3），
      **八维指标一个都没动** —— PCS 是比值，分子分母同时变小比值不变。
      所以必须有一条测**绝对亮度**的指标，否则光源老化永远不报警。
    """
    from codeqc.capabilities.quality import illumination_level

    bright = illumination_level(_img(210)).value
    dim = illumination_level(_img(157)).value     # 掉 25%
    assert bright is not None and dim is not None
    assert dim < bright * 0.85, f"亮 {bright} → 暗 {dim}，必须明显下降"


def test_illumination_is_absolute_not_ratio():
    """两个不同亮度水平的图，照明水平必须不同（不能像 PCS 那样饱和）。"""
    from codeqc.capabilities.quality import illumination_level
    a = illumination_level(_img(220)).value
    b = illumination_level(_img(120)).value
    assert a != b, "绝对亮度指标不能因归一化而失去区分度"
    assert a > b


def test_dimming_detected_as_drift_end_to_end():
    """端到端：良品建基线 → 压暗 → 必须检出漂移且提示指向光源。"""
    from codeqc.capabilities.quality import illumination_level

    reps = []
    for i in range(8):
        r = QualityReport()
        r.add(illumination_level(_img(210 + (i % 3))))
        reps.append(r)
    b = Baseline.build(reps)
    assert "illumination_level" in b.items

    drifted = b.check({"illumination_level": illumination_level(_img(155)).value})
    assert drifted, "压暗必须检出"
    d = drifted[0]
    assert d["key"] == "illumination_level"
    assert d["drift"] < -0.15
    assert "光源" in d["hint"] or "照明" in d["hint"], d["hint"]


def test_illumination_brighter_has_its_own_hint():
    """照明变亮的提示要跟变暗不同 —— 原因完全不一样。"""
    from codeqc.capabilities.quality import illumination_level

    reps = []
    for _ in range(6):
        r = QualityReport()
        r.add(illumination_level(_img(150)))
        reps.append(r)
    b = Baseline.build(reps)
    up = b.check({"illumination_level": illumination_level(_img(215)).value})
    assert up
    assert "变亮" in up[0]["hint"]
    assert "变暗" not in up[0]["hint"]
