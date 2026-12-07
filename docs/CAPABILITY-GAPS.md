# 能力补漏（第二轮）

> 日期：2026-12-07 ｜ 触发：补完运维层后重新对同类产品做一次全面比对，发现仍有遗漏
> 方法：从 `libon_system.so`（1509 个函数）按功能类别扫描，找我们架构里没覆盖的
> **结论：又找到 3 个必须补的能力，架构从 29 → 34 个单元**

---

## 1. 这一轮找到什么

| 类别 | 同类产品函数数 | 我们有没有 | 判断 |
|---|---|---|---|
| **相机管理**（含断线恢复） | 156 | ❌ 只有 `image_source` 一个空壳 | **必须补** |
| **配方/项目管理** | 34 | ❌ 完全没有 | **必须补** |
| **数据统计**（OK/NG 历史） | 95 | ⚠️ 只有 `save_result` | **必须补** |
| 生产报表导出 | 13 | ⚠️ 只有 `report` | 已覆盖，但要看细节 |
| 用户/权限 | 9 | ❌ 没有 | **不补**（见 §5） |
| 报警 | 1 | ⚠️ 分散在各处 | 已覆盖 |
| 时间/NTP 同步 | 36 | ❌ 没有 | **必须补**（藏在细节里） |
| 屏幕标定 | 3 | ❌ 没有 | 暂不补 |

---

## 2. 补漏一：相机管理（不只是"取图"）

### 2.1 同类产品做了什么

`CCameraDataSwap`、`CCameraManager`、`CCameraObject` 合计 156 个函数。抽查到的关键方法：

```
CCameraDataSwap::initDataSwap              初始化数据交换
CCameraDataSwap::resetCameraGlobal         相机全局参数重置
CCameraDataSwap::resetCameraPixelSize      像素尺寸重置
CCameraDataSwap::resetCameraSetting        相机参数重置
CCameraDataSwap::setCameraID               相机 ID
CCameraObject::resetDeviceLostFrame        **设备掉线帧恢复**
```

配置里 `GlobalSettings.xml`：

```xml
<Parameter Id="DeviceCameraNum" Value="1" MinValue="1" MaxValue="8" />
```

**说明它支持 1–8 个相机，且有独立的相机对象管理。**

### 2.2 我的错误

我在 `ARCHITECTURE.md` 里把 `image_source` 写成"相机取图 / 文件 / 视频 / 模拟器"，一句话带过。**这严重低估了。**

真实的相机模块要处理：

| 必须处理的场景 | 不处理的后果 |
|---|---|
| **掉线检测与自动重连** | 网线松了、相机重启，程序就卡死或一直报错，产线停 |
| **掉线期间的帧策略** | 掉线时的帧要不要计为 NG？不计会让质量数据失真，计了会误判 |
| **多相机同步** | 两台相机拍同一个产品，时间戳必须对得上 |
| **像素尺寸标定** | 不知道 1 像素 = 多少毫米，所有尺寸测量都是错的 |
| **曝光/增益在线调整** | 换批次材料后亮度变了，要能不停机调 |
| **触发模式切换** | 硬触发、软触发、编码器跟随 |

### 2.3 补充后的设计

`image_source` 拆成 **2 个单元**：

| # | 单元 | 职责 |
|---|---|---|
| **A1a** | `camera` | 相机设备管理：枚举、连接、参数、掉线重连、多相机同步 |
| **A1b** | `image_source` | 图像输入抽象：相机 / 文件 / 视频 / 模拟器（统一接口） |

**关键设计：掉线必须有三态，不能只有"有图/没图"**

```
正常 → 掉线中（自动重连，最多 N 次）→ 故障（告警 + 停止检测）
```

掉线期间的行为必须可配：
- `on_lost: skip`（跳过，不计数）—— 适合调试
- `on_lost: ng`（计为 NG）—— 适合质量追溯
- `on_lost: alarm`（报警停机）—— 适合高速产线

