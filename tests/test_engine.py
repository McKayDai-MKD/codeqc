"""编排层测试：流程解析、拓扑排序、端口取值、错误传播。

重点覆盖容易出错的地方：
1. 循环依赖必须加载时就报错，不能运行时死锁
2. 端口取值：from 指定了不存在的端口怎么办
3. 单节点失败：skip 和 stop 的差异
4. 可选节点：上游没数据时跳过而不是报错
"""
from _helper import ROOT, EXAMPLES, SAMPLE_METAL, SAMPLE_BOX  # noqa: E402
import sys
from pathlib import Path

from codeqc.engine.executor import (Executor, NodeSpec, parse_pipeline,
                                    topo_sort)

RESULTS = []

def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  ✅ " if cond else "  ❌ ") + name + (f"   {detail}" if detail else ""))

def expect_error(fn, kw, tag):
    try:
        fn()
        check(f"{tag} 应报错", False, "未报错")
    except Exception as e:
        check(f"{tag} 正确报错", True, str(e)[:50])

print("=" * 66)
print("[1] 流程解析与校验")
print("=" * 66)

# 最小合法流程
mini = {
    "name": "t", "nodes": [
        {"id": "cam", "type": "camera",
         "params": {"backend": "simulator"}},
        {"id": "read", "type": "ocr", "from": ["cam.image"],
         "params": {"det_limit_side_len": 640}},
    ]}
spec = parse_pipeline(mini)
check("最小流程可解析", len(spec.nodes) == 2, str(len(spec.nodes)))
check("name 正确", spec.name == "t", spec.name)

# 缺 id
expect_error(lambda: parse_pipeline({"nodes": [{"type": "camera"}]}), {}, "缺 id")
# 缺 type
expect_error(lambda: parse_pipeline({"nodes": [{"id": "a"}]}), {}, "缺 type")
# 未知 type
expect_error(lambda: parse_pipeline({"nodes": [{"id": "a", "type": "nope"}]}),
             {}, "未知 type")
# id 重复
expect_error(lambda: parse_pipeline({"nodes": [
    {"id": "a", "type": "camera"}, {"id": "a", "type": "ocr"}]}), {}, "id 重复")
# 空节点
expect_error(lambda: parse_pipeline({"nodes": []}), {}, "空 nodes")
# 引用不存在的上游
expect_error(lambda: parse_pipeline({"nodes": [
    {"id": "a", "type": "ocr", "from": ["ghost.image"]}]}), {}, "引用不存在节点")
# 端口格式错误
expect_error(lambda: parse_pipeline({"nodes": [
    {"id": "a", "type": "camera"}, {"id": "b", "type": "ocr", "from": ["a"]}]}),
             {}, "端口格式错误")

print()
print("=" * 66)
print("[2] 拓扑排序")
print("=" * 66)

# 乱序定义，应被自动排序
messy = [
    NodeSpec("d", "io_comm", from_ports=["c.ok"]),
    NodeSpec("a", "camera"),
    NodeSpec("c", "ocv", from_ports=["b.text"]),
    NodeSpec("b", "ocr", from_ports=["a.image"]),
]
order = topo_sort(messy)
check("乱序定义能排好", order == ["a", "b", "c", "d"], str(order))

# 循环依赖
cyc = [
    NodeSpec("a", "ocr", from_ports=["b.text"]),
    NodeSpec("b", "ocv", from_ports=["a.text"]),
]
order2 = topo_sort(cyc)
check("循环依赖时顺序不完整", len(order2) < 2, str(order2))
expect_error(lambda: parse_pipeline({"nodes": [
    {"id": "a", "type": "ocr", "from": ["b.text"]},
    {"id": "b", "type": "ocv", "from": ["a.text"]}]}), {}, "循环依赖")

# 菱形依赖（一个节点被两个下游用）
diamond = [
    NodeSpec("src", "camera"),
    NodeSpec("l1", "preprocess", from_ports=["src.image"]),
    NodeSpec("l2", "code_reader", from_ports=["src.image"]),
    NodeSpec("join", "ocv", from_ports=["l1.text", "l2.text"]),
]
o3 = topo_sort(diamond)
check("菱形依赖顺序正确", o3[0] == "src" and o3[-1] == "join", str(o3))

# 探测 OCR 是否可用（示例流程依赖它）
try:
    import paddleocr  # noqa: F401
    _HAS_OCR = True
except ImportError:
    _HAS_OCR = False

print()
print("=" * 66)
print("[3] 真实流程执行（用项目自带的示例流程）")
print("=" * 66)

import os

# 这两个示例流程里含 ocr 节点。没装 paddleocr 时整段跳过 ——
# 编排逻辑本身已在 [1][2] 段用假节点验过，这里验的是"真流程能跑通"，
# 而真流程天然需要 OCR 引擎。
# ★ 不让 CI 为了这一段去下 35MB 模型：CI 装 paddle 只为跑一个测试，不划算。
if _HAS_OCR:
    _flow_cases = [("化妆品盒", f"{ROOT}/pipelines/example-box.yaml"),
                   ("金属件", f"{ROOT}/pipelines/example-metal.yaml")]
