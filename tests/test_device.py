"""设备维度：多工位的数据必须能分开，汇总必须能合并。

## 为什么现在就要做

现在只有一台设备，加 device_id 看起来是"为将来做准备"。
但**等有十台设备再改，就得迁移历史数据** —— 那时用户的库里已经有几百万行，
迁移要停机、要备份、要验证，代价是现在的几十倍。

所以这一列现在加，成本几乎为零，收益是"以后不用停线改库"。

## 三态语义（最容易写错的地方）

| 传入 | 含义 | 用在哪 |
|---|---|---|
| None（默认） | **只看本机** | 工控机自己的界面 |
| "line-a-01" | 看指定设备 | 上位机查某工位 |
| "*" | 所有设备之和 | 上位机看全厂 |

★ 第一版很容易写成"不传就看全部"。
  那会让单机部署的界面在多工位数据同步过来后突然显示别人的产量，
  而工控机操作工完全不知道发生了什么 —— 这是不可接受的。
"""

import os
import sqlite3
import tempfile

import pytest

from codeqc.capabilities.record import Record


def _mk(device_id: str = None, tmpdir: str = None, env: str = None):
    if env is not None:
        os.environ["CODEQC_DEVICE_ID"] = env
    else:
        os.environ.pop("CODEQC_DEVICE_ID", None)
    os.environ.pop("CODEQC_DB", None)
    d = tmpdir or tempfile.mkdtemp()
    r = Record()
    params = {"db_path": os.path.join(d, "t.db"), "batch_size": 1,
              "flush_ms": 100}
    if device_id is not None:
        params["device_id"] = device_id
    r.setup(params)
    return r


@pytest.fixture(autouse=True)
def _clean_env():
    yield
    os.environ.pop("CODEQC_DEVICE_ID", None)
    os.environ.pop("CODEQC_DB", None)


# ══ 一、默认行为不变（最关键）══════════════════════════
def test_default_device_is_default():
    """不传 device_id 时用 'default'，与加这一列之前行为一致。"""
    r = _mk()
    assert r._device_id == "default"
    r.run({"ok": True, "text": "A", "metrics": {}}, {})
    r.flush()
    assert r.summary(since_ts=0)["total"] == 1


def test_device_id_written_to_rows():
    r = _mk(device_id="line-a-01")
    r.run({"ok": True, "text": "A", "metrics": {}}, {})
    r.flush()
    rows = sqlite3.connect(r._path).execute(
        "SELECT DISTINCT device_id FROM judge_log").fetchall()
    assert rows == [("line-a-01",)]


def test_env_overrides_param():
    """★ 环境变量优先于参数。

    容器部署时同一个镜像要在不同工位上跑，
    用环境变量注入比改配置文件方便得多。
    """
    r = _mk(device_id="from-config", env="from-env")
    assert r._device_id == "from-env", "环境变量没生效"


# ══ 二、三态语义 ═══════════════════════════════════════
def _seed_two_devices(tmpdir):
    """造两台设备的数据写进同一个库。"""
    a = _mk(device_id="line-a", tmpdir=tmpdir)
    a.run({"ok": True, "text": "A1", "metrics": {}}, {})
    a.run({"ok": True, "text": "A2", "metrics": {}}, {})
    a.flush()

    b = Record()
    b.setup({"db_path": os.path.join(tmpdir, "t.db"), "batch_size": 1,
             "flush_ms": 100, "device_id": "line-b"})
    b.run({"ok": False, "text": "B1", "metrics": {}}, {})
    b.flush()
    return a, b


def test_summary_isolated_per_device():
    """★ 默认只看本机 —— 不能把别人的产量算进自己的界面。"""
    d = tempfile.mkdtemp()
    a, b = _seed_two_devices(d)
    assert a.summary(since_ts=0)["total"] == 2, "a 看到了别人的数据"
    assert b.summary(since_ts=0)["total"] == 1


def test_summary_star_is_global():
    """'*' = 全厂合计。"""
    d = tempfile.mkdtemp()
    a, _ = _seed_two_devices(d)
    s = a.summary(since_ts=0, device="*")
    assert s["total"] == 3, f"全厂应为 3，实际 {s['total']}"


