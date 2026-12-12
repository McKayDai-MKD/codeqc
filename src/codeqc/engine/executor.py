"""流程执行器：把 YAML 定义的节点图跑起来。

设计要点（为什么不写成简单的顺序调用）：

1. **连线按「节点.端口」命名**
   同类产品的 Link 字段就是这个意思（`Link="ImageInTask.Image"`）。
   我们借鉴：`from: [ocr.text]`。
   有了端口，一个节点可以产出多个东西给不同下游用。

2. **拓扑排序，不靠人排顺序**
   YAML 里节点顺序可以乱写，执行器自己算依赖。
   循环依赖必须在加载时报错，不能等运行时死锁。

3. **每个节点都有耗时和错误记录**
   同类产品每个模块带 ProcessTime + ErrorCode，我们借鉴并加强：
   记输入端口、输出端口、耗时、错误码、错误信息。

4. **单节点失败有两种处理**
   - `on_error: skip`  —— 跳过该节点，下游拿不到它的输出（默认）
   - `on_error: stop`  —— 整个流程中止
   产线上多半要 skip：一个检测环节挂了不应该让整条线停。

5. **不引入第三方依赖**
   YAML 解析用 PyYAML（已有），其余全部标准库。
"""
from __future__ import annotations

import importlib
import time
import traceback
from dataclasses import dataclass, field
from typing import Any

from ..capabilities.base import CapabilityError


# ── 能力单元注册表 ──────────────────────────────────────
# 显式注册，不用自动扫描。
# 理由：自动扫描在打包/部署时容易出问题（路径不对就找不到模块），
# 而且显式列表本身就是一份「我们有哪些能力」的清单，比魔法更可靠。
REGISTRY: dict[str, str] = {
    "camera": "codeqc.capabilities.camera:Camera",
    "preprocess": "codeqc.capabilities.preprocess:Preprocess",
    "crop": "codeqc.capabilities.crop:Crop",
    "locate": "codeqc.capabilities.locate:Locate",
    "ocr": "codeqc.capabilities.ocr:OCR",
    "ocv": "codeqc.capabilities.ocv:OCV",
    "code_reader": "codeqc.capabilities.code_reader:CodeReader",
    "io_comm": "codeqc.capabilities.io_comm:IoComm",
    "record": "codeqc.capabilities.record:Record",
    "quality": "codeqc.capabilities.quality_cap:Quality",
    "mes": "codeqc.capabilities.mes:MesReport",
}


def load_capability(type_name: str):
    """按类型名实例化能力单元。"""
    if type_name not in REGISTRY:
        raise ValueError(
            f"未知节点类型「{type_name}」。可用：{sorted(REGISTRY)}")
    mod_path, cls_name = REGISTRY[type_name].split(":")
    mod = importlib.import_module(mod_path)
    return getattr(mod, cls_name)()


# ── 数据结构 ────────────────────────────────────────────
@dataclass
class NodeSpec:
    id: str
    type: str
    params: dict = field(default_factory=dict)
    from_ports: list[str] = field(default_factory=list)
    on_error: str = "skip"      # skip | stop
    optional: bool = False      # 为 True 时，输入缺失不报错，直接跳过

    def inputs_map(self) -> dict[str, str]:
        """把 ["ocr.text", "ocr.lines"] 解析成 {"text": "ocr", "lines": "ocr"}

        端口名取「.」后面那段。如果上游输出里没有这个键，
        执行时按「整包传入」处理（见 Executor._collect_inputs）。
        """
        m = {}
        for p in self.from_ports:
            if "." not in p:
                raise ValueError(f"节点 {self.id} 的输入「{p}」格式应为 节点名.端口名")
            src, port = p.rsplit(".", 1)
            m[port] = src
        return m


@dataclass
class PipelineSpec:
    name: str
    nodes: list[NodeSpec]
    version: int = 1
    description: str = ""
    output: dict = field(default_factory=dict)


@dataclass
class NodeResult:
    node_id: str
    type: str
    ok: bool
    outputs: dict = field(default_factory=dict)
    elapsed_ms: float = 0.0
    error_code: str = ""
    error_msg: str = ""
    skipped: bool = False

    def to_dict(self) -> dict:
        return {
            "node": self.node_id, "type": self.type, "ok": self.ok,
            "skipped": self.skipped, "elapsed_ms": round(self.elapsed_ms, 2),
            "outputs": sorted(self.outputs.keys()),
            "error_code": self.error_code or None,
            "error_msg": self.error_msg or None,
        }


