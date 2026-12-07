"""OCR 能力单元：PP-OCR 封装。

★ 核心结论（2026-12-07 实测，见 log/S2-ROI定位报告.md §10）：
  det_limit_side_len 是真正的速度旋钮，不是 ROI 裁切。
  640 vs 默认 960：A 图 36,141ms → 1,850ms（19.5×），命中率完全相同。

  所以本模块的默认值就是 640，并且不推荐随意调大。

设计要点：
1. 输入可以是整图，也可以是 ROI 裁切图 —— 定位不是必需的
2. 输出统一结构：文本行 + 框 + 置信度
3. 支持「字段提取」：给定正则/格式，把识别结果按字段切出来
   （这一条是解决 A 图「2025102118:34 CD1163」粘连问题的关键）
"""
from __future__ import annotations

import re
import time
from typing import Any

import numpy as np

from ..inference.base import InferenceError, create_backend
from .base import BaseCapability, CapabilityError, Param


class OCR(BaseCapability):
    name = "ocr"
    version = "0.1.0"

    def __init__(self):
        super().__init__()
        self._ocr = None

    def schema(self) -> list[Param]:
        return [
            Param("engine", "enum", "paddle", options=["paddle", "onnx", "null"],
                  label="推理后端",
                  help="paddle=现有实现（x86 已验证）；"
                       "onnx=ARM 板子用（需要自己导出模型，后处理未完成）；"
                       "null=不识别（测试流程用）",
                  group="引擎"),
            Param("det_model", "string", "",
                  label="检测模型路径",
                  help="engine=onnx 时必填：det.onnx 的路径",
                  group="引擎"),
            Param("rec_model", "string", "",
                  label="识别模型路径",
                  help="engine=onnx 时必填：rec.onnx 的路径",
                  group="引擎"),
            Param("lang", "enum", "ch", options=["ch", "en"],
                  label="语言",
                  help="ch=中英文混合；en=纯英文（更小更快，字典更少）",
                  group="识别"),
            Param("det_limit_side_len", "number", 640, 320, 2560, 32, "px",
                  label="检测输入长边",
                  help="OCR 检测时把图缩到长边不超过此值。"
                       "这是**最重要的速度参数**：640 比默认 960 快 5–19 倍且准确率不降。"
                       "字特别小时才调大到 960",
                  group="性能"),
            Param("use_angle_cls", "bool", True,
                  label="方向分类",
                  help="自动判断文字是否倒了（0/90/180/270 度）。有歪斜的开着",
                  group="识别"),
            Param("drop_score", "number", 0.5, 0.0, 1.0, 0.05, "",
                  label="识别置信度下限",
                  help="低于此置信度的结果被丢弃。漏字调小，噪声多调大",
                  group="识别"),
            Param("det_db_box_thresh", "number", 0.6, 0.0, 1.0, 0.05, "",
                  label="检测框阈值",
                  help="低于此值的文本框被丢弃。**漏掉字符时调小**（如 0.3）",
                  group="识别"),
            Param("det_db_unclip_ratio", "number", 1.5, 1.0, 3.0, 0.1, "",
                  label="文本框外扩",
                  help="检测框向外扩张的比例。字符被切一半时调大",
                  group="识别"),
            Param("fields", "string", "", 
                  label="字段规则",
                  help="可选。用 name=正则 的格式从结果中抽取字段，多个用分号分隔。"
                       "例：date=^20\\d{6};batch=CD\\d{4}",
                  group="字段"),
        ]

    def setup(self, params: dict, ctx: dict | None = None) -> None:
        errs = self.validate(params)
        if errs:
            raise CapabilityError("参数不合法：" + "；".join(errs), "E_BAD_PARAM")
        self._params = {p.key: params.get(p.key, p.default) for p in self.schema()}
        # ★ 通过推理后端工厂创建，不再直接 import paddleocr。
        #   这样换到 ARM 板子只需改 engine 参数，不用改这个文件。
        engine = self._params.get("engine", "paddle")
        opts = {
            "det_limit_side_len": self._params["det_limit_side_len"],
            "lang": self._params["lang"],
            "use_angle_cls": self._params["use_angle_cls"],
            "det_db_box_thresh": self._params["det_db_box_thresh"],
            "det_db_unclip_ratio": self._params["det_db_unclip_ratio"],
            "drop_score": self._params["drop_score"],
            "det_model": self._params.get("det_model", ""),
            "rec_model": self._params.get("rec_model", ""),
        }
        try:
            self._ocr = create_backend(engine, **opts)
        except InferenceError as e:
            raise CapabilityError(e.message, e.code)
        self._ready = True

    def run(self, inputs: dict, params: dict, ctx: dict | None = None) -> dict:
        img = inputs.get("image")
        if img is None:
            raise CapabilityError("缺少输入图像（image）", "E_NO_INPUT")
        if not isinstance(img, np.ndarray):
            raise CapabilityError(f"输入不是图像，收到 {type(img).__name__}", "E_BAD_INPUT")
        if img.size == 0:
            raise CapabilityError("输入图像为空", "E_EMPTY_INPUT")
        if self._ocr is None:
            self.setup({**self._params, **params})

        t0 = time.perf_counter()
        try:
            text_lines = self._ocr.run(img)
        except InferenceError as e:
            raise CapabilityError(e.message, e.code)
        except Exception as e:
            raise CapabilityError(f"OCR 执行失败：{e}", "E_OCR_FAILED", str(e))
        ms = (time.perf_counter() - t0) * 1000

        lines = [{"text": l.text, "conf": round(l.conf, 4), "box": l.box}
                 for l in text_lines]

        full_text = " ".join(l["text"] for l in lines)
        avg_conf = float(np.mean([l["conf"] for l in lines])) if lines else 0.0

        out = {
            "lines": lines,
            "text": full_text,
            "count": len(lines),
            "avg_conf": round(avg_conf, 4),
            "elapsed_ms": round(ms, 2),
        }

        # 字段抽取
        fields_expr = params.get("fields") or self._params.get("fields") or ""
        if fields_expr:
            out["fields"] = extract_fields(full_text, fields_expr)
        return out

    def teardown(self) -> None:
        if self._ocr is not None:
            try:
                self._ocr.close()
            except Exception:
                pass
        self._ocr = None
        self._ready = False

    def engine_info(self) -> dict:
        """当前用的什么推理后端。移植排查时看这个。"""
        if self._ocr is None:
            return {"backend": None}
        return self._ocr.info()


