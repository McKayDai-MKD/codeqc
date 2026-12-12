-- codeqc MySQL 初始化
--
-- 由 docker-entrypoint-initdb.d 在**首次启动**时自动执行。
-- ★ 只在数据目录为空时才跑 —— 已有数据不会重复执行（安全）。
--
-- 与 SQLite 版的差异（只有这几处，其余字段完全一致）：
--   INTEGER PRIMARY KEY AUTOINCREMENT  →  BIGINT AUTO_INCREMENT PRIMARY KEY
--   REAL（unix 时间戳）                →  DOUBLE
--   TEXT                               →  VARCHAR / TEXT（有长度上限的用 VARCHAR，省空间）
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
    id          BIGINT AUTO_INCREMENT PRIMARY KEY,
    ts          DOUBLE      NOT NULL COMMENT 'unix 时间戳，便于范围查',
    ts_text     VARCHAR(32) NOT NULL COMMENT '人类可读，导出用',
    shift       VARCHAR(16) NOT NULL DEFAULT '' COMMENT '班次',
    recipe      VARCHAR(64) NOT NULL DEFAULT '' COMMENT '配方名',
    ok          TINYINT     NOT NULL COMMENT '1=合格 0=不合格',
    reason      VARCHAR(255) NOT NULL DEFAULT '',
    ng_fields   VARCHAR(255) NOT NULL DEFAULT '' COMMENT '逗号分隔',
    elapsed_ms  INT         NOT NULL DEFAULT 0,
    text_hash   VARCHAR(32) NOT NULL DEFAULT '' COMMENT '识别文本短哈希，查重复',
    text_head   VARCHAR(120) NOT NULL DEFAULT '' COMMENT '前 60 字',
    -- 八维指标快照。用 JSON 而不是拆列，因为指标集会变（以后加新指标不用改表）
    metrics_json JSON       NULL COMMENT '指标快照',
    INDEX idx_log_ts (ts),
    INDEX idx_log_ok (ok, ts),
    INDEX idx_log_recipe (recipe, ts)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
  COMMENT='每件产品的判定明细，保留 7 天';

-- ═══ 小时聚合 ═══
-- ★ 明细留 7 天，聚合留 2 年 —— 工控机 eMMC 才 32GB，这么分才存得住。
CREATE TABLE IF NOT EXISTS stat_hourly (
    hour        VARCHAR(20) NOT NULL COMMENT '2026-12-07T09',
    shift       VARCHAR(16) NOT NULL DEFAULT '',
    recipe      VARCHAR(64) NOT NULL DEFAULT '',
    total       INT NOT NULL DEFAULT 0,
    ok          INT NOT NULL DEFAULT 0,
    ng          INT NOT NULL DEFAULT 0,
    ng_reasons  JSON NULL COMMENT '按原因的计数 {"date":3}',
    sum_ms      BIGINT NOT NULL DEFAULT 0,
    max_ms      INT    NOT NULL DEFAULT 0,
    -- ★ 存累加和而不是均值。
    --   均值不可再累加：把几个小时的平均值再平均，
    --   在样本数不等时会算错（偏差很大）。
    --   所以存 sum + n，用的时候 sum/n。
    sum_metrics JSON   NULL COMMENT '各指标小时累加和',
    n_metrics   INT    NOT NULL DEFAULT 0 COMMENT '有效样本数',
    PRIMARY KEY (hour, shift, recipe),
    INDEX idx_stat_hour (hour)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
  COMMENT='按小时聚合，保留 2 年';

-- ═══ MES 欠账本 ═══
-- 上报失败的生产记录暂存这里，后台退避补传，网恢复自动清账。
CREATE TABLE IF NOT EXISTS mes_outbox (
    id          BIGINT AUTO_INCREMENT PRIMARY KEY,
    seq         BIGINT  NOT NULL COMMENT '单调序号，MES 侧靠它去重',
    created     DOUBLE  NOT NULL,
    payload     JSON    NOT NULL,
    attempts    INT     NOT NULL DEFAULT 0,
    next_at     DOUBLE  NOT NULL DEFAULT 0,
    last_error  VARCHAR(500) NOT NULL DEFAULT '',
    UNIQUE KEY uniq_outbox_seq (seq),
    INDEX idx_outbox_next (next_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
  COMMENT='MES 上报欠账本，断电不丢';

-- ═══ 应用账号 ═══
-- 由 MYSQL_USER/MYSQL_PASSWORD 环境变量自动创建，这里只补权限。
-- ★ 只给必要权限，不给 DROP（防止程序 bug 把表删了）。
GRANT SELECT, INSERT, UPDATE, DELETE ON codeqc.* TO 'codeqc'@'%';
FLUSH PRIVILEGES;
