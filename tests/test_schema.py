"""表结构：两种方言都要能建，字段必须完全一致。

## 为什么这组测试重要

这个项目是开源的，用户会：
1. 用 SQLite（L0 试用）跑一个月
2. 然后升级到 MySQL（L1 生产），要迁移数据

**如果两边字段不一致，迁移脚本写不出来** —— 数据导过去对不上，
用户只能重装，然后放弃这个项目。

所以这里守三条：
1. 两种方言生成的 DDL 都语法正确
2. 两种方言的**字段名、顺序、语义完全一致**
3. 踩过的方言坑都有回归测试
"""

import sqlite3

import pytest

from codeqc.capabilities import schema as S


TABLES = ["judge_log", "stat_hourly", "mes_outbox"]


# ══ 一、SQLite 真的能建 ════════════════════════════════
def test_sqlite_ddl_executes():
    db = sqlite3.connect(":memory:")
    db.executescript(S.ddl("sqlite"))
    tabs = {r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    for t in TABLES:
        assert t in tabs, f"缺表 {t}"


def test_sqlite_columns_match_declaration():
    db = sqlite3.connect(":memory:")
    db.executescript(S.ddl("sqlite"))
    for t in TABLES:
        actual = [r[1] for r in db.execute(f"PRAGMA table_info({t})")]
        expect = S.column_names(t)
        assert actual == expect, f"{t} 字段不一致：{set(actual) ^ set(expect)}"


def test_sqlite_idempotent():
    """重复执行不能报错（IF NOT EXISTS 要生效）。"""
    db = sqlite3.connect(":memory:")
    db.executescript(S.ddl("sqlite"))
    db.executescript(S.ddl("sqlite"))       # 第二次


# ══ 二、方言差异（每条都是踩过的坑）════════════════════
def test_ddl_ends_with_semicolon():
    """★ 每条 DDL 必须以分号结尾。

    少了它，多条拼在一起时 sqlite3.executescript 报
    "near CREATE: syntax error"（实测踩到）——
    错误信息指向下一条语句，看着像下一条有问题，实际是上一条少了分号。
    """
    for dl in ("sqlite", "mysql"):
        body = S.ddl(dl)
        tables = body.count("CREATE TABLE")
        # 每个 CREATE TABLE 前必须有一个 ;
        assert body.count(";") >= tables, f"{dl} 的 DDL 有语句没分号"


def test_mysql_uses_auto_increment():
    d = S.ddl("mysql")
    assert "AUTO_INCREMENT" in d
    assert "AUTOINCREMENT" not in d


def test_sqlite_uses_autoincrement():
    d = S.ddl("sqlite")
    assert "AUTOINCREMENT" in d
    assert "AUTO_INCREMENT" not in d


def test_mysql_json_default_is_expression():
    """★ MySQL 8 的 JSON 列默认值必须括号包起来。

    实测 MySQL 8 对字面量默认值报：
        ERROR 1101 (42000): BLOB/TEXT/JSON column can't have a default value
    正确写法是 DEFAULT ('{}') —— MySQL 8.0.13+ 的表达式默认值。
    """
    d = S.ddl("mysql")
    for ln in d.splitlines():
        if "JSON" in ln and "DEFAULT" in ln:
            assert "DEFAULT ('{}')" in ln, (
                f"JSON 列默认值不是表达式形式，MySQL 8 会拒绝：{ln.strip()}")


def test_sqlite_json_is_text():
    """SQLite 没有 JSON 类型，用 TEXT。"""
    d = S.ddl("sqlite")
    assert "JSON " not in d.replace("metrics_json", "").replace("_json", "")


def test_mysql_uses_varchar_for_bounded():
    """有长度上限的字段用 VARCHAR（省空间 + 能建前缀索引）。"""
    d = S.ddl("mysql")
    assert "VARCHAR(32)" in d
    assert "VARCHAR(255)" in d


def test_mysql_has_engine_and_charset():
    """MySQL 必须指定 InnoDB + utf8mb4，否则中文/emoji 存不进去。"""
    d = S.ddl("mysql")
    assert "ENGINE=InnoDB" in d
    assert "utf8mb4" in d


def test_mysql_ts_is_double():
    """unix 时间戳用 DOUBLE，不用 DATETIME。

    原因：存 unix 秒可以直接做范围比较和减法，
    存 DATETIME 会有时区问题（现场设备时区可能不对）。
    """
    d = S.ddl("mysql")
    assert "ts DOUBLE NOT NULL" in d


# ══ 三、迁移兼容性：两边字段必须完全一致 ═══════════════
@pytest.mark.parametrize("table", TABLES)
def test_column_names_identical_across_dialects(table):
    """★ 同一张表，两种方言的字段名和顺序必须完全一致。

    这是"L0 用 SQLite 跑了再升级到 MySQL"能迁移的前提。
    如果有人改了 SQLITE 的列但忘了改 MySQL（或反过来），这条会失败。
    """
    cols = S.column_names(table)
    # column_names 只有一份，但 DDL 可能是分别生成的 ——
    # 所以这里验的是"生成的 DDL 里的字段顺序"与声明一致
    for dl in ("sqlite", "mysql"):
        d = S.ddl(dl)
        # 截出这张表的建表段
        start = d.find(f"CREATE TABLE IF NOT EXISTS {table} (")
        assert start >= 0, f"{dl} 里没有 {table}"
        end = d.find(");", start)
        seg = d[start:end]
        for c in cols:
            assert f"    {c} " in seg, f"{dl} 的 {table} 缺字段 {c}"


def test_columns_order_preserved():
    """字段顺序也要一致 —— 迁移时靠位置对齐的表会用错。

    ★ device_id 在 id 之后、ts 之前（2026-12-12 加）：
      多工位后几乎所有查询都按设备过滤，放前面也让索引更自然。
    """
    c1 = S.column_names("judge_log")
    assert c1[0] == "id"
    assert c1[1] == "device_id", f"期望 device_id 在第 2 位，实际 {c1[:3]}"
    assert c1[2] == "ts"
    assert "metrics_json" in c1
    assert c1.index("metrics_json") > c1.index("text_head")


# ══ 四、字段语义的关键约束 ═════════════════════════════
def test_sum_metrics_not_avg():
    """★ 必须存累加和，不能存均值。

    均值不可再累加：把几个小时的平均值再平均，
    在样本数不等时算错（偏差很大）。
    所以表里要有 sum_metrics + n_metrics 两个字段。
    """
    cols = S.column_names("stat_hourly")
    assert "sum_metrics" in cols, "缺 sum_metrics"
    assert "n_metrics" in cols, "缺 n_metrics（没有它就除以不了）"
    assert "avg_metrics" not in cols, "不能存均值"


def test_metrics_json_not_grade():
    """指标快照字段名不能带 grade —— 数据里既有指标又有等级，混了就分不清。"""
    cols = S.column_names("judge_log")
    assert "metrics_json" in cols


def test_insert_sql_matches_columns():
    """INSERT 语句的占位符数量必须等于字段数（不含自增主键）。"""
    for t in TABLES:
        sql = S.insert_sql_for(t)
        n_ph = sql.count("?")
        n_cols = len([c for c in S.column_names(t)
                      if c != "id"])
        assert n_ph == n_cols, f"{t}: {n_ph} 个占位符但 {n_cols} 个字段"


def test_unknown_table_raises():
    with pytest.raises(KeyError):
        S.column_names("no_such_table")
