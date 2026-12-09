"""质量量化指标的测试。

原则：每条指标都要有一个「好件 vs 坏件」的对照，
不能只测「函数不报错」——那不叫测试指标，叫测试语法。
"""

import numpy as np
import pytest

from codeqc.capabilities.quality import (
    BASIS_STANDARD, char_height_cv, contrast_pcs, edge_sharpness, evaluate,
    grade_from_ratio, ink_density, ocr_confidence, position_offset,
    stroke_continuity, trend,
)


def _text_image(scale=1.0, blur=0.0, noise=0.0, contrast=1.0, seed=0):
    """造一张「白底黑字」的合成图。用矩形块模拟字符笔画。

    scale: 笔画粗细缩放（模拟载墨量）
    blur: 高斯模糊 sigma（模拟虚印）
    noise: 高斯噪声 sigma（模拟粗材质/低对比）
    contrast: 墨色深度（1.0=纯黑，越小越淡）
    """
    h, w = 200, 600
    img = np.full((h, w), 235, dtype=np.uint8)
    # 五个字符，每个宽 60，笔画宽 12*scale
    for i in range(5):
        x0 = 40 + i * 100
        bw = max(2, int(round(12 * scale)))
        img[60:140, x0:x0 + bw] = int(235 * (1 - contrast))   # 竖笔
        img[60:60 + bw, x0:x0 + 60] = int(235 * (1 - contrast))  # 横笔
    if blur > 0:
        k = max(3, int(blur * 6) | 1)
        kernel = np.zeros((k, k), dtype=np.float32)
        c = k // 2
        yy, xx = np.mgrid[0:k, 0:k]
        kernel[:] = np.exp(-(((xx - c) ** 2 + (yy - c) ** 2) / (2 * blur ** 2)))
        kernel /= kernel.sum()
        img = _conv(img, kernel)
    if noise > 0:
        rng = np.random.default_rng(seed)
        img = np.clip(img.astype(np.float32) + rng.normal(0, noise, img.shape), 0, 255).astype(np.uint8)
    return img


def _conv(img, kernel):
    try:
        import cv2
        return cv2.filter2D(img, -1, kernel)
    except Exception:
        return img


# ── 分级映射 ────────────────────────────────────────────────
def test_grade_mapping_edges():
    assert grade_from_ratio(0.0) == 0.0
    assert grade_from_ratio(0.1) == 0.0
    assert grade_from_ratio(0.3) == 1.0
    assert grade_from_ratio(0.5) == 2.0
    assert grade_from_ratio(0.7) == 3.0
    assert grade_from_ratio(0.9) == 4.0
    assert grade_from_ratio(None) is None


def test_grade_clamped():
    assert grade_from_ratio(-5.0) == 0.0
    assert grade_from_ratio(99.0) == 4.0


# ── 对比度 PCS ──────────────────────────────────────────────
def test_pcs_high_on_clean_print():
    m = contrast_pcs(_text_image())
    assert m.value is not None and m.value > 0.6
    assert m.state == "ok"
    assert m.basis == BASIS_STANDARD


def test_pcs_drops_with_low_contrast():
    good = contrast_pcs(_text_image(contrast=1.0)).value
    weak = contrast_pcs(_text_image(contrast=0.25)).value
    assert weak < good * 0.5, f"低对比应该明显掉：{weak} vs {good}"


def test_pcs_none_without_image():
    assert contrast_pcs(None).value is None
    assert contrast_pcs(None).state == "na"


# ── 边缘锐度 ────────────────────────────────────────────────
def test_sharpness_drops_when_blurred():
    sharp = edge_sharpness(_text_image()).value
    blurred = edge_sharpness(_text_image(blur=3.0)).value
    assert sharp is not None and blurred is not None
    assert blurred < sharp, f"模糊图锐度应更低：{blurred} vs {sharp}"


# ── 笔画连续性 ──────────────────────────────────────────────
def test_continuity_high_on_solid_strokes():
    m = stroke_continuity(_text_image())
    assert m.value is not None and m.value > 0.8, m.note