def test_summary_by_specific_device():
    """指定设备名可以查别人。"""
    d = tempfile.mkdtemp()
    a, _ = _seed_two_devices(d)
    assert a.summary(since_ts=0, device="line-b")["total"] == 1
    assert a.summary(since_ts=0, device="line-b")["ng"] == 1


def test_summary_unknown_device_is_zero():
    d = tempfile.mkdtemp()
    a, _ = _seed_two_devices(d)
    assert a.summary(since_ts=0, device="no-such")["total"] == 0


def test_hourly_isolated():
    """小时趋势也要按设备分开。"""
    d = tempfile.mkdtemp()
    a, _ = _seed_two_devices(d)
    h_local = a.hourly(24)
    h_all = a.hourly(24, device="*")
    assert sum(x["total"] for x in h_local) == 2
    assert sum(x["total"] for x in h_all) == 3


def test_ng_reasons_isolated():
    """NG 原因分布也要按设备分开。"""
    d = tempfile.mkdtemp()
    a = _mk(device_id="line-a", tmpdir=d)
    a.run({"ok": False, "text": "X", "reason": "日期错误",
           "ng_fields": ["date"]}, {})
    a.flush()
    b = Record()
    b.setup({"db_path": os.path.join(d, "t.db"), "batch_size": 1,
             "flush_ms": 100, "device_id": "line-b"})
    b.run({"ok": False, "text": "Y", "reason": "批号错误",
           "ng_fields": ["batch"]}, {})
    b.flush()

    ra = a.summary(since_ts=0)["ng_reasons"]
    assert ra == {"date": 1}, f"a 看到了别人的原因：{ra}"
    rall = a.summary(since_ts=0, device="*")["ng_reasons"]
    assert rall.get("date") == 1 and rall.get("batch") == 1


# ══ 三、聚合不能互相覆盖（这是最隐蔽的）════════════════
def test_hourly_aggregation_not_overwritten():
    """★ 两台设备同一小时同一配方 —— 聚合不能互相覆盖。

    唯一索引不带 device_id 的话，B 会把 A 的那一行 REPLACE 掉。
    表现是：汇总数字少一半，而且**完全不报错**。
    """
    d = tempfile.mkdtemp()
    t = __import__("time").strftime("%Y-%m-%d %H:%M:%S")

    a = _mk(device_id="line-a", tmpdir=d)
    for _ in range(3):
        a.run({"ok": True, "text": "A", "metrics": {}, "recipe": "same"}, {})
    a.flush()

    b = Record()
    b.setup({"db_path": os.path.join(d, "t.db"), "batch_size": 1,
             "flush_ms": 100, "device_id": "line-b"})
    for _ in range(5):
        b.run({"ok": True, "text": "B", "metrics": {}, "recipe": "same"}, {})
    b.flush()

    rows = sqlite3.connect(os.path.join(d, "t.db")).execute(
        "SELECT device_id, total FROM stat_hourly ORDER BY device_id"
    ).fetchall()
    assert len(rows) == 2, f"两台设备应有两行，实际 {rows}"
    assert dict(rows) == {"line-a": 3, "line-b": 5}, f"数字串了：{rows}"


def test_global_sum_equals_parts():
    """★ 全厂合计必须等于各设备之和。这条不对说明聚合逻辑有漏。"""
    d = tempfile.mkdtemp()
    a, _ = _seed_two_devices(d)
    parts = (a.summary(since_ts=0, device="line-a")["total"]
             + a.summary(since_ts=0, device="line-b")["total"])
    whole = a.summary(since_ts=0, device="*")["total"]
    assert parts == whole, f"各设备之和 {parts} ≠ 全厂 {whole}"


