"""能力单元基类：定义插件契约。

契约来自 docs/ARCHITECTURE.md §4，由同类产品 79 个模块的 12 个导出符号简化而来。
同类产品每个模块要写 12 个方法，我们只要 8 个 —— 减少了 33% 的样板代码。

设计原则：
1. schema() 返回参数定义，驱动 UI 自动生成（抄同类产品最值钱的一条）
2. 每个参数必须带「人话帮助」—— 这是同类产品最缺的
3. run() 只做纯计算，不碰 IO；失败抛 CapabilityError，由引擎统一处理
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


class CapabilityError(Exception):
    """能力执行失败。带 error_code 便于上层区分处理。"""
    def __init__(self, message: str, code: str = "E_UNKNOWN", detail: Any = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.detail = detail


@dataclass
class Param:
    """一个参数的定义。抄同类产品的 Parameter 模型，但加了 label 和 help。

    同类产品的写法：
        <Parameter Id="SiePLCConnectRack" Type="Number" MinValue="0" MaxValue="65535" />
    我们的写法：
        Param("rack", "number", 0, 0, 65535, label="机架号",
              help="西门子 PLC 的机架号，一般 S7-1200 是 0")

    差别就在 label 和 help —— 同类产品有上百个这种 ID 名，新手根本不知道填什么。
    """
    key: str
    type: str                       # number / string / bool / enum / roi / path
    default: Any = None
    min: float | None = None
    max: float | None = None
    step: float | None = None
    unit: str = ""
    options: list[str] = field(default_factory=list)   # type=enum 时
    label: str = ""                 # 中文名（人话）
    help: str = ""                  # 一句话说明（人话）
    group: str = ""                 # 分组，UI 按组渲染
    required: bool = False
    pattern: str = ""               # 正则校验（type=string 时）

    def to_dict(self) -> dict:
        return {k: v for k, v in {
            "key": self.key, "type": self.type, "default": self.default,
            "min": self.min, "max": self.max, "step": self.step, "unit": self.unit,
            "options": self.options or None, "label": self.label, "help": self.help,
            "group": self.group, "required": self.required, "pattern": self.pattern or None,
        }.items() if v is not None and v != ""}


@runtime_checkable
class Capability(Protocol):
    """插件契约。所有能力单元都实现这 8 个成员。"""

    name: str
    version: str

    def schema(self) -> list[Param]:
        """返回参数定义。驱动 UI 生成 + 参数校验 + 文档生成。"""
        ...

    def validate(self, params: dict) -> list[str]:
        """校验参数。返回人话错误列表，不抛异常。"""
        ...

    def setup(self, params: dict, ctx: dict | None = None) -> None:
        """初始化（加载模型、建立连接）。只做一次。"""
        ...

    def run(self, inputs: dict, params: dict, ctx: dict | None = None) -> dict:
        """核心执行。返回 dict，键名即为输出端口名。"""
        ...

    def teardown(self) -> None:
        """释放资源。必须幂等，可以重复调用。"""
        ...

    # 可选：仅训练型模块实现
    def can_train(self) -> bool:
        return False

    def train(self, samples: list, params: dict) -> dict:
        raise CapabilityError("该模块不支持训练", "E_NOT_TRAINABLE")


class BaseCapability:
    """提供通用实现，子类只需写 name/schema/run。"""

    name = "base"
    version = "0.1.0"

    def __init__(self):
        self._params: dict = {}
        self._ready = False

    # ── 参数校验（通用实现，子类可覆盖）──────────────
    def validate(self, params: dict) -> list[str]:
        errs: list[str] = []
        schema = {p.key: p for p in self.schema()}
        for p in schema.values():
            if p.required and (params.get(p.key) is None):
                errs.append(f"「{p.label or p.key}」必填")
                continue
            v = params.get(p.key, p.default)
            if v is None:
                continue
            if p.type == "number":
                if not isinstance(v, (int, float)):
                    errs.append(f"「{p.label or p.key}」应为数字，收到 {type(v).__name__}")
                else:
                    if p.min is not None and v < p.min:
                        errs.append(f"「{p.label or p.key}」不能小于 {p.min}{p.unit}")
                    if p.max is not None and v > p.max:
                        errs.append(f"「{p.label or p.key}」不能大于 {p.max}{p.unit}")
            elif p.type == "enum" and p.options and v not in p.options:
                errs.append(f"「{p.label or p.key}」只能是 {p.options} 之一，收到 {v}")
            elif p.type == "bool" and not isinstance(v, bool):
                errs.append(f"「{p.label or p.key}」应为 true/false")
            elif p.type == "string" and p.pattern:
                import re
                if not re.match(p.pattern, str(v)):
                    errs.append(f"「{p.label or p.key}」格式不正确：{v}")
        for k in params:
            if k not in schema:
                errs.append(f"未知参数「{k}」")
        return errs

    def setup(self, params: dict, ctx: dict | None = None) -> None:
        errs = self.validate(params)
        if errs:
            raise CapabilityError("参数不合法：" + "；".join(errs), "E_BAD_PARAM")
        self._params = {p.key: params.get(p.key, p.default) for p in self.schema()}
        self._ready = True

    def run(self, inputs: dict, params: dict, ctx: dict | None = None) -> dict:
        raise NotImplementedError

    def teardown(self) -> None:
        self._ready = False

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.name} v{self.version}>"
