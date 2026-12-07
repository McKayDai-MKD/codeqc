"""OCV（打印质量校验）：判断喷码"对不对"。

设计依据（实测样品，见 log/S2-ROI定位报告.md 与 CUSTOMERS.md）：
  A 图真实输出：2025102118:34 CD1163  ← 三段字段粘连
  A 图「货号:D732120」在 640 缩放下根本没检出 ← 这是漏检，不是识别错

所以判定分两层，第一版只做这两层：

  第一层 · 有没有（presence）
    - 规则里要求的字段，是不是都出现了
    - 缺失 → NG，原因写明缺哪个

  第二层 · 内容对不对（content）
    - 格式校验（正则）
    - 日期合法性（2025-13-45 这种要判出来是错的）
    - 与期望值比对（如批号必须等于工单号）

  第三层 · 清不清楚（clarity）—— 不做，留接口
    理由：需要多档模糊度的实拍样本才能定阈值，现在只有 3 张样品。

★ 一个重要的设计决定：**不跟模板比"长得一样"**。
  喷码是点阵字符，每次打印都有随机抖动，像素级比对会大量误判。
  正确做法是判"内容对不对"，这正是同类产品 OpticalCharacterRecognition 里
  DateJudgement/TimeJudgement/NumberJudgement/IdenticalJudgement/ContainJudgement
  这五个判定函数在做的事。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .base import BaseCapability, CapabilityError, Param


@dataclass
class Rule:
    """一条字段规则。

    name:    字段名（报错时用，说人话）
    pattern: 正则（从 OCR 文本里抠出这个字段）
    expect:  期望值；None 表示只要格式对就行
    judge:   判定方式
             presence = 只要出现就算过
             format   = 必须匹配 pattern
             equal    = 必须等于 expect
             in       = 必须属于 expect 列表（用 | 分隔）
             date     = 必须是合法日期
             number   = 必须是数字且落在 min/max 之间
    min/max: judge=number 时用
    """
    name: str
    pattern: str = ""
    expect: str | None = None
    judge: str = "format"
    min: float | None = None
    max: float | None = None
    required: bool = True


@dataclass
class FieldResult:
    name: str
    ok: bool
    found: str | None
    reason: str = ""

    def to_dict(self) -> dict:
        return {"name": self.name, "ok": self.ok,
                "found": self.found, "reason": self.reason}


@dataclass
class OcvResult:
    ok: bool
    fields: list[FieldResult] = field(default_factory=list)
    reason: str = ""
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "fields": [f.to_dict() for f in self.fields],
            "ng_fields": [f.name for f in self.fields if not f.ok],
            "elapsed_ms": round(self.elapsed_ms, 2),
        }


def parse_rules(spec: str) -> list[Rule]:
    """解析规则串。

    格式：name=pattern[:judge[:expect]]
    多条用 ; 分隔。

    ★ 这里有个坑：正则里本身可能带冒号（如时间 \\d{2}:\\d{2}），
      所以不能简单地按冒号切。

    正确做法：**从右往左**看，只有最后一段（或最后两段）是合法 judge/expect 时才剥掉。
      判断依据是「这一段必须是已知的 judge 名」。
      如果最后一段不是 judge 名，就认为整个 rest 都是 pattern。

    例：
      time=\\d{2}:\\d{2}:format   -> pattern=\\d{2}:\\d{2}, judge=format
      time=\\d{2}:\\d{2}          -> pattern=\\d{2}:\\d{2}, judge=format（默认）
      batch=CD\\d{4}:equal:CD1163 -> pattern=CD\\d{4}, judge=equal, expect=CD1163
    """
    rules = []
    if not spec:
        return rules
    valid_judges = {"presence", "format", "equal", "in", "date", "number"}

    for part in spec.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, rest = part.split("=", 1)
        name = name.strip()
        rest = rest.strip()

        pattern = rest
        judge = "format"
        expect = None

        # 尝试 1：右侧剥两段 -> pattern:judge:expect
        pos = rest.rfind(":")
        if pos > 0:
            tail = rest[pos + 1:].strip()
            head = rest[:pos]
            pos2 = head.rfind(":")
            if pos2 > 0:
                mid = head[pos2 + 1:].strip()
                if mid in valid_judges:
                    pattern = head[:pos2].strip()
                    judge = mid
                    expect = tail
            # 尝试 2：右侧只剥一段 -> pattern:judge
            if judge == "format" and expect is None:
                last = rest[pos + 1:].strip()
                if last in valid_judges:
                    pattern = rest[:pos].strip()
                    judge = last

        rules.append(Rule(name=name, pattern=pattern, judge=judge, expect=expect))
    return rules



# 形近字分组：组内字符互相认错是常态（点阵喷码 / 激光刻印尤其明显）。
# 只用**真的长得像**的，组越大误匹配越多。
_CONFUSABLE: dict[str, str] = {}
for _grp in ("O0", "I1l", "S5", "B8", "Z2", "G6", "Q0"):
    for _c in _grp:
        _CONFUSABLE[_c] = _grp


class OCV(BaseCapability):
    name = "ocv"
    version = "0.1.0"

    def schema(self) -> list[Param]:
        return [
            Param("rules", "string", "",
                  label="字段规则",
                  help="必填。格式 字段名=正则:判定方式:期望值，多条用分号隔开。"
                       "例：date=20\\d{6}:date;batch=CD\\d{4}:equal:CD1163。"
                       "判定方式可选 presence/format/equal/in/date/number",
                  group="规则", required=True),
            Param("allow_extra", "bool", True,
                  label="允许额外字符",
                  help="开着=识别到规则之外的内容也算过（推荐，避免误判）；"
                       "关掉=必须完全匹配",
                  group="规则"),
            Param("min_clarity", "number", 0.0, 0.0, 1.0, 0.05, "",
                  label="清晰度下限",
                  help="第一版不生效（留接口）。设 0 表示不判清晰度",
                  group="清晰度"),
            Param("case_sensitive", "bool", False,
                  label="大小写敏感",
                  help="批号类建议关掉，避免 O/0、I/l 误判",
                  group="规则"),
        ]

    def validate(self, params: dict) -> list[str]:
        errs = super().validate(params)
        spec = params.get("rules")
        if not spec:
            errs.append("「字段规则」必填 —— 不告诉程序要查哪些字段，它无法判断对错")
            return errs
        rules = parse_rules(spec)
        if not rules:
            errs.append("「字段规则」解析后为空，检查格式：字段名=正则:判定方式:期望值")
        for r in rules:
            if r.pattern:
                try:
                    re.compile(r.pattern)
                except re.error as e:
                    errs.append(f"字段「{r.name}」的正则无效：{e}")
        return errs

    def run(self, inputs: dict, params: dict, ctx: dict | None = None) -> dict:
        """输入：ocr 输出的 text（或 lines）；输出：判定结果"""
        text = inputs.get("text")
        lines = inputs.get("lines")
        if not text and lines:
            text = " ".join(l.get("text", "") if isinstance(l, dict) else str(l)
                            for l in lines)
        if text is None:
            raise CapabilityError("缺少输入文本（text 或 lines）", "E_NO_INPUT")
        if not isinstance(text, str):
            raise CapabilityError(f"输入不是文本，收到 {type(text).__name__}", "E_BAD_INPUT")

        p = {**{k.key: k.default for k in self.schema()}, **params}
        rules = parse_rules(p["rules"] or "")
        if not rules:
            raise CapabilityError("规则为空", "E_NO_RULES")

        case_sensitive = bool(p.get("case_sensitive"))
        search_text = text if case_sensitive else text.upper()

        t0 = time.perf_counter()
        results: list[FieldResult] = []
        for r in rules:
            results.append(self._judge_one(r, search_text, text, case_sensitive))
        ms = (time.perf_counter() - t0) * 1000

        ng = [r for r in results if not r.ok]
        ok = len(ng) == 0
        reason = "全部通过" if ok else "；".join(f"{r.name}: {r.reason}" for r in ng)

        return OcvResult(ok=ok, fields=results, reason=reason, elapsed_ms=ms).to_dict()

    @staticmethod
    def _judge_one(r: Rule, search_text: str, orig_text: str,
                   case_sensitive: bool) -> FieldResult:
        # 1. 先按正则抠出来
        pattern = r.pattern
        if not pattern:
            return FieldResult(r.name, False, None, "规则缺少正则，无法提取")

        flags = 0 if case_sensitive else re.IGNORECASE
        try:
            m = re.search(pattern, orig_text, flags)
        except re.error as e:
            return FieldResult(r.name, False, None, f"正则无效: {e}")

        if not m:
            if not r.required:
                return FieldResult(r.name, True, None, "非必填，未出现")

            # ★ 兜底一：把规则里的字面字符放宽成形近字集合，再匹配一次。
            #
            # 这是实测抓出来的：金属件上的 DEMO 被 OCR 认成 DEM0，
            # 规则 sn=DEMO-SN-... = 严格匹配失败 → 判 NG。
            # 但这不是打印错误，是 O 和 0 本身长得一样。
            #
            # 注意：只放宽**字面字符**，不动 \\d 的语义 ——
            # "2025l207" 里的 l 仍应判不合格，不能因为"长得像"就放过。
            loosened = OCV._loosen_pattern(pattern)
            if loosened != pattern:
                try:
                    m2 = re.search(loosened, orig_text, flags)
                except re.error:
                    m2 = None
                if m2:
                    found2 = m2.group(0)
                    if r.judge in ("presence", "format"):
                        return FieldResult(
                            r.name, True, found2,
                            f"形近字匹配（规则放宽后命中）：{found2}")
                    # 走到这里说明还有 equal/range 之类的判断，
                    # 让它继续走后面的流程
                    m = m2
                    found = found2

            if not m:
                # ★ 兜底二：按形近字做模糊搜索（需要规则里写了 expect）
                fuzzy, ndiff = OCV._fuzzy_search(r, orig_text, case_sensitive)
                if fuzzy:
                    return FieldResult(r.name, True, fuzzy,
                                       f"形近字匹配（{ndiff} 位不同），严格规则未命中")

                # 兜底三：不管格式，只查「有没有这么多个字符」
                # 目的是区分「漏印」和「印了但识别乱」
                return FieldResult(r.name, False, None,
                                   "未找到（可能漏印，或字符识别严重偏差）")

        found = m.group(0)

        # 2. 按 judge 判定
        j = r.judge
        if j in ("presence", "format"):
            return FieldResult(r.name, True, found, "")

        if j == "equal":
            want = r.expect or ""
            ok = (found == want) if case_sensitive else (found.upper() == want.upper())
            if ok:
                return FieldResult(r.name, True, found, "")

            # ★ 关键改进：完全不等时，先看是不是 OCR 混淆造成的
            #   实测案例：货号 D732120 被识别成 DT32120（7 认成 T）
            #   这不是打印错误，是识别混淆。直接判 NG 会大量误报。
            sim, reason = _confusable_equal(found, want)
            if sim:
                return FieldResult(r.name, True, found,
                                   f"容忍字符混淆（{reason}），期望「{want}」")
            return FieldResult(r.name, False, found,
                               f"应为「{want}」，实际「{found}」")

        if j == "in":
            opts = [x.strip() for x in (r.expect or "").split("|") if x.strip()]
            cand = found if case_sensitive else found.upper()
            pool = opts if case_sensitive else [o.upper() for o in opts]
            ok = cand in pool
            return FieldResult(r.name, ok, found,
                               "" if ok else f"应为 {opts} 之一，实际「{found}」")

        if j == "date":
            return OCV._judge_date(r, found)

        if j == "number":
            return OCV._judge_number(r, found)

        return FieldResult(r.name, False, found, f"未知判定方式「{j}」")

    # ── 模糊匹配（容错）───────────────────────────
    @staticmethod
    def _loosen_pattern(pattern: str) -> str:
        """把规则里的字面字符放宽成"也接受形近字"。

        例：`DEMO` → `[DEM0][DEM0][DEM0M][O0]`

        为什么要这个：实测里金属件上的 DEMO 被 OCR 认成 DEM0，
        `:format` 规则直接判 NG —— 但这不是打印错误，是 O/0 长得一样。

        边界（很重要，这几条都是踩出来的）：
          - `\\d` `\\w` 这类转义**原样保留**，语义不能放宽
            （否则 "2025l207" 会被当成合法日期，把真错误放过去）
          - `{m,n}` 量词整体跳过（里面的 8 是数量，不是字符）
          - `[...]` 字符类整体跳过（已经写明接受什么，不用再放宽）
        """
        META = set("^$.*+?{}[]()|\\")
        out = []
        i, n = 0, len(pattern)
        while i < n:
            ch = pattern[i]

            if ch == "\\" and i + 1 < n:          # 转义序列
                out.append(pattern[i:i + 2])
                i += 2
                continue

            if ch == "{":                          # 量词 {m,n}
                j = pattern.find("}", i)
                if j != -1 and pattern[i + 1:j].replace(",", "").isdigit():
                    out.append(pattern[i:j + 1])
                    i = j + 1
                    continue

            if ch == "[":                          # 字符类
                j = i + 1
                if j < n and pattern[j] == "^":
                    j += 1
                if j < n and pattern[j] == "]":
                    j += 1
                while j < n and pattern[j] != "]":
                    if pattern[j] == "\\":
                        j += 1
                    j += 1
                if j < n:
                    out.append(pattern[i:j + 1])
                    i = j + 1
                    continue

            if ch in META:
                out.append(ch)
                i += 1
                continue

            grp = _CONFUSABLE.get(ch)
            out.append("[" + re.escape(grp) + "]" if grp else re.escape(ch))
            i += 1
        return "".join(out)

    @staticmethod
    def _fuzzy_search(r: Rule, text: str, case_sensitive: bool = False) -> tuple[str | None, int]:
        """规则匹配失败时的兜底：把「形近字」归一化后再搜。

        ★ 为什么需要（实测依据）：
          A 图规则 `D\\d{6}`，OCR 输出 `DT32120`。
          真值是 D732120 —— 第 2 位的 7 被认成 T，于是 `\\d` 匹配不上。
          结果被判「漏印」，操作工会以为设备坏了。

        ★ 实现思路（第三次才想对）：
          前两次都错在「想改正则」。但 `\\d` 是「任意数字」的抽象，
          没法把 T 塞进去。而且改正则极易破坏语法。

          正确做法：**把文本里的形近字归一化到规范形，再用归一化后的模式搜**。
            归一化：T->7, O->0, I->1, S->5, B->8, Z->2, G->6, Q->0, D->0, L->1
            然后模式里的 `\\d` 就能匹配到原本是 T 的位置了。
          搜到之后，再把结果映射回原文的真实字符。
        """
        if not r.pattern:
            return None, 0

        # 归一化映射：只处理「确定是数字被误认成字母」的情况。
        #
        # ★ 这里踩过一个坑（必须保留这条注释）：
        #   第一版把 D -> 0 也加进去了，结果规则 `D\d{6}` 归一化成 `0\d{6}`，
        #   直接匹配到了日期 `20251021` 里的 `0251021`，把「漏印」误判成「通过」。
        #
        #   教训：**D / A / B / S 这类在编号里常作前缀的字母，不能归一化成数字。**
        #   它们出现在开头时几乎总是有意的设计字符，不是误认。
        #   只有出现在「本该是数字」的位置才该怀疑误认 —— 但静态替换分不清位置，
        #   所以宁可不替换，靠后面的 equal 判定兜底。
        if case_sensitive:
            # ★ 大小写敏感模式下不做归一化。
            #   原因：归一化表里 o->0、l->1 这类转换会抹掉大小写差异，
            #   导致 "cd1163" 被当成 "CD1163" 通过，违反了敏感模式的语义。
            #   这条是测试 [4.5] 抓出来的。
            return None, 0

        NORM = str.maketrans({
            "T": "7",   # 7 被认成 T：最常见，实测案例 D732120 -> DT32120
            "O": "0",   # 0 被认成 O
            "I": "1",   # 1 被认成 I
            "L": "1",   # 1 被认成 L
            "Q": "0",   # 0 被认成 Q
            "Z": "2",   # 2 被认成 Z
        })
        norm_text = text.translate(NORM)
        norm_pat = r.pattern.translate(NORM)

        try:
            flags = 0 if case_sensitive else re.IGNORECASE
            m = re.search(norm_pat, norm_text, flags)
        except re.error:
            return None, 0
        if not m:
            return None, 0

        # 位置一致，从原文本里取出对应片段（保持原始字符）
        cand = text[m.start():m.end()]
        ref = r.expect
        if ref and len(ref) == len(cand):
            ndiff = sum(1 for a, b in zip(cand.upper(), ref.upper()) if a != b)
            # 注意：ndiff==0 也要放行。
            # 因为执行到这里说明 strict 匹配已经失败了，
            # 而 cand 与 ref 相同意味着「文本内容其实对，只是模式写法与实现不一致」，
            # 这恰恰是形近字容错该救的情况，不能丢。
            if ndiff > max(1, len(cand) // 2):
                return None, 0          # 差太多，可能是别的内容
        else:
            ndiff = 0
        return cand, ndiff


    @staticmethod
    def _judge_date(r: Rule, found: str) -> FieldResult:
        """日期合法性。支持 YYYYMMDD / YYYY-MM-DD / YYMMDD。

        这一步很关键：喷码打错最常见的就是 13 月、2 月 30 日这种。
        正则能匹配 8 位数字，但匹配不了「是不是真日期」。
        """
        digits = re.sub(r"\D", "", found)
        if len(digits) == 8:
            fmt = "%Y%m%d"
        elif len(digits) == 6:
            fmt = "%y%m%d"
        else:
            return FieldResult(r.name, False, found, f"日期位数不对（{len(digits)} 位）")

        try:
            dt = datetime.strptime(digits, fmt)
        except ValueError as e:
            return FieldResult(r.name, False, found, f"不是合法日期（{e}）")

        now = datetime.now()
        if dt.year < 2000:
            return FieldResult(r.name, False, found, f"年份 {dt.year} 明显异常")
        if (dt - now).days > 366:
            return FieldResult(r.name, False, found, f"日期在未来 {dt.year} 年，可能打错")
        return FieldResult(r.name, True, found, "")

    @staticmethod
    def _judge_number(r: Rule, found: str) -> FieldResult:
        nums = re.findall(r"-?\d+\.?\d*", found)
        if not nums:
            return FieldResult(r.name, False, found, "未提取到数字")
        v = float(nums[0])
        if r.min is not None and v < r.min:
            return FieldResult(r.name, False, found, f"小于下限 {r.min}")
        if r.max is not None and v > r.max:
            return FieldResult(r.name, False, found, f"大于上限 {r.max}")
        return FieldResult(r.name, True, found, "")


def judge_clarity(gray_img, boxes: list[dict], min_clarity: float) -> dict:
    """清晰度评估（第三层，第一版不启用）。

    预留实现，说明思路：
      真实 OCV 用灰度投影（GrayProjections）计算每个字符的笔画对比度与连续性。
      我们的近似做法：
        1. 按 box 裁出每个字符
        2. 算 ROI 内 前景均值 与 背景均值 的差（对比度）
        3. 算笔画连通域数量（断笔画会变多）

    为什么第一版不启用：**没有多档模糊度的实拍样本**，
    定不出「多模糊算不合格」的阈值。硬编码一个值就是拍脑袋。
    等拿到客户的真实 NG 样品再定。
    """
    return {"enabled": False,
            "reason": "需要多档模糊度实拍样本才能定阈值，第一版不启用"}


# 形近字符等价类（OCR 最常见的混淆）
CONFUSABLE = {
    "0": "0OQD", "O": "0OQD", "D": "0OQD", "Q": "0OQD",
    "1": "1IlL", "I": "1IlL", "L": "1IlL",
    "2": "2Z", "Z": "2Z",
    "5": "5S", "S": "5S",
    "6": "6Gb", "G": "6Gb",
    "7": "7T", "T": "7T",
    "8": "8B", "B": "8B",
    "9": "9gq", "g": "9gq", "q": "9gq",
    "4": "4A", "A": "4A",
    "C": "CG6", "U": "UV", "V": "UV",
}


def _confusable_equal(found: str, want: str) -> tuple[bool, str]:
    """判断 found 与 want 是否「仅因形近字混淆」而不同。

    返回 (是否等价, 混淆说明)

    ★ 实测案例（A 图）：
        货号真值 D732120，OCR 识别成 DT32120（7 认成 T）
        规则 exact 匹配失败 -> 会被判为「漏印」-> 操作工以为设备坏了

      这类误判在现场破坏性极大。所以 exact 判定失败时，
      要再检查一遍是不是「只差形近字」。

    严格要求：长度必须相同，且每一位都在同一概念类里。
    不允许 "长度不同" 或 "两个以上无关字符不同" 也算等价。
    """
    if not found or not want:
        return False, ""
    a, b = found.upper(), want.upper()
    if len(a) != len(b):
        return False, ""
    diffs = []
    for i, (x, y) in enumerate(zip(a, b)):
        if x == y:
            continue
        # 两者必须在同一个等价类里
        same_class = False
        for cls in CONFUSABLE.values():
            if x in cls and y in cls:
                same_class = True
                break
        if not same_class:
            return False, ""
        diffs.append(f"{y}->{x}")
    if not diffs:
        return False, ""
    # 混淆位不能超过总长的一半（否则可能是完全不同的内容）
    if len(diffs) > max(1, len(a) // 2):
        return False, ""
    return True, "、".join(diffs)
