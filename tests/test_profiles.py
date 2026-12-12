"""部署档位：同一份代码，不同配置，都能跑。

## 这组测试守的是开源项目的核心承诺

开源之后，用户会在完全不同的环境里装这个东西：

- 一台笔记本，10 分钟想看到效果（L0）
- 一个工位，要断电自恢复（L1）
- 20 个工位，要看全厂（L2）

**如果只有一种部署方式，其中两类人会直接放弃。**

所以这里守三层：
1. 档位定义完整、推荐逻辑正确
2. L0 真的零外部依赖（pip install 就能跑）
3. 配置错（比如配了 MySQL 但连不上）**不能把系统搞崩**
"""

import os
import tempfile

import pytest

from codeqc.profiles import (
    PROFILES, env_for_profile, format_table, get_profile, suggest)


# ══ 一、档位定义 ═══════════════════════════════════════
def test_all_profiles_defined():
    for k in ("l0", "l1", "l2", "l3", "l4"):
        assert k in PROFILES, f"缺档位 {k}"


def test_each_profile_answers_three_questions():
    """★ 每档必须回答：装什么、牺牲什么、什么时候升级。

    只写"需要什么"不写"牺牲什么"，用户装完才发现少功能，会很恼火。
    """
    for p in PROFILES.values():
        assert p.requires, f"{p.key} 没写需要装什么"
        assert p.sacrifices, f"{p.key} 没写牺牲什么"
        assert p.upgrade_when, f"{p.key} 没写什么时候该升级"


def test_l0_has_no_external_deps():
    """★ L0 必须零外部服务 —— 这是"10 分钟看到效果"的前提。"""
    l0 = get_profile("l0")
    assert l0.db == "sqlite", "L0 不能用 MySQL，用户会被挡在第一步"
    assert l0.cache == "none", "L0 不该要求 Redis"
    assert l0.compose is False, "L0 不该要求 Docker"
    joined = " ".join(l0.requires).lower()
    assert "docker" not in joined


def test_l1_requires_compose():
    l1 = get_profile("l1")
    assert l1.compose is True
    assert l1.db == "mysql"


def test_unknown_profile_raises():
    with pytest.raises(KeyError):
        get_profile("l9")


# ══ 二、推荐逻辑 ═══════════════════════════════════════
@pytest.mark.parametrize("kw,expect", [
    ({"devices": 1, "single_machine": True}, "l0"),
    ({"devices": 1, "single_machine": False}, "l1"),
    ({"devices": 2}, "l2"),
    ({"devices": 5}, "l2"),
    ({"devices": 20}, "l2"),
    ({"devices": 21}, "l3"),
    ({"devices": 100}, "l3"),
    ({"offline": True}, "l4"),
])
def test_suggest(kw, expect):
    assert suggest(**kw).key == expect


def test_offline_overrides_everything():
    """全离线优先于规模 —— 不能联网时，规模再小也要用离线包。"""
    assert suggest(devices=100, offline=True).key == "l4"


# ══ 三、环境变量生成 ═══════════════════════════════════
def test_l0_env_has_no_external_hosts():
    """L0 的环境变量里不能出现 mysql / redis 的地址。

    出现了就意味着代码会去连，而 L0 用户根本没装。
    """
    env = env_for_profile(get_profile("l0"))
    assert env["CODEQC_DB"] == "sqlite"
    assert env["CODEQC_CACHE"] == "none"
    assert not [k for k in env if "MYSQL" in k or "REDIS" in k], \
        f"L0 不该配外部服务地址：{env}"


def test_l1_env_has_mysql_and_redis():
    env = env_for_profile(get_profile("l1"))
    assert env["CODEQC_DB"] == "mysql"
    assert env["CODEQC_CACHE"] == "redis"
    assert "CODEQC_DB_HOST" in env
    assert "CODEQC_REDIS_HOST" in env


def test_format_table_mentions_all():
    t = format_table()
    for p in PROFILES.values():
        assert p.name in t


