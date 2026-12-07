# codeqc

[![CI](https://github.com/McKayDai-MKD/codeqc/actions/workflows/ci.yml/badge.svg)](https://github.com/McKayDai-MKD/codeqc/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-3ddc97.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.9%2B-4a9eff.svg)](pyproject.toml)

**开源的工业喷码质量检测系统（OCV）。** 相机 → 识别 → 判定 → PLC，一条命令跑通。

用于产线上「印的字对不对」这一道工序：日期打歪了吗、批号对不对、条码扫得出吗、有没有漏印。
判完给 PLC 一个 OK/NG 信号，让产线自动剔除。

**[→ 官网 codeqc.pages.dev](https://codeqc.pages.dev)** · 有截图、有架构图、有做不到的清单

<a href="https://codeqc.pages.dev">
<picture>
  <img src="site/assets/screenshot.jpg" alt="codeqc 界面：左侧超大 OK/NG 判定，右侧产量与节拍，下方最近判定记录" width="880">
</picture>
</a>

> 上面是操作工界面。产线上 5 米外要能一眼看出这台机器在不在正常干活，
> 所以 OK/NG 占了三分之一屏，字号最大到 96px。

---

## 它能做什么

| 能力 | 说明 |
|---|---|
| **喷码识别** | 日期、批号、序列号、净含量等字段抽取（PP-OCR） |
| **条码解码** | EAN-13 / Code128 / 二维码（独立模块，OCR 检不出条码） |
| **规则判定** | 格式校验、**日期合法性**（20251301、20250230 都能判出来）、数值越界 |
| **形近字容错** | `D732120` 被识别成 `DT32120` 时不会误判成「漏印」 |
| **PLC 通信** | Modbus TCP 写线圈/寄存器，OK/NG 双通道，可配脉冲宽度与极性 |
| **真实触发** | 读 PLC 线圈等产品到位信号，**不是定时轮询** —— 这决定了计件准不准 |
| **结果入库** | SQLite，明细留 7 天 + 小时聚合留 2 年 |
| **本地界面** | 生产页（操作工）/ 统计页（班组长）/ 参数页（工程师），零依赖网页 |
| **远程运维** | 原子升级、断电自动回滚、遥测（独立进程，主程序崩溃仍存活） |

---

## 快速开始

### 只用样图跑一次（不需要相机、不需要 PLC）

```bash
git clone https://github.com/McKayDai-MKD/codeqc.git
cd codeqc
pip install -e ".[full]"

# 看有哪些能力单元和参数
codeqc types

# 看流程会按什么顺序执行
codeqc plan pipelines/example-metal.yaml

# 真正跑一次
codeqc run pipelines/example-metal.yaml
```

预期输出：

```
流程：金属件序列号检测
======================================================================
  cam          camera         OK      157.0ms
  pre          preprocess     OK        3.0ms
  read         ocr            OK     3796.0ms
  judge        ocv            OK        4.1ms
  rec          record         OK        1.5ms
  out          io_comm        OK        1.0ms
======================================================================
判定：OK  合格
原因：全部通过
总耗时：3961 ms
```

### 启动界面

```bash
python -m codeqc.engine.ui_server --pipeline pipelines/example-metal.yaml --port 8080
# 浏览器打开 http://127.0.0.1:8080
```

界面分三个页签：
- **生产**：超大 OK/NG，5 米外看得出机器在不在正常干活
- **统计**：产量、合格率、NG 原因分布、分小时趋势
- **设备设置**：所有参数带中文说明，改完重载生效

---

## 为什么值得看

### 1. 不绑死在某块板子上

四层抽象，换硬件只改一层：

| 抽象 | 已有实现 |
|---|---|
| `capture`（取图） | simulator / opencv |
| `trigger`（触发） | timer / manual / file / **modbus 线圈** |
| `output`（输出） | modbus / tcp / file |
| `inference`（推理） | paddle / onnx / null |

移植指南见 [`docs/PORTING.md`](docs/PORTING.md)，含六个已知障碍按难度排序。

### 2. 所有性能数字都是实测的

在**无 GPU、无 AVX2** 的普通 x86 工控机上：

| 指标 | 数字 |
|---|---|
| OCR 单帧 | **1.85 秒**（12MP 图，`det_limit_side_len=640`） |
| 常驻吞吐 | **68 件/分钟** |
| 内存 | 60 秒连续跑无增长 |
| 断电恢复 | 升级中/切换后/运行中 三个阶段均通过 |
| 测试 | **455 项** |

### 3. 诚实说明哪里不行

见 [`docs/CAPABILITY-GAPS.md`](docs/CAPABILITY-GAPS.md)。包括：

- 清晰度判定（模糊/断笔）需要多档实拍样本才能定阈值，**没有做**
- 工业相机 GigE 后端**明确报未实现**，不假装支持
- 配方热切换、在途产品保护需要知道客户产线节拍，**留了接口没实现**

**假成功比没功能更糟**，所以宁可报错。

---

## 架构

```
YAML 流程定义
     ↓
Worker（常驻，模型只加载一次）
     ↓
Executor（拓扑排序、端口取值、错误传播）
     ↓
能力单元 camera / preprocess / ocr / ocv / code_reader / io_comm / record
     ↓
PLC / 文件 / TCP / SQLite
```

详见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)。

### 改检测逻辑不用改代码

```yaml
name: 湿巾纸箱检测
nodes:
  - id: cam
    type: camera
    params: {backend: opencv, source: 0}

  - id: read
    type: ocr
    from: [cam.image]
    params: {det_limit_side_len: 640}

  - id: judge
    type: ocv
    from: [read.text]
    params: {rules: "date=20\\d{6}:date;batch=CD\\d{4}:format"}

  - id: out
    type: io_comm
    from: [judge.ok, judge.reason]
    params:
      protocol: modbus_tcp
      host: 192.168.1.10
      ok_addr: 20      # OK 走线圈 20
      ng_addr: 21      # NG 走线圈 21（必须是不同地址）
      pulse_ms: 100
```

---

## 环境要求

| 项 | 要求 |
|---|---|
| Python | 3.9+ |
| 系统 | Linux（推荐 Ubuntu 22.04）；Windows/macOS 可跑但未经充分验证 |
| 内存 | 2 GB 起（加载 OCR 模型后约 600 MB） |
| 显卡 | **不需要**。纯 CPU 可跑 68 件/分钟 |
| 相机 | 可不接（有模拟器）；USB 相机走 opencv 后端 |

**Paddle 版本必须锁 2.6.x。** 3.x 在没有 AVX2 的老 CPU 上会 `Illegal instruction`。

---

## 测试

```bash
pip install -e ".[full]"

# 全部测试
bash runall.sh

# 单个模块
pytest tests/test_ocv.py -v
```

测试覆盖：能力单元、编排、Worker 状态机、触发器去抖、IO 断网退避、
断电恢复、进程隔离、界面接口安全边界。

---

## 许可证

[Apache-2.0](LICENSE)

**这个项目不会做「开源版删功能、商业版才给全」那一套。**
开源版是能跑通生产的完整版。如果你需要上门装机、配方调参、产线对接，
那是服务，另议。

---

## 参与

见 [`CONTRIBUTING.md`](CONTRIBUTING.md)。

最需要帮助的地方：

- **真实产线的样本图**（特别是模糊、断笔、虚印的 NG 样本）
- **不同 PLC 的对接经验**（西门子 S7、三菱 MC、欧姆龙 FINS）
- **其他板型的移植**（RK3588 / Jetson / 树莓派）

---

## 正在解决什么

**→ [四个真实难点，按「真正卡住人的程度」排序](docs/DIFFICULTIES.md)**

一句话：**AI 认字是最容易的那一项**（现成模型就能干，半天搞定）。

真正难的是这两件：

| 难点 | 为什么难 |
|---|---|
| 稳定跑一万小时不出事 | 相机掉线、PLC 抖动、磁盘满、跳闸重启 —— 每件都让产线停 |
| 定义「什么算不合格」 | 品控、生产、老板三方标准不一样，系统只能有一个阈值 |

这两项都还没解决，卡在哪写在上面那份文档里。

## 已知的边界

这套东西在虚拟机里跑过 455 项断言（16 个套件），**但没在真实产线上跑过一分钟**。

如果你打算用，建议先做一件事：**拿你自己的图跑一遍 `codeqc run`，看结果对不对。**
这比看文档有用。