# ── 字段抽取：解决「2025102118:34 CD1163」粘连问题 ──────────
def extract_fields(text: str, expr: str) -> dict:
    """按 `name=正则;name2=正则` 的规则从文本中抽取字段。

    背景（实测）：PP-OCR 会把一行里的多个字段连成一串，空格丢失。
      「20251021 18:34 CD 1163」→ 识别成「2025102118:34 CD1163」

    所以在做字段校验前，必须先从粘连的文本里把字段「抠」出来。
    这一步是 OCV 判定的前提 —— 不知道哪个数字是批号，就没法判它对不对。

    设计取舍：
    - 用正则而不是位置切分，因为 OCR 输出的顺序不确定
    - 每个字段返回 None 表示没找到，交给下游判定
    """
    out: dict[str, Any] = {}
    if not expr:
        return out
    for part in expr.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, pattern = part.split("=", 1)
        name = name.strip()
        pattern = pattern.strip()
        try:
            m = re.search(pattern, text)
        except re.error:
            out[name] = {"error": f"正则无效: {pattern}"}
            continue

        if m:
            out[name] = m.group(0)
            continue

        # ★ 第一次没匹配上，再试一次「放宽形近字」。
        #
        # 这是实测抓出来的：样例图上的 DEMO 被 PP-OCR 识别成 DEM0
        # （字母 O → 数字 0），规则 sn=DEMO-SN-... 直接抽不出来。
        #
        # 点阵喷码、激光刻印里 O/0、I/1/l、S/5、B/8、Z/2 混淆是常态，
        # 不是"识别质量差"，是这类字符本身长得一样。
        #
        # 注意：返回的**永远是原文片段**，不是"修正后"的片段。
        # 否则会把 DEM0 报成 DEMO，掩盖真实的打印问题 ——
        # 我们只是"认得出来"，不是"替它改掉"。
        try:
            m2 = re.search(_loosen(pattern), text)
        except re.error:
            m2 = None
        out[name] = m2.group(0) if m2 else None
    return out