@dataclass
class RunResult:
    ok: bool
    results: list[NodeResult]
    outputs: dict           # 最后一个节点的输出 / output 指定的
    total_ms: float
    error: str = ""

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "total_ms": round(self.total_ms, 2),
            "error": self.error or None,
            "nodes": [r.to_dict() for r in self.results],
            "outputs": {k: v for k, v in self.outputs.items()
                        if k in ("ok", "count", "reason", "ng_fields", "text")},
        }

    def summary(self) -> str:
        """一行摘要，给人看的。"""
        lines = []
        for r in self.results:
            mark = "跳过" if r.skipped else ("OK" if r.ok else "失败")
            lines.append(f"  {r.node_id:12s} {r.type:14s} {mark:4s} {r.elapsed_ms:8.1f}ms"
                         + (f"  {r.error_code}" if r.error_code else ""))
        return "\n".join(lines)


# ── 加载与校验 ──────────────────────────────────────────
def parse_pipeline(d: dict) -> PipelineSpec:
    """从 dict 解析流程定义。所有校验都在这里做完。"""
    if not isinstance(d, dict):
        raise ValueError("流程定义必须是字典（YAML 的顶层）")
    name = d.get("name") or "未命名流程"
    raw_nodes = d.get("nodes")
    if not raw_nodes:
        raise ValueError("流程里没有节点（nodes 为空）")

    seen = set()
    nodes = []
    for i, rn in enumerate(raw_nodes):
        if not isinstance(rn, dict):
            raise ValueError(f"第 {i+1} 个节点格式错误，应为字典")
        nid = rn.get("id")
        if not nid:
            raise ValueError(f"第 {i+1} 个节点缺少 id")
        if nid in seen:
            raise ValueError(f"节点 id 重复：{nid}")
        seen.add(nid)
        ntype = rn.get("type")
        if not ntype:
            raise ValueError(f"节点 {nid} 缺少 type")
        if ntype not in REGISTRY:
            raise ValueError(f"节点 {nid} 的类型「{ntype}」不存在。"
                             f"可用：{sorted(REGISTRY)}")
        outs = rn.get("from") or []
        if isinstance(outs, str):
            outs = [outs]
        nodes.append(NodeSpec(
            id=nid, type=ntype, params=rn.get("params") or {},
            from_ports=outs, on_error=rn.get("on_error", "skip"),
            optional=bool(rn.get("optional", False))))

    spec = PipelineSpec(name=name, nodes=nodes,
                        version=int(d.get("version", 1)),
                        description=d.get("description", "") or "",
                        output=d.get("output") or {})

    # 校验：输入引用的节点必须存在
    ids = {n.id for n in nodes}
    for n in nodes:
        for p in n.from_ports:
            if "." not in p:
                raise ValueError(f"节点 {n.id} 的输入「{p}」格式应为 节点名.端口名")
            src = p.rsplit(".", 1)[0]
            if src not in ids:
                raise ValueError(f"节点 {n.id} 引用了不存在的上游节点「{src}」")

    # 校验：不能有循环依赖
    order = topo_sort(spec.nodes)
    if len(order) != len(nodes):
        raise ValueError("流程存在循环依赖，无法确定执行顺序")

    return spec


def topo_sort(nodes: list[NodeSpec]) -> list[str]:
    """拓扑排序。返回可执行顺序的节点 id 列表。

    用 Kahn 算法。有环时返回的顺序会短于节点数，由调用方判断。
    """
    deps = {n.id: {p.rsplit(".", 1)[0] for p in n.from_ports} for n in nodes}
    indeg = {nid: len(d) for nid, d in deps.items()}
    succ: dict[str, set[str]] = {nid: set() for nid in deps}
    for nid, d in deps.items():
        for s in d:
            succ[s].add(nid)

    queue = [nid for nid, d in indeg.items() if d == 0]
    # 保证同一层的节点按定义顺序执行，结果可复现
    order_hint = {n.id: i for i, n in enumerate(nodes)}
    queue.sort(key=lambda x: order_hint[x])
    out = []
    while queue:
        cur = queue.pop(0)
        out.append(cur)
        for nxt in sorted(succ[cur], key=lambda x: order_hint[x]):
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                queue.append(nxt)
    return out


