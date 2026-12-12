"""趋势预测：指标还在容差内，但正在往下走 —— 提前说"还能撑多久"。

## 为什么要有

漂移告警只在**已经超限**时才响。但现场更值钱的信息是：
「现在还没超标，照这个速度，明天早上就会超」。

典型场景：LED 光源老化。它是**缓慢单调下降**的，
从 210 掉到 178 大概两周。一直不报，直到某天突然报——那时只剩几天寿命。

## ★ 三条自我约束（这块最容易做成"看起来很专业的胡说"）

1. **样本不够就不算**。少于 8 个时间点算出来的斜率毫无意义。
2. **不单调就不算**。上下抖动的序列做线性拟合，斜率接近 0 但会给出
   一个"还有 47 天"的荒谬结论 —— 那种数字比不报更糟，
   因为它让人产生"已经知道未来了"的错觉。
3. **必须给区间，不给单点**。永远只说"大约 N~M 天"。
   单点数字（"还有 13 天"）会被当成承诺，而线性外推本来就不该被当承诺。

## 判据

对每个指标，取最近若干个小时点，做最小二乘拟合，
算出「按当前斜率，再走多久会跌出容差」。
只在满足这三件事时才给预测：
  - 参数够（≥ MIN_POINTS）
  - 趋势明确（R² ≥ MIN_R2，说明确实是单调的）
  - 方向是朝容差外走的（不是朝好的方向）
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from .baseline import DRIFT_TOLERANCE, Baseline

# 至少要这些时间点才拟合
MIN_POINTS = 8
# 拟合优度门槛。低于这个说明数据上下抖，斜率不可信
MIN_R2 = 0.55
# 容差外多少算"已经超了"（不给预测，交给漂移告警）
# 容差内的多少比例算"正在逼近"
APPROACHING = 0.6


@dataclass
class Forecast:
    """一个指标的预测结果。"""

    key: str
    current: float
    baseline: float
    allowed: float
    # 相对基线的当前漂移（带符号）
    drift: float
    # 每个时间点的相对漂移（给拟合用）
    slope_per_hour: float
    r2: float
    # 到达容差边界还要多少小时；None 表示算不出来/不是朝外的
    hours_to_limit: float | None
    # 区间（宽估）。永远给区间不给单点
    hours_low: float | None
    hours_high: float | None
    confidence: str = "low"      # low / medium / high
    reason: str = ""             # 为什么没有预测

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "current": round(self.current, 4),
            "baseline": round(self.baseline, 4),
            "drift": round(self.drift, 4),
            "allowed": self.allowed,
            "slope_per_hour": round(self.slope_per_hour, 6),
            "r2": round(self.r2, 3),
            "hours_to_limit": (None if self.hours_to_limit is None
                               else round(self.hours_to_limit, 1)),
            "hours_low": (None if self.hours_low is None
                          else round(self.hours_low, 1)),
            "hours_high": (None if self.hours_high is None
                           else round(self.hours_high, 1)),
            "days_low": (None if self.hours_low is None
                         else round(self.hours_low / 24, 1)),
            "days_high": (None if self.hours_high is None
                          else round(self.hours_high / 24, 1)),
            "confidence": self.confidence,
            "reason": self.reason,
        }


def _linfit(xs: list[float], ys: list[float]) -> tuple[float, float, float]:
    """最小二乘。返回 (斜率, 截距, R²)。"""
    n = len(xs)
    if n < 2:
        return 0.0, (ys[0] if ys else 0.0), 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx < 1e-12:
        return 0.0, my, 0.0
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    slope = sxy / sxx
    intercept = my - slope * mx
    ss_tot = sum((y - my) ** 2 for y in ys)
    if ss_tot < 1e-12:
        # 完全平的一条线：R² 给 1（确实是确定不变），但斜率是 0
        return 0.0, my, 1.0
    ss_res = sum((y - (slope * x + intercept)) ** 2 for x, y in zip(xs, ys))
    r2 = max(0.0, 1.0 - ss_res / ss_tot)
    return slope, intercept, r2


def forecast_series(key: str, series: list[dict],
                    baseline: Baseline) -> Forecast | None:
    """对单个指标做趋势预判。

    series 是 metric_trend 的 series：[{hour, n, metrics:{key: value}}]
    """
    base = baseline.items.get(key)
    if base is None or abs(base.p50) < 1e-9:
        return None

    pts = []
    for i, p in enumerate(series):
        v = (p.get("metrics") or {}).get(key)
        if isinstance(v, (int, float)):
            pts.append((float(i), float(v)))     # 用序号当 x，避开时区/间隔问题

    if len(pts) < MIN_POINTS:
        return Forecast(
            key=key, current=pts[-1][1] if pts else 0.0,
            baseline=base.p50, allowed=DRIFT_TOLERANCE.get(key, 0.20),
            drift=0.0, slope_per_hour=0.0, r2=0.0,
            hours_to_limit=None, hours_low=None, hours_high=None,
            reason=f"只有 {len(pts)} 个时间点，少于 {MIN_POINTS} 个不做预测")

    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    # 转成"相对基线的漂移"，这样不同量纲的指标能用同一个容差比较
    drifts = [(y - base.p50) / abs(base.p50) for y in ys]

    slope, intercept, r2 = _linfit(xs, drifts)
    cur = drifts[-1]
    allowed = DRIFT_TOLERANCE.get(key, 0.20)
    # series 的相邻点是"每小时"采集的（metric_trend 按小时），
    # 所以 x 的单位就是小时
    slope_per_hour = slope

    # ★ 趋势不明显（R² 低）就不给预测 —— 这是本模块最重要的一条
    if r2 < MIN_R2:
        return Forecast(
            key=key, current=ys[-1], baseline=base.p50, allowed=allowed,
            drift=cur, slope_per_hour=slope_per_hour, r2=r2,
            hours_to_limit=None, hours_low=None, hours_high=None,
            reason=f"数据波动大（R²={r2:.2f} < {MIN_R2}），算不出可信的走势")

    # 已经超了：不给预测，让漂移告警去处理
    if abs(cur) >= allowed:
        return Forecast(
            key=key, current=ys[-1], baseline=base.p50, allowed=allowed,
            drift=cur, slope_per_hour=slope_per_hour, r2=r2,
            hours_to_limit=None, hours_low=None, hours_high=None,
            reason="已经超容差，不需要预测（看漂移告警）")

    # 判断方向：朝容差外面走才有意义
    limit = allowed if cur >= 0 else -allowed
    if cur >= 0:
        # 正方向：只有继续上升才会越界
        if slope_per_hour <= 1e-9:
            return Forecast(
                key=key, current=ys[-1], baseline=base.p50, allowed=allowed,
                drift=cur, slope_per_hour=slope_per_hour, r2=r2,
                hours_to_limit=None, hours_low=None, hours_high=None,
                reason="趋势平稳或朝好的方向，不会越界")
    else:
        if slope_per_hour >= -1e-9:
            return Forecast(
                key=key, current=ys[-1], baseline=base.p50, allowed=allowed,
                drift=cur, slope_per_hour=slope_per_hour, r2=r2,
                hours_to_limit=None, hours_low=None, hours_high=None,
                reason="趋势平稳或朝好的方向，不会越界")

    gap = limit - cur
    if abs(slope_per_hour) < 1e-9:
        hours = None
    else:
        hours = gap / slope_per_hour
    if hours is None or hours <= 0:
        return Forecast(
            key=key, current=ys[-1], baseline=base.p50, allowed=allowed,
            drift=cur, slope_per_hour=slope_per_hour, r2=r2,
            hours_to_limit=None, hours_low=None, hours_high=None,
            reason="按当前走势不会越界")

    # ★ 区间怎么给：斜率的不确定度 + 一个固定的"外推折扣"。
    #
    #   第一版只用拟合残差算 σ，结果完美线性数据的残差是 0 →
    #   区间宽度 0 → 显示"11.0~11.0 小时"，等于给了一个假精确的承诺。
    #   线性外推永远不该被当承诺：真实设备会拐弯、会修、会换料。
    #
    #   所以区间 = 斜率不确定度带来的宽度 ∪ 至少 ±35% 的经验折扣，
    #   取更宽的那个。宁可说"7~15 小时"，也不说"11 小时"。
    resid = [d - (slope * x + intercept) for x, d in zip(xs, drifts)]
    sigma = math.sqrt(sum(r * r for r in resid) / max(1, len(resid) - 2))
    sxx = sum((x - sum(xs) / len(xs)) ** 2 for x in xs)
    slope_se = sigma / math.sqrt(sxx) if sxx > 1e-12 else 0.0

    # 斜率越小，到达时间越长
    slow = abs(slope_per_hour) - 1.5 * slope_se
    fast = abs(slope_per_hour) + 1.5 * slope_se
    hi_stat = abs(gap) / slow if slow > 1e-9 else hours * 4
    lo_stat = abs(gap) / fast if fast > 1e-9 else hours

    # 经验折扣：外推越远越不可信，至少给 ±35%
    lo_exp = hours * 0.65
    hi_exp = hours * 1.35

    hours_low = min(lo_stat, lo_exp)
    hours_high = max(hi_stat, hi_exp)

    conf = "high" if r2 > 0.85 else ("medium" if r2 > 0.7 else "low")

    return Forecast(
        key=key, current=ys[-1], baseline=base.p50, allowed=allowed,
        drift=cur, slope_per_hour=slope_per_hour, r2=r2,
        hours_to_limit=hours, hours_low=hours_low, hours_high=hours_high,
        confidence=conf)


def forecast_all(series: list[dict], baseline: Baseline,
                 keys: list[str] | None = None,
                 current: dict | None = None,
                 skip: set[str] | None = None) -> list[dict]:
    """对一批指标做预判，只返回"会越界"的那些。

    ★ 只返回会越界的：把"不会越界"的也列出来会让界面全是噪音，
      人就不会看了 —— 这和告警刷屏是同一个问题。

    ★★ 两个必须的修正（都实测踩到）：

    1. `current`：预测要用**当前真实值**校准，不能直接用 series 最后一点。
       series 是按小时聚合的，最后一个小时可能混着建基线时的良品，
       把 168.5 平均成 200 → drift 从 -19.7% 变成 -5%
       → 已经超容差却还被判成"还没超，38 小时后才超"。
       同一条指标同时出现在告警和"未来会告警"里，看的人只会困惑。

    2. `skip`：已经超容差的指标**不该出预测** —— 它已经在告警里了。
       预测的语义是"还没发生、但快发生了"，已发生的事情不叫预测。
    """
    if not series or not baseline.items:
        return []
    if keys is None:
        keys = [k for k in series[-1].get("metrics", {}) if k in baseline.items]
    skip = skip or set()
    out = []
    for k in keys:
        if k in skip:
            continue
        f = forecast_series(k, series, baseline)
        if f is None:
            continue
        if f.hours_to_limit is None:
            continue

        # 用当前真实值复核：已经超了就不给预测
        if current:
            cv = current.get(k)
            base = baseline.items.get(k)
            if isinstance(cv, (int, float)) and base and abs(base.p50) > 1e-9:
                real_drift = (cv - base.p50) / abs(base.p50)
                if abs(real_drift) >= f.allowed:
                    continue          # 已在告警范围，交给告警
                # 用真实值重算剩余时间，别用被污染的序列末点
                if abs(f.slope_per_hour) > 1e-9:
                    limit = f.allowed if real_drift >= 0 else -f.allowed
                    gap = limit - real_drift
                    if gap * f.slope_per_hour <= 0:
                        continue
                    h = gap / f.slope_per_hour
                    if h <= 0:
                        continue
                    ratio = h / f.hours_to_limit if f.hours_to_limit else 1.0
                    f.hours_to_limit = h
                    if f.hours_low is not None:
                        f.hours_low *= ratio
                    if f.hours_high is not None:
                        f.hours_high *= ratio
                    f.drift = real_drift
        out.append(f.to_dict())
    # 最紧急的排前面
    out.sort(key=lambda x: x["hours_to_limit"])
    return out
