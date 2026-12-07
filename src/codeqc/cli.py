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
