"""命令行入口：跑一个流程，或看流程结构。

用法：
  # 跑一个流程
  python -m codeqc.cli run pipelines/example-box.yaml

  # 看流程会按什么顺序执行
  python -m codeqc.cli plan pipelines/example-box.yaml

  # 列出所有可用节点类型
  python -m codeqc.cli types

设计原则：输出是给人看的，不是给程序看的。
  - 每个节点一行，标出耗时和结果
  - 最后一行给出总的 OK/NG 和总耗时
  - 出错时说清"哪个节点、什么错、怎么办"
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .engine.executor import (REGISTRY, Executor, load_capability, load_yaml,
                              topo_sort)


def cmd_types(_args) -> int:
    print("可用节点类型：\n")
    for name in sorted(REGISTRY):
        try:
            inst = load_capability(name)
            params = inst.schema()
            print(f"  {name}")
            print(f"    参数 {len(params)} 个：")
            for p in params:
                req = "必填" if p.required else f"默认 {p.default!r}"
                label = p.label or p.key
                print(f"      {p.key:22s} {label:12s} {req}")
                if p.help:
                    # 帮助太长就截断，保持可读
                    h = p.help if len(p.help) <= 60 else p.help[:57] + "..."
                    print(f"      {'':22s} {h}")
            print()
        except Exception as e:
            print(f"  {name}: 加载失败 {e}\n")
    return 0


def cmd_plan(args) -> int:
    spec = load_yaml(args.pipeline)
    print(f"流程：{spec.name}  (v{spec.version})")
    if spec.description:
        print(f"说明：{spec.description}")
    print(f"节点数：{len(spec.nodes)}\n")
    order = topo_sort(spec.nodes)
    nm = {n.id: n for n in spec.nodes}
    print("执行顺序（自动按依赖排序）：")
    for i, nid in enumerate(order, 1):
        n = nm[nid]
        src = f" ← {', '.join(n.from_ports)}" if n.from_ports else ""
        print(f"  {i}. {nid:12s} ({n.type}){src}")
    if len(order) != len(spec.nodes):
        print("\n⚠️  存在循环依赖，流程无法执行")
        return 1
    print(f"\n最终输出取：{(spec.output or {}).get('from', '最后一个成功节点')}")
    return 0


def cmd_run(args) -> int:
    spec = load_yaml(args.pipeline)
    print(f"流程：{spec.name}")
    print("=" * 68)

    ex = Executor(spec)
    try:
        r = ex.run({})
    finally:
        ex.close()

    print(r.summary())
    print("=" * 68)

    o = r.outputs
    if "ok" in o:
        verdict = "OK  合格" if o["ok"] else "NG  不合格"
        print(f"判定：{verdict}")
        if o.get("reason"):
            print(f"原因：{o['reason']}")
        if o.get("ng_fields"):
            print(f"不过的字段：{', '.join(o['ng_fields'])}")
    if o.get("text"):
        t = o["text"]
        print(f"识别文本：{t if len(t) <= 100 else t[:97] + '...'}")
    print(f"总耗时：{r.total_ms:.0f} ms")

    if args.json:
        print("\n--- JSON ---")
        print(json.dumps(r.to_dict(), ensure_ascii=False, indent=1))

    return 0 if r.ok else 2


def cmd_quality(args) -> int:
    """对单张图出一份质量体检单。

    这是"当场跑给你看"那条承诺的执行底座：
    客户丢一张最难件的图过来，一条命令出识别串 + 八个维度的数，
    不用搭流程、不用接相机、不用说好话。
    """
    import cv2
    import numpy as np

    from .capabilities.quality import evaluate

    path = Path(args.image)
    if not path.exists():
        raise FileNotFoundError(str(path))

    # ★ 不能直接用 cv2.imread：中文路径会静默返回 None
    buf = np.frombuffer(path.read_bytes(), np.uint8)
    img = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    if img is None:
        print(f"读不出图像：{path}（格式不支持？）", file=sys.stderr)
        return 1

    lines = []
    if args.ocr:
        try:
            from .capabilities.ocr import OcrCapability
            cap = OcrCapability()
            cap.setup({"det_limit_side_len": args.limit})
            out = cap.run({"image": img}, {})
            lines = out.get("lines", [])
            print(f"识别结果：{out.get('text', '')}")
            print(f"        {len(lines)} 行，平均置信度 {out.get('avg_conf')}")
            print()
        except Exception as e:
            print(f"OCR 未跑通（{e}），只出图像类指标\n", file=sys.stderr)

    ref = None
    if args.ref:
        parts = [float(v) for v in args.ref.split(",")]
        if len(parts) >= 2:
            ref = {"x": parts[0], "y": parts[1],
                   "tol_px": parts[2] if len(parts) > 2 else 12}

    rep = evaluate(gray=img, lines=lines, ref_box=ref, auto_roi=not args.no_auto_roi,
                   scenario=args.scenario, substrate=args.substrate)

    sub_name = {"print": "印刷基材（纸/塑料）", "dpm": "直接标刻（金属/激光）"}.get(
        rep.substrate, rep.substrate)
    print(f"材质口径：{sub_name}")
    print()

    print(f"{'指标':<16}{'值':>10}  {'级':^3} 状态   说明")
    print("─" * 84)
    for m in rep.metrics:
        v = "  —  " if m.value is None else f"{m.value:.3f}"
        g = m.letter if m.grade is not None else "—"
        print(f"{m.label:<16}{v:>10}  {g:^3} {m.state:<5} {m.note}")
    print("─" * 84)

    from .capabilities.quality import ACCEPT_THRESHOLDS
    ov = "—" if rep.overall is None else f"{rep.overall:.1f} ({rep.letter})"
    print(f"总等级：{ov}    判定：{rep.verdict}")

    if rep.scenario in ACCEPT_THRESHOLDS:
        need = ACCEPT_THRESHOLDS[rep.scenario][0]
        meets = {True: "达标 ✅", False: "不达标 ❌", None: "无法判定（缺等级）"}[rep.meets]
        print(f"场景：{rep.scenario}（{ACCEPT_THRESHOLDS[rep.scenario][1]}）"
              f"　要求 ≥ {need} 级（{rep.threshold_grade:.1f}）　→ {meets}")

    if args.verbose:
        print("\n标准依凭：")
        for m in rep.metrics:
            if m.iso_ref:
                print(f"  · {m.label}：{m.iso_ref}")
                if m.claimable:
                    print(f"    能声称：{m.claimable}")
    if rep.missing:
        # 同一原因往往同时影响好几个指标，按原因归组，别一行行重复
        by_reason: dict[str, list[str]] = {}
        for m in rep.metrics:
            if m.value is None:
                by_reason.setdefault(m.note or "缺输入", []).append(m.label)
        print("算不出来的：")
        for reason, labels in by_reason.items():
            print(f"  · {reason}")
            print(f"    → 影响 {len(labels)} 项：{'、'.join(labels)}")

    if args.json:
        print("\n--- JSON ---")
        print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=1))

    return 0 if rep.verdict in ("ok", "warn") else 2


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="codeqc",
        description="喷码检测流程执行器")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="执行一个流程")
    p_run.add_argument("pipeline", help="流程 YAML 文件路径")
    p_run.add_argument("--json", action="store_true", help="额外输出 JSON")
    p_run.set_defaults(func=cmd_run)

    p_plan = sub.add_parser("plan", help="查看流程执行顺序")
    p_plan.add_argument("pipeline")
    p_plan.set_defaults(func=cmd_plan)

    p_types = sub.add_parser("types", help="列出可用节点类型与参数")
    p_types.set_defaults(func=cmd_types)

    p_q = sub.add_parser("quality", help="对单张图出质量体检单（八维指标）")
    p_q.add_argument("image", help="图片路径")
    p_q.add_argument("--ocr", action="store_true",
                     help="同时跑 OCR（能出置信度/字符框类指标）")
    p_q.add_argument("--limit", type=int, default=640,
                     help="OCR 检测输入长边，默认 640")
    p_q.add_argument("--ref", default="",
                     help="参考位置 x,y[,容差px]，用于算位置偏移")
    p_q.add_argument("--no-auto-roi", action="store_true",
                     help="不自动定位字符区域（只能配合 --ocr 使用）")
    p_q.add_argument("--scenario", default="",
                     choices=["", "retail", "pharma", "premium", "export", "udi"],
                     help="行业场景，给了就按该行业门槛判达标"
                          "（retail/pharma=C级, premium/udi=B级, export=A级）")
    p_q.add_argument("--substrate", default="", choices=["", "print", "dpm"],
                     help="材质口径：print=纸/塑料印刷，dpm=金属激光刻印。"
                          "不给则自动判断。金属件必须用 dpm，套 15415 无意义")
    p_q.add_argument("--verbose", "-v", action="store_true",
                     help="列出每条指标的标准依凭与可声称范围")
    p_q.add_argument("--json", action="store_true", help="额外输出 JSON")
    p_q.set_defaults(func=cmd_quality)

    a = ap.parse_args(argv)
    try:
        return a.func(a)
    except FileNotFoundError as e:
        print(f"找不到文件：{e}", file=sys.stderr)
        return 1
    except ValueError as e:
        print(f"流程定义有误：{e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
