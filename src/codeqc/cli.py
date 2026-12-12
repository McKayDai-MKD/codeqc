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

    from .capabilities.quality import ACCEPT_THRESHOLDS, to_letter
    # ★ rep 是 QualityReport（整份体检单），它没有 letter 属性 ——
    #   letter 在 Metric（单个指标）上。这里要用 to_letter() 换算。
    #   实测：这条命令之前每次跑到这里都崩，前面整张表都打出来了，
    #   最后一行却抛 AttributeError —— 用户会以为"体检单没出"。
    ov = ("—" if rep.overall is None
          else f"{rep.overall:.1f} ({to_letter(rep.overall)})")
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


def cmd_grading(args) -> int:
    """按对象类型说明「能出到什么程度的等级」。

    这是对「你们能出 A–F 等级吗？」的准确回答。
    答案不是一句"能"或"不能"，而是四类对象四种情况。
    """
    import unicodedata

    from .capabilities.quality import TERM_STATUS, GradingMode, explain_grading

    def dw(s: str) -> int:
        return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)

    def pad(s: str, width: int) -> str:
        return s + " " * max(0, width - dw(s))

    caps = explain_grading(args.only)
    names = {
        "verification": "ISO 验证（可作合规证据）",
        "grading": "内部分级（Barcode Grading）",
        "trend_only": "只出趋势（不能叫等级）",
        "none": "完全出不了",
    }
    labels = {"oned": "一维码", "twod": "二维码", "dpm": "金属激光刻印", "text": "纯字符（无条码）"}

    print("能出到什么程度的「等级」—— 按对象分，不是一刀切")
    print("─" * 78)

    keys = [args.only] if args.only else ["oned", "twod", "dpm", "text"]
    for k, cap in zip(keys, caps):
        print(f"\n【{labels.get(k, k)}】　→　{names.get(cap.mode.value, cap.mode.value)}")
        print(f"  能出：{cap.what}")
        print(f"  不能：{cap.cannot}")
        if cap.condition:
            print(f"  升级条件：{cap.condition}")
        print(f"  对外讲：{cap.claim}")
        if cap.basis_ref:
            print(f"  标准出处：{cap.basis_ref}")
        if not cap.level_is_from_iso:
            print("            （分类有标准；「能出到什么程度」是我们的推理，不是原文）")

    print()
    print("─" * 78)
    print("★ 术语地位（这条最容易搞错）：")
    for k, v in TERM_STATUS.items():
        flag = "✅ 是 ISO 术语" if v["in_iso"] else "❌ 不是 ISO 术语"
        print(f"    {k:12s} {flag}　{v['note']}")
    print()
    print("★ 四类里没有一类能到「ISO Verification」—— 那要 NIST 可追溯校准卡 + 固定几何，")
    print("  但条码能出「内部分级」，这在 OEM 官方口径里是分开的两件事：")
    print("    ISO Barcode Verification = 要校准，可作合规证据")
    print("    Barcode Grading           = 同一套 ISO 算法，不要求校准，内部质控用")

    if args.json:
        print("\n--- JSON ---")
        print(json.dumps([c.to_dict() for c in caps], ensure_ascii=False, indent=1))
    return 0


