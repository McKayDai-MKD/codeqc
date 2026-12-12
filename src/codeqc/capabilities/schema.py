"""表结构定义：SQLite 和 MySQL 共用一份逻辑结构，分方言输出。

## 为什么单独抽出来

原来表结构是写死在 `record.py` 里的 SQLite 语句。
加 MySQL 支持时有两个选择：

| 方案 | 问题 |
|---|---|
| 在 record.py 里写两套 if | 改一个字段要改两处，迟早不一致 |
| 抽出结构描述，按方言生成 | 改一处，两边都对 |

选第二个。结构用 Python 数据描述，`ddl(dialect)` 生成对应的 SQL。

## ★ 必须处理的方言差异（只有 4 处）

1. `INTEGER PRIMARY KEY AUTOINCREMENT` → `BIGINT AUTO_INCREMENT PRIMARY KEY`
2. `REAL` → `DOUBLE`
3. `TEXT` → `VARCHAR(n)` 或 `TEXT`（有长度上限的用 VARCHAR，省空间且能建索引）
4. `INSERT OR REPLACE` → `REPLACE INTO`

**其余全部一致**，所以生成器很薄。

## 一条不能忘的兼容性约束

这个项目是开源的，用户可能：
- L0 用 SQLite 跑了一个月，然后升级到 L1 换 MySQL

所以两张表的**字段名、字段顺序、语义必须完全一致**，
否则迁移脚本没法写（数据导过去对不上）。

`test_schema_parity.py` 专门守这条。
"""

from __future__ import annotations

# 每列：(名字, 类型, 约束, 注释)
# 类型用中性写法，ddl() 按方言翻译
SQLITE = "sqlite"
MYSQL = "mysql"

JUDGE_LOG_COLS = [
    ("id", "PK", "", "自增主键"),
    # ★ device_id 必须放在最前面（id 之后）。
    #   理由：多工位时几乎所有查询都按设备过滤，
    #   放前面也让"按设备看明细"这个最常见的操作用得上索引。
    #   现在设备只有一台时值是 'default'，加这一列不改变任何现有行为。
    ("device_id", "STR64", "NOT NULL DEFAULT 'default'",
     "设备标识。单机部署为 default，多工位时是工位号"),
    ("ts", "TS", "NOT NULL", "unix 时间戳，便于范围查"),
    ("ts_text", "STR32", "NOT NULL", "人类可读，导出用"),
    ("shift", "STR16", "NOT NULL DEFAULT ''", "班次"),
    ("recipe", "STR64", "NOT NULL DEFAULT ''", "配方名"),
    ("ok", "BOOL", "NOT NULL", "1=合格 0=不合格"),
    ("reason", "STR255", "NOT NULL DEFAULT ''", ""),
    ("ng_fields", "STR255", "NOT NULL DEFAULT ''", "逗号分隔"),
    ("elapsed_ms", "INT", "NOT NULL DEFAULT 0", ""),
    ("text_hash", "STR32", "NOT NULL DEFAULT ''", "识别文本短哈希，查重复"),
    ("text_head", "STR120", "NOT NULL DEFAULT ''", "前 60 字"),
    ("metrics_json", "JSON", "NOT NULL DEFAULT ''", "八维指标快照"),
]

STAT_HOURLY_COLS = [
    ("device_id", "STR64", "NOT NULL DEFAULT 'default'", "设备标识"),
    ("hour", "STR20", "NOT NULL", "2026-12-07T09"),
    ("shift", "STR16", "NOT NULL DEFAULT ''", ""),
    ("recipe", "STR64", "NOT NULL DEFAULT ''", ""),
    ("total", "INT", "NOT NULL DEFAULT 0", ""),
    ("ok", "INT", "NOT NULL DEFAULT 0", ""),
    ("ng", "INT", "NOT NULL DEFAULT 0", ""),
    ("ng_reasons", "JSON", "NOT NULL DEFAULT '{}'", "按原因的计数"),
    ("sum_ms", "BIGINT", "NOT NULL DEFAULT 0", ""),
    ("max_ms", "INT", "NOT NULL DEFAULT 0", ""),
    # ★ 存累加和不是均值：均值不可再累加（样本数不等时偏差很大）
    ("sum_metrics", "JSON", "NOT NULL DEFAULT '{}'", "各指标小时累加和"),
    ("n_metrics", "INT", "NOT NULL DEFAULT 0", "有效样本数"),
]