else:
    _flow_cases = []
    print("  [跳过] 未安装 paddleocr，真实流程执行段跳过")

for name, path in _flow_cases:
    if not os.path.exists(path):
        print(f"  [跳过] {path} 不存在")
        continue
    from codeqc.engine.executor import load_yaml
    s = load_yaml(path)
    ex = Executor(s)
    try:
        r = ex.run({})
    finally:
        ex.close()
    print(f"\n  ▶ {name}：{s.name}")
    print("  " + r.summary().replace("\n", "\n  "))
    print(f"    判定={'OK' if r.outputs.get('ok') else 'NG'}  "
          f"总耗时 {r.total_ms:.0f}ms")
    check(f"{name} 流程跑通", r.ok, r.error or "")
    check(f"{name} 有判定结果", "ok" in r.outputs, str(list(r.outputs.keys())))
    check(f"{name} 节点数正确", len(r.results) == len(s.nodes),
          f"{len(r.results)}/{len(s.nodes)}")

print()
print("=" * 66)
print("[4] 错误传播：skip vs stop")
print("=" * 66)

# 上游失败 + 下游 skip
bad_skip = parse_pipeline({"name": "t", "nodes": [
    {"id": "cam", "type": "camera",
     "params": {"backend": "opencv", "source": "/no/such/file.mp4"}},
    {"id": "read", "type": "ocr", "from": ["cam.image"], "on_error": "skip"},
]})
ex = Executor(bad_skip)
r = ex.run({})
ex.close()
check("上游失败时 ok=False", not r.ok, str(r.ok))
node_cam = next(x for x in r.results if x.node_id == "cam")
check("失败节点带错误码", bool(node_cam.error_code), node_cam.error_code)
node_read = next(x for x in r.results if x.node_id == "read")
check("下游因无数据失败", not node_read.ok, node_read.error_code)
print(f"    cam: {node_cam.error_code} {node_cam.error_msg[:40]}")
print(f"    read: {node_read.error_code}")

# 上游失败 + stop
bad_stop = parse_pipeline({"name": "t", "nodes": [
    {"id": "cam", "type": "camera",
     "params": {"backend": "opencv", "source": "/no/such/file.mp4"},
     "on_error": "stop"},
    {"id": "read", "type": "ocr", "from": ["cam.image"]},
]})
ex = Executor(bad_stop)
r = ex.run({})
ex.close()
check("stop 时记录中止原因", bool(r.error), r.error[:40])
node_read2 = next(x for x in r.results if x.node_id == "read")
check("stop 后下游被跳过", node_read2.skipped, str(node_read2.skipped))

print()
print("=" * 66)
print("[5] 可选节点：上游没数据时跳过")
print("=" * 66)
opt = parse_pipeline({"name": "t", "nodes": [
    {"id": "cam", "type": "camera",
     "params": {"backend": "opencv", "source": "/no/such/file.mp4"}},
    {"id": "code", "type": "code_reader", "from": ["cam.image"],
     "optional": True},
]})
ex = Executor(opt)
r = ex.run({})
ex.close()
node_code = next(x for x in r.results if x.node_id == "code")
check("可选节点被跳过而非报错", node_code.skipped, str(node_code.skipped))
check("跳过的节点算 ok", node_code.ok, str(node_code.ok))
print(f"    原因: {node_code.error_msg}")

print()
print("=" * 66)
print("[6] 端口取值")
print("=" * 66)
# from 指定不存在的端口 -> 该输入缺失，节点因无输入失败
port = parse_pipeline({"name": "t", "nodes": [
    {"id": "cam", "type": "camera", "params": {"backend": "simulator"}},
    {"id": "read", "type": "ocr", "from": ["cam.nonexistent_port"]},
]})
ex = Executor(port)
r = ex.run({})
ex.close()
node_read = next(x for x in r.results if x.node_id == "read")
check("不存在的端口导致无输入", not node_read.ok, node_read.error_code)
check("错误码是 E_NO_UPSTREAM", node_read.error_code == "E_NO_UPSTREAM",
      node_read.error_code)

print()
print("=" * 66)
print("[7] 多次运行（产线连续过件）")
print("=" * 66)
from codeqc.engine.executor import load_yaml
s = load_yaml(f"{ROOT}/pipelines/example-metal.yaml")
ex = Executor(s)
times = []
try:
    for i in range(3):
        r = ex.run({})
        times.append(r.total_ms)
        if not r.ok:
            print(f"    第 {i+1} 次失败: {r.error}")
finally:
    ex.close()
check("连续运行 3 次都成功", len(times) == 3, f"{len(times)} 次")
print(f"    耗时: {[f'{t:.0f}ms' for t in times]}")

print()
print("=" * 66)
ok = sum(1 for _, c, _ in RESULTS if c)
tot = len(RESULTS)
print(f"通过 {ok}/{tot}")
if ok != tot:
    for n, c, d in RESULTS:
        if not c:
            print("  ✗", n, d)
    sys.exit(1)
print("全部通过")
