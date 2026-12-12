"""趋势预测：能提前说"还有多久会超"，但不能胡说。

## 为什么这组测试必须守得很严

预测是这套系统里**最容易被当成承诺**的部分。
一旦给出"还有 13 天"，人会据此安排维护计划。
所以这里宁可"不给预测"，也不能给一个错的。

三条底线都靠测试钉：
1. 样本不够 → 不预测
2. 数据抖动 → 不预测（R² 门槛）
3. 必须给区间，不给单点
"""

import pytest

from codeqc.capabilities.baseline import Baseline, MetricBaseline
from codeqc.capabilities.forecast import (
    MIN_POINTS, MIN_R2, forecast_all, forecast_series, _linfit)


@pytest.fixture
def base():
    b = Baseline()
    b.items["illumination_level"] = MetricBaseline(
        key="illumination_level", p10=200.0, p50=210.0, p90=215.0, n=100)
    b.items["contrast_pcs"] = MetricBaseline(
        key="contrast_pcs", p10=0.80, p50=0.86, p90=0.90, n=100)
    return b


def _series(key, vals):
    return [{"hour": f"h{i}", "n": 50, "metrics": {key: v}}
            for i, v in enumerate(vals)]


# ── 线性下降要算得准 ────────────────────────────────────
def test_linear_decline_gives_forecast(base):
    """每小时降 0.5%：从 210 起，容差 15%，应该在 11 小时左右到界。"""
    vals = [210 * (1 - 0.005 * i) for i in range(20)]
    f = forecast_series("illumination_level", _series("illumination_level", vals), base)
    assert f.hours_to_limit is not None
    # 手算：(0.15 - 0.095) / 0.005 = 11 小时
    assert f.hours_to_limit == pytest.approx(11.0, abs=1.0)


def test_forecast_always_has_range(base):
    """★ 必须给区间。

    完美线性数据的拟合残差是 0，第一版就给出"11.0~11.0" ——
    那是个假精确的承诺，而线性外推永远不该被当承诺。
    现在至少有 ±35% 的经验折扣。
    """
    vals = [210 * (1 - 0.005 * i) for i in range(20)]
    f = forecast_series("illumination_level", _series("illumination_level", vals), base)
    assert f.hours_low is not None and f.hours_high is not None
    assert f.hours_high > f.hours_low, (
        f"区间宽度为 0：{f.hours_low}~{f.hours_high} —— 假精确")
    # 至少 ±30%
    assert (f.hours_high - f.hours_low) / f.hours_to_limit > 0.3


def test_range_widens_with_noise(base):
    """噪声越大，区间越宽 —— 不确定度要反映到结论上。"""
    import random
    clean = [210 * (1 - 0.004 * i) for i in range(20)]
    random.seed(5)
    noisy = [210 * (1 - 0.004 * i) + random.uniform(-2, 2) for i in range(20)]

    f1 = forecast_series("illumination_level", _series("illumination_level", clean), base)
    f2 = forecast_series("illumination_level", _series("illumination_level", noisy), base)
    assert f2.hours_high is not None
    # 带噪声的区间应该不窄于干净的
    assert (f2.hours_high - f2.hours_low) >= (f1.hours_high - f1.hours_low) * 0.9


# ── 不该预测的情况 ──────────────────────────────────────
def test_too_few_points_no_forecast(base):
    """样本不足就不预测 —— 4 个点算斜率毫无意义。"""
    vals = [210 * (1 - 0.005 * i) for i in range(4)]
    f = forecast_series("illumination_level", _series("illumination_level", vals), base)
    assert f.hours_to_limit is None
    assert str(MIN_POINTS) in f.reason


def test_noisy_series_no_forecast(base):
    """★ 上下抖动时不给预测。

    抖动序列做线性拟合，斜率接近 0 但会算出一个荒谬的"还有 47 天"。
    那种数字比不报更糟 —— 它让人产生"已经知道未来"的错觉。
    """
    import random
    random.seed(1)
    vals = [210 + random.uniform(-8, 8) for _ in range(20)]
    f = forecast_series("illumination_level", _series("illumination_level", vals), base)
    assert f.hours_to_limit is None, f"抖动数据却给了预测：{f.hours_to_limit}"
    assert "R²" in f.reason or "波动" in f.reason


def test_flat_series_no_forecast(base):
    """平稳不动的序列不该说"会越界"。"""
    vals = [207.0] * 20          # 略低于基线但不变
    f = forecast_series("illumination_level", _series("illumination_level", vals), base)
    assert f.hours_to_limit is None


def test_improving_series_no_forecast(base):
    """正在变好的序列不该预测"会越界"。

    ★ 起点要留足余量：195 * 1.005^19 ≈ 214 会越过基线 210，
      那时 drift 变正数，方向判断就成了"朝正方向越界"，
      测的就不是"改善"这件事了。
    """
    vals = [185 * (1 + 0.002 * i) for i in range(20)]    # 185 → 192，一直在基线下方但往上走
    f = forecast_series("illumination_level", _series("illumination_level", vals), base)
    assert f.hours_to_limit is None


def test_already_over_no_forecast(base):
    """已经超容差的不给预测 —— 那属于告警，不叫"未来"。"""
    vals = [210 * (1 - 0.01 * i) for i in range(20)]     # 已跌 20%
    f = forecast_series("illumination_level", _series("illumination_level", vals), base)
    assert f.hours_to_limit is None
    assert "容差" in f.reason