# ══ 四、★ 关键：L0 真的能跑（零外部依赖）═══════════════
def test_record_defaults_to_sqlite(monkeypatch):
    """默认（不设 CODEQC_DB）必须是 SQLite。

    ★ 这是 L0 的存在基础。如果哪天有人把默认改成 mysql，
      所有 L0 用户第一次跑就崩，而且不知道为什么。
    """
    monkeypatch.delenv("CODEQC_DB", raising=False)
    from codeqc.capabilities.record import Record

    d = tempfile.mkdtemp()
    r = Record()
    r.setup({"db_path": os.path.join(d, "t.db")})
    assert r._backend == "sqlite"
    r.run({"ok": True, "text": "X", "metrics": {}}, {})
    r.flush()
    assert r.summary(since_ts=0)["total"] == 1


def test_l0_full_cycle_works(monkeypatch):
    """L0 整条链路：写 → 聚合 → 查。不依赖任何外部服务。"""
    monkeypatch.delenv("CODEQC_DB", raising=False)
    from codeqc.capabilities.record import Record

    d = tempfile.mkdtemp()
    r = Record()
    r.setup({"db_path": os.path.join(d, "t.db"), "batch_size": 10,
             "flush_ms": 1000})
    for i in range(5):
        r.run({"ok": i < 4, "text": f"SN{i}",
               "metrics": {"contrast_pcs": 0.8 + i * 0.01,
                           "ink_density": 0.9}}, {})
    r.flush()
    s = r.summary(since_ts=0)
    assert s["total"] == 5
    assert s["ok"] == 4
    assert s["ng"] == 1
    # 小时聚合也要有
    h = r.hourly(hours=1)
    assert h and h[0]["total"] == 5
    # 指标趋势
    t = r.metric_trend(hours=1)
    assert t.get("series")


# ══ 五、★ 配置错不能把系统搞崩 ═════════════════════════
def test_mysql_unreachable_falls_back_not_crash(monkeypatch):
    """★ 配了 MySQL 但连不上 → 降级到 SQLite，不能抛异常。

    理由：用户配了 MySQL 但忘了启动，产线在等着跑。
    直接崩 = 整个检测起不来，这是最坏结果。
    降级 = 检测照常，数据写本地，日志里明说该修什么。
    """
    monkeypatch.setenv("CODEQC_DB", "mysql")
    monkeypatch.setenv("CODEQC_DB_HOST", "127.0.0.1")
    monkeypatch.setenv("CODEQC_DB_PORT", "1")     # 不可能是 MySQL

    import codeqc.capabilities.record as R
    R._warned_mysql = False

    d = tempfile.mkdtemp()
    r = R.Record()
    r.setup({"db_path": os.path.join(d, "t.db")})
    # 没崩
    assert "sqlite" in r._backend, f"没降级：{r._backend}"
    # 还能正常干活
    r.run({"ok": True, "text": "A", "metrics": {}}, {})
    r.flush()
    assert r.summary(since_ts=0)["total"] == 1


def test_fallback_is_labelled(monkeypatch):
    """★ 降级后 backend 名字要标出来。

    如果显示 "mysql" 而实际写 SQLite，
    运维会以为数据在 MySQL 里 —— 这是最坑的"看着正常"。
    """
    monkeypatch.setenv("CODEQC_DB", "mysql")
    monkeypatch.setenv("CODEQC_DB_PORT", "1")
    import codeqc.capabilities.record as R
    R._warned_mysql = False

    d = tempfile.mkdtemp()
    r = R.Record()
    r.setup({"db_path": os.path.join(d, "t.db")})
    assert "fallback" in r._backend or r._backend == "sqlite", \
        f"降级没标出来：{r._backend}"


def test_sqlite_and_mysql_schema_compatible():
    """★ 两边表结构必须一致 —— 这是 L0 → L1 能迁移的前提。"""
    from codeqc.capabilities import schema as S
    for t in ("judge_log", "stat_hourly", "mes_outbox"):
        cols = S.column_names(t)
        for dl in ("sqlite", "mysql"):
            d = S.ddl(dl)
            seg = d[d.find(f"CREATE TABLE IF NOT EXISTS {t} ("):
                    d.find(");", d.find(f"CREATE TABLE IF NOT EXISTS {t} ("))]
            for c in cols:
                assert f"    {c} " in seg, f"{dl}.{t} 缺字段 {c}"