# ── 执行器 ──────────────────────────────────────────────
class Executor:
    """按流程定义执行。可重复调用 run()，内部保持能力单元实例。"""

    def __init__(self, spec: PipelineSpec):
        self.spec = spec
        self._instances: dict[str, Any] = {}
        self._order = topo_sort(spec.nodes)
        self._node_map = {n.id: n for n in spec.nodes}
        self._setup_done: set[str] = set()

    def _instance(self, node: NodeSpec):
        if node.id not in self._instances:
            self._instances[node.id] = load_capability(node.type)
        return self._instances[node.id]

    def _ensure_setup(self, node: NodeSpec) -> None:
        if node.id in self._setup_done:
            return
        inst = self._instance(node)
        inst.setup(dict(node.params))
        self._setup_done.add(node.id)

    def _collect_inputs(self, node: NodeSpec, results: dict[str, NodeResult]) -> dict:
        """把上游输出组装成本节点的输入。

        规则：
          - from: [ocr.text]        -> 取 ocr 输出里的 text 键
          - from: [ocr]             -> 把 ocr 的整个输出当输入（端口名不重要时用）
          - 上游被跳过或失败        -> 该端口缺失，由 optional 决定是否报错
        """
        inputs: dict = {}
        for p in node.from_ports:
            src, port = p.rsplit(".", 1)
            r = results.get(src)
            if r is None or not r.ok or r.skipped:
                continue
            if port in r.outputs:
                inputs[port] = r.outputs[port]
            elif port in ("*", "all"):
                inputs.update(r.outputs)
        return inputs

    def run(self, ctx: dict | None = None) -> RunResult:
        t_start = time.perf_counter()
        results: dict[str, NodeResult] = {}
        stopped = False
        stop_reason = ""

        for nid in self._order:
            node = self._node_map[nid]
            if stopped:
                results[nid] = NodeResult(nid, node.type, False, skipped=True,
                                          error_msg="上游中止")
                continue

            inputs = self._collect_inputs(node, results)

            # 输入完全为空且节点声明了可选 -> 跳过
            if node.from_ports and not inputs:
                if node.optional:
                    results[nid] = NodeResult(nid, node.type, True, skipped=True,
                                              error_msg="上游未产出数据，按可选跳过")
                    continue
                results[nid] = NodeResult(
                    nid, node.type, False, error_code="E_NO_UPSTREAM",
                    error_msg=f"上游没有产出（需要 {node.from_ports}）")
                if node.on_error == "stop":
                    stopped, stop_reason = True, f"{nid}: 上游无数据"
                continue

            t0 = time.perf_counter()
            try:
                self._ensure_setup(node)
                inst = self._instance(node)
                outputs = inst.run(inputs, dict(node.params), ctx or {})
                if not isinstance(outputs, dict):
                    raise CapabilityError(
                        f"节点 {nid} 的 run() 返回值不是字典", "E_BAD_OUTPUT")
                ms = (time.perf_counter() - t0) * 1000
                results[nid] = NodeResult(nid, node.type, True,
                                          outputs=outputs, elapsed_ms=ms)
            except CapabilityError as e:
                ms = (time.perf_counter() - t0) * 1000
                results[nid] = NodeResult(nid, node.type, False, elapsed_ms=ms,
                                          error_code=e.code, error_msg=e.message)
                if node.on_error == "stop":
                    stopped, stop_reason = True, f"{nid}: {e.message}"
            except Exception as e:
                ms = (time.perf_counter() - t0) * 1000
                results[nid] = NodeResult(
                    nid, node.type, False, elapsed_ms=ms,
                    error_code="E_UNEXPECTED",
                    error_msg=f"{type(e).__name__}: {e}")
                if node.on_error == "stop":
                    stopped, stop_reason = True, f"{nid}: {e}"

        total_ms = (time.perf_counter() - t_start) * 1000

        # 取最终输出：优先 output.from 指定，否则取最后一个成功节点
        final: dict = {}
        src = (self.spec.output or {}).get("from")
        if src and src in results and results[src].ok:
            final = dict(results[src].outputs)
        else:
            for nid in reversed(self._order):
                r = results.get(nid)
                if r and r.ok and not r.skipped:
                    final = dict(r.outputs)
                    break

        ok = all(r.ok or r.skipped for r in results.values())
        return RunResult(ok=ok, results=list(results.values()), outputs=final,
                         total_ms=total_ms, error=stop_reason)

    def close(self) -> None:
        for nid, inst in self._instances.items():
            try:
                inst.teardown()
            except Exception:
                pass
        self._instances.clear()
        self._setup_done.clear()


# ── YAML 加载入口 ───────────────────────────────────────
def load_yaml(path: str) -> PipelineSpec:
    """从 YAML 文件加载流程。"""
    import yaml
    with open(path, encoding="utf-8") as f:
        d = yaml.safe_load(f)
    return parse_pipeline(d)


def load_text(text: str) -> PipelineSpec:
    """从 YAML 字符串加载流程（测试用）。"""
    import yaml
    return parse_pipeline(yaml.safe_load(text))
