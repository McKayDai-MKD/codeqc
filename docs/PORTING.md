# 板型移植指南

> 版本 v0.1 ｜ 2026-12-07
> **目的**：让别人拿一块新板子，能照着这份文档把它跑起来。
> **前提诚实说明**：这份文档描述的抽象层，目前**只在一个平台（x86 + Ubuntu）上验证过**。
> 接口形状很可能在接第二块板子时被推翻。这是已知风险，不藏着。

---

## 1. 一块板子需要提供四样东西

| 接口 | 做什么 | 现在有几个实现 |
|---|---|---|
| `CaptureBackend` | 取图（同步 grab 或异步推帧） | simulator / opencv（gige 未实现） |
| `TriggerBackend` | 等产品到位的信号 | timer / manual / file / **modbus** |
| `OutputBackend` | 给 PLC 或继电器信号 | modbus / tcp / file |
| `InferenceBackend` | 模型推理 | 只有 Paddle CPU |

**四个都填上，这套东西就能跑。** 填不全也能跑，`Platform.missing()` 会告诉你缺什么。

---

## 2. 最小移植步骤

### 步骤 1：确认板子的基本情况

```python
import platform
print(platform.machine())      # aarch64 / x86_64
print(platform.system())       # Linux
```

### 步骤 2：装基础依赖

```bash
# 系统依赖
sudo apt install -y python3-opencv libzbar0

# Python 依赖
pip install opencv-python pyyaml numpy pyzbar

# OCR（可选，先跑通其他再说）
pip install paddlepaddle==2.6.2 paddleocr
```

**注意 Paddle 的坑**：3.x 在无 AVX2 的 CPU 上会 `Illegal instruction`。
ARM 板子上 Paddle 通常装不了，需要用 ONNX Runtime 或板子厂商的 NPU SDK。

### 步骤 3：实现四个后端

**取图**（如果板子接 USB 摄像头，可以直接用现有 opencv 实现）：

```python
from codeqc.capabilities.camera import OpenCVBackend
capture = OpenCVBackend(0)          # /dev/video0
```

**取图**（工业相机，需要厂商 SDK）：

```python
from codeqc.platform.base import CaptureBackend

class HikRobotBackend(CaptureBackend):
    """海康 MVS SDK 后端示例（伪代码，未在真实硬件上验证）"""
    def open(self):
        from MvCameraControl_class import MvCamera   # 厂商 SDK
        self.cam = MvCamera()
        # ... 枚举、打开、设置触发模式
    def grab(self, timeout_ms=3000):
        # 工业相机通常是回调推帧，这里用队列中转
        return self._frame_queue.get(timeout=timeout_ms / 1000)
    def on_frame(self, callback):
        # 注册 SDK 回调，把帧塞进 queue 后调 callback
        return True
    def close(self):
        self.cam.Close()
```

**触发**（板子有 GPIO 直接接光电开关）：

```python
from codeqc.platform.base import TriggerBackend, TriggerEvent

class GpioTrigger(TriggerBackend):
    def open(self):
        import gpiod          # 不同板子的 GPIO 库不一样
        self.line = gpiod.request_lines(...)
    def wait(self, timeout_ms=10000):
        # 等上升沿。注意去抖。
        ...
```

**输出**（板子 GPIO 直接驱动继电器）：

```python
from codeqc.platform.base import OutputBackend

class GpioOutput(OutputBackend):
    def open(self): ...
    def set(self, channel, value): ...      # channel 是引脚号
    def close(self): ...
```

**推理**（NPU）：

```python
from codeqc.platform.base import InferenceBackend

class RknnBackend(InferenceBackend):
    def load(self, model_path, **opts):
        from rknnlite.api import RKNNLite
        self.rknn = RKNNLite()
        self.rknn.load_rknn(model_path)
        self.rknn.init_runtime()
    def run(self, inputs):
        return self.rknn.inference(inputs=[inputs["image"]])
```

### 步骤 4：组装成 Platform

```python
from codeqc.platform.base import Platform

board = Platform(
    name="rk3588-board",
    arch="aarch64",
    capture=HikRobotBackend(),
    trigger=GpioTrigger(),
    output=GpioOutput(),
    inference=RknnBackend(),
)
print(board.missing())     # 应该返回 []
```

### 步骤 5：跑起来

```bash
PYTHONPATH=src python -m codeqc.cli run pipelines/example-box.yaml
```

---

## 3. 已知的移植障碍（按难度排）

| # | 障碍 | 现状 | 难度 |
|---|---|---|---|
| 1 | **Paddle 在 ARM 上装不了** | 已抽 `OcrEngine` 接口，onnx 后端骨架在（后处理未实现） | **高**：仍要自己实现 DB/CTC 后处理 |
| 2 | **工业相机 SDK 各有各的接口** | gige 未实现 | 中：每家写一个后端 |
| 3 | **GPIO 库各板不同** | 完全没有 | 中：每板一个后端 |
| 4 | ~~硬编码 `/opt/codeqc`~~ | ✅ **已解决**（`config.py` 自动推导 + `CODEQC_ROOT` 覆盖） | ~~低~~ |
| 4b | ~~OCR 直绑 Paddle~~ | ✅ **已解决**（`inference/base.py` 三后端可换） | ~~中~~ |
| 5 | ~~`sudo reboot` 等系统命令~~ | ✅ **已解决**（`config.reboot()`，失败带人话提示） | ~~低~~ |
| 6 | systemd 服务路径 | 写死 | 低：安装脚本处理 |

> 第 4、5 条已于 2026-12-07 解决（见 `log/LOG.md` 同日期条目）。
> 验证方式：把 `src/` 复制到任意目录，路径会跟着推导过去 —— 「解压即用」成立。

**第 1 条是真正的门槛。** 其他都是工程量。

---

## 4. 现在做不到的事（诚实清单）

| 做不到 | 原因 |
|---|---|
| 「一行命令装好」 | 没有安装脚本，依赖要手动装 |
| 「docker 一键起」 | 没有镜像 |
| 「换板子只改一个文件」 | 要改的地方散在各处（见 §3 第 4、5、6 条） |
| 「NPU 加速」 | 没实现任何 NPU 后端 |
| 「工业相机」 | gige 后端明确报未实现 |

---

## 5. 抽象层目前的一个隐患

`CaptureBackend.grab()` 假定**同步阻塞拿图**。

但工业相机（海康、大恒、Basler）普遍是**回调推帧**：
相机一出图就回调，不是你去问它要。

我加了个 `on_frame(callback)` 作为妥协，但**这是事后补的，没经过真实检验**。

**接第二块板子时，最可能被推翻的就是这个接口。** 届时改动会往上蔓延到 `camera` 能力单元。

---

## 6. 为什么现在还是「纸面标准」

一个接口只有一个实现时，它的形状必然是错的。

现在四个接口：
- `capture` 有 2 个实现（simulator、opencv），**但都是同一种模式（同步拉）**
- `trigger` 有 4 个实现，都验证过（这是最扎实的一块）
- `output` 有 3 个，都验证过
- `inference` 只有 1 个

**只有 trigger 和 output 经过了多实现检验，capture 和 inference 没有。**

所以：**说「这是标准」还早。说「这是一个尝试中的接口约定」准确。**

---

*本文档随移植进展更新。有第二块真实板子后，§5 和 §6 的结论会有变化。*
