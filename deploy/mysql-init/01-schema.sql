-- codeqc MySQL 初始化
--
-- 由 docker-entrypoint-initdb.d 在**首次启动**时自动执行。
-- ★ 只在数据目录为空时才跑 —— 已有数据不会重复执行（安全）。
--
-- ★★ 本文件必须与 src/codeqc/capabilities/schema.py 的 MySQL 输出保持一致 ★★
--   schema.py 是唯一真相源（single source of truth）。改表结构先改它，
--   再用 `python -c "from codeqc.capabilities import schema; print(schema.tables_ddl('mysql'))"`
--   生成这里的建表语句。两份不同步的后果很实在：
--     - 缺 device_id 列 → 应用层 INSERT 带 device_id 直接报错
--     - 唯一索引不带 device_id → 两个工位同一小时同一配方互相覆盖，
--       汇总数字少一半，而且不报错、看起来完全正常
--   2026-12-13 真机验收就是踩了这个坑（老版本这里缺 device_id）。
--
-- 类型方言差异（由 schema.py 统一处理，这里只列结果）：
--   INTEGER PRIMARY KEY AUTOINCREMENT  →  BIGINT AUTO_INCREMENT PRIMARY KEY
--   REAL（unix 时间戳）                →  DOUBLE
--   TEXT                               →  VARCHAR(n) / TEXT
--   JSON 默认值                        →  DEFAULT ('{}')（MySQL 8 字面量会报 1101）
--   INSERT OR REPLACE                  →  REPLACE INTO（写在应用层，不在这里）
--
-- ★ 为什么不加外键：这两张表是独立的事实表，没有关联删除需求。
--   加外键会让写入变慢（每次要检查父表），而我们在 10 次/秒的写入路径上。

CREATE DATABASE IF NOT EXISTS codeqc
  DEFAULT CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;

USE codeqc;

-- ═══ 判定明细 ═══
CREATE TABLE IF NOT EXISTS judge_log (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    device_id VARCHAR(64) NOT NULL DEFAULT 'default' COMMENT '设备标识。单机为 default，多工位为工位号',
    ts DOUBLE NOT NULL COMMENT 'unix 时间戳，便于范围查',
    ts_text VARCHAR(32) NOT NULL COMMENT '人类可读，导出用',
    shift VARCHAR(16) NOT NULL DEFAULT '' COMMENT '班次',
    recipe VARCHAR(64) NOT NULL DEFAULT '' COMMENT '配方名',
    ok TINYINT NOT NULL COMMENT '1=合格 0=不合格',
    reason VARCHAR(255) NOT NULL DEFAULT '',
    ng_fields VARCHAR(255) NOT NULL DEFAULT '' COMMENT '逗号分隔',
    elapsed_ms INT NOT NULL DEFAULT 0,
    text_hash VARCHAR(32) NOT NULL DEFAULT '' COMMENT '识别文本短哈希，查重复',
    text_head VARCHAR(120) NOT NULL DEFAULT '' COMMENT '前 60 字',
    metrics_json JSON NOT NULL DEFAULT ('{}') COMMENT '八维指标快照'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='每件产品的判定明细，保留 7 天';

-- ═══ 小时聚合 ═══
-- ★ 明细留 7 天，聚合留 2 年 —— 工控机 eMMC 才 32GB，这么分才存得住。
CREATE TABLE IF NOT EXISTS stat_hourly (
    device_id VARCHAR(64) NOT NULL DEFAULT 'default' COMMENT '设备标识',
    hour VARCHAR(20) NOT NULL COMMENT '2026-12-07T09',
    shift VARCHAR(16) NOT NULL DEFAULT '',
    recipe VARCHAR(64) NOT NULL DEFAULT '',
    total INT NOT NULL DEFAULT 0,
    ok INT NOT NULL DEFAULT 0,
    ng INT NOT NULL DEFAULT 0,
    ng_reasons JSON NOT NULL DEFAULT ('{}') COMMENT '按原因的计数',
    sum_ms BIGINT NOT NULL DEFAULT 0,
    max_ms INT NOT NULL DEFAULT 0,
    -- ★ 存累加和而不是均值。均值不可再累加：几个小时的平均值再平均，
    --   样本数不等时会算错。所以存 sum + n，用的时候 sum/n。
    sum_metrics JSON NOT NULL DEFAULT ('{}') COMMENT '各指标小时累加和',
    n_metrics INT NOT NULL DEFAULT 0 COMMENT '有效样本数'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='按小时聚合，保留 2 年';

-- ═══ MES 欠账本 ═══
-- 上报失败的生产记录暂存这里，后台退避补传，网恢复自动清账。
CREATE TABLE IF NOT EXISTS mes_outbox (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    seq BIGINT NOT NULL COMMENT '单调序号，MES 侧靠它去重',
    created DOUBLE NOT NULL,
    payload JSON NOT NULL,
    attempts INT NOT NULL DEFAULT 0,
    next_at DOUBLE NOT NULL DEFAULT 0,
    last_error VARCHAR(500) NOT NULL DEFAULT ''
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='MES 上报欠账本，断电不丢';

-- ═══ 索引（与 schema.index_ddl("mysql") 一致）═══
-- ★ idx_log_dev 是上位机拉取和"看某工位"的主路径。
-- ★ uniq_stat 必须带 device_id：不带的话两个工位在同一小时的同一配方
--   会互相覆盖，汇总少一半且不报错。
-- MySQL 8.0 不支持 CREATE INDEX IF NOT EXISTS；本脚本只在空数据目录首次执行，
-- 不会重复建索引，所以直接 CREATE。应用运行期的索引建在 schema.py + 应用层容错逻辑里。
CREATE INDEX idx_log_ts ON judge_log(ts);
CREATE INDEX idx_log_ok ON judge_log(ok, ts);
CREATE INDEX idx_log_dev ON judge_log(device_id, ts);
CREATE INDEX idx_outbox_next ON mes_outbox(next_at);
CREATE UNIQUE INDEX uniq_stat ON stat_hourly(device_id,hour,shift,recipe);
CREATE UNIQUE INDEX uniq_outbox_seq ON mes_outbox(seq);

-- ═══ 应用账号 ═══
-- 由 MYSQL_USER/MYSQL_PASSWORD 环境变量自动创建，这里只补权限。
-- ★ 只给必要权限，不给 DROP（防止程序 bug 把表删了）。
GRANT SELECT, INSERT, UPDATE, DELETE ON codeqc.* TO 'codeqc'@'%';
FLUSH PRIVILEGES;
