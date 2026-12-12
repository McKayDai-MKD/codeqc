# 现场部署（Docker Compose）

> 目标：**技术人员到现场，30 分钟内起来，断电后能自己恢复。**

---

## 一、准备

### 硬件要求

| 项 | 最低 | 建议 | 为什么 |
|---|---|---|---|
| CPU | 4 核 | 8 核 | OCR 吃核，600 件/分要多实例 |
| 内存 | 4 GB | 8 GB | MySQL 768M + Redis 320M + codeqc 2G |
| 磁盘 | 64 GB SSD | 256 GB SSD | 图片是真正的存储大头 |
| 网口 | 千兆 | 万兆 | 600 件/分时 12MP 图 120MB/s，千兆不够 |

### 磁盘空间要算清楚

```
结构化数据：86 万行/天 × 500 字节 × 7 天 ≈ 2.8 GB
图片：      66–165 GB/天（取决于存图策略）
```

★ **图片是真正的大头。** 部署前必须跟客户确认：
- 全部存 / 只存 NG / 抽样存
- 保留几天

选"全部存 7 天"的话，**至少 1 TB**。

---

## 二、三步起来

### 1. 改密码

```bash
cd /opt/codeqc
cp .env.example .env
vi .env            # 改掉两个密码，别用默认值
```

`.env` 内容：

```bash
MYSQL_ROOT_PASSWORD=换成强密码
MYSQL_PASSWORD=换成另一个强密码
```

★ 这两个密码会进 git 如果直接写进 compose。所以必须用 `.env`，
而 `.env` 要在 `.gitignore` 里（已经加了）。

### 2. 建目录并给权限

```bash
mkdir -p data/{mysql,redis,logs,images,baseline,pipelines}
# 容器里用 uid 1000 跑（非 root），目录要对上
sudo chown -R 1000:1000 data/logs data/images data/baseline
```

★ 不 chown 的话，容器启动后写日志会 Permission denied ——
而错误发生在启动阶段，日志也写不出来，现场会看到"什么都没发生"。

### 3. 起来

```bash
docker compose up -d
docker compose ps            # 等 mysql 变成 healthy（首次要 60 秒）
docker compose logs -f codeqc
```

打开 `http://<设备IP>:8080`。

---

## 三、验证（四条，都要过）

```bash
# ① 存活
curl -s localhost:8080/healthz
# 期望：{"ok": true, ...}

# ② 就绪（数据库通了）
curl -s localhost:8080/api/readiness
# 期望：{"ready": true, "reason": ""}

# ③ 四个容器都 healthy
docker compose ps
# 期望：codeqc / mysql / redis 都是 healthy

# ④ 数据库里表都在
docker compose exec mysql mysql -ucodeqc -p codeqc -e "SHOW TABLES;"
# 期望：judge_log / stat_hourly / mes_outbox
```

---

## 四、断电测试（必做）

**这是现场最重要的一次验收。** 不是"停服务"，是**直接拔电**。

```bash
# 1. 跑起来，让它产生一些数据
# 2. 直接拔掉电源
# 3. 等 10 秒，插回去，开机
# 4. 等 3 分钟，检查：
```

| 检查项 | 通过标准 |
|---|---|
| 容器自动起来 | `docker compose ps` 全部 healthy，**不需要人工干预** |
| 数据库没坏 | `SELECT COUNT(*) FROM judge_log` 能查出来 |
| 最后的数据还在 | 记录数不少于拔电前（可能少最后 1 秒） |
| MES 欠账能补 | 如果当时断网，网通后 `mes_outbox` 自动清空 |
| 图片没丢 | `data/images` 里的文件能正常打开 |

★ **必须实测。** `restart: unless-stopped` + healthcheck 的组合在纸上都对，
但真实的断电时序（先掉网、再掉电、恢复顺序不同）只有实测能验证。

---

## 五、常见故障

### 容器起来了但连不上 MySQL

```
codeqc 日志：MySQL 连接失败
```

**原因**：`depends_on` 的 condition 没生效（用了旧版 compose）。
**检查**：`docker compose version`，必须是 V2。
**临时处理**：`docker compose restart codeqc`。

### MySQL 一直 unhealthy

**原因**：多半是 `data/mysql` 里有上次崩溃的残留。
**看日志**：`docker compose logs mysql | tail -50`
**处理**：如果日志里有 `InnoDB: ... corrupted`，需要从备份恢复。
★ **这正是为什么必须做备份**（见第七节）。

### 磁盘满了

```
MySQL 报：No space left on device
```

**现场最常见的死法。** 原因八成是图片没清理。

```bash
du -sh data/images      # 看占多少
find data/images -mtime +7 -delete      # 删 7 天前的
```

★ 应该配定时任务，别等满了才处理。

### 内存不够，容器被 OOM 杀掉

```bash
docker compose logs codeqc | grep -i "killed"
free -h
```

**处理**：降 `max_memory`，或者减少 OCR 实例数。

---

## 六、架构要点（为什么这么配）

