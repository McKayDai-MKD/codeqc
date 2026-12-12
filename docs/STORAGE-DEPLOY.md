# 600 件/分的存储与部署选型

> 用户要求：① SQLite 换 MySQL ② 第一版就用 Redis/RabbitMQ ③ Docker Compose
> 日期：2026-12-12

---

## 先说结论

| 你的要求 | 我的判断 | 理由 |
|---|---|---|
| SQLite → MySQL | **做，但只换一部分** | 明细/统计换 MySQL；**图片绝不能进数据库** |
| 第一版上 Redis/RabbitMQ | **上 Redis，不上 RabbitMQ** | Redis 有不可替代的用处；RabbitMQ 在这个规模是纯负担 |
| Docker Compose | **做** | 但要处理它和"工控机断电重启"的冲突 |

下面逐条讲依据。

---

## 一、先算清楚量级（避免凭感觉选型）

600 件/分 = **10 次/秒 INSERT**。

| 数据 | 量级 | 归宿 |
|---|---|---|
| 判定明细 | 86.4 万行/天，7 天约 **2.8 GB** | 数据库 |
| 小时聚合 | 168 行（留 2 年） | 数据库 |
| **图片存档** | **66–165 GB/天**（每张 80–200KB × 10/秒） | **文件系统，不进数据库** |

### ★ 第一个关键判断

**写入量根本不是问题。** MySQL 单机扛几千 INSERT/秒，10 次/秒连热身都算不上。
所以"换 MySQL 是为了性能"这个理由**不成立**。

真正的理由只有三个：
1. 客户已经有 MySQL，运维体系复用
2. 多个系统要共享数据（MES 也要读质检结果）
3. 客户 IT 不认 SQLite（"单文件数据库"在他们印象里不严肃）

### ★ 第二个关键判断

**图片是真正的存储大头，66–165 GB/天。**
这部分**绝对不能进数据库** —— 不管 MySQL 还是别的。
进了数据库的后果：备份变成 TB 级、查询被大字段拖死、迁移无法做。

正确做法：文件系统（本地或 NAS）+ 定期清理 + 数据库只存路径。

---

## 二、数据库选型分析

### 4 个候选

| 数据库 | 600 件/分写入 | 运维复杂度 | 工控机资源 | 断电安全 | 客户接受度 |
|---|---|---|---|---|---|
| **SQLite** | 轻松 | **零** | 0 额外内存 | 好（WAL） | 低（觉得不严肃） |
| **MySQL 8** | 轻松 | 中（要配、要起服务） | 300–500MB | 好（InnoDB） | **高** |
| **PostgreSQL** | 轻松 | 中 | 300–500MB | 好 | 中 |
| **TimescaleDB** | 极好（时序） | **高**（PG 扩展） | 500MB+ | 好 | 低（没听过） |

### 为什么选 MySQL 而不是 PostgreSQL

你的要求是"至少 MySQL"。在 MySQL 和 PostgreSQL 之间：

| 维度 | 胜者 | 说明 |
|---|---|---|
| 客户现成数据库 | **MySQL** | 国内制造业客户 80% 以上是 MySQL，PG 少见 |
| MES 系统对接 | **MySQL** | 多数国产 MES 用 MySQL 或 SQL Server |
| 运维人员熟悉度 | **MySQL** | 招个会 MySQL 的比会 PG 的容易 |
| 时序查询能力 | PostgreSQL | 但我们的查询是"按小时求和"，MySQL 完全够 |
| 分区表管理 | PostgreSQL | 但数据只留 7 天，靠定时删除就行，不需要分区 |

**结论：MySQL。** 不是因为技术更优，是因为**客户环境里它更常见**。
选型的第一原则是"能在客户那里跑起来"，不是"技术最先进"。

### 为什么不用 TimescaleDB / InfluxDB

它们擅长高频时序写入，但我们：
- 只有 10 次/秒（对它们来说是玩具量级）
- 查询是「按小时聚合求和」，不是「降采样 + 插值」
- 多了个扩展/专用数据库，客户运维直接拒绝

**用重武器打小仗，只会增加故障面。**

---

## 三、MySQL 怎么用才不拖累产线

### 关键设计：写入必须走批量 + 异步

```
❌ 错误做法：
   每件判定完 → INSERT INTO judge_log ... → 等 MySQL 返回 → 继续
   MySQL 抖一下（主从切换/慢查询/锁） → 产线卡住

✅ 正确做法：
   每件判定完 → 塞进旁路队列（内存，微秒级）→ 继续
                ↓
            后台线程每 500ms 或攒够 50 条 → 一条多值 INSERT
```

**一条 INSERT 写 50 行，比 50 条 INSERT 快 10–30 倍。**
这是 MySQL 上必做的，不做就是给自己找麻烦。

### 另一个关键：连接必须带重连

MySQL 会主动断空闲连接（默认 8 小时，也可能被中间设备掐）。
「MySQL server has gone away」是这类系统最常见的线上故障。