**默认值建议 `alarm`**：宁可停，不要产出无法追溯的产品。

---

## 3. 补漏二：配方管理（换产品时的核心）

### 3.1 同类产品做了什么

`CSettingProject`、`CNetworkCommand` 里的项目相关函数，共 34 个：

```
CSettingProject::setCurrentProject        当前配方
CSettingProject::getSwitchDelay           **切换延时**
CSettingProject::setSwitchProjectDelay    切换延时可配
CExternalControl::setSwitchProjectReady   **外部设备通知切换就绪**
CMesystemControl::setSwitchProjectReady   MES 通知切换就绪
CNetworkCommand::createProject            新建配方
CNetworkCommand::cloneProject             复制配方
CNetworkCommand::deleteProject            删除
CNetworkCommand::exportProject            导出
CNetworkCommand::importProject            导入
CNetworkCommand::modifyProjectCover       改封面图
CNetworkCommand::previewProject           预览
```

### 3.2 为什么这是必需品

一条产线不会只做一个产品。**换批次、换规格、换客户，检测参数全都要变。**

没有配方管理会怎样：
- 操作工要手动改十几个参数，改错一个就是批量误判
- 改完想改回来，记不住原来是什么
- 不同班次的人用不同参数，质量数据没法比

### 3.3 设计

新增 **1 个单元** `recipe`（配方管理）：

| 功能 | 说明 |
|---|---|
| 配方 = 一个文件夹 | 含流程 YAML + 模板图 + 参数 + 参考样本 |
| 一键切换 | 选配方 → 加载 → 校验 → 生效 |
| **切换延时保护** | 抄它的 `setSwitchProjectDelay`：切换后延时 N 帧才启用新参数，避免切到一半的旧产品被误判 |
| **切换就绪握手** | 抄它的 `setSwitchProjectReady`：通知外部设备（PLC / 打标机）"配方已就绪" |
| 导入导出 | 一个 zip，可复制到另一台设备 |
| 复制/克隆 | 新配方基于旧配方改，不用从零配 |

**`切换延时` 这个细节非常值得注意。** 它说明同类产品踩过坑：配方切换不是瞬时的，产线上还有在途产品。**没有延时，切换瞬间的产品会被错判。**

我们的设计：

```yaml
recipe_switch:
  delay_frames: 3          # 切换后忽略前 3 帧
  delay_ms: 2000           # 或按时间
  notify: [plc, marking]   # 通知哪些外部设备
  require_ready: true      # 等外部设备回执才认为切换完成
```

---

## 4. 补漏三：数据统计与可追溯

### 4.1 同类产品做了什么

95 个函数，关键的是 OK/NG 历史管理：

```
CAlgorithm::addRamHistoryOK / addRamHistoryNG    内存里记 OK/NG 历史
CAlgorithm::clearRamHistoryOK/NG                 清理
CAlgorithm::clearDiskHistory                     磁盘历史清理
CAlgorithm::exportRamHistoryImage                导出历史图
CProductionReportExportWorker                    报表导出（独立线程）
CProductionReportService::createProductionReportExportTask
```

### 4.2 这对应什么真实需求

客户买这台设备，不只是要"判 OK/NG"，还要能回答：

| 客户会问 | 需要什么 |
|---|---|
| "昨天的产品有没有问题？" | 按天的历史统计 |
| "这批货是哪台设备判的？" | 产品与结果关联 |
| "上周 NG 率是多少？" | 按时间段聚合 |
| "把上周所有 NG 图给我" | 批量导出 |

### 4.3 设计

`save_result` 拆成 **2 个单元**：

| # | 单元 | 职责 |
|---|---|---|
| **H1a** | `record` | 结果记录：入库、按时间/配方/班次聚合、历史清理 |
| **H1b** | `export` | 导出：报表（PDF/CSV）、NG 图批量导出 |

**数据结构（SQLite，第一版就够）**：