# ── forecast_all 的过滤与校准 ───────────────────────────
def test_forecast_all_skips_marked(base):
    """已在告警里的指标不该再出现在预测里。

    ★ 实测踩到过同一条指标同时出现在两处：
      「照明变暗 -19.7%」在告警里，又出现「38 小时后会超」。
      看的人只会困惑：到底超了没有？
    """
    vals = [210 * (1 - 0.003 * i) for i in range(20)]
    s = _series("illumination_level", vals)
    assert forecast_all(s, base), "先要有预测"
    assert forecast_all(s, base, skip={"illumination_level"}) == [], \
        "skip 没生效"


def test_forecast_all_uses_current_value(base):
    """★ 要用当前真实值校准，不能用序列末点。

    series 按小时聚合，最后一点可能混着历史良品，
    把 -19.7% 平均成 -5% —— 于是超了的还被说成"38 小时后才超"。
    """
    # 序列显示 -5%（被稀释），但真实当前值是 -20%（已超）
    vals = [210 * (1 - 0.0025 * i) for i in range(20)]
    s = _series("illumination_level", vals)
    out = forecast_all(s, base, current={"illumination_level": 168.0})
    assert out == [], f"真实值已超容差却给了预测：{out}"


def test_forecast_all_recalibrates_time(base):
    """用真实值校准后，剩余时间要重算（不是沿用被稀释的序列末点）。

    ★ 序列末点 210*(1-0.004*19)=194.04（-7.6%，被历史良品稀释过），
      真实当前值给 185（-11.9%，更差）→ 剩余时间必须更短。
      这就是"series 末点不可信"的实际后果。
    """
    vals = [210 * (1 - 0.004 * i) for i in range(20)]
    s = _series("illumination_level", vals)
    f_seq = forecast_series("illumination_level", s, base)
    out = forecast_all(s, base, current={"illumination_level": 185.0})   # -11.9%，更差
    assert out, "应给预测"
    assert out[0]["hours_to_limit"] < f_seq.hours_to_limit, (
        f"真实值更差却没缩短时间：{out[0]['hours_to_limit']} vs {f_seq.hours_to_limit}")
    assert out[0]["drift"] == pytest.approx(-0.119, abs=0.002), \
        "drift 没用真实值"


def test_forecast_all_sorts_by_urgency(base):
    """最紧急的排前面。"""
    s = []
    for i in range(20):
        s.append({"hour": f"h{i}", "n": 50, "metrics": {
            "illumination_level": 210 * (1 - 0.006 * i),    # 快
            "contrast_pcs": 0.86 * (1 - 0.002 * i),          # 慢
        }})
    out = forecast_all(s, base)
    assert len(out) == 2
    assert out[0]["hours_to_limit"] <= out[1]["hours_to_limit"]


def test_forecast_all_empty_inputs(base):
    """空输入要安全返回空。"""
    assert forecast_all([], base) == []
    assert forecast_all(_series("illumination_level", [210] * 20), Baseline()) == []


# ── 拟合函数本身 ────────────────────────────────────────
def test_linfit_perfect_line():
    slope, intercept, r2 = _linfit([0, 1, 2, 3], [10, 12, 14, 16])
    assert slope == pytest.approx(2.0)
    assert intercept == pytest.approx(10.0)
    assert r2 == pytest.approx(1.0)


def test_linfit_flat():
    slope, _, r2 = _linfit([0, 1, 2, 3], [5, 5, 5, 5])
    assert slope == pytest.approx(0.0)
    assert r2 == pytest.approx(1.0)


def test_linfit_degenerate():
    """单点或全同 x 要安全返回，不能除零。"""
    s, _, _ = _linfit([1], [5])
    assert s == 0.0
    s2, _, _ = _linfit([1, 1, 1], [1, 2, 3])
    assert s2 == 0.0


# ── 构造时路径必须就位 ──────────────────────────────────
def test_monitor_sets_baseline_path_on_init(tmp_path):
    """★ DriftMonitor(recipes_dir=...) 构造后 baseline_path 必须已设置。

    之前在只有 set_recipe() 里设，于是"没跑过数据"的场景
    baseline_path 是空的 → 基线读不到 → 预测和漂移全不工作，
    而且不报错。实测踩到。
    """
    from codeqc.capabilities.drift import DriftMonitor
    m = DriftMonitor(recipes_dir=str(tmp_path))
    assert m.baseline_path, "构造后 baseline_path 是空的"
    assert str(tmp_path) in m.baseline_path


# ── 走势展示：动的才占版面 ──────────────────────────────
def test_changed_metric_ranks_first(base):
    """变化最大的指标要排在最前。

    ★ 前端走势区按"变化幅度"排序，不是按后端返回顺序。
      实测踩到：照明水平是唯一在动的（-8.8%），
      却因为排在第 7 位被 slice(0,6) 切掉，
      剩下 6 条全是水平直线 —— 恰好把最该看的信息藏了。

      这里从预测的角度确认"能算出照明在动"，
      前端的选择逻辑见 app.js 的 withPts.sort。
    """
    s = []
    for i in range(20):
        s.append({"hour": f"h{i}", "n": 50, "metrics": {
            "contrast_pcs": 0.86,                                # 完全不动
            "illumination_level": 210 * (1 - 0.00125 * i),       # 在动
        }})
    out = forecast_all(s, base)
    keys = [x["key"] for x in out]
    assert "illumination_level" in keys, "照明在下降却没算出预测"
    assert "contrast_pcs" not in keys, "没变化的指标不该进预测"