处理：连接池 + 失败重连 + 写失败进本地兜底队列（复用已写好的 `Outbox` 思路）。

### 断电安全

MySQL 的 InnoDB 有 redo log，断电后能恢复。但**要配对**：

```ini
innodb_flush_log_at_trx_commit = 1     # 最安全，每次提交刷盘
sync_binlog = 1                        # 如果开了 binlog
```

代价是慢一点，但我们 10 次/秒根本不在乎这点延迟。
**不要为了"性能"改成 2，工控机断电是常态。**

---

## 四、Redis 要不要上

**答：上，但只用来做两件事。**

| 用途 | 为什么必须 Redis | SQLite/内存字典为什么不行 |
|---|---|---|
| **跨进程共享状态** | 主程序 + 守护进程 + 可能的多个 Worker 要看到同一份"当前产量/在跑配方" | 内存字典不跨进程 |
| **实时看板的缓存** | 界面 500ms 轮询，每次都查 MySQL 会浪费资源 | 内存缓存重启就没了 |

**不用 Redis 做的事：**

| 不做 | 为什么 |
|---|---|
| 当消息队列（代替 RabbitMQ） | Redis 的 List/Stream 能当队列，但不保证不丢（除非配 AOF everysec，那性能就打折）。我们要的是"不丢"，用本地队列 + 数据库兜底更可靠 |
| 当主数据库 | 它是缓存，不是数据库。断电丢数据 |
| 存图片 | 内存数据库，别干这个 |

### Redis 的持久化必须配

```conf
appendonly yes
appendfsync everysec     # 每秒刷一次，最多丢 1 秒
maxmemory 256mb
maxmemory-policy allkeys-lru
```

★ **断电丢 1 秒的缓存无所谓**，因为它存的是"能从数据库重建的东西"。
但**绝对不能让它当唯一数据源**。

---

## 五、RabbitMQ 要不要上

**答：第一版不上。** 这不是技术保守，是权衡后的判断。

### 支持上的理由（你的角度）

- 架构上"专业"，招聘/客户演示好看
- 解耦彻底，将来加消费者容易

### 反对的理由（现场角度）

| 问题 | 具体后果 |
|---|---|
| **多一个 JVM 进程** | RabbitMQ 常驻 150–300MB 内存。工控机 4GB 内存很常见，这占 5–7% |
| **多一个故障点** | 工控机断电重启后，RabbitMQ 要 10–30 秒才 ready。这期间检测程序连不上，整个系统起不来 |
| **数据可能丢** | 默认非持久化队列，断电丢消息。要开持久化 + publisher confirm，性能和复杂度都上去了 |
| **排查困难** | 客户那边没有会看 RabbitMQ 管理界面的人。队列堆积了、连接断了，现场没人知道怎么看 |
| **收益有限** | 我们的消费者只有 3 个（统计、MES、图片），而且都在同一台机器上 |

### ★ 最关键的一条：同机通信用 MQ 是绕远路

RabbitMQ 的价值在**跨机器、跨团队、跨语言**的场景。
而我们现在的三个消费者**都在同一台工控机上**，用进程内队列就能做到：

- 延迟更低（微秒 vs 毫秒）
- 不用序列化
- 不用网络
- 断了就是断了（没有"消息在网络里飞但进程死了"这种诡异状态）

### 什么情况下我会建议上 RabbitMQ

1. 客户有**多台设备**，结果要汇总到一个中心（跨机器）
2. 客户要求**质检结果必须进他们的统一消息总线**（他们已有 RabbitMQ/Kafka）
3. 需要**多个不同的下游系统**订阅同一批数据

这三种情况现在都没有。**但如果客户明确要求，接进去不难** ——
我已经把旁路通道设计成可替换的（`SideChannel` 的 handler 换个实现即可）。

---

## 六、Docker Compose 怎么用才不出事

**答：用，但必须解决三个现场冲突。**

### 冲突一：断电重启后起不来

```yaml
# ❌ 错误：服务之间没有健康依赖
services:
  codeqc:
    depends_on: [mysql]

# ✅ 正确：等 MySQL 真的能连了再起
services:
  codeqc:
    depends_on:
      mysql:
        condition: service_healthy
  mysql:
    healthcheck:
      test: ["CMD", "mysqladmin", "ping", "-h", "localhost"]
      interval: 5s
      retries: 10
```

★ `depends_on` 默认只等"容器启动"，不等"服务能连"。
MySQL 容器启动 2 秒，但能接受连接要 10–20 秒。
**不写 healthcheck，重启后 codeqc 会一直连不上 MySQL 然后自杀。**

### 冲突二：`restart: always` 会掩盖真问题

```yaml
restart: always     # 崩了就重启，重启就再崩 → 无限循环，日志刷爆磁盘
```

正确做法：

```yaml
restart: unless-stopped
logging:
  driver: json-file
  options:
    max-size: "10m"      # 必须限大小
    max-file: "3"        # 最多 3 个文件
```