```sql
CREATE TABLE detect_record (
  id           INTEGER PRIMARY KEY,
  ts           TEXT NOT NULL,        -- ISO8601
  recipe       TEXT,                 -- 配方名
  product_sn   TEXT,                 -- 产品序列号（若有）
  result       TEXT NOT NULL,        -- OK / NG / SKIP
  ng_reason    TEXT,                 -- 判定原因（哪个字段不过）
  elapsed_ms   INTEGER,
  image_path   TEXT,                 -- 仅 NG 存图
  shift        TEXT,                 -- 班次
  operator     TEXT                  -- 可选
);
CREATE INDEX idx_ts ON detect_record(ts);
CREATE INDEX idx_result_ts ON detect_record(result, ts);
```

**存储策略（抄同类产品 + 改进）**：

| 项 | 同类产品 | 我们 |
|---|---|---|
| 记录保留 | 未明确 | **默认 90 天**，可配 |
| NG 图 | 最多 10 张 | **按天分目录，总量上限可配（默认 2GB）**，超了删最旧 |
| OK 图 | 默认不存 | **默认不存**（借鉴，这是对的） |

---

## 5. 补漏四：时间同步（容易被忽略）

同类产品的 `GlobalSettings.xml` 里有 `NTPControls` 组，且 `tools.syncTime = "TRUE"`。

**为什么必须做**：所有历史记录都带时间戳。时间不对，追溯就是废的。

| 场景 | 后果 |
|---|---|
| 设备时间不准 | 记录的时间全是错的，"昨天的数据"其实是前天的 |
| 断电后时间重置 | 记录乱序，无法追溯 |
| 多设备时间不一致 | 同一条产线两台设备的数据对不上 |

设计：启动时 NTP 同步一次，之后每 6 小时同步；无 NTP 服务器时允许手工设定并显示"未同步"警告。

**这条并入 `telemetry`（I2），不单独设单元。**

---

## 6. 用户/权限：为什么不做

同类产品只有 9 个函数，且都是 `OutputAccount`（输出计数），**没有真正的用户登录/权限体系**。

我的判断：**第一版不做，这是对的。**

| 理由 | 说明 |
|---|---|
| 现场就 1–2 个操作工 | 做权限是给谁分权？ |
| 有物理隔离 | 设备就在产线上，能碰到的人都是自己人 |
| 做了反而添麻烦 | 每次操作要登录，操作工嫌烦就共用账号，等于没有 |

**但要做一件事**：所有关键操作（改参数、切配方、升级）**记录操作者名字**（从下拉选，不验证密码）。这样出问题能追溯，又不添麻烦。

---

## 7. 修正后的架构：29 → 34 个单元

| 组 | 原 | 现 | 变化 |
|---|---|---|---|
| A 图像基础 | 6 | **8** | `image_source` 拆成 `camera` + `image_source` |
| B 定位 | 2 | 2 | — |
| C 识别 | 4 | 4 | — |
| D 分析 | 3 | 3 | — |
| E 判定 | 3 | 3 | — |
| F 数据流 | 3 | 3 | — |
| G 通信 | 1 | 1 | — |
| H 输出 | 2 | **3** | `save_result` 拆成 `record` + `export` |
| I 运维 | 5 | 5 | 时间同步并入 telemetry |
| **J 配方** | — | **2** | `recipe` 配方管理 + `calibration` 标定 |
| **合计** | **29** | **34** | |

**新增的 5 个**：
1. `camera`（从 image_source 拆出）
2. `record`（从 save_result 拆出）
3. `export`（从 save_result 拆出）
4. `recipe`（全新）
5. `calibration`（全新，像素尺寸标定 —— 从相机管理里独立出来，因为它是测量精度的基础）

---

## 8. 新增人天估算

