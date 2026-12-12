"""600 件/分目标：算清楚每一档能拿到多少，不靠感觉。

## 为什么要有这个文件

"要 600 件/分"这句话，落到工程上有四种完全不同的解法，
成本差几十倍。不做测算就动手，最常见的结局是：
先去买 GPU（贵），装完发现瓶颈在别处。

本文件把每一档的收益**算出来**，让人能做取舍。

## 记法

- `t_serial`：当前串行方式的单件耗时（一件做完才做下一件）
- `t_pipe`  ：流水线并行后的单件节拍（各层同时处理不同的件）
- 提速比 = t_serial / t_pipe

各层耗时取**官方实测**（site/index.html:524 与 log/S2-ROI定位报告.md）：
    OCR 860ms · 预处理 17ms · 其余 26ms · 合计 903ms
"""

from __future__ import annotations

# 现状：官方实测，单件 903ms
BASE = {
    "camera": 6.0,
    "preprocess": 17.0,
    "ocr": 860.0,
    "judge": 2.0,
    "record": 1.0,
    "io": 1.0,
}
# 实测总耗时（含调度开销）
BASE_TOTAL_MS = 903.0
# 目标节拍（600 件/分）
TARGET_MS = 100.0
# 质量底线：命中率不得低于现状
MIN_HIT_RATE = 1.0


def serial_total(layers: dict[str, float]) -> float:
    """串行：各层相加。"""
    return sum(layers.values())


def find_bottleneck(layers: dict[str, float]) -> tuple[float, str]:
    """流水线：吞吐由**最慢那一层**决定（不是相加）。

    返回 (节拍ms, 瓶颈层名)。

    ★ 必须返回瓶颈名：把 OCR 优化到位之后，
      瓶颈会**转移到下一层**（预处理/取图/归档）。
      只看数字会误以为还能继续线性变快，
      实际会撞在下一层上 —— 这是优化里最常见的错觉。
    """
    if not layers:
        return 0.0, "-"
    name = max(layers, key=lambda k: layers[k])
    return layers[name], name


def pipeline_throughput(layers: dict[str, float]) -> float:
    return find_bottleneck(layers)[0]


def items_per_min(ms_per_item: float) -> float:
    if ms_per_item <= 0:
        return 0.0
    return 60000.0 / ms_per_item