# ── 形近字容错 ────────────────────────────────────────────────
#
# 为什么需要：实测里样例图上的 DEMO 被 PP-OCR 识别成 DEM0
# （字母 O → 数字 0），规则 sn=DEMO-SN-... 直接抽不出来。
#
# 点阵喷码、激光刻印里 O/0、I/1/l、S/5、B/8、Z/2 混淆是常态。
# 这不是"识别质量差"，是这类字符本身长得就一样。
#
# 走过的两个弯路（都失败，记下来免得再踩）：
#   1. 归一化**文本**再匹配 → 文本里的 1 被归成 I，\d 就匹配不上数字了
#   2. 文本和规则都归一 → D 在 D0 组、0 在 O0 组，两组冲突，结果不稳定
#
# 现在：**只放宽规则，不动文本**。每个字面字符换成"可接受集合"。
_CONFUSABLE = [
    "O0",    # 字母 O / 数字 0
    "I1l",   # 大写 I / 数字 1 / 小写 l
    "S5",    # S / 5
    "B8",    # B / 8
    "Z2",    # Z / 2
    "G6",    # G / 6
    "Q0",    # Q / 0
]

_ALIAS: dict[str, str] = {}
for _grp in _CONFUSABLE:
    for _ch in _grp:
        _ALIAS[_ch] = _grp

# 正则元字符：一律原样保留，不能放宽
_META = set("^$.*+?{}[]()|\\")


def _loosen(pattern: str) -> str:
    """把规则里的字面字符放宽成"也接受形近字"。

    例：`DEMO` → `[DEM0][DEM0][DEM0M][O0]`
    这样 DEM0 和 DEMO 都能匹配上，返回的仍是原文片段。
    """
    out = []
    i, n = 0, len(pattern)
    while i < n:
        ch = pattern[i]

        # 转义序列整体保留（\d \w \s \. 等）
        if ch == "\\" and i + 1 < n:
            out.append(pattern[i:i + 2])
            i += 2
            continue

        # ★ 量词 {m,n} 必须整体跳过，判断要在"元字符保留"之前。
        #   第一版放在后面，`{` 先被 _META 分支截走，判断永远走不到。
        #   后果：{8} 里的 8 被放宽成 {[B8]}，量词失效，
        #   所有规则都匹配不上 —— 但正则编译不报错，极难发现。
        if ch == "{":
            j = pattern.find("}", i)
            if j != -1 and pattern[i + 1:j].replace(",", "").isdigit():
                out.append(pattern[i:j + 1])
                i = j + 1
                continue

        # ★ 字符类 [...] 整体保留，不进去放宽。
        #   字符类里已经写明了"接受哪些字符"，再去放宽只会把
        #   A-Z 拆成 A\-[Z2][Q0]\-9 这种坏掉的东西。
        if ch == "[":
            j = i + 1
            # 处理 [^...] 和内部转义
            if j < n and pattern[j] == "^":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                if pattern[j] == "\\":
                    j += 1
                j += 1
            if j < n:                       # 找到了闭合 ]
                out.append(pattern[i:j + 1])
                i = j + 1
                continue

        # 元字符保留
        if ch in _META:
            out.append(ch)
            i += 1
            continue

        grp = _ALIAS.get(ch)
        if grp:
            out.append("[" + re.escape(grp) + "]")
        else:
            out.append(re.escape(ch))
        i += 1
    return "".join(out)
