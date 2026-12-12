"""质量量化能力单元：把八维指标接进流水线。

## 之前缺了什么

`capabilities/quality.py` 早就算得出八维指标，也能出 ISO 分级，
但它**只是一个计算库，没有作为能力单元接入流水线**。

结果是：界面上有"指标态势"，但真实跑流程时八维指标根本不被计算。
（`quality.py` 被 import 的唯一地方是 `camera.py` 里借用了 `imread_unicode`。）

这个模块把它补上。

## 600 件/分下的关键决定

### 1. 只算必要的，别全算

八维里有两类：
- **像素类**（对比度/锐度/连续性/载墨量）—— 要做图像运算，有成本
- **OCR 类**（置信度/高度一致性/位置偏移/条码）—— 只用已有结果，几乎免费

600 件/分时必须能选。默认全开（质量优先），但给出 `enable` 参数
让现场可以按需关掉像素类指标（比如只关心判定、不关心趋势时）。

### 2. 失败不能让判定失败

质量量化是**附加信息**，不是判定依据。
它算不出来（缺 ROI、缺 OCR 结果）时，判定该怎么走还怎么走，
只是这次没有体检单而已。

★ 这一点很重要：不能因为质量指标算失败，
  就把一件本来合格的产品判成 NG —— 那才是真正的损失。

### 3. 输出必须能直接进 SQLite 和 MES

`metrics` 输出扁平 dict（**不含等级项**，等级项单独放 `grades`），
这样：
- `record` 能直接累加到 `sum_metrics`
- `mes` 能原样放进报文
- `baseline` / `drift` 不用再转换

`barcode_grade` 是指标名不是等级项 —— 这个坑之前踩过
（导致载墨量/条码被当成等级项排除，实测过）。
"""

from __future__ import annotations

from ..capabilities import quality as Q
from .base import BaseCapability, Param


class Quality(BaseCapability):
    name = "quality"
    version = "0.1.0"

    def __init__(self):
        super().__init__()

    def schema(self) -> list[Param]:
        return [
            Param("scenario", "enum", "",
                  options=["", "retail", "pharma", "premium", "export", "udi"],
                  label="行业场景",
                  help="给了就按该行业门槛判达标（retail/pharma=C 级，"
                       "premium/udi=B 级，export=A 级）。不给只出等级",
                  group="判据"),
            Param("substrate", "enum", "",
                  options=["", "print", "dpm"],
                  label="材质口径",
                  help="print=纸/塑料印刷，dpm=金属激光刻印。"
                       "留空自动判断。**金属件必须走 dpm**，"
                       "用 15415 算金属刻印在技术上没有意义",
                  group="判据"),
            Param("enable", "string", "",
                  label="只算这几项",
                  help="留空=全算。填指标 key 用逗号分隔可只算部分，"
                       "例：contrast_pcs,ocr_confidence。"
                       "600 件/分下想省时间可以关掉像素类",
                  group="性能"),
            Param("auto_roi", "bool", True,
                  label="自动找字符区",
                  help="**建议别关**。关掉会对整张图硬算，"
                       "背景占多数时分位数统计被背景支配，"
                       "结果全是 A 级 —— 这种'全绿'比报错危险",
                  group="性能"),
            Param("ref_box", "string", "",
                  label="参考位置",
                  help="算位置偏移用，格式 x,y,w,h。不填则不算偏移",
                  group="判据"),
            Param("attach_to", "enum", "metrics",
                  options=["metrics", "standalone"],
                  label="输出方式",
                  help="metrics=合并进 inputs 的 metrics（默认，"
                       "让 record/mes 直接拿到）；"
                       "standalone=只作为独立输出",
                  group="输出"),
        ]

    def setup(self, params: dict, ctx: dict | None = None) -> None:
        errs = self.validate(params)
        if errs:
            from .base import CapabilityError
            raise CapabilityError("参数不合法：" + "；".join(errs), "E_BAD_PARAM")
        self._params = {p.key: params.get(p.key, p.default)
                        for p in self.schema()}
        self._ready = True

    def run(self, inputs: dict, params: dict, ctx: dict | None = None) -> dict:
        """算一份体检单，指标合并回 inputs["metrics"]。

        ★ 任何异常都不能让判定失败 —— 质量指标是附加信息。
        """
        img = inputs.get("image")
        gray = None
        if img is not None:
            try:
                gray = Q._to_gray(img)
            except Exception:
                gray = None

        # ROI：优先用上游定位给的，其次自动找
        roi = inputs.get("roi")
        auto_roi = bool(self._params.get("auto_roi", True))

        enable = None
        raw = str(self._params.get("enable") or "").strip()
        if raw:
            enable = [x.strip() for x in raw.split(",") if x.strip()]

        ref_box = None
        rb = str(self._params.get("ref_box") or "").strip()
        if rb:
            try:
                parts = [float(x) for x in rb.replace("，", ",").split(",")]
                if len(parts) == 4:
                    ref_box = {"x": parts[0], "y": parts[1],
                               "w": parts[2], "h": parts[3]}
            except ValueError:
                ref_box = None        # 格式不对就忽略，不影响判定

        # OCR 结果（可能来自上游 read 节点）
        lines = inputs.get("lines") or inputs.get("ocr_lines") or None
        barcode = inputs.get("barcode") or None

        try:
            rep = Q.evaluate(
                gray=gray, roi=roi, lines=lines, ref_box=ref_box,
                barcode=barcode, enable=enable, auto_roi=auto_roi,
                scenario=str(self._params.get("scenario") or ""),
                substrate=str(self._params.get("substrate") or ""),
            )
        except Exception as e:
            # ★ 算失败不等于产品不合格
            return {
                "ok": True,
                "quality_ok": False,
                "reason": "",
                "note": f"质量指标计算失败（不影响判定）：{e}",
                "metrics": inputs.get("metrics") or {},
            }

        # 扁平化成可直接入库/上报的形式
        metrics: dict[str, float] = {}
        grades: dict[str, float] = {}
        missing: list[str] = []
        for m in rep.metrics:
            if m.value is None:
                missing.append(m.label)
                continue
            metrics[m.key] = float(m.value)
            if m.grade is not None:
                # ★ 等级键必须是 `<指标名>_grade`，不能直接用指标名。
                #   用指标名会和 metrics 里的同名键互相覆盖，
                #   而且 record 的 is_grade_key() 正是按这个后缀判断的。
                #   实测踩到：写成 grades["contrast_pcs"]，两处同名打架。
                grades[f"{m.key}_grade"] = float(m.grade)

        out: dict = {
            "ok": True,
            "metrics": metrics,
            "grades": grades,
            "substrate": rep.substrate,
            "scenario": rep.scenario,
            "missing": missing,
        }
        if rep.overall is not None:
            out["overall_grade"] = float(rep.overall)
            out["overall_letter"] = Q.to_letter(rep.overall)
        if rep.meets is not None:
            out["meets_threshold"] = bool(rep.meets)

        # 关键：合并回 inputs 的 metrics，让 record/mes 直接拿到
        if self._params.get("attach_to", "metrics") == "metrics":
            merged = dict(inputs.get("metrics") or {})
            merged.update(metrics)
            # 等级项单独放，不混进 metrics
            if grades:
                merged_g = dict(inputs.get("metric_grades") or {})
                merged_g.update(grades)
                out["metric_grades"] = merged_g
            out["metrics"] = merged
        else:
            out["metrics"] = metrics

        return out