def cmd_alert(args) -> int:
    """告警链路演示与查看。

    三段串起来的完整链路：
        质量指标（quality） → 跟基线比（baseline） → 变成告警（alerting）
    """
    from .capabilities.alerting import (OFFLINE_SAFE, ROUTING, Alert, AlertBox,
                                        Channel, Severity, route)

    if args.action == "routes":
        print("告警级别与通道路由")
        print("─" * 68)
        for sev in Severity:
            chans = ROUTING[sev]
            parts = []
            for c in chans:
                mark = "（离线可用）" if c in OFFLINE_SAFE else ""
                parts.append(c.value + mark)
            icon = {"info": "ℹ", "warning": "⚠", "critical": "🚨"}[sev.value]
            print(f"{icon} {sev.value:9s} → {'、'.join(parts)}")
        print()
        print("★ 每个级别都至少有一个离线通道（本地日志 + 屏幕横幅）：")
        print("  产线断网是常态，不能因为发不出去就什么都看不到。")
        return 0

    # demo：跑一遍完整链路
    from .capabilities.baseline import Baseline
    from .capabilities.quality import evaluate

    base = Baseline.load(args.baseline) if args.baseline else None
    if base is None:
        print(f"需要基线文件：{args.baseline or '(未指定)'}", file=sys.stderr)
        print("先跑：codeqc baseline build <良品图...> --file base.json", file=sys.stderr)
        return 1

    print(f"基线 {args.baseline}（{base.built_at}，{base.sample_count} 件）")
    print("─" * 68)

    box = AlertBox(rate_limit_per_hour=args.rate_limit)
    log_path = args.log or "alerts.log"
    total = 0
    fired = 0

    for path in args.images:
        img = _load_image(path)
        if img is None:
            print(f"  跳过（读不出）：{path}")
            continue
        rep = evaluate(gray=img, lines=[])
        cur = {m.key: m.value for m in rep.metrics if m.value is not None}
        total += 1
        drifts = base.check(cur)
        alerts = box.feed(drifts)
        if alerts:
            fired += len(alerts)
            box.append_log(alerts, log_path)
            print(f"  {Path(path).name}：")
            for a in alerts:
                for line in a.render().splitlines():
                    print(f"    {line}")

    print("─" * 68)
    print(f"处理 {total} 张，产生 {fired} 条告警，当前活动 {len(box.active)} 项")
    if fired:
        print(f"已追加到 {log_path}")
        sample = next(iter(box.active.values())) if box.active else None
        if sample:
            print(f"通道：{'、'.join(c.value for c in route(sample))}")
    box.save(args.state or "alert-state.json")
    return 0


def cmd_baseline(args) -> int:
    """建立或检查基线。

    两个动作：
      baseline build  用一批良品图建基线
      baseline check  拿当前指标跟基线比，报漂移

    存在的理由：系统原来有阈值但没有基准。阈值是固定的，
    光源老化 13% 也照样判 ok —— 部署后第一个月就会出事。
    """
    from .capabilities.baseline import Baseline
    from .capabilities.quality import evaluate

    if args.action == "check":
        base = Baseline.load(args.file)
        if base is None:
            print(f"找不到基线文件：{args.file}", file=sys.stderr)
            print("先跑：codeqc baseline build 图1 图2 ... --out " + args.file,
                  file=sys.stderr)
            return 1

        print(f"基线：{args.file}")
        print(f"  建立于 {base.built_at}　样本 {base.sample_count} 件"
              f"　材质 {base.substrate}")
        if base.note:
            print(f"  ⚠ {base.note}")
        print()

        cur: dict[str, float] = {}
        for path in args.images:
            img = _load_image(path)
            if img is None:
                continue
            rep = evaluate(gray=img, lines=[])
            for m in rep.metrics:
                if m.value is not None:
                    cur.setdefault(m.key, []).append(float(m.value))
        if not cur:
            print("这一批没有算出任何指标，无法比对", file=sys.stderr)
            return 1
        cur = {k: sum(v) / len(v) for k, v in cur.items()}

        drifts = base.check(cur)
        if not drifts:
            print(f"✅ 无明显漂移（{len(cur)} 个指标都在容差内）")
            return 0

        print(f"⚠ 检出 {len(drifts)} 项漂移：\n")
        for d in drifts:
            arrow = "↓" if d["drift"] < 0 else "↑"
            print(f"  {d['key']:20s} 基线 {d['baseline']:.3f} → 现在 {d['current']:.3f}"
                  f"　{arrow} {abs(d['drift']):.1%}（容差 {d['allowed']:.0%}）")
            print(f"  {'':20s} 级别 {d['severity']}")
            print(f"  {'':20s} 先查：{d['hint']}")
            print()
        return 2

    # build
    from .capabilities.quality import QualityReport
    reps: list[QualityReport] = []
    for path in args.images:
        img = _load_image(path)
        if img is None:
            print(f"跳过（读不出）：{path}", file=sys.stderr)
            continue
        reps.append(evaluate(gray=img, lines=[], substrate=args.substrate))
    if not reps:
        print("没有可用图像，无法建立基线", file=sys.stderr)
        return 1

    base = Baseline.build(reps, substrate=args.substrate)
    base.save(args.file)

    print(f"已建立基线 → {args.file}")
    print(f"  样本 {base.sample_count} 件　指标 {len(base.items)} 个")
    if base.note:
        print(f"  ⚠ {base.note}")
    print()
    print(f"{'指标':<22}{'p10':>9}{'中位':>9}{'p90':>9}{'样本':>7}")
    print("─" * 60)
    for k, v in base.items.items():
        print(f"{k:<22}{v.p10:>9.3f}{v.p50:>9.3f}{v.p90:>9.3f}{v.n:>7}")
    print()
    print("★ 基线必须用良品建立。混进不良品会把基线拉低，之后真出问题也报不出来。")
    return 0