def test_continuity_drops_with_noise():
    """高噪声会把笔画切碎，连续性应当下降。"""
    clean = stroke_continuity(_text_image()).value
    noisy = stroke_continuity(_text_image(noise=40)).value
    assert noisy < clean, f"噪声应降低连续性：{noisy} vs {clean}"


# ── 载墨量 ──────────────────────────────────────────────────
def test_ink_density_drops_with_thin_strokes():
    full = ink_density(_text_image(scale=1.0)).value
    thin = ink_density(_text_image(scale=0.15, contrast=0.4)).value
    assert thin < full


# ── OCR 置信度：取最低不是平均 ──────────────────────────────
def test_confidence_takes_min_not_mean():
    lines = [{"conf": 0.99}] * 9 + [{"conf": 0.30}]
    m = ocr_confidence(lines)
    assert m.value == pytest.approx(0.30), "必须取最低值，否则一个坏字段会被平均值藏起来"
    assert m.state == "fail"


def test_confidence_none_when_empty():
    assert ocr_confidence([]).value is None


# ── 字符高度一致性 ──────────────────────────────────────────
def test_char_height_cv_penalises_uneven():
    def box(h):
        return [[0, 0], [20, 0], [20, h], [0, h]]

    even = char_height_cv([{"box": box(50)} for _ in range(5)])
    uneven = char_height_cv([{"box": box(h)} for h in (50, 50, 50, 50, 90)])
    assert even.value > uneven.value


# ── 位置偏移：没有参考就明确说没有 ──────────────────────────
def test_position_offset_requires_reference():
    lines = [{"box": [[100, 100], [200, 100], [200, 150], [100, 150]]}]
    m = position_offset(lines, ref_box=None)
    assert m.value is None, "没有参考位置就不许编一个 0 出来"
    assert "标定" in m.note


def test_position_offset_computes_distance():
    lines = [{"box": [[110, 100], [210, 100], [210, 150], [110, 150]]}]
    m = position_offset(lines, ref_box={"x": 150, "y": 125, "tol_px": 10})
    assert m.value == pytest.approx(10.0, abs=0.5)


# ── 汇总 ────────────────────────────────────────────────────
def test_evaluate_reports_missing_not_silent():
    rep = evaluate(gray=_text_image(), lines=[], ref_box=None)
    assert rep.missing, "算不出来的指标必须进 missing，不能静默跳过"
    d = rep.to_dict()
    assert "metrics" in d and "missing" in d
    assert any("标定" in x for x in rep.missing)


def test_evaluate_full_has_overall_grade():
    img = _text_image()
    lines = [{"conf": 0.97, "box": [[40, 60], [100, 60], [100, 140], [40, 140]]},
             {"conf": 0.95, "box": [[140, 60], [200, 60], [200, 140], [140, 140]]}]
    rep = evaluate(gray=img, lines=lines,
                   ref_box={"x": 120, "y": 100, "tol_px": 10},
                   barcode={"grade": 0.9})
    assert rep.overall is not None
    assert rep.verdict in ("ok", "warn", "fail")
    # 好件不该被判 fail
    assert rep.verdict == "ok", [m.to_dict() for m in rep.metrics]


def test_evaluate_enable_filter():
    rep = evaluate(gray=_text_image(), lines=[], enable=["contrast_pcs"])
    assert len(rep.metrics) == 1
    assert rep.metrics[0].key == "contrast_pcs"


# ── 趋势 ────────────────────────────────────────────────────
def test_trend_detects_degradation():
    r = trend([0.9 - i * 0.01 for i in range(20)])
    assert r["slope"] < 0
    assert r["verdict"] in ("warn", "fail")


def test_trend_flat_is_ok():
    r = trend([0.9] * 20)
    assert abs(r["slope"]) < 1e-6
    assert r["verdict"] == "ok"


def test_trend_too_short():
    assert trend([0.9, 0.9])["verdict"] == "na"