| 配置 | 原因 |
|---|---|
| `agent` 独立容器 | 主程序崩了容器就重启，守护逻辑没机会跑。**必须分开** |
| healthcheck + condition | 只等"容器启动"不够，MySQL 要 10–20 秒才能连 |
| 日志限 10MB × 3 | 工控机 eMMC 32GB，不限大小一周写满 |
| 数据 bind mount | 落容器内 = 升级删容器时数据全没 |
| MySQL `flush_log_at_trx_commit=1` | 断电是常态，性能其次 |
| 镜像分两档（基础 / with-ocr） | OCR 依赖 2GB+，只用条码的客户不该被迫拉 |

---

## 七、备份（必须配）

### 每天备一次数据库

```bash
# /opt/codeqc/backup.sh
#!/bin/bash
set -e
D=$(date +%Y%m%d)
docker compose exec -T mysql mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" \
    --single-transaction codeqc | gzip > data/backup/codeqc-$D.sql.gz
# 留 14 天
find data/backup -name "codeqc-*.sql.gz" -mtime +14 -delete
```

`crontab -e` 加：

```
0 2 * * * /opt/codeqc/backup.sh
```

★ `--single-transaction` 必须加：不然 mysqldump 会给全表加锁，
产线写不进去。

### 图片不用每天备

量太大（几十 GB/天）。做法：
- 只备 NG 图（量小，价值高）
- 或者确认客户有 NAS/文件服务器，图片直接存那里

---

## 八、升级

```bash
# 1. 先备份
/opt/codeqc/backup.sh

# 2. 拉新镜像
docker compose pull

# 3. 只滚 codeqc，不动数据库
docker compose up -d --no-deps codeqc

# 4. 验证
curl -s localhost:8080/api/readiness
```

★ `--no-deps` 很重要：不加的话 compose 可能会一起重启 MySQL，
那就不必要地中断了数据服务。

★ 数据库结构变更（加列/加表）要走迁移脚本，**不能靠 `docker compose down -v`**——
那个 `-v` 会删数据卷，等于把客户记录全删了。

---

## 九、多工位上汇总（L2）

一个工位以上就该加。上位机是**独立的一台机器**（也可以和某个工位共用）。

### 起上位机

```bash
# 在 .env 里加：要监控哪些工控机
SUPERVISOR_DEVICES=line-a-01:192.168.1.50:8770,line-a-02:192.168.1.51:8770
CODEQC_AGENT_TOKEN=<各工控机 agent 的 token>

# 起来（profile 控制，不会影响单工位部署）
docker compose --profile supervisor up -d
```

打开 `http://<上位机IP>:8771`。

### ★ 上位机的三条边界（这决定了它不会变成风险）

| 边界 | 含义 |
|---|---|
| **只拉不推** | 只调 agent 的只读接口。代码层面禁止调 reboot/upgrade |
| **工控机不知道它存在** | 工控机不需任何配置就能独立运行 |
| **只汇总数字** | 不存单件明细、不存图片。要看细节去那台机器 |

**上位机整个删掉，产线一行代码不用改。** 这是它敢上线的理由。

### 各工控机要开的准备

```bash
# 在每台工控机上，让 agent 开放局域网
codeqc-agent --host 192.168.1.50 --app-port 8080
# 首次启动会生成 agent-token，把它复制到上位机的 .env 里
```

★ agent 开放局域网**必须**有 token（没有就拒绝启动），
这是为了防止内网里随便谁都能重启产线。

## 十、全离线部署（L4）

客户内网禁外网时用。

### 在能联网的机器上打包

```bash
# ★ 必须在 Linux 上打包（Windows 打出来的 wheel 装不到 Linux）
./deploy/build-offline.sh              # 精简包（不含 OCR）
./deploy/build-offline.sh --with-ocr   # 含 OCR（+2GB）
./deploy/build-offline.sh --out /mnt/usb
```

没有 Linux 机器的话，用 Docker 跑：

```bash
docker run --rm -v "$PWD":/w -w /w python:3.11 bash deploy/build-offline.sh
```

产物是一个目录（或打成 tar.gz），里面有镜像、wheel、源码、校验和、安装脚本。

### 在现场安装

```bash
tar xzf codeqc-offline-*.tar.gz
cd codeqc-offline-*/
sudo ./install.sh
```

`install.sh` 会先验 SHA256 校验和（U 盘拷贝损坏是常事），
再依次导入镜像、建目录、装依赖。

**它不装 Docker** —— 客户内网装 Docker 的方式千差万别，
不碰客户的系统规范，只检查有没有。

## 十一、还没做的（诚实说明）

| 项 | 现状 |
|---|---|
| MySQL 高可用 | 单实例。挂了就停，靠 backup 恢复 |
| 图片进对象存储 | 现在走本地文件系统 |
| K8s 部署 | 不需要，单机 Compose 够 |
| 镜像签名 | 没有。所以 agent 默认只监听 127.0.0.1 |
| 自动清理图片的定时任务 | 需要手动配，没内置 |

**第一条和最后一条建议尽快补。** 前者关系到能不能扛住故障，
后者关系到会不会因为磁盘满整系统挂。