def _load_image(path):
    """读图，支持中文路径。"""
    try:
        import cv2
        import numpy as np
        from pathlib import Path
        p = Path(path)
        if not p.exists():
            return None
        return cv2.imdecode(np.frombuffer(p.read_bytes(), np.uint8),
                            cv2.IMREAD_COLOR)
    except Exception:
        return None


def cmd_verifier(args) -> int:
    """说明验码器对接的三种路径，以及我们现在处在哪一条。

    这个命令存在的理由：客户最常问的两句话是
      「你们能出 A–F 等级吗？」
      「对接验码器是不是又要买一台硬件？」
    两句话都得在同一个地方答清楚，不能靠销售口头解释。
    """
    from .capabilities.verifier import (IntegrationMode, NEEDS_HARDWARE,
                                        describe_capability)

    mode = IntegrationMode(args.mode)
    d = describe_capability(mode)

    print(f"当前模式：{mode.value}")
    print("─" * 72)
    print(f"需要新硬件？　{'是' if d['needs_hardware'] else '否'}")
    print(f"　{d['hardware_hint']}")
    print()
    print(f"等级由谁出？　{d['grade_owner']}")
    print(f"我们做什么？　{d['what_we_do']}")
    print(f"对外怎么说？　{d['claim']}")
    print()
    print(f"为什么我们不出等级：")
    # 按标点折行，避免终端上一行太长
    why = d["why_not"]
    width = 68
    line = "  "
    for ch in why:
        if len(line) >= width and ch in "，。；：":
            print(line + ch)
            line = "  "
        else:
            line += ch
    if line.strip():
        print(line)

    print()
    print("三种路径对照：")

    def dw(s: str) -> int:
        """显示宽度：中日韩字符算 2，其余算 1。

        ★ 不能用 len() 对齐 —— 中文是双宽，len("不接验码器")==5 但屏幕占 10 格。
          不处理的话三张表永远歪。
        """
        import unicodedata
        return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)

    def pad(s: str, width: int) -> str:
        return s + " " * max(0, width - dw(s))

    print(f"  {pad('路径', 18)}{pad('要硬件', 9)}{pad('等级由谁出', 16)}我们做什么")
    print("  " + "-" * 74)
    rows = [
        (IntegrationMode.NONE, "不接验码器"),
        (IntegrationMode.REPORT_IMPORT, "导报告（纯软件）"),
        (IntegrationMode.HARDWARE_DIRECT, "直连验码器"),
    ]
    for m, label in rows:
        dd = describe_capability(m)
        mark = "  ← 当前" if m == mode else ""
        print(f"  {pad(label, 18)}{pad('是' if NEEDS_HARDWARE[m] else '否', 9)}"
              f"{pad('验码器', 16)}{dd['what_we_do'][:30]}{mark}")

    if args.json:
        print("\n--- JSON ---")
        print(json.dumps(d, ensure_ascii=False, indent=1))
    return 0