MES_OUTBOX_COLS = [
    ("id", "PK", "", ""),
    ("seq", "BIGINT", "NOT NULL", "单调序号，MES 侧去重用"),
    ("created", "TS", "NOT NULL", ""),
    ("payload", "JSON", "NOT NULL", ""),
    ("attempts", "INT", "NOT NULL DEFAULT 0", ""),
    ("next_at", "TS", "NOT NULL DEFAULT 0", ""),
    ("last_error", "STR500", "NOT NULL DEFAULT ''", ""),
]


def _type_sql(kind: str, dialect: str) -> str:
    """把中性类型名翻成方言 SQL。"""
    if kind == "PK":
        return ("INTEGER PRIMARY KEY AUTOINCREMENT" if dialect == SQLITE
                else "BIGINT AUTO_INCREMENT PRIMARY KEY")
    if kind == "TS":
        return "REAL" if dialect == SQLITE else "DOUBLE"
    if kind == "BIGINT":
        return "INTEGER" if dialect == SQLITE else "BIGINT"
    if kind == "INT":
        return "INTEGER" if dialect == SQLITE else "INT"
    if kind == "BOOL":
        # SQLite 没有布尔，用 0/1
        return "INTEGER" if dialect == SQLITE else "TINYINT"
    if kind == "JSON":
        # ★ SQLite 用 TEXT；MySQL 用 JSON（有校验 + 可建函数索引）
        return "TEXT" if dialect == SQLITE else "JSON"
        # 注意：JSON 列的 DEFAULT 由 _table_sql 特殊处理 ——
        # MySQL 8 不允许 JSON 列写 DEFAULT ''（必须是合法 JSON 或没有默认值）。
        # 而 SQLite 的 TEXT 允许 DEFAULT ''。这个差异见 _table_sql。
    if kind.startswith("STR"):
        n = int(kind[3:])
        # ★ SQLite 的 TEXT 没有长度概念，写 VARCHAR(n) 也不会约束
        #   但为了两边字段定义一致（迁移时好对），都写 VARCHAR
        return f"VARCHAR({n})" if dialect == MYSQL else "TEXT"
    raise ValueError(f"未知类型 {kind}")


def _table_sql(name: str, cols: list, dialect: str,
               comment: str = "") -> str:
    parts = []
    for cname, ctype, cons, _c in cols:
        use_cons = cons
        if ctype == "JSON" and dialect == MYSQL:
            # ★ MySQL 8 的 JSON 列不能写 DEFAULT ''（必须是合法 JSON，
            #   或者干脆不写默认值）。实测会报：
            #   ERROR 1101 (42000): BLOB/TEXT/JSON column can't have a default value
            # 换成 DEFAULT ('{}') —— 括号包裹的表达式默认值，MySQL 8.0.13+ 支持。
            # 这是"同一份结构，两边都能建表"必须处理的一处方言差异。
            # 所有 JSON 列的默认值都必须是"表达式形式"：DEFAULT ('...')
            # 实测 MySQL 8 对字面量 DEFAULT '{}' 同样报 1101 错误 ——
            # 只要列类型是 JSON，默认值就必须括号包起来。
            if "DEFAULT ''" in use_cons:
                use_cons = use_cons.replace("DEFAULT ''", "DEFAULT ('{}')")
            elif "DEFAULT '{}'" in use_cons:
                use_cons = use_cons.replace("DEFAULT '{}'", "DEFAULT ('{}')")
        parts.append(
            f"    {cname} {_type_sql(ctype, dialect)} {use_cons}".rstrip())
    body = ",\n".join(parts)
    sql = f"CREATE TABLE IF NOT EXISTS {name} (\n{body}\n)"
    if dialect == MYSQL:
        sql += " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"
        if comment:
            sql += f" COMMENT='{comment}'"
    # ★ 必须以分号结尾。少了它，多条 DDL 拼在一起时
    #   sqlite3.executescript 会报 "near CREATE: syntax error"（实测踩到）。
    return sql + ";"