# ══ 四、老库升级 ═══════════════════════════════════════
def test_old_db_gets_device_id(tmp_path):
    """★ 老库升级必须补上 device_id，且历史数据归到 default。

    这是"现在加这一列"的全部意义所在：
    以后有十台设备时，老数据的归属是明确的，不需要人工判断。
    """
    p = str(tmp_path / "old.db")
    db = sqlite3.connect(p)
    db.executescript("""
        CREATE TABLE judge_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL, ts_text TEXT NOT NULL,
            shift TEXT NOT NULL DEFAULT '', recipe TEXT NOT NULL DEFAULT '',
            ok INTEGER NOT NULL, reason TEXT NOT NULL DEFAULT '',
            ng_fields TEXT NOT NULL DEFAULT '', elapsed_ms INTEGER NOT NULL DEFAULT 0,
            text_hash TEXT NOT NULL DEFAULT '', text_head TEXT NOT NULL DEFAULT '',
            metrics_json TEXT NOT NULL DEFAULT ''
        );
        INSERT INTO judge_log (ts, ts_text, ok) VALUES (1.0, 'old', 1);
    """)
    db.commit()
    db.close()

    r = _mk(tmpdir=str(tmp_path))
    r.setup({"db_path": p})

    cols = {x[1] for x in sqlite3.connect(p).execute(
        "PRAGMA table_info(judge_log)")}
    assert "device_id" in cols, "没补上 device_id"

    val = sqlite3.connect(p).execute(
        "SELECT device_id FROM judge_log").fetchone()[0]
    assert val == "default", f"历史数据没归到 default：{val}"


def test_index_created_after_migration(tmp_path):
    """★ 索引必须在迁移之后建 —— 否则老库上引用新列的索引建不出来。

    实测踩到：tables_ddl 和 index_ddl 一起 executescript，
    老库上 idx_log_dev(device_id, ts) 报 no such column: device_id，
    整个 setup 抛异常，程序起不来。
    """
    p = str(tmp_path / "old2.db")
    db = sqlite3.connect(p)
    db.executescript("""
        CREATE TABLE judge_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL, ts_text TEXT NOT NULL,
            shift TEXT NOT NULL DEFAULT '', recipe TEXT NOT NULL DEFAULT '',
            ok INTEGER NOT NULL, reason TEXT NOT NULL DEFAULT '',
            ng_fields TEXT NOT NULL DEFAULT '', elapsed_ms INTEGER NOT NULL DEFAULT 0,
            text_hash TEXT NOT NULL DEFAULT '', text_head TEXT NOT NULL DEFAULT '',
            metrics_json TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE stat_hourly (
            hour TEXT NOT NULL, shift TEXT NOT NULL DEFAULT '',
            recipe TEXT NOT NULL DEFAULT '', total INTEGER NOT NULL DEFAULT 0,
            ok INTEGER NOT NULL DEFAULT 0, ng INTEGER NOT NULL DEFAULT 0,
            ng_reasons TEXT NOT NULL DEFAULT '{}', sum_ms INTEGER NOT NULL DEFAULT 0,
            max_ms INTEGER NOT NULL DEFAULT 0, sum_metrics TEXT NOT NULL DEFAULT '{}',
            n_metrics INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (hour, shift, recipe)
        );
    """)
    db.commit()
    db.close()

    # 不能抛异常
    r = _mk(tmpdir=str(tmp_path))
    r.setup({"db_path": p})

    # 索引应该建出来了
    idx = {x[0] for x in sqlite3.connect(p).execute(
        "SELECT name FROM sqlite_master WHERE type='index'")}
    assert "idx_log_dev" in idx, f"缺 idx_log_dev，实际索引：{idx}"


def test_migration_keeps_data(tmp_path):
    """迁移不能丢历史数据。"""
    p = str(tmp_path / "old3.db")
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
    for i in range(7):
        db.execute("INSERT INTO judge_log (ts, ts_text, ok) VALUES (?,?,1)",
                   (float(i), f"n{i}"))
    db.commit()
    db.close()

    r = _mk(tmpdir=str(tmp_path))
    r.setup({"db_path": p})
    n = sqlite3.connect(p).execute("SELECT COUNT(*) FROM judge_log").fetchone()[0]
    assert n == 7, f"历史数据丢了，剩 {n}/7"
