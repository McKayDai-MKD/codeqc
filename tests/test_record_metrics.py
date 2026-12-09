"""结果存储与老库迁移的测试。

核心不是测函数，是锁两条**上线会出事**的承诺：
1. 老库升级不能挂 —— 现场升级时程序起不来，检测全停
2. 升级不能丢历史数据
"""

import os
import sqlite3

import pytest

from codeqc.capabilities.record import Record


OLD_SCHEMA = """
CREATE TABLE judge_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, ts_text TEXT NOT NULL,
    shift TEXT NOT NULL DEFAULT '', recipe TEXT NOT NULL DEFAULT '',
    ok INTEGER NOT NULL, reason TEXT NOT NULL DEFAULT '',
    ng_fields TEXT NOT NULL DEFAULT '', elapsed_ms INTEGER NOT NULL DEFAULT 0,
    text_hash TEXT NOT NULL DEFAULT '', text_head TEXT NOT NULL DEFAULT '');
"""


def _old_db(path):
    """造一个没有 metrics_json 列的老库，带 1 条历史数据。"""
    db = sqlite3.connect(path)
    db.executescript(OLD_SCHEMA)
    db.execute("INSERT INTO judge_log (ts,ts_text,shift,recipe,ok,reason,"
               "ng_fields,elapsed_ms,text_hash,text_head) VALUES "
               "(1.0,'2026-12-01 09:00:00','白班','default',1,'','',10,'','OLD ROW')")
    db.commit()
    db.close()


def _cols(path, table="judge_log"):
    return {r[1] for r in sqlite3.connect(path).execute(f"PRAGMA table_info({table})")}


# ── 老库迁移 ────────────────────────────────────────────
def test_old_db_gets_new_column(tmp_path):
    """老库打开后必须自动加 metrics_json 列。

    ★ CREATE TABLE IF NOT EXISTS 对已存在的表是空操作 ——
      不加 ALTER TABLE 的话，老库一插入就报 no such column，
      现场升级直接起不来。
    """
    p = str(tmp_path / "old.db")
    _old_db(p)
    assert "metrics_json" not in _cols(p), "前置条件：老库确实没有这列"

    r = Record()
    r.setup({"db_path": p, "batch_size": 1, "flush_ms": 200})
    assert "metrics_json" in _cols(p), "迁移没生效"


def test_migration_keeps_history(tmp_path):
    """迁移不能丢历史数据。"""
    p = str(tmp_path / "old.db")
    _old_db(p)

    r = Record()
    r.setup({"db_path": p, "batch_size": 1, "flush_ms": 200})
    rows = r.recent(limit=10)
    assert any(x["text"] == "OLD ROW" for x in rows), "历史数据丢了"


def test_migration_is_idempotent(tmp_path):
    """反复打开不能出错（每次启动都会跑迁移）。"""
    p = str(tmp_path / "old.db")
    _old_db(p)
    for _ in range(3):
        r = Record()
        r.setup({"db_path": p, "batch_size": 1, "flush_ms": 200})
    assert "metrics_json" in _cols(p)


def test_new_db_has_column_directly(tmp_path):
    """新库建表就带这列，不依赖迁移。"""
    p = str(tmp_path / "new.db")
    r = Record()
    r.setup({"db_path": p, "batch_size": 1, "flush_ms": 200})
    assert "metrics_json" in _cols(p)


# ── 指标快照的存与取 ────────────────────────────────────
def test_metrics_roundtrip(tmp_path):
    """八维指标要能存下去、读回来。

    这是"检测了个寂寞"的正面解法：以前只有 ok/reason，
    操作工问"这件为什么 NG"答不出来，因为指标算完就丢了。
    """
    p = str(tmp_path / "m.db")
    r = Record()
    r.setup({"db_path": p, "batch_size": 1, "flush_ms": 200})
    metrics = {"contrast_pcs": 0.83, "illumination_level": 212.0,
               "stroke_continuity": 0.99}
    r.run({"ok": True, "text": "ABC123", "metrics": metrics}, {})
    r.flush()

    row = r.recent(limit=1)[0]
    assert row["metrics"]["contrast_pcs"] == pytest.approx(0.83)
    assert row["metrics"]["illumination_level"] == pytest.approx(212.0)


def test_missing_metrics_does_not_break_record(tmp_path):
    """没有指标也要能记 —— 记录模块不能成为流程里的故障点。"""
    p = str(tmp_path / "n.db")
    r = Record()
    r.setup({"db_path": p, "batch_size": 1, "flush_ms": 200})
    r.run({"ok": False, "reason": "模糊", "text": "X"}, {})
    r.flush()
    row = r.recent(limit=1)[0]
    assert row["ok"] is False
    assert row["metrics"] == {}


def test_bad_metrics_type_is_ignored(tmp_path):
    """metrics 传了个非 dict（比如字符串）也不能炸。"""
    p = str(tmp_path / "b.db")
    r = Record()
    r.setup({"db_path": p, "batch_size": 1, "flush_ms": 200})
    r.run({"ok": True, "text": "X", "metrics": "not a dict"}, {})
    r.flush()
    assert r.recent(limit=1)[0]["metrics"] == {}


def test_metrics_size_is_capped(tmp_path):
    """指标 JSON 要限长，明细表不能无限膨胀。"""
    p = str(tmp_path / "c.db")
    r = Record()
    r.setup({"db_path": p, "batch_size": 1, "flush_ms": 200})
    many = {f"m{i}": float(i) for i in range(200)}
    r.run({"ok": True, "text": "X", "metrics": many}, {})
    r.flush()
    row = r.recent(limit=1)[0]
    assert len(row["metrics"]) < 200, "应当被截断"
    assert len(row["metrics"]) > 0, "不能全丢"


def test_non_numeric_metrics_skipped(tmp_path):
    """只存数字。字符串之类会让体积失控且没法做趋势。"""
    p = str(tmp_path / "d.db")
    r = Record()
    r.setup({"db_path": p, "batch_size": 1, "flush_ms": 200})
    r.run({"ok": True, "text": "X",
           "metrics": {"contrast_pcs": 0.8, "note": "文字不该进来"}}, {})
    r.flush()
    row = r.recent(limit=1)[0]
    assert "contrast_pcs" in row["metrics"]
    assert "note" not in row["metrics"]
