"""质量指标与行业标准的对齐测试。

背景：第一版的分级是自创等距（0/1/2/3/4），术语也是自己起的，
跟业内日常用的 ISO/IEC 15415 口径对不上 —— 客户拿报告去对验收单会发现
"你说的 C 级跟我理解的 C 级不一样"。

这组测试锁住三件事：
1. A–F 分档边界必须是 ISO 的（C=2.5 / D=1.5，不是等距的 2.0 / 1.0）
2. 行业门槛判定必须按档位算，不能按连续分数
3. 金属件必须切到 DPM 口径，不能套 15415 的措辞
"""

import numpy as np
import pytest

from codeqc.capabilities.quality import (
    ACCEPT_THRESHOLDS, ISO_GRADES, QualityReport, Metric, detect_substrate,
    evaluate, meets_threshold, to_iso_grade, to_letter,
)


# ── 分档边界必须跟 ISO 一致 ────────────────────────────────
def test_iso_grade_values_are_not_equidistant():
    """C 级是 2.5、D 级是 1.5。等距分（2.0 / 1.0）是错的。

    很多自研分级按 0/1/2/3/4 五等分，看着整齐，但跟 GB/T 18348、
    ISO 15415 的实际档位对不上，客户对验收单时直接谈崩。
    """
    assert ISO_GRADES["A"] == 4.0
    assert ISO_GRADES["B"] == 3.5
    assert ISO_GRADES["C"] == 2.5, "C 级必须是 2.5，不是 2.0"
    assert ISO_GRADES["D"] == 1.5, "D 级必须是 1.5，不是 1.0"
    assert ISO_GRADES["F"] == 0.0


@pytest.mark.parametrize("g,letter", [
    (4.0, "A"), (3.9, "A"), (3.5, "A"),
    (3.4, "B"), (2.5, "B"),
    (2.4, "C"), (1.5, "C"),
    (1.4, "D"), (0.5, "D"),
    (0.4, "F"), (0.0, "F"),
])
def test_to_letter_boundaries(g, letter):
    assert to_letter(g) == letter


def test_to_letter_none():
    assert to_letter(None) == "—"


def test_to_iso_grade_snaps_to_standard_value():
    """连续分数要吸附到标准档位，才能拿去对验收单。"""
    assert to_iso_grade(3.7) == 4.0     # A
    assert to_iso_grade(3.2) == 3.5     # B
    assert to_iso_grade(2.2) == 2.5     # C
    assert to_iso_grade(1.2) == 1.5     # D
    assert to_iso_grade(0.2) == 0.0     # F


# ── 行业门槛 ──────────────────────────────────────────────
def test_thresholds_cover_real_scenarios():
    """门槛必须覆盖业内真实场景，不是编的。"""
    for k in ("retail", "pharma", "premium", "export", "udi"):
        assert k in ACCEPT_THRESHOLDS, f"缺场景 {k}"


def test_pharma_requires_c_or_better():
    assert meets_threshold(2.5, "pharma") is True      # B 够
    assert meets_threshold(3.5, "pharma") is True      # A 够
    assert meets_threshold(1.5, "pharma") is True      # C 刚好够
    assert meets_threshold(1.0, "pharma") is False     # D 不够
    assert meets_threshold(0.0, "pharma") is False     # F 不够


def test_export_requires_a():
    """出口要 A 级。ISO 的 A 是 ≥3.5，所以 3.5 算 A（够），2.5 是 B（不够）。"""
    assert meets_threshold(4.0, "export") is True
    assert meets_threshold(3.5, "export") is True, "ISO 里 3.5 已经是 A 级"
    assert meets_threshold(2.5, "export") is False, "2.5 是 B 级，出口不够"
    assert meets_threshold(1.5, "export") is False
    assert meets_threshold(0.0, "export") is False


def test_meets_threshold_none_when_grade_missing():
    assert meets_threshold(None, "pharma") is None, "缺等级 ≠ 不合格"


# ── 材质口径 ──────────────────────────────────────────────
def test_metal_substrate_detected_as_dpm():
    """深色背景 + 强高光是典型金属件，必须判成 dpm。"""
    img = np.full((400, 600), 60, dtype=np.uint8)   # 深灰底
    img[100:140, 150:450] = 250                      # 高光条
    assert detect_substrate(img) == "dpm"


def test_paper_substrate_detected_as_print():
    """接近纯白、分布窄的是纸箱/纸盒，走印刷口径。"""
    img = np.full((400, 600), 235, dtype=np.uint8)
    img[180:220, 100:500] = 20                       # 黑字
    assert detect_substrate(img) == "print"


def test_dpm_substrate_changes_iso_reference():
    """金属件上 PCS 这条的 iso_ref 必须切成 DPM 口径。"""
    img = np.full((400, 600), 55, dtype=np.uint8)
    img[100:110, 100:110] = 250
    rep = evaluate(gray=img, lines=[], substrate="dpm",
                   enable=["contrast_pcs"], auto_roi=False)
    m = rep.metrics[0]
    # 即使没定位到字符区域（value=None），口径标注也该是对的
    assert "29158" in m.iso_ref or "DPM" in m.iso_ref, m.iso_ref


def test_print_substrate_keeps_30116_reference():
    img = np.full((400, 600), 240, dtype=np.uint8)
    img[180:220, 100:500] = 15
    rep = evaluate(gray=img, lines=[], substrate="print",
                   enable=["contrast_pcs"], auto_roi=False)
    assert "30116" in rep.metrics[0].iso_ref


