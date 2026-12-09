"""质量量化：真实数据暴露过的 bug 的回归测试。

这些 case 全部来自 2026-12-09 拿三张真实样品跑出来的问题。
凡是这里锁住的，都是**当时出了一次数、后来证明是错数**的。
改成"函数不报错"的测试毫无意义，必须是"数值方向对不对"。
"""

import numpy as np
import pytest

from codeqc.capabilities.quality import (
    Metric, QualityReport, char_height_cv, evaluate, position_offset,
)


# ── bug 1：位置偏移越大反而判 ok ────────────────────────────
def test_position_offset_far_away_must_fail():
    """偏移 1771px、容差 20px，必须判 fail，不能因为「值高于阈值」就放过。

    2026-12-09 实测：A 纸箱图 dx=+669 dy=+1640，算出 1771px，
    原实现判 ok —— 因为 state 只实现了「低于阈值告警」。
    """
    lines = [{"box": [[1000, 2000], [1100, 2000], [1100, 2100], [1000, 2100]]}]
    m = position_offset(lines, ref_box={"x": 400, "y": 400, "tol_px": 20})
    assert m.value > 1000
    assert m.state == "fail", f"偏移 {m.value}px 远超容差，必须 fail"


def test_position_offset_within_tolerance_is_ok():
    lines = [{"box": [[100, 100], [200, 100], [200, 150], [100, 150]]}]
    m = position_offset(lines, ref_box={"x": 150, "y": 125, "tol_px": 20})
    assert m.value is not None and m.value < 1
    assert m.state == "ok"


def test_position_offset_just_over_tolerance_warns():
    # 中心在 (150,125)，参考在 (150+30, 125) → 偏移 30px，容差 20 → warn
    lines = [{"box": [[100, 100], [200, 100], [200, 150], [100, 150]]}]
    m = position_offset(lines, ref_box={"x": 180, "y": 125, "tol_px": 20})
    assert m.state == "warn"


# ── bug 2：多行字混在一起算高度一致性 ──────────────────────
def test_char_height_cv_groups_by_row():
    """一个件上三行字、每行字号不同，但每行内部很整齐 → 应判「一致」。

    2026-12-09 实测：A 图 155 个框混算 CV=1.047，判 fail。
    那反映的是「有多行字」，不是「行内不齐」，方向完全错。
    """
    lines = []
    for row_y, h in ((100, 30), (200, 50), (320, 20)):
        for i in range(5):
            x = 40 + i * 60
            lines.append({"box": [[x, row_y], [x + 40, row_y],
                                  [x + 40, row_y + h], [x, row_y + h]]})
    m = char_height_cv(lines)
    assert m.value is not None
    assert m.value > 0.9, f"每行内部整齐，应判一致，实得 {m.value}（{m.note}）"


def test_char_height_cv_catches_one_uneven_row():
    """四行整齐、一行乱 → 取最差行，应判不齐。"""
    lines = []
    for row_y in (100, 200, 300):
        for i in range(5):
            x = 40 + i * 60
            lines.append({"box": [[x, row_y], [x + 40, row_y],
                                  [x + 40, row_y + 40], [x, row_y + 40]]})
    # 一行里高度乱跳
    for i, h in enumerate((20, 70, 25, 80, 30)):
        x = 40 + i * 60
        lines.append({"box": [[x, 420], [x + 40, 420],
                              [x + 40, 420 + h], [x, 420 + h]]})
    m = char_height_cv(lines)
    assert m.value is not None
    assert m.value < 0.85, f"有一行乱，应被抓住，实得 {m.value}（{m.note}）"


def test_char_height_cv_single_box_is_na():
    m = char_height_cv([{"box": [[0, 0], [10, 0], [10, 10], [0, 10]]}])
    assert m.value is None


# ── bug 3：缺指标（na）拖累整体判定 ────────────────────────
def test_missing_metric_does_not_fail_overall():
    """条码没检出（na）不该让整件判 fail。缺指标 ≠ 不合格。"""
    rep = QualityReport()
    rep.add(Metric("a", "好指标", 0.95, warn=0.8, fail=0.6,
                   grade=4.0, basis="derived"))
    rep.add(Metric("b", "缺输入", None, note="没数据"))
    rep.finish()
    assert rep.verdict == "ok", f"缺指标不应判 fail，实得 {rep.verdict}"
    assert rep.missing


def test_all_missing_is_na():
    rep = QualityReport()
    rep.add(Metric("a", "缺", None))
    rep.finish()
    assert rep.verdict == "na"


def test_any_failed_metric_forces_fail():
    """只要有一个维度塌了，整件就该 fail。"""
    rep = QualityReport()
    rep.add(Metric("a", "很好", 0.99, warn=0.8, fail=0.6, grade=4.0, basis="derived"))
    rep.add(Metric("b", "很烂", 0.10, warn=0.8, fail=0.6, grade=4.0, basis="derived"))
    rep.finish()
    assert rep.verdict == "fail"


