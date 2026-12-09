"""质量量化：把「合不合格」从一个字变成一组数。

## 为什么要有这个模块

原来的判定只输出 `ok: true/false` 加一句 `reason: "全部通过"`。
这有两个问题：

1. **客户问「差多少」的时候答不出来。** 「这批 NG 率 3%」是结果，不是原因。
   客户真正要的是「这 3% 差在哪个维度、差多少、趋势在往哪走」。
2. **无法做过程控制。** 只有 0/1 就没有统计过程控制（SPC）可言，
   只能等 NG 发生了再剔除，不能提前预警「再打 200 件这批就要出问题」。

所以这里提供一组**可解释、可回归、可跨批次比较**的量化指标。

## 口径纪律（很重要，别自己骗自己）

| 指标类型 | 能不能拿来当验收标准 |
|---|---|
| **绝对指标**（PCS 对比度、笔画连续性、分级 A–F） | 只有在**标定过的光学条件**下才有意义。没标定的相机拍出来的数只能自己跟自己比 |
| **相对指标**（本批 vs 上批、本班 vs 上班） | **可以**。这是它的主要用途 |
| **趋势指标**（滑动均值、斜率） | **可以**，而且比单帧值有用得多——喷码质量是渐变失效，不是突变 |

每条指标在文档里都标了 `basis`：`standard`（有标准依据）/ `derived`（按标准思路推导）/
`heuristic`（工程经验，无标准）。**heuristic 的不许写进验收报告。**

## 参考标准

- **ISO/IEC 30116:2016** —— OCR 字符质量测试。三维度：字符拟合度 / 背景噪声 / 对比度 PCS。
  本项目取它的 PCS 概念与「最低等级决定总等级」的聚合规则。
- **ISO/IEC 15415 / 15416** —— 二维 / 一维条码印制质量分级，A(4.0)–F(0.0)。
  本项目取它的**分级思路**，不声称等同实现（真等级需要标定验码器）。
- **MVTec AD 基准** —— 异常检测的 image-level / pixel-level AUROC 口径，
  用于评估「这套系统本身检测得准不准」，属于**离线评测**指标，不在产线上算。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, asdict
from enum import Enum

import numpy as np

try:
    import cv2
except Exception:  # pragma: no cover
    cv2 = None


def imread_unicode(path) -> "np.ndarray | None":
    """读图，支持中文路径。

    ★ 环境坑（2026-12-09 实测）：`cv2.imread()` 在 Windows 上遇到中文路径
      （比如工作区在 `D:\\C盘分流\\...`）会**静默返回 None**，
      不报错、不抛异常，只在 stderr 吐一行 WARN。
      于是测试里就变成 "找不到文件" 的假故障，排查方向完全跑偏。

    正确做法是自己读字节再 imdecode，绕开 OpenCV 的路径处理。
    项目里所有读图的地方都该走这个函数。
    """
    from pathlib import Path
    if cv2 is None:
        return None
    p = Path(path)
    if not p.exists():
        return None
    try:
        buf = np.frombuffer(p.read_bytes(), np.uint8)
        return cv2.imdecode(buf, cv2.IMREAD_COLOR)
    except Exception:
        return None


# ═══════════════════════════════════════════════════════════════════
# 一、指标定义
# ═══════════════════════════════════════════════════════════════════

BASIS_STANDARD = "standard"     # 有标准可直接引用
BASIS_DERIVED = "derived"       # 按标准思路推导，实现是自研
BASIS_HEURISTIC = "heuristic"   # 工程经验，无标准依据


@dataclass
class Metric:
    """一条质量指标。"""

    key: str                # 机器名，进 CSV / API
    label: str              # 中文名，给现场看
    value: float | None     # 实测值；None = 没有效输入，不是 0
    unit: str = ""
    basis: str = BASIS_DERIVED
    grade: float | None = None      # 0.0–4.0（ISO 15415 口径的 A–F），None=不分级
    warn: float | None = None       # 低于此值标黄
    fail: float | None = None       # 低于此值标红
    note: str = ""                  # 人话解释，为什么是这个数
    lower_is_better: bool = False   # True 时「超过阈值」才告警（如位置偏移）
    # ★ 标准对齐：这条能在业内标准里对到哪个分项。对不上就留空，不硬套。
    # ★ 设备状态项 vs 质量项（2026-12-09 补）
    #   True = 反映的是"设备/环境状态"（如照明亮度），不是产品本身的质量。
    #   这类指标**不参与 verdict 判定**，只用来报警维护。
    #   踩过的坑：照明水平有值就让整份报告从 na 变成 ok，
    #   等于"光照正常所以产品合格" —— 完全错误的推论。
    equipment_only: bool = False
    iso_ref: str = ""               # 例："ISO/IEC 30116 PCS"
    claimable: str = ""             # 能声称到什么程度 / 不能声称什么

    @property
    def letter(self) -> str:
        """A/B/C/D/F。没分级就返回 —。"""
        return to_letter(self.grade)

    @property
    def state(self) -> str:
        """ok / warn / fail / na

        ★ 方向很关键。绝大多数指标是「越高越好」（对比度、连续性、置信度），
          但位置偏移是「越低越好」。2026-12-09 实测抓到：偏移 1771px
          却被判 ok，就是因为只实现了「低于阈值告警」这一个方向。
        """
        if self.value is None:
            return "na"
        if self.lower_is_better:
            if self.fail is not None and self.value > self.fail:
                return "fail"
            if self.warn is not None and self.value > self.warn:
                return "warn"
            return "ok"
        if self.fail is not None and self.value < self.fail:
            return "fail"
        if self.warn is not None and self.value < self.warn:
            return "warn"
        return "ok"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["state"] = self.state
        return d


@dataclass
class QualityReport:
    """一件产品的完整体检单。"""

    metrics: list[Metric] = field(default_factory=list)
    overall: float | None = None    # 总等级 0.0–4.0，取所有分级指标的最低值
    verdict: str = ""               # ok / warn / fail / na
    missing: list[str] = field(default_factory=list)   # 因为缺输入算不出来的指标
    substrate: str = "print"        # print（印刷基材）/ dpm（直接标刻·金属）
    scenario: str = ""              # 按哪个行业场景判的
    threshold_grade: float | None = None   # 该场景要求的最低等级
    meets: bool | None = None       # 是否达标（None = 等级缺失）
    grading_mode: str = "trend_only"       # 见 grade_capability()
    claimable_grade: bool = False   # 这个等级能不能对外当等级用

    def add(self, m: Metric) -> None:
        if m.value is None:
            self.missing.append(f"{m.label}（{m.note or '缺输入'}）")
        self.metrics.append(m)

    def finish(self) -> "QualityReport":
        """汇总。

        规则（依据 ISO/IEC 15415 的聚合规则：**取所有分项里的最低等级**）：

        1. 取所有分级指标的最小值作为 overall。
        2. 换算成 A–F 字母等级（to_letter）。
        3. 若指定了行业场景，比对业内门槛（ACCEPT_THRESHOLDS）。
        4. 没有分级指标时，退化为「有没有 fail / warn」。

        ★ verdict 只看 ok / warn / fail，**不看 na**。
          缺指标不代表不合格，缺指标记在 missing 里由调用方决定怎么处理。
          2026-12-09 实测：条码没检出（na）就把整件判 fail，那是错的。

        ★ 门槛用 ISO 的档位判，不用连续分数判：
          C 级是 2.5 不是 2.0，B 级是 3.5 不是 3.0。
          按连续分数 2.0 判「及格」会跟客户的验收单对不上。
        """
        graded = [m for m in self.metrics if m.grade is not None and m.value is not None]
        self.overall = min((m.grade for m in graded), default=None)

        # 场景门槛
        if self.scenario in ACCEPT_THRESHOLDS:
            need_letter = ACCEPT_THRESHOLDS[self.scenario][0]
            self.threshold_grade = ISO_GRADES[need_letter]
            self.meets = meets_threshold(self.overall, self.scenario)

        if self.overall is not None:
            letter = to_letter(self.overall)
            # F/D 算不合格，C 算刚好过线（warn），B/A 算良好
            if letter in ("F", "D"):
                self.verdict = "fail"
            elif letter == "C":
                self.verdict = "warn"
            else:
                self.verdict = "ok"
            # 硬规则：任一分级指标已 fail，即使最小值算法给出别的结论也判 fail
            # 硬规则：任一**质量项**已 fail，即使最小值算法给出别的结论也判 fail。
            # ★ 只算质量项 —— 照明不足是设备问题，不该把合格品判成不良。
            if any(m.state == "fail" for m in self.metrics if not m.equipment_only):
                self.verdict = "fail"
            # 场景门槛是最终判据：不达标就是 fail，哪怕总分好看
            if self.meets is False:
                self.verdict = "fail"
            return self

        # ★ 只让"质量项"参与判定。设备状态项（照明水平）有值不代表产品合格，
        #   否则会出现"光照正常 → 判 ok"的荒谬结论。
        states = {m.state for m in self.metrics
                  if not m.equipment_only} - {"na"}
        if not states:
            self.verdict = "na"
        elif "fail" in states:
            self.verdict = "fail"
        elif "warn" in states:
            self.verdict = "warn"
        else:
            self.verdict = "ok"
        return self

    def to_dict(self) -> dict:
        return {
            "metrics": [m.to_dict() for m in self.metrics],
            "overall": self.overall,
            "overall_letter": to_letter(self.overall),
            "verdict": self.verdict,
            "missing": self.missing,
            "substrate": self.substrate,
            "scenario": self.scenario,
            "threshold_grade": self.threshold_grade,
            "meets": self.meets,
            # ★ 扁平字典，直接喂给 record 模块落库
            #   （2026-12-09 补：之前只有 list[dict]，下游还得自己转，
            #    实际就没人转，结果指标一直没进库）
            "metrics_flat": {m.key: m.value for m in self.metrics
                             if m.value is not None},
            "metric_grades": {m.key: m.grade for m in self.metrics
                              if m.grade is not None},
            "metric_labels": {m.key: m.label for m in self.metrics},
        }


# ═══════════════════════════════════════════════════════════════════
# 二、分级映射（对齐 ISO/IEC 15415 的 A–F 五档）
# ═══════════════════════════════════════════════════════════════════

# ISO/IEC 15415 / 15416 / GB/T 23704 的分档**区间**（0.0–4.0 连续分）：
#
#   A  3.5 – 4.0
#   B  2.5 – 3.4
#   C  1.5 – 2.4      ← GS1 多数符号规格的最低要求落在这个区间
#   D  0.5 – 1.4
#   F  < 0.5
#
# ★ 2026-12-09 订正：我原先写成「A=4.0 / B=3.5 / C=2.5 / D=1.5」，
#   那一列是**各档的代表值**，不是区间下界。真实门槛是上表。
#   差别很实用：总分 2.0 是 **C**（够药品追溯），不是 B。
#   写错会让客户拿报告去对验收单时说错话。
#
# 另一个必须知道的点：**D 和 F 都算不合格**，只有 A/B/C 是合格档。
# 业内那句"1.5 级以上算过"就是从这来的 —— 1.5 是 C 的下界。
GRADE_BANDS = [
    ("A", 3.5, 4.0),
    ("B", 2.5, 3.5),
    ("C", 1.5, 2.5),
    ("D", 0.5, 1.5),
    ("F", 0.0, 0.5),
]

# 各档代表值（报告里显示用，判档看 GRADE_BANDS）
ISO_GRADES = {"A": 4.0, "B": 3.5, "C": 2.5, "D": 1.5, "F": 0.0}

# 业内实际验收门槛（这才是客户真正关心的数）
ACCEPT_THRESHOLDS = {
    "retail":  ("C", "零售 / 商超 / 国内流通 —— GB/T 18348 底线"),
    "pharma":  ("C", "药品追溯码 —— 行业通行做法"),
    "premium": ("B", "烟酒 / 医药 / 食品 —— 更稳妥"),
    "export":  ("A", "出口 / 海关 / 汽车航空关键件"),
    "udi":     ("B", "医疗器械 UDI（DPM 口径，按 ISO 29158 评）"),
}


def grade_from_ratio(x: float | None,
                     edges: tuple[float, ...] = (0.2, 0.4, 0.6, 0.8)) -> float | None:
    """把 0–1 的比率映射成 0.0–4.0 的等级。

    ★ 单位是「级」，不是百分比。映射到 A–F 用 `to_letter()`。
    edges 是四个分界点，默认 (0.2,0.4,0.6,0.8) 把 0–1 五等分。
    不同指标的分界点该按标准定，不该一律五等分 —— 见各指标的调用处。
    """
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return None
    x = min(max(float(x), 0.0), 1.0)
    for i, e in enumerate(edges):
        if x < e:
            return float(i)
    return 4.0


def to_letter(grade: float | None) -> str:
    """0.0–4.0 映射到 A/B/C/D/F。

    按 ISO 的分档边界：
      ≥3.5 → A,  ≥2.5 → B,  ≥1.5 → C,  ≥0.5 → D,  否则 F
    """
    if grade is None:
        return "—"
    g = float(grade)
    if g >= 3.5:
        return "A"
    if g >= 2.5:
        return "B"
    if g >= 1.5:
        return "C"
    if g >= 0.5:
        return "D"
    return "F"


def to_iso_grade(g: float) -> float:
    """把任意 0–4 的分数吸到最接近的 ISO 档位（4.0/3.5/2.5/1.5/0.0）。

    用于"给出可对照验收单的等级"，而不是连续分数。
    """
    letter = to_letter(g)
    return ISO_GRADES[letter]


def meets_threshold(grade: float | None, scenario: str = "pharma") -> bool | None:
    """这个等级够不够某个场景的行业门槛。

    返回 None 表示等级缺失（不是不合格）。
    """
    if grade is None or scenario not in ACCEPT_THRESHOLDS:
        return None
    need_letter = ACCEPT_THRESHOLDS[scenario][0]
    return _GRADE_ORDER[to_letter(grade)] <= _GRADE_ORDER[need_letter]


# A 最好、F 最差；数字越小越好。
# ★ 2026-12-09 抓到的 bug：原来用「满足集合」写，_AT_LEAST["A"]={"A"} 看着对，
#   但传进去的是 3.5（B 级）却判成满足 —— 因为大小关系写反了。
#   改用排位比较，逻辑只有一处，不会再反。
_GRADE_ORDER = {"A": 0, "B": 1, "C": 2, "D": 3, "F": 4, "—": 9}


# ═══════════════════════════════════════════════════════════════════
# 三、需要 ROI 的指标：对比度 / 清晰度 / 连续性
# ═══════════════════════════════════════════════════════════════════

def _to_gray(img: np.ndarray) -> np.ndarray:
    if img is None or not isinstance(img, np.ndarray):
        return None
    if img.ndim == 3:
        return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if cv2 else img[..., 0]
    return img


def detect_substrate(gray: np.ndarray) -> str:
    """粗判材质类型，用来决定「该套哪个标准口径」。

    ★ 这一步不是炫技，是必须的：ISO/IEC 15415 是为「黑墨印白纸」写的，
      假设 90° 固定照明 + 50% 二值阈值。钢/铝/钛上的激光刻印是"灰对灰"，
      套 15415 算出来的数**在技术上没有意义**，业内应该走
      ISO/IEC TR 29158（DPM 口径，四种照明、Cell Contrast）。

    判据（都很粗，只为选口径，不参与质量评分）：
      - 背景中位灰度偏低 + 高光占比小 → 可能是金属件/深色基材
      - 背景灰度分布宽（纹理重）     → 可能是粗糙金属或铸件
      - 背景接近纯白、分布窄         → 纸箱/纸盒/塑料，走印刷口径

    返回 "print"（印刷基材）或 "dpm"（直接标刻/金属）。
    """
    if gray is None or not isinstance(gray, np.ndarray) or gray.size == 0:
        return "print"
    g = _to_gray(gray)
    med = float(np.median(g))
    std = float(np.std(g))
    hi = float(np.mean(g > 240))     # 高光（镜面反射）占比
    # 金属件：中位灰度低，或纹理重（std 大），或既有高光又有大片暗区
    if med < 90 or std > 75 or (hi > 0.02 and med < 150):
        return "dpm"
    return "print"
    """roi 支持 (x, y, w, h) 或四点框 [(x1,y1),...]。"""
    if roi is None:
        return img
    if isinstance(roi, (list, tuple)) and len(roi) == 4 and all(isinstance(v, (int, float)) for v in roi):
        x, y, w, h = (int(v) for v in roi)
        return img[max(0, y):y + h, max(0, x):x + w]
def _crop(img: np.ndarray, roi) -> np.ndarray:
    """roi 支持 (x, y, w, h) 或四点框 [(x1,y1),...]。"""
    if roi is None:
        return img
    if isinstance(roi, (list, tuple)) and len(roi) == 4 and all(isinstance(v, (int, float)) for v in roi):
        x, y, w, h = (int(v) for v in roi)
        return img[max(0, y):y + h, max(0, x):x + w]
    if isinstance(roi, (list, tuple)) and len(roi) >= 4 and isinstance(roi[0], (list, tuple)):
        pts = np.array(roi, dtype=np.int32).reshape(-1, 1, 2)
        x, y, w, h = cv2.boundingRect(pts)
        return img[max(0, y):y + h, max(0, x):x + w]
    return img


def auto_text_region(gray: np.ndarray, pad_ratio: float = 0.12) -> tuple[tuple[int, int, int, int] | None, float]:
    """自动找「字在哪」，返回 (roi, ink_ratio)。

    ## 为什么必须有这个

    实测教训（2026-12-09）：直接对整张 1209×1612 的原图算 PCS / 笔画连续性，
    三张样品 —— 包括已知看不清的金属刻印 —— 全部拿 A 级满分。
    原因是**整张图 90% 是背景**：分位数统计被背景支配，字怎么样根本不影响结果。

    指标必须只对「字符所在的小区域」计算，否则它测的是背景。

    ## 怎么找

    这一步是**启发式**的，不是通用分割：
      1. 归一化光照（大核背景估计后相减）—— 抵消反光与不均匀照明
      2. Otsu 二值化，取前景
      3. 形态学闭运算把断笔连起来（否则一个字符会碎成很多块）
      4. 连通域筛选：按面积与长宽比，留下像字符的块
      5. 取这些块的外接框

    找不到像字符的东西时返回 `(None, 0.0)` —— **不猜一个框出来**。
    调用方拿到 None 必须拒绝出体检单，而不是对整图硬算。

    `ink_ratio` 是字符前景占全图面积比。它本身也是信息：
    喷码字通常占 1%–15%；明显偏离说明 ROI 框法或打光有问题。
    """
    if gray is None or not isinstance(gray, np.ndarray) or gray.size == 0 or cv2 is None:
        return None, 0.0
    g = _to_gray(gray)
    h, w = g.shape[:2]
    if min(h, w) < 32:
        return None, 0.0

    # 1. 光照归一化：用大核模糊估计背景，相减后增强局部对比
    k = max(15, (min(h, w) // 12) | 1)
    k = min(k, 151)
    bg = cv2.morphologyEx(g, cv2.MORPH_CLOSE,
                          cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
    norm = cv2.subtract(bg, g)          # 暗字变亮字
    norm = cv2.normalize(norm, None, 0, 255, cv2.NORM_MINMAX)

    # 2. Otsu
    _, bw = cv2.threshold(norm, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)

    # 3. 闭运算连断笔
    ck = max(3, (min(h, w) // 120) | 1)
    bw = cv2.morphologyEx(bw, cv2.MORPH_CLOSE,
                          cv2.getStructuringElement(cv2.MORPH_RECT, (ck, ck)))

    # 4. 连通域筛选
    n, _, stats, _ = cv2.connectedComponentsWithStats(bw, connectivity=8)
    if n <= 1:
        return None, 0.0
    areas = stats[1:, cv2.CC_STAT_AREA].astype(float)
    ws = stats[1:, cv2.CC_STAT_WIDTH].astype(float)
    hs = stats[1:, cv2.CC_STAT_HEIGHT].astype(float)
    img_area = float(h * w)

    amask = (areas > max(20.0, img_area * 5e-5)) & (areas < img_area * 0.05)
    ar = np.divide(ws, hs, out=np.zeros_like(ws), where=hs > 0)
    amask &= (ar > 0.08) & (ar < 25.0)

    # 4b. 同一行聚类 —— 关键一步
    # ★ 实测教训（2026-12-09）：金属件上有大量圆孔、凹槽、划痕，
    #   单靠面积/长宽比筛不掉，它们会被当成"字符"，ROI 直接扩到整张图，
    #   于是指标又回到"测背景"。真实喷码是**同一水平线上、高度相近的一排块**，
    #   所以必须按 y 中心分行聚类，只接受"块数≥4 且高度一致"的那一行。
    if not amask.any():
        return None, 0.0
    sel = stats[1:][amask]
    if len(sel) == 0:
        return None, 0.0

    cy = sel[:, cv2.CC_STAT_TOP] + sel[:, cv2.CC_STAT_HEIGHT] / 2.0
    hh = sel[:, cv2.CC_STAT_HEIGHT].astype(float)
    med_h = float(np.median(hh))
    tol = max(4.0, med_h * 0.45)

    best = None       # (块数, 行内索引)
    used = np.zeros(len(sel), dtype=bool)
    for i in np.argsort(cy):
        if used[i]:
            continue
        band = (np.abs(cy - cy[i]) <= tol)
        band &= (hh >= med_h * 0.45) & (hh <= med_h * 2.2)
        idx = np.where(band & ~used)[0]
        if len(idx) == 0:
            continue
        used[idx] = True
        if best is None or len(idx) > best[0]:
            best = (len(idx), idx)

    # 一行至少 4 个块才当"一行字"。凑不够就当没找到。
    if best is None or best[0] < 4:
        return None, 0.0
    sel = sel[best[1]]
    if len(sel) == 0:
        return None, 0.0

    x0 = int(sel[:, cv2.CC_STAT_LEFT].min())
    y0 = int(sel[:, cv2.CC_STAT_TOP].min())
    x1 = int((sel[:, cv2.CC_STAT_LEFT] + sel[:, cv2.CC_STAT_WIDTH]).max())
    y1 = int((sel[:, cv2.CC_STAT_TOP] + sel[:, cv2.CC_STAT_HEIGHT]).max())

    # 5. 外扩一圈，保留一点边缘上下文
    pw = max(2, int((x1 - x0) * pad_ratio))
    ph = max(2, int((y1 - y0) * pad_ratio))
    x0, y0 = max(0, x0 - pw), max(0, y0 - ph)
    x1, y1 = min(w, x1 + pw), min(h, y1 + ph)
    rw, rh = x1 - x0, y1 - y0
    if rw < 16 or rh < 8:
        return None, 0.0

    ink_ratio = float(sel[:, cv2.CC_STAT_AREA].sum()) / img_area

    # 6. 可信度闸门 —— 不合格就当没找到
    # ★ 实测教训（2026-12-09）：C 金属件图上，字符被反光切断成 12px 高的小块，
    #   而大圆孔、凹槽却顺利通过了面积/长宽比筛选。最终框出来 98% 画面。
    #   结论：**基于连通域的"找字"在金属反光/结构件上不可靠**。
    #   与其给一个错的框，不如老实说找不到 —— 让调用方用 OCR 的字符框，
    #   或者干脆不上这项指标。给错数的危害远大于不给数。
    box_frac = (rw * rh) / img_area
    if box_frac > 0.55:
        return None, ink_ratio           # 框到超过半个画面 = 没锁住字
    if rh < 10 or rw < 20:
        return None, ink_ratio           # 太扁太窄
    if (rw / rh) > 40 or (rh / rw) > 4:
        return None, ink_ratio           # 长宽比不像一行字

    # ★ 最后一道闸：**字必须在框里占够面积**。
    #   2026-12-09 实测：一张 600×800 几乎全白、只有一个 20×20 黑块的图，
    #   被自动定位到那个块，PCS 算出 0.958 满分。
    #   但"一个字"根本不是"一行喷码"，这种图不该有质量报告。
    #   喷码一行字的墨迹通常占其外接框的 8%–45%。低于 3% 说明框里几乎没东西。
    box_area = float(rw * rh)
    ink_in_box = float(sel[:, cv2.CC_STAT_AREA].sum()) / box_area if box_area > 0 else 0.0
    if ink_in_box < 0.03:
        return None, ink_ratio
    if len(sel) < 4:
        return None, ink_ratio           # 少于 4 个块不成一行字

    return (x0, y0, rw, rh), ink_ratio


def contrast_pcs(gray: np.ndarray, roi=None) -> Metric:
    """印刷对比度信号 PCS（Print Contrast Signal）。

    PCS = (R_light − R_dark) / R_light，反射率用灰度近似（未标定时是近似值）。

    这是 ISO/IEC 30116 与条码标准里都在用的核心量。
    ★ 未标定相机时它是**相对值**：能比同一台设备、同一光照下的两批货，
      不能对外说「PCS = 0.62，达到标准」。

    做法：ROI 内取 5% 与 95% 分位数当暗部与亮部。
    用分位数而不是 min/max，避免一个反光点毁掉整张图。
    """
    g = _to_gray(gray)
    if g is None or g.size == 0:
        return Metric("contrast_pcs", "印刷对比度 PCS", None, basis=BASIS_STANDARD,
                      note="缺图像")
    r = _crop(g, roi)
    if r.size < 16:
        return Metric("contrast_pcs", "印刷对比度 PCS", None, basis=BASIS_STANDARD,
                      note="ROI 太小")
    dark = float(np.percentile(r, 5)) / 255.0
    light = float(np.percentile(r, 95)) / 255.0
    if light <= 1e-6:
        pcs = 0.0
    else:
        pcs = max(0.0, min(1.0, (light - dark) / light))
    return Metric("contrast_pcs", "印刷对比度 PCS", round(pcs, 4), basis=BASIS_STANDARD,
                  grade=grade_from_ratio(pcs, (0.15, 0.30, 0.45, 0.60)),
                  warn=0.45, fail=0.25,
                  note=f"暗部 {dark:.2f} / 亮部 {light:.2f}（分位数 5–95）",
                  iso_ref="ISO/IEC 30116 对比度 PCS（门槛 ≥0.6 推荐）",
                  claimable="可算 PCS。不能叫 SC（符号反差）或 CC（单元对比度）——测法不同")


def edge_sharpness(gray: np.ndarray, roi=None) -> Metric:
    """边缘锐度：Laplacian 方差归一化。

    ★ 这是**相对指标**。不同相机、不同增益、不同材质的分母完全不同，
      绝对值不能跨设备比。用途是同一台设备上「这批比上批糊了没有」。

    判模糊的绝对阈值必须靠实拍样本标定（多档模糊度 × 多材质）。
    没标定之前不要给它设 warn/fail。
    """
    g = _to_gray(gray)
    if g is None or g.size == 0 or cv2 is None:
        return Metric("edge_sharpness", "边缘锐度", None, basis=BASIS_HEURISTIC,
                      note="缺图像或 OpenCV")
    r = _crop(g, roi)
    if r.size < 256:
        return Metric("edge_sharpness", "边缘锐度", None, basis=BASIS_HEURISTIC,
                      note="ROI 太小")
    # 归一化到 0–1：分母是 8 位图的 Laplacian 方差经验上限
    var = float(cv2.Laplacian(r, cv2.CV_64F).var())
    norm = min(1.0, math.log1p(var) / math.log1p(2000.0))
    return Metric("edge_sharpness", "边缘锐度", round(norm, 4), basis=BASIS_HEURISTIC,
                  note=f"Laplacian 方差 {var:.1f}（相对值，只能同设备自比）")


def stroke_continuity(gray: np.ndarray, roi=None, dark_is_ink: bool = True) -> Metric:
    """笔画连续性：字符主体区域的连通域破碎程度。

    断笔（笔画断开）和虚印（笔画残缺）是这个指标要抓的。
    做法：Otsu 二值化 → 取字符色 → 统计小连通域占比。
    笔画完整时，字符是少数几个大连通域；断笔时碎成很多小块。

    ★ 依赖二值化，反光严重的材质上会误报。这类工况必须配合局部阈值或
      光照校正预处理，否则这个数不可信 —— 会在 note 里标出来。
    """
    g = _to_gray(gray)
    if g is None or g.size == 0 or cv2 is None:
        return Metric("stroke_continuity", "笔画连续性", None, basis=BASIS_DERIVED,
                      note="缺图像或 OpenCV")
    r = _crop(g, roi)
    if r.size < 256:
        return Metric("stroke_continuity", "笔画连续性", None, basis=BASIS_DERIVED,
                      note="ROI 太小")

    _, bw = cv2.threshold(r, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    fg = bw if dark_is_ink else cv2.bitwise_not(bw)
    # 反色判断：字符色应占少数
    if np.count_nonzero(fg) > 0.5 * fg.size:
        fg = cv2.bitwise_not(fg)

    n, _, stats, _ = cv2.connectedComponentsWithStats(fg, connectivity=8)
    if n <= 1:
        return Metric("stroke_continuity", "笔画连续性", 0.0, basis=BASIS_DERIVED,
                      grade=0.0, note="没有检出字符前景")
    areas = stats[1:, cv2.CC_STAT_AREA]
    total = float(areas.sum())
    if total <= 0:
        return Metric("stroke_continuity", "笔画连续性", 0.0, basis=BASIS_DERIVED, grade=0.0,
                      note="前景面积为 0")
    # 小于中位面积 10% 的连通域算「碎片」
    med = float(np.median(areas))
    frag = float(areas[areas < max(2.0, med * 0.1)].sum())
    cont = max(0.0, 1.0 - frag / total)

    warn, fail, note = 0.85, 0.70, f"{n - 1} 个连通域，碎片面积占 {frag / total:.1%}"
    # 光照不均时 Otsu 会切碎，明确标注
    p5, p95 = np.percentile(r, [5, 95])
    if (p95 - p5) < 60:
        note += "；⚠ 对比度偏低，该值可能不可信"

    # ★ 不给 grade（2026-12-09 修订）：这是自研指标，业内没有对应分项。
    #   给 A–F 就等于我们自己发明了一套标准 —— 而那正是我们指责别人的事。
    #   只给 0–1 的值 + 相对趋势。
    return Metric("stroke_continuity", "笔画连续性", round(cont, 4), basis=BASIS_DERIVED,
                  warn=warn, fail=fail, note=note)


def ink_density(gray: np.ndarray, roi=None) -> Metric:
    """载墨量（相对）：字符区域平均灰度与背景的偏离程度。

    喷码的墨量不足会让字发灰、边缘毛糙；墨量过多会糊。这个指标抓的是
    **同型号喷码机、同一批次之间的渐变**（喷头堵塞早期就是这个数在掉）。

    ★ 相对指标。绝对值受材质与光照支配，不设绝对阈值。
    """
    g = _to_gray(gray)
    if g is None or g.size == 0:
        return Metric("ink_density", "载墨量", None, basis=BASIS_HEURISTIC, note="缺图像")
    r = _crop(g, roi)
    if r.size < 16:
        return Metric("ink_density", "载墨量", None, basis=BASIS_HEURISTIC, note="ROI 太小")
    bg = float(np.percentile(r, 95))
    # 墨区取最暗的 2%，不是 10%。
    # ★ 实测教训（2026-12-09）：字符只占 ROI 很小面积时（喷码字细、ROI 框得松），
    #   10% 分位会落在背景上 → 载墨量恒为 0，指标形同虚设。
    #   喷码字符一般只占 5%–15% 面积，所以分位必须取到 2% 才不会采到背景。
    ink = float(np.percentile(r, 2))
    if bg <= 1e-6:
        return Metric("ink_density", "载墨量", None, basis=BASIS_HEURISTIC, note="背景全黑")
    d = max(0.0, min(1.0, (bg - ink) / bg))
    return Metric("ink_density", "载墨量", round(d, 4), basis=BASIS_HEURISTIC,
                  note=f"背景 {bg:.0f} / 墨区 {ink:.0f}（相对值，取 95% 与 2% 分位）")


# ═══════════════════════════════════════════════════════════════════
# 四、不需要 ROI 的指标：置信度 / 尺寸 / 位置
# ═══════════════════════════════════════════════════════════════════

def ocr_confidence(lines: list[dict]) -> Metric:
    """OCR 置信度：取最低行置信度，不是平均值。

    ★ 为什么取最低：一段字里只要有一个字段识别得不可靠，整件就不能算过。
      平均值会把一个 0.3 的字段藏在九个 0.99 里面 —— 这正是最危险的漏检。
    """
    confs = [float(l.get("conf", 0)) for l in (lines or []) if l.get("conf") is not None]
    if not confs:
        return Metric("ocr_confidence", "OCR 最低置信度", None, basis=BASIS_DERIVED,
                      note="没有识别结果")
    lo = min(confs)
    # ★ 不给 grade：模型置信度不是物理量，标准里没有这一项。
    return Metric("ocr_confidence", "OCR 最低置信度", round(lo, 4), basis=BASIS_DERIVED,
                  warn=0.85, fail=0.70,
                  note=f"最低 {lo:.3f} / 均 {float(np.mean(confs)):.3f} / {len(confs)} 行")


def char_height_cv(lines: list[dict]) -> Metric:
    """字符高度一致性：**同一行内**各字符框高度的变异系数（CV）。

    喷头倾斜、喷码距离变化，会让字符忽大忽小。CV 直接反映这个。

    ★ 必须按行分组算（2026-12-09 实测修正）：
      一个喷码件上往往有好几行字（日期一行、批号一行、净含量一行），
      行与行之间字号本来就不一样。把 155 个框混在一起算 CV，
      得到的 1.047 反映的是「有多行字」，不是「行内不齐」—— 完全错。

      分组方法：按框的 y 中心聚类，间隔超过中位高度 0.6 倍算换行。

    ★ 无标准依据，是工程表征量。别写成「符合 XXX 标准」。
    """
    boxes = [l.get("box") for l in (lines or []) if l.get("box")]
    parsed: list[tuple[float, float, float]] = []   # (y中心, 高度, 宽度)
    for b in boxes:
        try:
            arr = np.array(b, dtype=float).reshape(-1, 2)
            y0, y1 = float(arr[:, 1].min()), float(arr[:, 1].max())
            x0, x1 = float(arr[:, 0].min()), float(arr[:, 0].max())
            parsed.append(((y0 + y1) / 2.0, y1 - y0, x1 - x0))
        except Exception:
            continue
    if len(parsed) < 2:
        return Metric("char_height_cv", "字符高度一致性", None, basis=BASIS_HEURISTIC,
                      note="需要至少 2 个字符框")

    parsed.sort(key=lambda t: t[0])
    heights = [p[1] for p in parsed]
    med_h = float(np.median(heights))
    if med_h <= 1e-6:
        return Metric("char_height_cv", "字符高度一致性", None, basis=BASIS_HEURISTIC,
                      note="字符高度为零")

    # 按行分组
    rows: list[list[float]] = []
    cur: list[float] = [parsed[0][1]]
    cur_y = parsed[0][0]
    gap = max(2.0, med_h * 0.6)
    for cy, h_, _w in parsed[1:]:
        if abs(cy - cur_y) > gap:
            rows.append(cur)
            cur = [h_]
            cur_y = cy
        else:
            cur.append(h_)
            cur_y = (cur_y * (len(cur) - 1) + cy) / len(cur)
    rows.append(cur)

    # 只对「像一行字」的组算（≥3 个框），再按行内 CV 取最差的一行
    cvs: list[float] = []
    for r in rows:
        if len(r) < 3:
            continue
        m = float(np.mean(r))
        if m <= 1e-6:
            continue
        cvs.append(float(np.std(r) / m))
    if not cvs:
        return Metric("char_height_cv", "字符高度一致性", None, basis=BASIS_HEURISTIC,
                      note=f"{len(parsed)} 个框但没有一行凑够 3 个，无法判断行内一致性")

    worst = max(cvs)
    # 取最差那一行：只要有一行字歪了，这件就不齐
    score = max(0.0, min(1.0, 1.0 - worst))
    # ★ 不给 grade：纯工程表征量，无标准依据。
    return Metric("char_height_cv", "字符高度一致性", round(score, 4), basis=BASIS_HEURISTIC,
                  warn=0.90, fail=0.75,
                  note=f"最差一行 CV = {worst:.3f}（{len(rows)} 行中 {len(cvs)} 行有效，越高越一致）")


def position_offset(lines: list[dict], ref_box: dict | None = None) -> Metric:
    """位置偏移：整段文字的包围盒相对参考位置的偏移（像素）。

    喷码位置漂移是最常见的「打歪了」。需要参考位置：
    - 有 `ref_box`（配准时学到的标准位置）→ 算绝对偏移
    - 没有 → 返回 None，并在 missing 里写明「需要先标定参考位置」

    ★ 不做假的默认值。没有参考位置就是没有，不返回 0。
    """
    if not lines:
        return Metric("position_offset", "位置偏移", None, basis=BASIS_DERIVED,
                      note="需要先用良品标定参考位置（未标定）")
    pts = []
    for l in lines:
        b = l.get("box")
        if not b:
            continue
        try:
            pts.append(np.array(b, dtype=float).reshape(-1, 2))
        except Exception:
            continue
    if not pts:
        return Metric("position_offset", "位置偏移", None, basis=BASIS_DERIVED,
                      note="需要先用良品标定参考位置（无字符框）")
    allp = np.vstack(pts)
    x0, y0 = float(allp[:, 0].min()), float(allp[:, 1].min())
    x1, y1 = float(allp[:, 0].max()), float(allp[:, 1].max())
    cur = {"x": (x0 + x1) / 2, "y": (y0 + y1) / 2}

    if not ref_box:
        return Metric("position_offset", "位置偏移", None, basis=BASIS_DERIVED,
                      note="需要先用良品标定参考位置（未标定）")

    dx = cur["x"] - float(ref_box.get("x", cur["x"]))
    dy = cur["y"] - float(ref_box.get("y", cur["y"]))
    dist = math.hypot(dx, dy)
    tol = float(ref_box.get("tol_px", 12) or 12)

    # ★ 这个指标的值「越小越好」，所以用 lower_is_better，阈值直接给容差。
    score = max(0.0, min(1.0, 1.0 - dist / (tol * 3)))
    # ★ 不给 grade：位置偏移属「标识位置规范」，不是印制质量分项。
    return Metric("position_offset", "位置偏移", round(dist, 2), "px", BASIS_DERIVED,
                  warn=tol, fail=tol * 2, lower_is_better=True,
                  note=f"dx={dx:+.1f} dy={dy:+.1f}，容差 {tol:.0f}px")


def barcode_grade(grade: float | None, detail: str = "") -> Metric:
    """条码可读性。给的是 **Barcode Grading 的近似值**，不是 ISO Verification。

    ★ 2026-12-09 修订，说清两件事的区别（依据 Cognex DM475V 手册与 Omron VHV5 技术说明）：

      ISO Barcode Verification —— 要 NIST 可追溯灰阶校准卡 + 固定照明几何，
                                  可作合规证据、可交客户验收
      Barcode Grading          —— **用同一套 ISO 分级算法**，但不要求校准，
                                  用于内部质量控制与趋势监控，不能当合规证据

    所以条码这一项我们**可以给 A–F**，但口径是 Grading。
    前提是逐扫描线算 SC/MOD/EC/Defects/Decode —— 目前只做了 Decode 的近似，
    其余分项还没实现，所以现在的等级只反映"能不能稳定解出"，不是完整分级。
    """
    if grade is None:
        return Metric("barcode_grade", "条码可读性", None, basis=BASIS_DERIVED,
                      note="未检出条码或未启用条码模块",
                      iso_ref="ISO/IEC 15416 / 15415 的 Decodability 分项（近似）",
                      claimable="未测")
    return Metric("barcode_grade", "条码可读性", round(float(grade), 3), basis=BASIS_DERIVED,
                  grade=grade_from_ratio(float(grade), (0.3, 0.5, 0.7, 0.85)),
                  warn=0.70, fail=0.45,
                  note=detail or "内部 Grading（近似 Decodability），非 ISO Verification",
                  iso_ref="ISO/IEC 15416 / 15415 的 Decodability 分项（近似）",
                  claimable=("可以说「内部分级（Barcode Grading）」，"
                             "不能说「ISO 验证通过」。SC/MOD/EC/Defects/静区尚未实现；"
                             "要合规证据必须用 NIST 校准过的验码器"))


# ═══════════════════════════════════════════════════════════════════
# 五、组装
# ═══════════════════════════════════════════════════════════════════

def evaluate(gray: np.ndarray | None = None,
             roi=None,
             lines: list[dict] | None = None,
             ref_box: dict | None = None,
             barcode: dict | None = None,
             enable: list[str] | None = None,
             auto_roi: bool = True,
             scenario: str = "",
             substrate: str = "") -> QualityReport:
    """算一份体检单。

    enable 为 None 表示能算的都算。给了列表就只算列表里的 key。

    ## scenario（行业场景）

    给了就按该行业的业内门槛判（见 ACCEPT_THRESHOLDS）：
    `retail` C 级 / `pharma` C 级 / `premium` B 级 / `export` A 级 / `udi` B 级。
    不给就只出等级、不做达标判定。

    ## substrate（材质口径）

    `print`（纸/塑料印刷）或 `dpm`（金属激光刻印/点刻）。留空则自动判断。

    ★ 这个参数不是装饰。ISO/IEC 15415 是为「黑墨印白纸」写的，
      金属上的激光刻印必须按 ISO/IEC TR 29158（DPM）口径评，
      用 15415 算出来的数在技术上没有意义。
      所以报告里会明确标出用的是哪套口径。

    ## auto_roi（默认开，别关）

    没给 roi 时自动找字符区域。**找不到就不算图像类指标**，
    并在 missing 里写明原因。

    ★ 2026-12-09 实测教训：关掉 auto_roi 对整张 1209×1612 原图硬算，
      三张样品（含已知看不清的金属刻印）全部 A 级满分。
      因为图里 90% 是背景，分位数统计被背景支配 —— 测的根本不是字。
      这种"全绿"的报告比报错危险得多。

    有几条指标不像素计算（置信度/字符框/条码），它们只依赖 OCR 结果，
    不受 ROI 影响，照常算。
    """
    want = set(enable) if enable else None
    rep = QualityReport()
    rep.scenario = scenario
    rep.substrate = substrate or (detect_substrate(gray) if gray is not None else "print")

    def on(k: str) -> bool:
        return want is None or k in want

    pixel_keys = ["contrast_pcs", "edge_sharpness", "stroke_continuity",
                  "ink_density", "illumination_level"]
    need_pixels = any(on(k) for k in pixel_keys)

    eff_roi = roi
    roi_reason = ""
    roi_source = ""

    # ★ ROI 优先级：调用方指定 > OCR 字符框 > 自动定位
    # OCR 的框是检测网络给的，比任何图像启发式都可靠。
    # 有 OCR 结果却还去猜框，属于自找误判。
    if need_pixels and gray is not None:
        if eff_roi is not None:
            roi_source = "指定"
        else:
            boxes = [l.get("box") for l in (lines or []) if l.get("box")]
            pts = []
            for b in boxes:
                try:
                    pts.append(np.array(b, dtype=float).reshape(-1, 2))
                except Exception:
                    continue
            if pts:
                allp = np.vstack(pts)
                x0, y0 = float(allp[:, 0].min()), float(allp[:, 1].min())
                x1, y1 = float(allp[:, 0].max()), float(allp[:, 1].max())
                pad = max(2.0, (x1 - x0) * 0.06)
                h_img, w_img = gray.shape[:2]
                eff_roi = (max(0, int(x0 - pad)), max(0, int(y0 - pad)),
                           int(min(w_img, x1 + pad) - max(0, x0 - pad)),
                           int(min(h_img, y1 + pad) - max(0, y0 - pad)))
                roi_source = "OCR 字符框"
        if eff_roi is None and auto_roi:
            eff_roi, ink_ratio = auto_text_region(gray)
            if eff_roi is None:
                roi_reason = ("定位不到可信的字符区域"
                              "（图上找不到「同一行、高度一致的一排块」；金属结构件/强反光常见）")
            else:
                roi_source = "自动定位"
                if ink_ratio < 1e-4:
                    roi_reason = f"自动定位到的区域字符占比极低（{ink_ratio:.4%}），结果可能不可信"

    def pixel_metric(fn, key, label):
        """没定位到字符区域时，返回一条 value=None 的指标并写明原因。"""
        if roi_reason and eff_roi is None:
            return Metric(key, label, None, basis=BASIS_DERIVED, note=roi_reason)
        m = fn(gray, eff_roi)
        if roi_reason:
            m.note = (m.note + "；⚠ " + roi_reason).strip("；")
        return m

    if on("contrast_pcs"):
        rep.add(pixel_metric(contrast_pcs, "contrast_pcs", "印刷对比度 PCS"))
    if on("edge_sharpness"):
        rep.add(pixel_metric(edge_sharpness, "edge_sharpness", "边缘锐度"))
    if on("stroke_continuity"):
        rep.add(pixel_metric(stroke_continuity, "stroke_continuity", "笔画连续性"))
    if on("ink_density"):
        rep.add(pixel_metric(ink_density, "ink_density", "载墨量"))
    if on("illumination_level"):
        # ★ 这条专门抓光源老化。上面几个都是相对量，等比压暗时全都不动。
        #
        # ★★ 特殊处理：**不依赖字符定位**。
        #    定位失败时其它指标只能给 na，但"光有多亮"跟找没找到字无关 ——
        #    整张图的背景亮度照样能测。
        #    2026-12-09 实测：走上面那条通用路径时，三张样品全 na，
        #    光源老化完全测不出来。这条指标存在的唯一目的就是抓光源老化，
        #    结果自己被 ROI 门槛挡住，等于白做。
        m_illum = illumination_level(gray, eff_roi)
        if m_illum.value is None and eff_roi is not None:
            # 指定/OCR 框太小之类，退回整图测
            m_illum = illumination_level(gray, None)
            if m_illum.value is not None:
                m_illum.note = m_illum.note + "；ROI 不可用，改用整图"
        rep.add(m_illum)
    if on("ocr_confidence"):
        rep.add(ocr_confidence(lines or []))
    if on("char_height_cv"):
        rep.add(char_height_cv(lines or []))
    if on("position_offset"):
        rep.add(position_offset(lines or [], ref_box))
    if on("barcode_grade"):
        rep.add(barcode_grade((barcode or {}).get("grade"),
                              (barcode or {}).get("detail", "")))

    # DPM 口径提示：金属件上套 15415 是业内明确的错
    if rep.substrate == "dpm":
        for m in rep.metrics:
            if m.key == "contrast_pcs" and m.iso_ref:
                m.iso_ref = "ISO/IEC TR 29158 单元对比度 CC（DPM 口径，金属件该走这条）"
                m.claimable = ("金属/激光刻印件：应报 DPM 等级并注明照明角度；"
                               "误用 ISO 15415 的数值在技术上没有意义")

    return rep.finish()


# ═══════════════════════════════════════════════════════════════════
# 六、趋势：单帧不够，要看走势
# ═══════════════════════════════════════════════════════════════════

def trend(series: list[float], window: int = 20) -> dict:
    """滑动均值 + 斜率。

    喷码质量是**渐变失效**：喷头慢慢堵、墨慢慢少。单帧看不出来，
    但 20 件的滑动均值会先掉下来。这才是能提前预警的信号。

    斜率为负 → 在退化，比当前值本身更值得报警。
    """
    vals = [v for v in (series or []) if v is not None]
    if len(vals) < 3:
        return {"n": len(vals), "mean": None, "slope": None, "verdict": "na"}
    w = min(window, len(vals))
    recent = vals[-w:]
    mean = float(np.mean(recent))
    x = np.arange(len(vals), dtype=float)
    # 最小二乘斜率（对全序列）
    try:
        slope = float(np.polyfit(x, np.array(vals, dtype=float), 1)[0])
    except Exception:
        slope = None
    v = "ok"
    if mean is not None and slope is not None and slope < -0.002:
        v = "warn"
    if mean is not None and slope is not None and slope < -0.006:
        v = "fail"
    return {"n": len(vals), "mean": round(mean, 4),
            "slope": None if slope is None else round(slope, 5),
            "window": w, "verdict": v}


# ═══════════════════════════════════════════════════════════════════
# 七、等级能力模型：不是"全都出不了"，是分开算的
# ═══════════════════════════════════════════════════════════════════

class GradingMode(str, Enum):
    """我们能出到什么程度的"等级"。

    这是 2026-12-09 修订的。原来的说法是「我们物理上出不了等级」，
    **那个说法不准确**，会让我们白白放弃一块本来能做的生意。

    康耐视官方文档（Cognex DM475V Manual）把条码质量分成两件不同的事：

      |            | ISO Barcode Verification | Barcode Grading |
      |------------|--------------------------|-----------------|
      | 分级算法    | 用 ISO 算法              | **用同一套 ISO 算法** |
      | 真实校准    | **必须**                 | **不需要**       |
      | 固定照明几何 | **必须**                 | 不强制            |
      | 用途        | 对外交付、法规、贸易伙伴   | 内部质量控制、趋势监控 |
      | 报告性质    | 可作为合规证据            | **不能**作为合规证据 |

    欧姆龙 VHV5 技术说明里的原话更直白：
      「If the application is for internal quality control purposes,
        Barcode Grading should suffice.」

    所以正确的回答是：**大部分场景能出，少数场景出不了。**
    """

    VERIFICATION = "verification"   # 严格 ISO 验证，可作为合规证据
    GRADING = "grading"             # 标准算法分级，内部质控用，不是合规证据
    TREND_ONLY = "trend_only"       # 只能出相对趋势，连分级都不该叫
    NONE = "none"                   # 什么都出不了


@dataclass
class GradeCapability:
    """针对某一类对象，我们能出到什么程度。"""

    mode: GradingMode
    what: str                        # 能出什么
    cannot: str                      # 不能出什么
    condition: str = ""              # 需要什么条件才能升级到上一档
    claim: str = ""                  # 对外该怎么讲
    # ★ 分清两件事，别混：
    #   `basis_ref`        = 这个**对象分类**的标准出处（前三类各有一份 ISO 文件）
    #   `level_is_from_iso`= "能出到什么程度"这个**判断**是不是标准原文直接写的
    #   —— 目前四类都是 False。ISO 文件只定义怎么给码分级，
    #      没有哪份文件写"某类软件能出 Grading 但不能出 Verification"。
    #      那个程度判断是我们根据"要不要校准"推理出来的，不是标准原文。
    basis_ref: str = ""
    level_is_from_iso: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


# 一维码：能出 Grading，出不了 Verification
_ONED = GradeCapability(
    mode=GradingMode.GRADING,
    what="按 ISO 15416 的 8 项参数算分并给 A–F（SC/MOD/EC/Defects/Decode 等，"
         "前提是逐扫描线实现，目前只做了 Decode 近似）",
    cannot="不能作为合规证据。Symbol Contrast 与孔径在未校准状态下不成立，"
           "所以对外只能说「内部分级」，不能说「ISO 验证通过」",
    condition="配标准红光条光 + 灰阶校准卡 + 固定几何，再做重复性验证",
    claim="内部分级（Barcode Grading），不是 ISO Verification",
    basis_ref="ISO/IEC 15416（分级方法）+ ISO/IEC 15426-1（验证器精度）",

)

# 二维码：同上，且更依赖 5 像素/模块的分辨率
_TWOD = GradeCapability(
    mode=GradingMode.GRADING,
    what="按 ISO 15415 的 7 项参数算分并给 A–F（前提是分辨率 ≥5 像素/模块）",
    cannot="未校准时 SC / 调制比的物理单位不成立；不足 5 像素/模块时**任何等级都无效**",
    condition="分辨率达标 + 灰阶校准卡 + 四向 45° 打光",
    claim="内部分级（Barcode Grading），不是 ISO Verification",
    basis_ref="ISO/IEC 15415（8 项参数）+ ISO/IEC 15426-2（验证器精度）",

)

# 金属激光刻印：**只有这一条连 Grading 都不能叫**
_DPM = GradeCapability(
    mode=GradingMode.TREND_ONLY,
    what="只能出单元对比度、连续性等相对指标与趋势",
    cannot="**不能叫 DPM 等级**。ISO/IEC TR 29158 要求四种规定的照明几何"
           "（30°/45°/90°/半球），照明角度不同等级差一整档；"
           "我们只有一种未知角度，出的数无法复现",
    condition="必须按 TR 29158 配四向光源并写明照明角度，才可能升级为 Grading",
    claim="金属件只出相对趋势，等级要走 DPM 验码器",
    basis_ref="ISO/IEC TR 29158（DPM 分级，规定四种照明几何）",

)

# 只有字符（无条码）：字符侧没有分级标准，所以两边都只到 Grading 以下
_TEXT = GradeCapability(
    mode=GradingMode.TREND_ONLY,
    what="PCS 对比度（ISO 30116 口径）+ 笔画连续性 + 趋势",
    cannot="**ISO 30116 是物理测量标准，不是分级标准** —— 它给的是三个维度的"
           "合格/需关注/不合格判定，没有 A–F。任何声称「字符 A–F 等级」的都是自创",
    condition="无。字符侧不存在公认的 A–F 分级体系",
    claim="字符只出多维指标与趋势，不出等级 —— 因为行业里就没有这个等级",
    basis_ref="ISO/IEC 30116（测量标准，无分级体系）",

)


# ── 标准术语的地位（这条区别容易搞错，写死在代码里）──────────────
#   "Verification" 是 ISO/IEC 15416 / 15415 明文定义的测量过程，
#   配套的 ISO/IEC 15426-1/-2 还规定了**验证器这台仪器本身**的精度要求。
#
#   "Grading" **不是 ISO 定义的术语**，是 Cognex / Omron 这些厂商
#   为了区分"要不要校准"而用的口语。所以对外绝不能写
#   "符合 ISO Grading 标准" —— 那句话不存在。
TERM_STATUS = {
    "verification": {
        "in_iso": True,
        "refs": ["ISO/IEC 15416", "ISO/IEC 15415", "ISO/IEC 15426-1/-2"],
        "note": "ISO 明文定义的测量过程；验证器本体的精度由 15426 规定",
    },
    "grading": {
        "in_iso": False,
        "refs": [],
        "note": "不是 ISO 术语，是厂商口径。别说「符合 ISO Grading 标准」",
    },
}


def grade_capability(substrate: str = "print",
                     has_barcode: bool = True,
                     barcode_is_2d: bool = False) -> GradeCapability:
    """这个对象我们能出到什么程度的等级。

    ★ 这是对客户最常问那句话的**准确**回答：
      「你们能出 A–F 等级吗？」
      → 「分情况：条码能出内部分级，金属刻印和纯字符不能。
          但哪一种都不是能拿去当合规证据的那种。」
    """
    if substrate == "dpm":
        return _DPM
    if not has_barcode:
        return _TEXT
    return _TWOD if barcode_is_2d else _ONED


def explain_grading(only: str = "") -> list[GradeCapability]:
    """列出四类对象的等级能力，供 CLI / 文档直接输出。"""
    table = {"oned": _ONED, "twod": _TWOD, "dpm": _DPM, "text": _TEXT}
    if only and only in table:
        return [table[only]]
    return [_ONED, _TWOD, _DPM, _TEXT]


def illumination_level(gray: np.ndarray, roi=None) -> Metric:
    """照明水平：ROI 内**背景**（纸上空白处）的绝对灰度。

    ## 为什么必须有这一条

    ★ 2026-12-09 实测发现的问题：把一张良品整体压暗 25%
      （均值 196.9 → 147.3，模拟光源老化），**八维指标没有一个动**。

      原因很清楚：PCS 是 (light-dark)/light 的**比值**，整体等比压暗时
      分子分母同时变小，比值不变。锐度、连续性、载墨量同理都是相对量。

      后果很严重：**光源慢慢老化，所有指标都不报警，直到彻底看不见才出事。**
      而这恰恰是工业现场最常见的漂移来源（LED 光衰、灯罩积灰）。

    ## 做法

    取 ROI 里偏亮的那部分（背景，不取字符）的灰度中位数。
    这个数直接反映"照到工件上的光有多亮"，会随光源老化单调下降。

    ★ 这是**绝对量**，跨设备不可比（不同相机、不同曝光、不同材质都不同）。
      只能跟**同一台设备的基线**比。这不是缺陷，是这类指标的定义 ——
      验码器也是靠校准卡把绝对值锚定到物理基准，我们没校准卡，
      所以只能自比。但"自比"已经足够发现光源衰减。
    """
    g = _to_gray(gray)
    if g is None or g.size == 0:
        return Metric("illumination_level", "照明水平", None, basis=BASIS_HEURISTIC,
                      note="缺图像")
    r = _crop(g, roi)
    if r.size < 16:
        return Metric("illumination_level", "照明水平", None, basis=BASIS_HEURISTIC,
                      note="ROI 太小")
    # 背景取 60–95 分位的中位数：避开字符（暗）也避开镜面高光（最亮的 5%）
    hi = r[(r >= np.percentile(r, 60)) & (r <= np.percentile(r, 95))]
    level = float(np.median(hi)) if hi.size else float(np.percentile(r, 80))
    return Metric("illumination_level", "照明水平", round(level, 1), "gray",
                  basis=BASIS_HEURISTIC, equipment_only=True,
                  note=f"背景灰度 {level:.0f}/255（绝对量，只能跟本机基线比）")