# ── 场景判定接入汇总 ──────────────────────────────────────
def test_report_carries_scenario_and_meets():
    img = np.full((400, 600), 240, dtype=np.uint8)
    img[180:220, 100:500] = 15
    lines = [{"conf": 0.97, "box": [[100, 180], [500, 180], [500, 220], [100, 220]]}]
    rep = evaluate(gray=img, lines=lines, scenario="pharma",
                   ref_box={"x": 300, "y": 200, "tol_px": 20})
    d = rep.to_dict()
    assert d["scenario"] == "pharma"
    assert d["threshold_grade"] == 2.5, "药品追溯码门槛是 C 级 2.5"
    assert "overall_letter" in d
    assert "substrate" in d


def test_failed_threshold_forces_fail():
    """总分好看但没过场景门槛，也必须判 fail。"""
    rep = QualityReport()
    rep.scenario = "export"          # 出口要 A
    rep.add(Metric("a", "一般", 0.5, warn=0.4, fail=0.2, grade=3.0, basis="derived"))
    rep.finish()
    assert rep.threshold_grade == 4.0
    assert rep.meets is False, "B 级不够出口门槛"
    assert rep.verdict == "fail", "没过门槛就得 fail"


def test_metric_carries_iso_ref_and_claimable():
    """每条指标都该说清对到哪个标准、能声称到什么程度。"""
    img = np.full((400, 600), 240, dtype=np.uint8)
    img[180:220, 100:500] = 15
    rep = evaluate(gray=img, lines=[], enable=["contrast_pcs"], auto_roi=False)
    m = rep.metrics[0]
    assert m.iso_ref, "PCS 必须标出标准依据"
    assert m.claimable, "必须说清能声称什么、不能声称什么"


def test_barcode_metric_states_grading_not_verification():
    """条码可以给 A–F，但必须说清是「内部分级」而非「ISO 验证」。

    ★ 2026-12-09 修订：这条原来断言「不许说是等级」，锁的是错误前提。
      康耐视官方区分 ISO Verification（要 NIST 校准、可作合规证据）
      与 Barcode Grading（同一套 ISO 算法、不要求校准、内部质控用）。
      条码确实能出 Grading，锁死"不是等级"会让我们放弃能做的生意。

      现在锁的是真正该锁的边界：
      - 必须出现「Grading」或「内部分级」
      - 必须否定「ISO 验证 / 合规证据」
      - 必须点明未实现的分项与验码器
    """
    from codeqc.capabilities.quality import barcode_grade
    m = barcode_grade(0.8)
    assert m.grade is not None, "条码应当能出 Grading 等级"
    c = m.claimable
    assert c, "条码指标必须有 claimable，说清能声称到什么程度"
    assert ("Grading" in c) or ("内部分级" in c), f"必须点明是 Grading：{c}"
    assert ("不能说" in c) or ("不是" in c), c
    assert "ISO 验证" in c or "合规" in c, f"必须否定 ISO 验证口径：{c}"
    assert "验码器" in c, f"必须点明合规等级要靠验码器：{c}"


def test_only_standard_backed_metric_keeps_grade():
    """除了条码和 PCS，其余指标不许给 A–F。

    原因：那些指标（连续性/置信度/高度一致性/位置偏移）业内没有对应分项，
    给 A–F 就等于自己发明一套标准 —— 而那正是我们指责别人的事。
    """
    img = np.full((400, 600), 240, dtype=np.uint8)
    img[180:220, 100:500] = 15
    lines = [{"conf": 0.97, "box": [[100, 180], [500, 180], [500, 220], [100, 220]]}]
    rep = evaluate(gray=img, lines=lines,
                   ref_box={"x": 300, "y": 200, "tol_px": 20})

    no_grade = {"stroke_continuity", "ocr_confidence", "char_height_cv",
                "position_offset", "edge_sharpness", "ink_density"}
    for m in rep.metrics:
        if m.key in no_grade:
            assert m.grade is None, f"{m.label} 不该给 A–F（无标准依据），实得 {m.grade}"


# ── 分档区间（不是代表值）────────────────────────────────
def test_grade_bands_match_iso_ranges():
    """A–F 是**区间**，不是几个孤立的分值。

    2026-12-09 订正：我原先写成「A=4.0 / B=3.5 / C=2.5 / D=1.5」，
    那是各档代表值。真实区间是：
        A 3.5–4.0 / B 2.5–3.4 / C 1.5–2.4 / D 0.5–1.4 / F <0.5
    差别很实用：总分 2.0 是 C（够药品追溯），不是 B。
    """
    from codeqc.capabilities.quality import GRADE_BANDS

    bands = dict((k, (lo, hi)) for k, lo, hi in GRADE_BANDS)
    assert bands["A"] == (3.5, 4.0)
    assert bands["B"] == (2.5, 3.5)
    assert bands["C"] == (1.5, 2.5)
    assert bands["D"] == (0.5, 1.5)
    assert bands["F"] == (0.0, 0.5)


@pytest.mark.parametrize("score,letter", [
    (4.0, "A"), (3.5, "A"),
    (3.4, "B"), (2.5, "B"),
    (2.4, "C"), (2.0, "C"),      # 2.0 是 C —— 这是最容易说错的一个
    (1.5, "C"),
    (1.4, "D"), (0.5, "D"),
    (0.4, "F"), (0.0, "F"),
])
def test_letter_cutoffs_by_range(score, letter):
    assert to_letter(score) == letter


def test_d_and_f_are_both_rejected():
    """D 和 F 都算不合格，只有 A/B/C 是合格档。

    业内那句「1.5 级以上算过」就是从这来的 —— 1.5 是 C 的下界。
    """
    assert meets_threshold(1.5, "retail") is True, "C 级下界应当合格"
    assert meets_threshold(1.4, "retail") is False, "掉到 D 就不合格了"
    assert meets_threshold(0.0, "retail") is False
