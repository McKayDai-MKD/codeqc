"""提速前后是否"没降质量"——用数据说话，不靠承诺。

## 为什么必须有这个工具

任何"优化"都可以通过牺牲准确性换来漂亮的耗时数字。
说要"保证速度不降质量"是承诺，不是工程。

这个工具把承诺变成**可执行的判定**：
对同一批图，分别用两套配置跑，逐条比对识别结果。
只要有一条不一致，就判定"不能这么优化"。

## 判定标准（这是本工具的价值所在）

| 情况 | 判定 | 理由 |
|---|---|---|
| 字段值完全一致 | ✅ 通过 | 这是目标 |
| 只是置信度略降（≥阈值） | ✅ 通过 | 判定结论没变 |
| 字段值不同 | ❌ **失败** | 这就是降质量 |
| 一边识出、另一边没识出 | ❌ **失败** | 漏检，最严重 |
| 两边都没识出 | ⚠ 跳过 | 与优化无关，单独统计 |

★ 特别注意第 4 行：**漏检比误检严重得多**。
误检会被操作工拦下来，漏检会直接流到客户手里。
所以"多识别出一个字"和"少识别出一个字"不能同等对待。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class CompareResult:
    """一次 A/B 对比的结论。"""

    total: int = 0
    identical: int = 0
    value_diff: int = 0
    missed_by_b: int = 0        # B 没识出 A 识出的 —— 漏检，最严重
    extra_by_b: int = 0         # B 比 A 多识出（一般无害，但要记录）
    both_empty: int = 0
    time_a_ms: float = 0.0
    time_b_ms: float = 0.0
    diffs: list[dict] = field(default_factory=list)
    worst: list[dict] = field(default_factory=list)

    @property
    def speedup(self) -> float:
        if self.time_b_ms <= 0:
            return 0.0
        return self.time_a_ms / self.time_b_ms

    @property
    def judged(self) -> int:
        """参与判定的样本数（排除两边都空的）。"""
        return max(0, self.total - self.both_empty)

    @property
    def pass_rate(self) -> float:
        if self.judged <= 0:
            return 0.0
        return self.identical / self.judged

    @property
    def ok(self) -> bool:
        """通过条件：**零漏检 且 零值差**。

        ★ 不给"99% 通过就算过"这种余地。
          1000 件里 10 件判错，在产线上就是 10 件错的流出。
        """
        return self.value_diff == 0 and self.missed_by_b == 0 and self.judged > 0

    def summary(self) -> str:
        lines = []
        lines.append(f"样本 {self.total} 件（可比 {self.judged}，两边都空 {self.both_empty}）")
        lines.append(f"  完全一致      {self.identical}")
        lines.append(f"  值不同        {self.value_diff}   ← 不允许 > 0")
        lines.append(f"  B 漏识        {self.missed_by_b}   ← 最严重，不允许 > 0")
        lines.append(f"  B 多识        {self.extra_by_b}")
        lines.append("")
        ta = self.time_a_ms / max(1, self.total)
        tb = self.time_b_ms / max(1, self.total)
        lines.append(f"耗时：A {ta:.1f}ms/件 → B {tb:.1f}ms/件  "
                     f"（提速 {self.speedup:.2f}×）")
        lines.append("")
        if self.ok:
            lines.append(f"判定：✅ 通过（{self.pass_rate*100:.1f}% 一致，零漏检零值差）")
        else:
            why = []
            if self.value_diff:
                why.append(f"{self.value_diff} 件值不同")
            if self.missed_by_b:
                why.append(f"{self.missed_by_b} 件漏识")
            if self.judged == 0:
                why.append("没有可比样本")
            lines.append(f"判定：❌ 不通过（{'，'.join(why)}）")
        return "\n".join(lines)


def _norm_fields(fields: dict | None) -> dict[str, str]:
    """字段值归一化。

    ★ 只做"不影响语义"的归一化：
      去空白、大小写统一（喷码大小写通常不区分）、全半角统一。
      不做任何"近似匹配" —— 那会把真的错判掩盖掉。
    """
    if not fields:
        return {}
    out = {}
    for k, v in fields.items():
        if v is None:
            continue
        s = str(v).strip()
        # 全角转半角（数字/字母）
        s = "".join(
            chr(ord(c) - 0xFEE0) if "０" <= c <= "９" or "Ａ" <= c <= "Ｚ" or "ａ" <= c <= "ｚ" else c
            for c in s)
        out[str(k)] = s.upper()
    return out


def compare_runs(
    run_a: list[dict],
    run_b: list[dict],
    time_a_ms: float,
    time_b_ms: float,
    max_detail: int = 20,
) -> CompareResult:
    """比两次运行的结果。

    run_a / run_b 是同一批图的两次结果，结构：
        [{"index": 0, "fields": {"date": "20261208", "sn": "A001"}, ...}, ...]

    按 `index` 对齐（不是按列表顺序 —— 顺序可能因为并行而变）。
    """
    res = CompareResult(time_a_ms=time_a_ms, time_b_ms=time_b_ms)

    a_by = {int(r.get("index", i)): r for i, r in enumerate(run_a)}
    b_by = {int(r.get("index", i)): r for i, r in enumerate(run_b)}
    keys = sorted(set(a_by) | set(b_by))
    res.total = len(keys)

    for k in keys:
        ra = a_by.get(k)
        rb = b_by.get(k)
        if ra is None or rb is None:
            # 一边完全缺这条：算漏检
            res.missed_by_b += 1
            if len(res.worst) < max_detail:
                res.worst.append({
                    "index": k,
                    "why": "B 完全没有这条结果" if rb is None else "A 没有这条",
                    "a": (ra or {}).get("fields"),
                    "b": (rb or {}).get("fields"),
                })
            continue

        fa = _norm_fields(ra.get("fields"))
        fb = _norm_fields(rb.get("fields"))

        if not fa and not fb:
            res.both_empty += 1
            continue

        # A 识出了、B 没识出 → 漏检，最严重
        if fa and not fb:
            res.missed_by_b += 1
            if len(res.worst) < max_detail:
                res.worst.append({"index": k, "why": "A 有结果，B 空",
                                  "a": fa, "b": fb})
            continue

        # B 识出了、A 没识出 → 多识，记录但不判失败
        if fb and not fa:
            res.extra_by_b += 1
            continue

        # 两边都有：逐字段比
        if fa == fb:
            res.identical += 1
        else:
            res.value_diff += 1
            if len(res.diffs) < max_detail:
                diff = {kk: [fa.get(kk), fb.get(kk)]
                        for kk in set(fa) | set(fb)
                        if fa.get(kk) != fb.get(kk)}
                res.diffs.append({"index": k, "diff": diff})

    return res


def save_report(res: CompareResult, path: str | Path,
                meta: dict | None = None) -> None:
    """把对比结果存成 JSON，作为"验证过"的证据。

    ★ 存证据而不是只打印：将来有人问"你们提速降质量了吗"，
      能拿出当时那一批图的逐条比对结果。
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "meta": meta or {},
        "ok": res.ok,
        "pass_rate": round(res.pass_rate, 4),
        "total": res.total,
        "judged": res.judged,
        "identical": res.identical,
        "value_diff": res.value_diff,
        "missed_by_b": res.missed_by_b,
        "extra_by_b": res.extra_by_b,
        "both_empty": res.both_empty,
        "time_a_ms": round(res.time_a_ms, 1),
        "time_b_ms": round(res.time_b_ms, 1),
        "speedup": round(res.speedup, 3),
        "diffs": res.diffs,
        "worst": res.worst,
    }, ensure_ascii=False, indent=2), encoding="utf-8")


# ── CLI：对着两批已有结果直接比 ──────────────────────────
def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(
        description="比对两批识别结果，判断提速是否降了质量")
    ap.add_argument("a", help="基准运行结果 JSON（列表）")
    ap.add_argument("b", help="优化后运行结果 JSON（列表）")
    ap.add_argument("--time-a", type=float, default=0, help="A 总耗时 ms")
    ap.add_argument("--time-b", type=float, default=0, help="B 总耗时 ms")
    ap.add_argument("--save", default="", help="把报告存到哪")
    args = ap.parse_args(argv)

    ra = json.loads(Path(args.a).read_text(encoding="utf-8"))
    rb = json.loads(Path(args.b).read_text(encoding="utf-8"))
    res = compare_runs(ra, rb, args.time_a, args.time_b)

    print(res.summary())
    if res.diffs:
        print("\n值不同的明细：")
        for d in res.diffs[:10]:
            print(f"  #{d['index']}  {d['diff']}")
    if res.worst:
        print("\n漏检明细：")
        for d in res.worst[:10]:
            print(f"  #{d['index']}  {d['why']}  A={d['a']} B={d['b']}")

    if args.save:
        save_report(res, args.save)
        print(f"\n报告已存：{args.save}")

    return 0 if res.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