# ── bug 4：没有字符区域就对整图硬算，全绿 ──────────────────
def test_no_text_region_refuses_pixel_metrics():
    """没有可信字符区域时，图像类指标必须是 None，不许对整图算出一个漂亮分数。

    2026-12-09 实测：对 1209×1612 原图硬算 PCS，三张样品（含已知看不清的
    金属刻印）全部 A 级满分。图里 90% 是背景，测的根本不是字。

    ★ 唯一例外是 illumination_level（照明水平）—— 2026-12-09 补。
      它测的是**背景亮度**，跟"找没找到字"无关：
        1. 概念上不需要字符区域
        2. 如果也被 ROI 门槛挡住，光源老化就完全测不出来（实测过）
      但必须确认它只影响自己，不能把其它四个指标带出水。
    """
    rng = np.random.default_rng(7)
    # 纯噪声图：没有任何像字的结构
    img = rng.integers(0, 255, (300, 400), dtype=np.uint8)
    rep = evaluate(gray=img, lines=[])
    for m in rep.metrics:
        if m.key in ("contrast_pcs", "edge_sharpness", "stroke_continuity", "ink_density"):
            assert m.value is None, f"{m.label} 不该在无字符区域时给值（{m.value}）"

    # 照明水平是例外，且必须确实给了值 —— 否则光源老化无人可测
    ill = [m for m in rep.metrics if m.key == "illumination_level"]
    if ill:
        assert ill[0].value is not None, "照明水平不该被字符定位挡住"

    # ★ 关键：不能因为照明水平有值就让整份报告变成非 na
    assert rep.verdict == "na", (
        "照明水平有值不代表这件产品可判定 —— "
        "其它指标全缺时整体仍是 na"
    )


def test_ocr_boxes_used_when_available():
    """有 OCR 框时用框，不要再去猜区域。"""
    img = np.full((400, 600), 230, dtype=np.uint8)
    img[150:200, 100:500] = 20          # 一块黑字区
    lines = [{"conf": 0.95, "box": [[100, 150], [500, 150], [500, 200], [100, 200]]}]
    rep = evaluate(gray=img, lines=lines, enable=["contrast_pcs"])
    m = rep.metrics[0]
    assert m.value is not None
    assert m.value > 0.8, f"对纯黑白块应得到高对比度，实得 {m.value}"


def test_pcs_saturates_on_uniform_background():
    """整图几乎全白、只有一个小黑块 —— 对整图算会得满分，这是不许发生的。"""
    img = np.full((600, 800), 240, dtype=np.uint8)
    img[300:320, 400:420] = 10          # 极小一块
    # 不传 lines、自动定位又找不到可信行 → 必须拒绝给值
    rep = evaluate(gray=img, lines=[])
    for m in rep.metrics:
        if m.key == "contrast_pcs":
            assert m.value is None, "极小字符不该让 PCS 得出满分"


# ── bug 6：设备状态项污染质量判定 ────────────────────────
def test_equipment_metric_does_not_decide_verdict():
    """照明水平有值不能让整份报告判 ok。

    ★ 2026-12-09 抓到的 bug：加了 illumination_level 之后，
      一张找不到字的噪声图从 na 变成了 **ok** ——
      因为 state 在没有阈值时默认返回 "ok"，而它参与了 verdict 退化判定。

      推论荒谬：光照正常 ≠ 产品合格。设备状态项必须排除在判定之外。
    """
    rep = QualityReport()
    # 只有一条设备状态项
    rep.add(Metric("illumination_level", "照明水平", 200.0, "gray",
                   basis="heuristic", equipment_only=True))
    rep.finish()
    assert rep.verdict == "na", "设备项不该让产品被判 ok"


def test_equipment_metric_does_not_downgrade_good_product():
    """反过来也要对：设备项异常不能把一个好产品判成 fail。"""
    rep = QualityReport()
    rep.add(Metric("contrast_pcs", "对比度", 0.95, warn=0.45, fail=0.25, grade=4.0))
    rep.add(Metric("illumination_level", "照明水平", 20.0, "gray",
                   basis="heuristic", equipment_only=True, warn=100, fail=80))
    rep.finish()
    assert rep.verdict == "ok", "照明低是设备问题，不该把合格品判成不良"
    assert rep.overall == 4.0


def test_equipment_metric_marked_in_dict():
    """设备状态项要能被下游识别（前端/导出要分开显示）。"""
    rep = QualityReport()
    rep.add(Metric("illumination_level", "照明水平", 200.0, basis="heuristic",
                   equipment_only=True))
    d = rep.to_dict()
    m = [x for x in d["metrics"] if x["key"] == "illumination_level"][0]
    assert m.get("equipment_only") is True