def ddl(dialect: str = SQLITE) -> str:
    """生成整套建表语句（含索引）。

    ★ 老库升级时不能直接用这个：索引可能引用还没补上的列。
      先用 tables_ddl() 建表 → 跑迁移补列 → 再 index_ddl() 建索引。
      见 record._open_sqlite() 的真实调用顺序。
    """
    return tables_ddl(dialect) + "\n" + index_ddl(dialect)


def tables_ddl(dialect: str = SQLITE) -> str:
    """只生成 CREATE TABLE，不含索引。"""
    return "\n".join([
        _table_sql("judge_log", JUDGE_LOG_COLS, dialect,
                   "每件产品的判定明细，保留 7 天") + "\n",
        _table_sql("stat_hourly", STAT_HOURLY_COLS, dialect,
                   "按小时聚合，保留 2 年") + "\n",
        _table_sql("mes_outbox", MES_OUTBOX_COLS, dialect,
                   "MES 上报欠账本，断电不丢") + "\n",
    ])


def index_ddl(dialect: str = SQLITE) -> str:
    """只生成索引。

    ★ 必须在迁移补列之后再执行 —— 索引引用了 device_id 这类新列，
      老库上如果先建索引会直接报 no such column（实测踩到）。
    """
    out = [
        "CREATE INDEX IF NOT EXISTS idx_log_ts ON judge_log(ts);" if dialect == SQLITE
        else "CREATE INDEX idx_log_ts ON judge_log(ts);",
        "CREATE INDEX IF NOT EXISTS idx_log_ok ON judge_log(ok, ts);" if dialect == SQLITE
        else "CREATE INDEX idx_log_ok ON judge_log(ok, ts);",
        # ★ 按设备查明细是上位机拉取和"看某工位"的主路径
        "CREATE INDEX IF NOT EXISTS idx_log_dev ON judge_log(device_id, ts);"
        if dialect == SQLITE else
        "CREATE INDEX idx_log_dev ON judge_log(device_id, ts);",
        "CREATE INDEX IF NOT EXISTS idx_outbox_next ON mes_outbox(next_at);" if dialect == SQLITE
        else "CREATE INDEX idx_outbox_next ON mes_outbox(next_at);",
        "",
        # stat_hourly 的主键在 SQLite 里用单独的 UNIQUE 保证
        # ★ uniq_stat 必须带 device_id。
        #   不带的话两个工位在同一小时的同一配方会**互相覆盖** ——
        #   汇总数字会少一半，而且看起来完全正常（不报错、不冲突）。
        "CREATE UNIQUE INDEX IF NOT EXISTS uniq_stat "
        "ON stat_hourly(device_id,hour,shift,recipe);"
        if dialect == SQLITE else
        "CREATE UNIQUE INDEX uniq_stat "
        "ON stat_hourly(device_id,hour,shift,recipe);",
        "CREATE UNIQUE INDEX IF NOT EXISTS uniq_outbox_seq ON mes_outbox(seq);"
        if dialect == SQLITE else
        "CREATE UNIQUE INDEX uniq_outbox_seq ON mes_outbox(seq);",
    ]
    return "\n".join(out)


def insert_sql_for(table: str, dialect: str = SQLITE) -> str:
    """生成 INSERT 语句的占位符版本（业务层用 `?`，由后端转换）。"""
    cols = {
        "judge_log": [c[0] for c in JUDGE_LOG_COLS if c[1] != "PK"],
        "stat_hourly": [c[0] for c in STAT_HOURLY_COLS],
        "mes_outbox": [c[0] for c in MES_OUTBOX_COLS if c[1] != "PK"],
    }[table]
    ph = ",".join("?" * len(cols)).replace("?", "?", 1)  # 保持 ?
    ph = ",".join(["?"] * len(cols))
    return f"INSERT INTO {table} ({','.join(cols)}) VALUES ({ph})"


def column_names(table: str) -> list[str]:
    """字段清单。用于迁移脚本和一致性检查。"""
    src = {
        "judge_log": JUDGE_LOG_COLS,
        "stat_hourly": STAT_HOURLY_COLS,
        "mes_outbox": MES_OUTBOX_COLS,
    }[table]
    return [c[0] for c in src]
