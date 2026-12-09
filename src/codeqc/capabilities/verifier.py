"""验码器对接：把「谁能出 A–F 等级」这件事在代码里写清楚。

## 为什么单独一个模块

被问过一句很关键的话：「标定验码器是不是又有个要对接的硬件？还是只是 API？」

这个问题背后是一个真实的混淆：**"验码器"和"读码器"是两种东西**，
而且买家会以为"对接了验码器 = 我们能出等级"。这两件事必须分开建模，
否则文档写一套、代码干一套，交付时变成纠纷。

## 三条路径（对应 docs/VERIFIER-INTEGRATION.md）

| 路径 | 需要硬件 | 谁出等级 | 枚举值 |
|---|---|---|---|
| 不接（现状） | 否 | 都不出 | `none` |
| 导入验码器报告（文件/接口） | **否** | 验码器出，我们只对账 | `report_import` |
| 直连验码器（串口/TCP） | **是** | 验码器出，我们只收 | `hardware_direct` |

## ★ 铁律

**这个模块永远不产出 A–F 等级。** 只做两件事：
1. 把外部（验码器）给的等级接进来，标清来源
2. 把我们的相对指标和外部等级对账

代码里 `GradeSource` 枚举没有 `codeqc` 这个值，就是为了让
"我们自己出等级"这件事**连写都写不出来**。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


# ═══════════════════════════════════════════════════════════════════
# 一、等级来源（枚举里故意没有 codeqc）
# ═══════════════════════════════════════════════════════════════════

class GradeSource(str, Enum):
    """A–F 等级是谁出的。

    ★ 没有 `CODEQC` 成员，这是刻意的。我们出不了等级，见模块 docstring 第 4 节。
    """

    VERIFIER_HARDWARE = "verifier_hardware"   # 硬件验码器（DataMan 475V / REA VeriCube…）
    VERIFIER_REPORT = "verifier_report"       # 验码器导出的报告（CSV/PDF）人工或导入
    CUSTOMER_QMS = "customer_qms"             # 客户 MES/QMS 里的记录
    MANUAL = "manual"                         # 工程师手工录入
    UNKNOWN = "unknown"                       # 来源不明，不许当成可信


class IntegrationMode(str, Enum):
    """三条对接路径。"""

    NONE = "none"                     # 什么都不接（当前默认）
    REPORT_IMPORT = "report_import"   # 纯软件：导报告，不买硬件
    HARDWARE_DIRECT = "hardware_direct"   # 接硬件：串口/TCP/DMCC


NEEDS_HARDWARE = {
    IntegrationMode.NONE: False,
    IntegrationMode.REPORT_IMPORT: False,
    IntegrationMode.HARDWARE_DIRECT: True,
}


# ═══════════════════════════════════════════════════════════════════
# 二、验码器接口能力
# ═══════════════════════════════════════════════════════════════════

class VerifierInterface(str, Enum):
    """验码器对外能怎么接。按实现难度从低到高排。"""

    FILE_EXPORT = "file_export"     # USB 存 CSV/PDF，扫目录读。**零协议风险，先做这个**
    RS232 = "rs232"                 # 串口，老产线最常见
    TCP = "tcp"                     # 以太网，最灵活
    DMCC = "dmcc"                   # Cognex 私有命令集，不通用
    HID_KB = "hid_keyboard"         # 模拟键盘，只能拿文本拿不到分项


@dataclass
class VerifierDevice:
    """一台验码器的描述。不是驱动，只是元信息 —— 驱动按接口单独实现。"""

    model: str = ""
    vendor: str = ""
    interface: VerifierInterface = VerifierInterface.FILE_EXPORT
    standards: tuple[str, ...] = ()     # 它能出哪些标准的等级
    needs_calibration: bool = True      # 恒为 True，留字段是为了提醒
    note: str = ""

    def to_dict(self) -> dict:
        return {
            "model": self.model, "vendor": self.vendor,
            "interface": self.interface.value,
            "standards": list(self.standards),
            "needs_calibration": self.needs_calibration,
            "note": self.note,
        }


# ═══════════════════════════════════════════════════════════════════
# 三、外部等级记录
# ═══════════════════════════════════════════════════════════════════

@dataclass
class ExternalGrade:
    """一条来自外部的等级记录。

    `grade` 是可以对外交付的那个数。`source` 必须标明是谁出的 ——
    来源不明的等级一律降到 UNKNOWN，不许当可信证据用。
    """

    grade: float                       # 0.0–4.0
    letter: str                        # A/B/C/D/F
    source: GradeSource
    standard: str = ""                 # ISO/IEC 15415 / 15416 / TR 29158
    illumination: str = ""             # ★ DPM 必须写照明角度（30Q / 90 / D）
    sample_id: str = ""                # 对应哪件/哪批
    calibrated_at: str = ""            # 上次校准时间，空=未知
    note: str = ""

    @property
    def trustworthy(self) -> bool:
        """这条记录能不能拿去对外说明。

        三个必要条件：来源明确、标准明确、校准时间可知。
        缺任一条件就只能当参考，不能当证据。
        """
        return (self.source != GradeSource.UNKNOWN
                and bool(self.standard)
                and bool(self.calibrated_at)
                and self.grade is not None)

    def to_dict(self) -> dict:
        d = {
            "grade": self.grade, "letter": self.letter,
            "source": self.source.value, "standard": self.standard,
            "illumination": self.illumination, "sample_id": self.sample_id,
            "calibrated_at": self.calibrated_at, "note": self.note,
        }
        d["trustworthy"] = self.trustworthy
        return d


# ═══════════════════════════════════════════════════════════════════
# 四、对账
# ═══════════════════════════════════════════════════════════════════

@dataclass
class ReconcileResult:
    """我们的相对趋势 vs 外部绝对等级的对照结果。

    这是接了验码器之后唯一真正有价值的产出：
    如果两边趋势对得上，说明我们的指标设计站得住；
    对不上，说明我们的指标有问题，得改。**不是拿来吹的，是拿来验自己的。**
    """

    pairs: int = 0
    agreement: float | None = None      # 同向变动比例 0–1
    our_series: list[float] = field(default_factory=list)
    ext_series: list[float] = field(default_factory=list)
    verdict: str = "insufficient"       # insufficient / consistent / inconsistent
    note: str = ""

    def to_dict(self) -> dict:
        return {"pairs": self.pairs, "agreement": self.agreement,
                "verdict": self.verdict, "note": self.note,
                "our_series": self.our_series, "ext_series": self.ext_series}


MIN_PAIRS = 8   # 少于这个对数就别下结论，统计上没意义


def reconcile(ours: list[float], externals: list[float]) -> ReconcileResult:
    """对账：我们的指标序列 vs 验码器等级序列，看趋势是否同向。

    ★ 样本少于一 MIN_PAIRS 对时明确返回 insufficient，不给一个好看的数糊过去。
      8 对是最低线，真要建换算关系，业内经验是几十对起步。
    """
    n = min(len(ours or []), len(externals or []))
    res = ReconcileResult(pairs=n)
    if n < MIN_PAIRS:
        res.verdict = "insufficient"
        res.note = (f"只有 {n} 对样本，少于 {MIN_PAIRS} 对不下结论。"
                    f"建立换算关系通常需要几十对。")
        return res

    a, b = list(ours[:n]), list(externals[:n])
    res.our_series, res.ext_series = a, b

    same = 0
    total = 0
    for i in range(1, n):
        da = a[i] - a[i - 1]
        db = b[i] - b[i - 1]
        if da == 0 or db == 0:
            continue
        total += 1
        if (da > 0) == (db > 0):
            same += 1

    if total == 0:
        res.verdict = "insufficient"
        res.note = "两组序列都没有变动，无法判断同向性"
        return res

    res.agreement = round(same / total, 3)
    if res.agreement >= 0.75:
        res.verdict = "consistent"
        res.note = f"同向率 {res.agreement:.0%}，两边趋势一致"
    elif res.agreement >= 0.5:
        res.verdict = "weak"
        res.note = f"同向率 {res.agreement:.0%}，只算弱相关，不足以建换算表"
    else:
        res.verdict = "inconsistent"
        res.note = (f"同向率只有 {res.agreement:.0%}，两边趋势不一致 —— "
                    f"这说明我们的指标设计有问题，应当改指标，不是改说法")
    return res


# ═══════════════════════════════════════════════════════════════════
# 五、对外话术（代码里也放一份，避免文案和实现走偏）
# ═══════════════════════════════════════════════════════════════════

def describe_capability(mode: IntegrationMode = IntegrationMode.NONE) -> dict:
    """按当前对接模式，老实说明「等级是谁出的」。

    给界面/文档/商谈用，一处定义，多出引用，防止不同地方说法不一。
    """
    # ★ 2026-12-09 修订：原来这里写死 we_produce_grade=False。
    #   **那个判断不准确**，会让我们白白放弃一块本来能做的生意。
    #   康耐视官方把两件事分开：
    #     ISO Barcode Verification —— 要 NIST 校准，可作合规证据
    #     Barcode Grading           —— 同一套 ISO 算法，**不要求校准**，内部质控用
    #   所以条码我们确实能出「内部分级」，只是不能叫「ISO 验证」。
    #   细分见 quality.py 的 GradingMode / grade_capability()。
    common = {
        "we_produce_grade": "partial",   # 条码能出内部分级；DPM/纯字符不能
        "grade_owner": "条码：我们出内部分级；合规等级：验码器",
        "why_not": ("可作合规证据的那种等级（ISO Verification）要求固定光学几何"
                    "（D65/45° 照明、660/890nm 波长、0.125–0.25mm 孔径）"
                    "＋ NIST 可追溯灰阶校准卡。我们用产线相机，这些不满足；"
                    "但同一套分级算法算出的内部 Grading 是能出的，只是不能拿去验收。"),
    }
    if mode == IntegrationMode.HARDWARE_DIRECT:
        return {**common,
                "mode": mode.value,
                "needs_hardware": True,
                "hardware_hint": "需要一台验码器（Cognex DataMan 475V / REA VeriCube 等），"
                                 "几万到十几万，且必须定期校准",
                "what_we_do": "接收验码器等级并回填到件级记录，做趋势对账",
                "claim": "等级由验码器出具，我们负责归档与对账"}
    if mode == IntegrationMode.REPORT_IMPORT:
        return {**common,
                "mode": mode.value,
                "needs_hardware": False,
                "hardware_hint": "不需要新硬件 —— 用客户已有的验码器报告（CSV/PDF）",
                "what_we_do": "导入验码器报告，按批次与我们的相对指标对账",
                "claim": "等级来自客户已有验码器的报告，我们负责对账"}
    return {**common,
            "mode": IntegrationMode.NONE.value,
            "needs_hardware": False,
            "hardware_hint": "不接任何验码器",
            "what_we_do": "条码出内部分级（Grading）+ 八维指标 + 趋势；"
                          "金属刻印与纯字符只出趋势",
            "claim": "条码能给内部分级（不能当合规证据）；金属与字符只给趋势。"
                     "但「每件都在算、掉了就报警」这件事，验码器做不到"}
