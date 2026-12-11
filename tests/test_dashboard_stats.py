"""统计页数据层：指标聚合与历史查询。

## 为什么这组测试必须存在

2026-12-11 用户反馈 dashboard 两个缺失：
1. 看不到多维度指标
2. 只有当下，没有历史

查下去发现两个真 bug，都是**不报错、只出空值**那种：
- `SUM(sum_metrics)` —— sum_metrics 是 JSON 文本，SQLite 的 SUM 对字符串
  一律当 0，指标全丢，但查询本身不报错。
- `len(old)` —— 这一小时第一次写入时 old 是 None，抛 TypeError，
  被 flush 的 except 吞掉，表现是"数量记上了、指标一条没有"。

两个都不会让程序崩，只会让数据悄悄消失。所以必须有测试。
"""

import json
import os
import time

import pytest

from codeqc.capabilities.record import Record, _hour_key


GOOD = {"contrast_pcs": 0.83, "edge_sharpness": 0.62, "ocr_confidence": 0.92}
BAD = {"contrast_pcs": 0.61, "edge_sharpness": 0.44, "ocr_confidence": 0.63}


def _rec(tmp_path):
    p = str(tmp_path / "t.db")
    r = Record()
    r.setup({"db_path": p, "batch_size": 1, "flush_ms": 200})
    return r


def _seed(r, n=10):
    for i in range(n):
        ok = i % 2 == 0
        r.run({"ok": ok, "text": f"S{i}", "reason": "" if ok else "模糊",
               "metrics": GOOD if ok else BAD,
               "metric_grades": {"contrast_pcs": 4.0 if ok else 2.5}}, {})
    r.flush()


# ── 指标聚合 ────────────────────────────────────────────
def test_first_write_does_not_crash(tmp_path):
    """这一小时第一次写入时不能崩。

    ★ 回归：之前写成 len(old) 而 old 为 None，
      抛 TypeError 被 flush 的 except 吞掉 —— flush 报 failed=1，
      但调用方只看"有没有报错"，很容易漏掉。
    """
    r = _rec(tmp_path)
    r.run({"ok": True, "text": "X", "metrics": {"contrast_pcs": 0.8}}, {})
    res = r.flush()
    assert res["failed"] == 0, f"flush 失败了：{res['last_error']}"
    assert res["written"] == 1


def test_metrics_aggregated_to_hourly(tmp_path):
    """指标要进小时聚合表，否则"历史"里永远看不到指标。"""
    r = _rec(tmp_path)
    _seed(r, 10)
    m = r.metric_latest(8)
    assert m, "metric_latest 返回空 —— 指标没进聚合表"
    assert m["_n"] == 10, f"样本数不对：{m.get('_n')}"
    # 5 好 5 坏：对比度均值应是 (0.83*5 + 0.61*5)/10 = 0.72
    assert m["contrast_pcs"] == pytest.approx(0.72, abs=0.001)


def test_metric_latest_not_zero_from_json_sum(tmp_path):
    """★ 回归：SUM(JSON 文本) 恒为 0。

    之前 metric_latest 写的是
        SELECT SUM(sum_metrics) FROM stat_hourly
    而 sum_metrics 存的是 JSON 字符串，SQLite 一律当 0，
    结果指标全部丢失且**不报任何错**。实测返回 0.0。
    """
    r = _rec(tmp_path)
    _seed(r, 6)
    m = r.metric_latest(8)
    assert m, "指标全丢"
    for k, v in m.items():
        if k.startswith("_"):
            continue
        assert v != 0, f"{k} 是 0 —— 大概率又踩了 SUM(JSON)"


def test_grade_keys_excluded_from_average(tmp_path):
    """等级（_grade）不能参与均值。

    ★ 等级是 0-4 的分档，它不是连续量：
      2.5 和 4.0 平均成 3.25 看着"还行"，
      但真实含义是"有一件刚过线"，用均值掩盖掉了。
      等级要看分布，不该进均值。
    """
    r = _rec(tmp_path)
    _seed(r, 4)
    m = r.metric_latest(8)
    assert "contrast_pcs" in m
    assert "contrast_pcs_grade" not in m, "等级不该参与均值"


def test_metric_trend_returns_series(tmp_path):
    """趋势要有维度列表和数据点。"""
    r = _rec(tmp_path)
    _seed(r, 8)
    t = r.metric_trend(24)
    assert t["dimensions"], "没有维度"
    assert t["series"], "没有数据点"
    assert "contrast_pcs" in t["dimensions"]
    pt = t["series"][0]
    assert "hour" in pt and "n" in pt and "metrics" in pt