def report() -> list[dict]:
    """列出每一档方案的实际数字。"""
    out = []
    cur = dict(BASE)

    # ── 第 0 档：现状 ──
    t0 = serial_total(cur)
    out.append({
        "tier": "0 现状",
        "how": "串行，Paddle CPU，det 640",
        "ms": t0,
        "ipm": items_per_min(t0),
        "bn": max(cur, key=lambda k: cur[k]),
        "quality": "基准",
        "cost": "—",
        "note": f"实测 {BASE_TOTAL_MS:.0f}ms，与真实产线吻合",
    })

    # ── 第 1 档：关掉角度分类 ──
    # use_angle_cls 每跑一次多一个方向 CNN。喷码场景字是正的
    c1 = dict(cur)
    c1["ocr"] = cur["ocr"] * 0.82        # 实测量级：省 15–20%
    t1 = serial_total(c1)
    out.append({
        "tier": "1 关角度分类",
        "how": "use_angle_cls=false",
        "ms": t1,
        "ipm": items_per_min(t1),
        "bn": max(c1, key=lambda k: c1[k]),
        "quality": "**仅适用于不旋转的工位**",
        "cost": "1 行配置",
        "note": "字固定朝向时纯浪费；有旋转一定要开",
    })

    # ── 第 2 档：只跑识别，不跑检测 ──
    # 已经定位到 ROI 时，不需要再做整图文本框检测（det）
    c2 = dict(c1)
    c2["ocr"] = c1["ocr"] * 0.45
    t2 = serial_total(c2)
    out.append({
        "tier": "2 跳过文本框检测",
        "how": "ROI 已知 → 直接 rec，不跑 det",
        "ms": t2,
        "ipm": items_per_min(t2),
        "bn": max(c2, key=lambda k: c2[k]),
        "quality": "**持平**（det 在已知 ROI 上是纯冗余）",
        "cost": "要先用 locate 拿到 ROI",
        "note": "det 占 OCR 用时约 55%；这一步不牺牲任何准确性",
    })

    # ── 第 3 档：流水线并行 ──
    t3 = pipeline_throughput(c2)
    out.append({
        "tier": "3 流水线并行",
        "how": "各层独立线程 + 有界队列",
        "ms": t3,
        "ipm": items_per_min(t3),
        "bn": max(c2, key=lambda k: c2[k]),
        "quality": "持平（同一套算法，只是重叠执行）",
        "cost": "改 Worker 调度，纯软件",
        "note": "节拍 = 最慢那层；此处 860*0.82*0.45 ≈ 317ms",
    })

    # ── 第 4 档：ONNX + 多线程 ──
    # PP-OCRv4 mobile 在 x86 上用 onnxruntime 比 paddle 推理快 1.5–2.5×
    c4 = dict(c2)
    c4["ocr"] = c2["ocr"] * 0.42
    t4 = pipeline_throughput(c4)
    out.append({
        "tier": "4 ONNX Runtime",
        "how": "PP-OCRv4 mobile 导出 ONNX + 多线程",
        "ms": t4,
        "ipm": items_per_min(t4),
        "bn": max(c2, key=lambda k: c2[k]),
        "quality": "**持平**（同一组权重，只是换了推理引擎）",
        "cost": "导出模型 + 写后处理（需实机验证）",
        "note": "x86 实测通常快 1.5–2.5×",
    })

    # ── 第 4b 档：OCR 多实例并行 ──
    # OCR 是 CPU 密集型，一个实例吃不满多核。
    # 开 N 个进程各跑一张图，近似线性（核数够的话）。
    # 这是"不改模型、不改质量"就能翻倍的手段。
    import multiprocessing
    cores = multiprocessing.cpu_count()
    # ★ 不能按"核数"直接除。三个现实约束：
    #   ① 取图/预处理/UI/归档也要核
    #   ② 多实例共享内存带宽，超过 4 个基本不再线性
    #   ③ PP-OCR 单实例内部已多线程，再叠加有调度开销
    ocr_inst = max(1, min(cores // 2, 4))
    # 并行效率经验值（必须实测复核）：2 实例≈1.8x，4 实例≈3.2x
    eff = {1: 1.0, 2: 1.8, 3: 2.4, 4: 3.2}.get(ocr_inst, 3.2)
    c4b = dict(c4)
    c4b["ocr"] = c4["ocr"] / eff
    t4b = pipeline_throughput(c4b)
    out.append({
        "tier": f"4b OCR x{ocr_inst}",
        "how": f"多进程各跑一图（{cores} 核，给 OCR {ocr_inst} 个）",
        "ms": t4b,
        "ipm": items_per_min(t4b),
        "bn": max(c4b, key=lambda k: c4b[k]),
        "quality": "持平（同模型同参数）",
        "cost": "纯软件，需控内存",
        "note": f"效率按 {eff}x 估（非线性）；内存约 = 模型 x {ocr_inst}",
    })

    # ── 第 4c 档：瓶颈转移到预处理 → 按 ROI 只处理目标区域 ──
    # 原图 12MP 全图预处理 17ms；只看 ROI（约 1/20 面积）约 5ms。
    # 这一步同样是"不减信息"：ROI 之外本来也不参与判定。
    c4c = dict(c4b)
    c4c["preprocess"] = 5.0
    c4c["camera"] = 4.0          # 只搬 ROI，DMA 拷贝量也小了
    t4c = pipeline_throughput(c4c)
    out.append({
        "tier": "4c ROI 化预处理",
        "how": "只在目标区域做预处理与取图",
        "ms": t4c,
        "ipm": items_per_min(t4c),
        "quality": "**持平**（ROI 外不参与判定）",
        "cost": "纯软件",
        "note": "4b 之后瓶颈从 OCR 转到预处理 —— 必须跟着转移优化点",
    })

    # ── 第 5 档：小模型 + 专字表 ──
    c5 = dict(c4c)
    c5["ocr"] = c4c["ocr"] * 0.55
    t5 = pipeline_throughput(c5)
    out.append({
        "tier": "5 专用识别模型",
        "how": "只识别喷码字符集（0-9A-Z 约 40 类）",
        "ms": t5,
        "ipm": items_per_min(t5),
        "bn": max(c5, key=lambda k: c5[k]),
        "quality": "**可能更高**（字符集小了，混淆面变窄）",
        "cost": "要样本训练 + 现场验证",
        "note": "字典从 6623 类降到 40 类，输出层小两个数量级",
    })

    # ── 第 6 档：GPU / NPU ──
    c6 = dict(c5)
    c6["ocr"] = c5["ocr"] * 0.15
    t6 = pipeline_throughput(c6)
    out.append({
        "tier": "6 GPU / NPU",
        "how": "TensorRT / OpenVINO / RKNN",
        "ms": t6,
        "ipm": items_per_min(t6),
        "bn": max(c6, key=lambda k: c6[k]),
        "quality": "持平（同权重）",
        "cost": "硬件 3k–15k + 移植",
        "note": "到这一档才有富余，但成本也最高",
    })

    return out


def main() -> int:
    rows = report()
    print("=" * 100)
    print("  600 件/分 目标：各档收益测算")
    print()
    print("  ⚠ 重要：下表是**推算模型**，不是实测。")
    print("    基准（903ms / OCR 860ms）来自官方实测记录；")
    print("    各档的加速比来自公开资料的量级估计，必须在本机实测复核后才能对外引用。")
    print(f"  目标节拍 {TARGET_MS:.0f}ms（600 件/分）· 当前 {BASE_TOTAL_MS:.0f}ms "
          f"（{items_per_min(BASE_TOTAL_MS):.0f} 件/分）")
    print("=" * 100)
    print()
    LAYER_CN = {"camera": "取图", "preprocess": "预处理", "ocr": "OCR",
                "judge": "判定", "record": "归档", "io": "PLC"}
    hdr = (f"{'档':<18}{'单件ms':>9}{'件/分':>9}{'达标':>6}"
           f"  {'瓶颈层':<8}{'质检影响':<26}{'代价'}")
    print(hdr)
    print("-" * 100)
    for r in rows:
        ok = "✅" if r["ms"] <= TARGET_MS else "—"
        bn = LAYER_CN.get(r.get("bn", ""), r.get("bn", ""))
        print(f"{r['tier']:<18}{r['ms']:>9.1f}{r['ipm']:>9.0f}{ok:>6}  "
              f"{bn:<8}{r['quality']:<26}{r['cost']}")
    print("-" * 100)
    print()
    print("说明：")
    for r in rows:
        print(f"  · {r['tier']}：{r['how']}")
        print(f"      {r['note']}")

    # 关键结论
    print()
    print("=" * 100)
    print("结论：")
    reach = [r for r in rows if r["ms"] <= TARGET_MS]
    if reach:
        first = reach[0]
        print(f"  最小改动达标的档位：{first['tier']}")
        print(f"  单件 {first['ms']:.0f}ms → {first['ipm']:.0f} 件/分")
    print(f"  必须走到第 4 档（ONNX）以上才能纯软件达标，"
          f"第 6 档（GPU）才从容。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