def cmd_supervisor(a) -> int:
    """启动上位机。

    ★ 这个命令的存在本身就是边界：它只拉数据，不碰产线。
      上位机挂了/删了，产线照常检测。
    """
    import os
    import signal
    import threading

    from .supervisor.server import DEFAULT_PORT, serve
    from .config import PATHS

    devs = []
    for spec in a.device:
        parts = spec.split(":")
        if len(parts) < 2:
            print(f"设备格式不对：{spec}。应为 工位号:IP[:端口]", file=sys.stderr)
            return 2
        did, host = parts[0], parts[1]
        port = int(parts[2]) if len(parts) > 2 else 8770
        devs.append((did, host, port))

    db = a.db or str(PATHS.logs / "supervisor.db")
    token = a.token or os.environ.get("CODEQC_AGENT_TOKEN", "")

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())

    serve(host=a.host, port=a.port or DEFAULT_PORT, db_path=db,
          devices=devs, interval_sec=a.interval, token=token,
          should_stop=stop)
    return 0


def cmd_profiles(a) -> int:
    """打印部署档位。

    ★ 这个命令的存在意义：开源项目用户不知道自己该装什么。
      直接在终端给他答案，比让他读一堆文档有效。
    """
    from .profiles import PROFILES, env_for_profile, format_table, get_profile, suggest

    if a.key:
        prof = get_profile(a.key)
    else:
        prof = suggest(devices=a.devices, offline=a.offline,
                       single_machine=a.single_machine)

    if a.env:
        # 只输出环境变量，方便 `eval $(codeqc profiles --env)` 或写进 compose
        for k, v in env_for_profile(prof).items():
            print(f"{k}={v}")
        return 0

    print("=" * 100)
    print("  codeqc 部署档位 —— 按你的规模选一档")
    print("=" * 100)
    print()
    print(format_table())
    print()
    print("=" * 100)
    print(f"  按你的条件推荐：{prof.name}")
    print("=" * 100)
    print(f"  谁会用：{prof.who}")
    print()
    print("  需要装：")
    for x in prof.requires:
        print(f"    · {x}")
    print()
    print("  能得到：")
    for x in prof.gives:
        print(f"    · {x}")
    print()
    print("  要牺牲的（★ 装之前先看清楚）：")
    for x in prof.sacrifices:
        print(f"    · {x}")
    print()
    print(f"  什么时候该升级：{prof.upgrade_when}")
    print()
    print("  需要的配置（写进 .env 或 docker-compose）：")
    for k, v in env_for_profile(prof).items():
        print(f"    {k}={v}")
    print()
    return 0


