"""上位机：多工位汇总。

★ 与工控机的关系是单向的 —— 它拉数据，不发布命令。
  整个模块可以删掉，产线一行代码不用改。见 puller.py 模块文档。
"""

from .puller import DeviceState, Puller
from .server import Supervisor, serve

__all__ = ["Puller", "DeviceState", "Supervisor", "serve"]