# ══ 六、★ 迁移顺序回归（踩过的坑）═════════════════════
def test_migration_runs_after_db_assigned(monkeypatch, tmp_path):
    """★ 老库升级必须真的补上新列。

    踩过的坑：`_open_sqlite()` 里在 return 之前调了 `self._migrate()`，
    但那时 `self._db` 还没赋值 ——  `_migrate` 操作的是 None，
    异常被它的 try 吞掉，**静默失败**。

    后果：老库升级后没有新列，一插入就报 no such column，
    现场升级直接起不来。而本机测不出来，因为新库本来就有这列。

    这条测试专门造一个"老库"来验。
    """
    import sqlite3

    p = str(tmp_path / "old.db")
    db = sqlite3.connect(p)
    db.executescript("""
        CREATE TABLE judge_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL, ts_text TEXT NOT NULL,
            shift TEXT NOT NULL DEFAULT '', recipe TEXT NOT NULL DEFAULT '',
            ok INTEGER NOT NULL, reason TEXT NOT NULL DEFAULT '',
            ng_fields TEXT NOT NULL DEFAULT '', elapsed_ms INTEGER NOT NULL DEFAULT 0,
            text_hash TEXT NOT NULL DEFAULT '', text_head TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE stat_hourly (
            hour TEXT NOT NULL, shift TEXT NOT NULL DEFAULT '',
            recipe TEXT NOT NULL DEFAULT '', total INTEGER NOT NULL DEFAULT 0,
            ok INTEGER NOT NULL DEFAULT 0, ng INTEGER NOT NULL DEFAULT 0,
            ng_reasons TEXT NOT NULL DEFAULT '{}',
            sum_ms INTEGER NOT NULL DEFAULT 0, max_ms INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (hour, shift, recipe)
        );
    """)
    db.commit()
    db.close()

    monkeypatch.delenv("CODEQC_DB", raising=False)
    from codeqc.capabilities.record import Record

    before = {r[1] for r in sqlite3.connect(p).execute(
        "PRAGMA table_info(judge_log)")}
    assert "metrics_json" not in before        # 确认它真是一个老库

    r = Record()
    r.setup({"db_path": p})

    after = {r2[1] for r2 in sqlite3.connect(p).execute(
        "PRAGMA table_info(judge_log)")}
    assert "metrics_json" in after, "迁移没生效 —— 老库升级会崩"

    hcols = {r2[1] for r2 in sqlite3.connect(p).execute(
        "PRAGMA table_info(stat_hourly)")}
    assert "sum_metrics" in hcols
    assert "n_metrics" in hcols


def test_migration_keeps_data(monkeypatch, tmp_path):
    """★ 迁移不能丢历史数据（不能重建表）。"""
    import sqlite3

    p = str(tmp_path / "old2.db")
    db = sqlite3.connect(p)
    db.executescript("""
        CREATE TABLE judge_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL, ts_text TEXT NOT NULL,
            shift TEXT NOT NULL DEFAULT '', recipe TEXT NOT NULL DEFAULT '',
            ok INTEGER NOT NULL, reason TEXT NOT NULL DEFAULT '',
            ng_fields TEXT NOT NULL DEFAULT '', elapsed_ms INTEGER NOT NULL DEFAULT 0,
            text_hash TEXT NOT NULL DEFAULT '', text_head TEXT NOT NULL DEFAULT ''
        );
    """)
    db.execute("INSERT INTO judge_log (ts, ts_text, ok) VALUES (1.0,'x',1)")
    db.commit()
    db.close()

    monkeypatch.delenv("CODEQC_DB", raising=False)
    from codeqc.capabilities.record import Record
    r = Record()
    r.setup({"db_path": p})

    n = sqlite3.connect(p).execute("SELECT COUNT(*) FROM judge_log").fetchone()[0]
    assert n == 1, "迁移把历史数据弄丢了"
