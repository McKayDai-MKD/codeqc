"""基线（baseline）：告诉系统「良品长什么样」，才能知道现在漂了多少。

## 为什么必须单独一个模块

2026-12-09 讨论部署问题时发现的缺口：

    系统能算八维指标，也能看趋势，但**没有"跟什么比"的基准**。

后果很具体：现场看到 PCS = 0.72，阈值 warn=0.45，判 ok。
但良品开机时是 0.83 —— **已经掉了 13%，系统不知道。**

这不是理论风险，是部署后第一个月就会发生的事。
光源老化、镜头积灰、架子松动，都会让指标整体缓慢偏移，
而固定阈值永远不会报警。

## 关键概念区分（经常被混为一谈）

| 术语 | 做什么 | 我们需不需要 |
|---|---|---|
| 标定 Calibration | 求相机内参、畸变、像素当量 | 做尺寸测量才需要，**我们不做** |
| 校准（验码器） | 灰阶卡对齐物理基准 | 出合规等级才需要，**我们不做** |
| **基线 Baseline** | 记录良品参考值，判断后续漂移 | ✅ **必须做** |

## 设计取舍

- 基线存**分布**而不是单个值：用分位数（p10/p50/p90）能容忍偶发异常件
- 漂移判定用**相对偏移百分比**，不用绝对差：不同指标量纲差太远
- 只用已有的图像数据，**不引入任何新传感器** —— 这是零安装定位的底线
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict
from pathlib import Path

import numpy as np


# 每个指标允许相对基线偏移多少算"漂移"
# ★ 这些是**初始建议值**，不是标准值。真实值要靠现场数据回归
#   （见 docs/CALIBRATION-MAINTENANCE.md §8 待确认）。
DRIFT_TOLERANCE = {
    "contrast_pcs": 0.12,        # 对比度掉 12% 就该看一眼
    "edge_sharpness": 0.25,      # 锐度本身波动大，放宽
    "stroke_continuity": 0.05,   # 连续性很稳，动一点就有事
    "ink_density": 0.10,
    "ocr_confidence": 0.05,
    "char_height_cv": 0.30,      # 高度一致性波动大
    "position_offset": 0.50,     # 位置偏移本来就抖
    "barcode_grade": 0.15,
    # ★ 照明水平专抓光源老化。它跌 15% 基本等于光源该换了
    #   （LED 光衰到初始 80% 就该处理，业内通常以照度计测，我们从图像取）
    "illumination_level": 0.15,
}


@dataclass
class MetricBaseline:
    """单个指标的基线：分位数分布 + 样本数。"""

    key: str
    p10: float
    p50: float
    p90: float
    n: int
    unit: str = ""

    def relative_drift(self, value: float) -> float | None:
        """相对基线中位数的偏移比例。正值=指标变高，负值=变低。

        用 p50 作分母而不是 p10/p90：中位数最稳，不会被一两件异常带偏。
        """
        if self.p50 is None or abs(self.p50) < 1e-9:
            return None
        return (value - self.p50) / abs(self.p50)


@dataclass
class Baseline:
    """一整份基线快照。"""

    items: dict[str, MetricBaseline] = field(default_factory=dict)
    built_at: str = ""
    sample_count: int = 0
    substrate: str = "print"
    note: str = ""

    # ── 建立 ──────────────────────────────────────────────
    @classmethod
    def build(cls, reports: list, substrate: str = "") -> "Baseline":
        """从一批良品报告建立基线。

        reports 是 QualityReport 列表。**必须都是良品** —— 混进不良品
        会把基线拉低，之后真出问题也报不出来。
        """
        b = cls()
        b.sample_count = len(reports)
        b.substrate = substrate or (reports[0].substrate if reports else "print")
        b.built_at = _now()

        keys: dict[str, list[float]] = {}
        for rep in reports:
            for m in rep.metrics:
                if m.value is None:
                    continue
                keys.setdefault(m.key, []).append(float(m.value))

        for k, vals in keys.items():
            # 少于 5 个样本不给基线 —— 分位数算不准，还不如不设
            if len(vals) < 5:
                continue
            arr = np.array(vals, dtype=float)
            b.items[k] = MetricBaseline(
                key=k,
                p10=float(np.percentile(arr, 10)),
                p50=float(np.percentile(arr, 50)),
                p90=float(np.percentile(arr, 90)),
                n=len(vals),
            )
        if b.sample_count < 5:
            b.note = f"只有 {b.sample_count} 个样本，少于 5 个不建议作为基线"
        return b

    # ── 判定漂移 ──────────────────────────────────────────
    def check(self, current: dict[str, float],
              tolerance: dict[str, float] | None = None) -> list[dict]:
        """把当前这批指标跟基线比，返回漂移超限的项。

        current 是 {metric_key: value}。返回按严重程度排序的列表。
        """
        tol = {**DRIFT_TOLERANCE, **(tolerance or {})}
        out: list[dict] = []
        for k, base in self.items.items():
            if k not in current or current[k] is None:
                continue
            drift = base.relative_drift(current[k])
            if drift is None:
                continue
            allowed = tol.get(k, 0.20)
            if abs(drift) <= allowed:
                continue
            out.append({
                "key": k,
                "baseline": base.p50,
                "current": current[k],
                "drift": round(drift, 4),
                "allowed": allowed,
                "severity": "high" if abs(drift) > allowed * 2 else "medium",
                "hint": _hint(k, drift),
            })
        out.sort(key=lambda d: -abs(d["drift"]))
        return out

    # ── 存取 ──────────────────────────────────────────────
    def save(self, path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=1),
                     encoding="utf-8")

    @classmethod
    def load(cls, path) -> "Baseline | None":
        p = Path(path)
        if not p.exists():
            return None
        d = json.loads(p.read_text(encoding="utf-8"))
        b = cls(built_at=d.get("built_at", ""),
                sample_count=d.get("sample_count", 0),
                substrate=d.get("substrate", "print"),
                note=d.get("note", ""))
        for k, v in (d.get("items") or {}).items():
            b.items[k] = MetricBaseline(**v)
        return b

    def to_dict(self) -> dict:
        return {
            "built_at": self.built_at,
            "sample_count": self.sample_count,
            "substrate": self.substrate,
            "note": self.note,
            "items": {k: asdict(v) for k, v in self.items.items()},
        }


def _now() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _hint(key: str, drift: float) -> str:
    """漂移了该先查什么。

    ★ 这条比"漂移了多少"更有用：现场拿到告警，第一反应是"哪坏了"。
      给一个检查顺序，比给一个百分比省时间。
      排序依据：先查最便宜、最常见的（灯和镜头），再查机械，最后才怀疑算法。
    """
    down = drift < 0
    if key == "illumination_level":
        # 这条最直白：数字掉了就是光变暗了，没有第二种解释
        return ("照明变暗：**先查光源**（LED 光衰、灯罩积灰、驱动电流）。"
                "这是光源老化的直接证据，不是产品质量问题"
                if drift < 0 else
                "照明变亮：查是否换了光源/调了增益，或环境光变强（如开窗、开灯）")
    if key in ("contrast_pcs", "ink_density"):
        return ("先查光源：亮度衰减或灯罩积灰。" if down
                else "对比度反而升高，查是否环境光变强或镜头被擦花")
    if key == "edge_sharpness":
        return "先查对焦是否被碰松、镜头是否有指纹" if down else "锐度异常升高，查是否增益被调大"
    if key == "stroke_continuity":
        return "断笔变多：先查喷头堵塞（这是产线侧问题，不是视觉侧）" if down else "连续性异常，查曝光是否变化"
    if key == "position_offset":
        # ★ 偏移这个指标特殊：绝对值才是关键，方向不重要。
        #   变小不代表没事 —— 很可能是整批工件换了个摆放位置。
        if drift > 0:
            return "偏移变大：**最可能是相机或工装移位/螺丝松了**，先查机械再看别处"
        return ("偏移反而变小：别当成好事 —— 可能整批工件换了摆放位置，"
                "或参考位被改过。先确认工装和参数有没有动过")
    if key == "ocr_confidence":
        if drift < 0:
            return "识别变差：先看图像质量（光源/对焦），再看是否换了材料或批次"
        return ("置信度升高：通常不是坏事，但若同时对比度上升，"
                "查是否增益被调大（会把噪声也放大）")
    if key == "char_height_cv":
        return "字高忽大忽小：查喷码距离变化或工件摆放不稳"
    if key == "barcode_grade":
        return "条码变难读：查打印质量与对焦" if down else "条码指标异常升高，注意是否换了更易读的码制"
    return "先查光源与镜头，再查机械紧固"