def test_trend_averages_by_sample_count(tmp_path):
    """跨小时汇总必须按样本数加权，不能简单平均各小时均值。

    ★ 这是易错点：上午 10 件、下午 500 件，
      简单平均会让 10 件那小时的影响力被放大 —— 算出来是错的。
      正确做法是「累加和 / 总样本数」。
    """
    r = _rec(tmp_path)
    _seed(r, 4)
    t = r.metric_trend(24)
    assert t["series"]
    s = t["series"][0]
    # 4 件：2 好(0.83) 2 坏(0.61) → 0.72
    assert s["metrics"]["contrast_pcs"] == pytest.approx(0.72, abs=0.001)
    assert s["n"] == 4


# ── 历史查询 ────────────────────────────────────────────
def test_history_returns_rows_and_total(tmp_path):
    r = _rec(tmp_path)
    _seed(r, 20)
    h = r.history(limit=5)
    assert h["total"] == 20
    assert len(h["rows"]) == 5
    # 倒序：最新的在前
    assert h["rows"][0]["id"] > h["rows"][-1]["id"]


def test_history_pagination_no_overlap(tmp_path):
    """翻页不能重复、不能漏。"""
    r = _rec(tmp_path)
    _seed(r, 25)
    a = r.history(limit=10, offset=0)["rows"]
    b = r.history(limit=10, offset=10)["rows"]
    ids_a = {x["id"] for x in a}
    ids_b = {x["id"] for x in b}
    assert not (ids_a & ids_b), "两页有重复记录"


def test_history_filter_ng_only(tmp_path):
    r = _rec(tmp_path)
    _seed(r, 10)
    h = r.history(limit=50, only="ng")
    assert h["total"] == 5, f"应有一半 NG，实际 {h['total']}"
    assert all(not x["ok"] for x in h["rows"])


def test_history_filter_ok_only(tmp_path):
    r = _rec(tmp_path)
    _seed(r, 10)
    h = r.history(limit=50, only="ok")
    assert h["total"] == 5
    assert all(x["ok"] for x in h["rows"])


def test_history_carries_metrics(tmp_path):
    """历史行要带指标 —— 点开详情才有东西看。"""
    r = _rec(tmp_path)
    _seed(r, 4)
    row = r.history(limit=1)["rows"][0]
    assert row["metrics"], "历史行没有指标"
    assert "contrast_pcs" in row["metrics"]


def test_history_date_filter(tmp_path):
    r = _rec(tmp_path)
    _seed(r, 5)
    today = time.strftime("%Y-%m-%d")
    h = r.history(limit=50, date=today)
    assert h["total"] == 5
    h2 = r.history(limit=50, date="1999-01-01")
    assert h2["total"] == 0


def test_available_dates(tmp_path):
    r = _rec(tmp_path)
    _seed(r, 6)
    d = r.available_dates(14)
    assert d, "没有可用日期"
    today = time.strftime("%Y-%m-%d")
    assert any(x["date"] == today for x in d)
    row = [x for x in d if x["date"] == today][0]
    assert row["total"] == 6
    assert row["ng"] == 3


# ── 老库迁移 ────────────────────────────────────────────
def test_migrate_adds_stat_hourly_columns(tmp_path):
    """老库（没有 sum_metrics/n_metrics）要能自动补列。"""
    import sqlite3
    p = str(tmp_path / "old.db")
    db = sqlite3.connect(p)
    db.executescript("""
    CREATE TABLE stat_hourly (
        hour TEXT NOT NULL, shift TEXT NOT NULL DEFAULT '',
        recipe TEXT NOT NULL DEFAULT '', total INTEGER NOT NULL DEFAULT 0,
        ok INTEGER NOT NULL DEFAULT 0, ng INTEGER NOT NULL DEFAULT 0,
        ng_reasons TEXT NOT NULL DEFAULT '{}', sum_ms INTEGER NOT NULL DEFAULT 0,
        max_ms INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (hour, shift, recipe));
    """)
    db.execute("INSERT INTO stat_hourly (hour,shift,recipe,total,ok,ng,sum_ms)"
               " VALUES ('2026-01-01T09','白班','x',5,4,1,4000)")
    db.commit(); db.close()

    r = Record()
    r.setup({"db_path": p, "batch_size": 1, "flush_ms": 200})
    cols = {x[1] for x in sqlite3.connect(p).execute("PRAGMA table_info(stat_hourly)")}
    assert "sum_metrics" in cols, "没补 sum_metrics 列"
    assert "n_metrics" in cols, "没补 n_metrics 列"
    # 历史聚合数据不能丢
    n = sqlite3.connect(p).execute("SELECT COUNT(*) FROM stat_hourly").fetchone()[0]
    assert n == 1, "迁移把历史聚合弄丢了"


def test_empty_db_does_not_crash_queries(tmp_path):
    """空库上四个查询都要能安全返回空，不能抛。"""
    r = _rec(tmp_path)
    assert r.metric_latest(8) == {}
    assert r.metric_trend(24)["series"] == []
    assert r.history()["total"] == 0
    assert r.available_dates() == []