def cmd_serve(a) -> int:
    """启动界面服务。生产部署的入口。

    ★ 为什么不复用 `run`：
      `run` 是调试用的（跑一遍就退、输出到终端）。
      `serve` 是常驻服务：起 HTTP 服务 + 可选的 Worker + 优雅处理 SIGTERM。

    ★ 优雅停机很重要：docker stop 会发 SIGTERM，
      收到就立刻退出的话，队列里没写完的件全丢。
      这里必须等收尾。
    """
    import signal
    import threading

    from .engine.ui_server import serve_forever

    log_dir = a.log_dir or ""
    if log_dir:
        import os
        os.environ["CODEQC_LOG_DIR"] = log_dir

    stop = threading.Event()

    def _on_term(signum, frame):
        # 只设标志，真正的收尾在主循环里做
        stop.set()

    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)

    print(f"codeqc 服务启动：http://{a.host}:{a.port}", flush=True)
    if a.pipeline:
        print(f"  流程：{a.pipeline}", flush=True)

    try:
        serve_forever(host=a.host, port=a.port,
                      pipeline=a.pipeline or None,
                      should_stop=stop)
    except KeyboardInterrupt:
        pass
    print("已退出。", flush=True)
    return 0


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

    p_v = sub.add_parser("verifier", help="说明验码器对接的三种路径（等级由谁出）")
    p_v.add_argument("--mode", default="none",
                     choices=["none", "report_import", "hardware_direct"],
                     help="要说明哪条路径。none=不接（默认）")
    p_v.add_argument("--json", action="store_true", help="额外输出 JSON")
    p_v.set_defaults(func=cmd_verifier)

    p_g = sub.add_parser("grading", help="按对象类型说明能出到什么程度的等级")
    p_g.add_argument("--only", default="",
                     choices=["", "oned", "twod", "dpm", "text"],
                     help="只看某一类（oned/twod/dpm/text）")
    p_g.add_argument("--json", action="store_true", help="额外输出 JSON")
    p_g.set_defaults(func=cmd_grading)

    p_b = sub.add_parser("baseline",
                         help="建立/检查基线（衡量长期漂移，不是标定）")
    p_b.add_argument("action", choices=["build", "check"],
                     help="build=用良品建基线，check=跟基线比漂移")
    p_b.add_argument("images", nargs="+", help="图像路径（build 用良品，check 用当前批）")
    p_b.add_argument("--file", default="baseline.json", help="基线文件，默认 baseline.json")
    p_b.add_argument("--substrate", default="", choices=["", "print", "dpm"],
                     help="材质口径")
    p_b.set_defaults(func=cmd_baseline)

    p_a = sub.add_parser("alert",
                         help="告警：把基线漂移变成有人知道的通知")
    p_a.add_argument("action", choices=["demo", "routes"],
                     help="demo=跑一遍完整链路，routes=看级别与通道对照")
    p_a.add_argument("images", nargs="*", help="demo 用：当前批图像")
    p_a.add_argument("--baseline", default="", help="基线文件（demo 必填）")
    p_a.add_argument("--log", default="", help="告警日志文件，默认 alerts.log")
    p_a.add_argument("--state", default="", help="状态快照，默认 alert-state.json")
    p_a.add_argument("--rate-limit", type=int, default=20,
                     help="每小时最多发多少条，超了合并成汇总（默认 20）")
    p_a.set_defaults(func=cmd_alert)

    p_sp = sub.add_parser("supervisor",
                          help="启动上位机（多工位汇总看板，只拉数据不下命令）")
    p_sp.add_argument("--host", default="0.0.0.0", help="监听地址")
    p_sp.add_argument("--port", type=int, default=8771, help="端口，默认 8771")
    p_sp.add_argument("--db", default="", help="汇总库路径")
    p_sp.add_argument("--device", action="append", default=[],
                      metavar="工位号:IP[:端口]",
                      help="要拉取的工控机，可重复。例："
                           "--device line-a-01:192.168.1.50")
    p_sp.add_argument("--interval", type=float, default=10.0,
                      help="拉取间隔秒，默认 10")
    p_sp.add_argument("--token", default="",
                      help="工控机 agent 的 token（agent 开放局域网时必需）")
    p_sp.set_defaults(func=cmd_supervisor)

    p_pf = sub.add_parser("profiles",
                          help="看部署档位：我该装哪一档、牺牲什么、何时升级")
    p_pf.add_argument("--devices", type=int, default=1,
                      help="工位数，默认 1")
    p_pf.add_argument("--offline", action="store_true",
                      help="是否全内网禁外网（军工/部分药企）")
    p_pf.add_argument("--single-machine", action="store_true",
                      help="是否只有一台机器（试用/单工位）")
    p_pf.add_argument("--env", action="store_true",
                      help="只输出该档需要的环境变量（给 docker/脚本用）")
    p_pf.add_argument("--key", default="", help="直接指定档位 l0..l4")
    p_pf.set_defaults(func=cmd_profiles)

    p_s = sub.add_parser("serve",
                         help="启动界面服务（生产部署用，别用 run 的调试模式）")
    p_s.add_argument("--host", default="127.0.0.1",
                     help="监听地址。容器里要 0.0.0.0，本机调试用 127.0.0.1")
    p_s.add_argument("--port", type=int, default=8080, help="端口，默认 8080")
    p_s.add_argument("--pipeline", default="", help="要跑的流程 yaml，可留空")
    p_s.add_argument("--log-dir", default="", help="日志/记录目录")
    p_s.set_defaults(func=cmd_serve)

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