★ 工控机 eMMC 只有 32GB。日志不限大小，一周就能把磁盘写满，
然后 MySQL 写不进去 → 整个系统挂。**这是现场最常见的死法。**

### 冲突三：数据必须落在宿主卷，不能留容器内

```yaml
volumes:
  - ./data/mysql:/var/lib/mysql      # 必须
  - ./data/images:/data/images       # 必须
  - ./logs:/app/logs                 # 必须
```

不留卷 = 容器删了数据就没了。升级镜像时一删容器，客户三个月的记录全没。

### 还有一条：MySQL 要限内存

```yaml
mysql:
  command: --innodb-buffer-pool-size=256M
  deploy:
    resources:
      limits:
        memory: 512M
```

★ MySQL 8 默认 buffer pool 128MB，但它会**慢慢把内存吃满**。
工控机 4GB 内存，MySQL + Redis + Python + 系统 = 要算着来。

---

## 七、最终架构（Docker Compose）

```yaml
services:
  codeqc:      # 主程序（含流水线）
  agent:       # 守护进程（主程序崩了它救）
  mysql:       # 明细 + 统计 + 欠账本
  redis:       # 跨进程状态 + 界面缓存
  # 不上 rabbitmq
```

### 为什么 agent 要单独一个容器

现有设计里守护进程是"主程序崩溃时它仍存活，能把设备救回来"。
如果打进同一个容器，主程序崩了容器就重启，守护逻辑没机会执行。

**必须分开。**

### 数据流

```
产线 ──► codeqc（快车道）
              │
              ├──► 本地队列（旁路）
              │         ├──► MySQL（批量写，500ms/50条）
              │         ├──► 图片 → 宿主卷 /data/images
              │         └──► MES（HTTP，失败进 MySQL 欠账本）
              │
              └──► Redis（更新实时计数，供界面读）
                        │
                     界面（500ms 轮询 Redis，不查 MySQL）
```

---

## 八、迁移成本评估

现有 SQLite 用法很浅，只两个文件：

| 文件 | 用途 | 迁移难度 |
|---|---|---|
| `capabilities/record.py` | 明细 + 统计 | 中（有几处 SQLite 方言） |
| `capabilities/mes.py` | 欠账本 | 低（很简单） |

**方言差异清单**（都要改）：

| SQLite | MySQL |
|---|---|
| `INTEGER PRIMARY KEY AUTOINCREMENT` | `BIGINT AUTO_INCREMENT PRIMARY KEY` |
| `INSERT OR REPLACE` | `REPLACE INTO` 或 `INSERT ... ON DUPLICATE KEY UPDATE` |
| `INSERT OR IGNORE` | `INSERT ... ON DUPLICATE KEY UPDATE id=id` |
| `AUTOINCREMENT` | `AUTO_INCREMENT` |
| `?` 占位符 | `%s` 占位符 |
| `PRAGMA` 语句 | 删除或改 MySQL 等价配置 |

**好消息**：`INSERT OR REPLACE` → `REPLACE INTO` 是**几乎直接替换**，
因为 MySQL 的 REPLACE 语义一样（先删后插）。
唯一的坑：REPLACE 会触发 DELETE 的级联和自增 ID 跳动 ——
我们表里没有外键，也没有依赖自增 ID 的地方，所以安全。

### 兼容策略：先双写，不要一刀切

第一版**保留 SQLite 作为兜底**：

```
写 MySQL ├── 成功 → 完成
         └── 失败 → 写入 SQLite 兜底 → 后台补

读：优先 MySQL，MySQL 不可用时降级读 SQLite
```

理由：客户现场 MySQL 可能因为任何原因挂（磁盘满、主从切换、配置被人改）。
**这时候检测不能停，数据也不能丢。**
已经写好的 `Outbox`（欠账本）模式可以直接复用。

---

## 九、明确不做的

| 不做 | 为什么 |
|---|---|
| 上 RabbitMQ/Kafka | 同机 3 个消费者，进程内队列够用。多一个 JVM 多一份风险 |
| 上 PostgreSQL | 客户环境里 MySQL 更常见 |
| 上 TimescaleDB / InfluxDB | 10 次/秒用不上时序库，反而多一个运维负担 |
| 图片进数据库 | 66–165 GB/天，进库就废了 |
| 数据库集群 / 主从 | 单机够用。真要做是另一个量级的项目 |
| Kubernetes | Compose 够。K8s 是给多机集群用的 |

---

## 十、诚实边界

本文档里的量级测算（86.4 万行/天、2.8GB/7天、66–165GB/天图片）
**是按 600 件/分 × 当前表结构推算的，不是实测**。

真实现场会影响这些数字的因素：
- 实际存图策略（全存 / 只存 NG / 抽样存）
- 明细保留天数（现在设 7 天，客户可能要求 90 天）
- 是否存缩略图

**这三条必须先跟客户确认，再定硬件规格。**