| 单元 | 人天 | 优先级 | 备注 |
|---|---|---|---|
| `camera` | 4 | **P0** | 掉线重连是硬需求 |
| `recipe` | 3 | **P0** | 换产品就要用 |
| `calibration` | 2 | P1 | 只做像素尺寸标定，不做镜头畸变 |
| `record` | 2 | **P0** | |
| `export` | 2 | P1 | |
| 时间同步（并入 telemetry +1） | 1 | **P0** | |
| **合计** | **14 人天** | | |

---

## 9. 三轮补漏后的完整清单

| 轮次 | 触发 | 补了什么 | 单元数 |
|---|---|---|---|
| 第一轮 | 分析 79 模块 | 从 79 合并到 24 | 24 |
| 第二轮 | 用户问"有没有远程升级" | 运维层 5 个 | 29 |
| 第三轮 | 自主复查同类产品 1509 个函数 | 相机拆细、配方、标定、记录/导出拆分 | **34** |

**这次能发现，是因为我没有停在"用户问什么答什么"，而是主动拿同类产品的全量函数清单做了一次比对。**

后续每拿到新信息（客户需求、新样品、新同类产品材料），都要做同样的比对。

---

## 10. 待确认

| # | 问题 | 建议 |
|---|---|---|
| 1 | 第一版真的要做 34 个单元吗？ | **不是。** 第一版只做 P0 的：`camera`、`c`组识别 4 个、`locate`、`preprocess`、`io_comm`、`recipe`、`record`、`upgrade_agent`、`telemetry`、`cmd` = **14 个** |
| 2 | 像素尺寸标定第一版做吗？ | P1。没有它测量类功能不能用，但喷码检测主要判"有没有/对不对"，不判"多大" |
| 3 | 配方切换延时默认多少帧？ | 3 帧。但**必须实测**，取决于产线速度和相机帧率 |

---

*补漏依据：`libon_system.so` 1509 个函数按类别扫描。工具见 `tools/probe_upgrade.py`。*

---

## 11. 补漏五（2026-12-07）：IO 触发取帧

> 用户提问"识别是连续识别还是 PLC 触发"时发现的缺口。
> **这是一处能力描述与实际实现不符的问题，必须记录。**

### 11.1 现状

Worker 有三种模式，但 `triggered` 是**假的**：

```python
if self.mode == "triggered":
    interval_s = 1.0 / max(self.trigger_hz, 0.01)   # 定时器冒充光电开关
    self.stats.trigger_count += 1
```

代码里留了 TODO：`真实产线这里应该等 IO 输入`。

### 11.2 现场后果

| 场景 | 现在的错误行为 |
|---|---|
| 产线停了 | 还在检测同一画面，**统计数据全废** |
| 产品间距不均 | 密的可能漏检，疏的重复检测同一条 |
| 产品在视野里停住 | 被重复检测，**计件数虚高** |

**最严重的是产量和 NG 率全是错的**，客户看报表会以为设备在乱跑。

### 11.3 正确做法

```
产品到位 → 光电开关 → PLC 置位线圈
             ↓
     Worker 轮询该线圈，检测上升沿
             ↓
         才取一帧、才检测
```

需要新增的能力：

| # | 能力 | 说明 |
|---|---|---|
| 1 | `io_trigger` 输入源 | 从 Modbus 读输入线圈，检测上升沿 |
| 2 | 触发超时 | 超过 N 秒没触发 → 报警（可能光电开关坏了） |
| 3 | 编码器模式 | 按脉冲数触发（比光电开关精确，适合高速线） |
| 4 | 去抖 | 机械开关抖动会产生假上升沿 |

### 11.4 为什么没做

**不知道客户的触发信号长什么样。**

- 用光电开关还是编码器？
- 信号是 NPN 还是 PNP？
- 接 PLC 的哪个输入点？
- 要不要 PLC 先给你的相机一个“准备就绪”的应答？

这些都必须问客户。**自己猜着做，做出来必然不匹配。**

### 11.5 暂时的替代方案

现场调试阶段可以用 `free_running` + 人工控制产品移动，
或者 `single_shot` + 手动点一下。**但不能作为交付形态。**
