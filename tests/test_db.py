"""数据库抽象与兜底队列：MySQL 挂了数据也不能丢。

## 这组测试守的是什么

第 1 组：**方言转换不能错**。
   `?` → `%s` 的替换如果误伤了字符串字面量里的问号，
   会是那种"上线才发现、查半天"的 bug。

第 2 组：**主库挂了，数据一条都不能丢**。
   这是现场底线：客户的 MySQL 会因各种原因挂，
   但检测数据不能因此消失。
"""

import json
import time

import pytest

from codeqc.capabilities.db import (
    DbError, MysqlBackend, SqliteBackend, create_backend)
from codeqc.capabilities.dbqueue import WriteQueue


# ══ 一、方言转换 ══════════════════════════════════════
def _mysql_shell():
    """不连数据库，只为拿到方言方法。"""
    return MysqlBackend.__new__(MysqlBackend)


def test_sqlite_placeholders_unchanged():
    b = create_backend("sqlite", path=":memory:")
    assert b.ph() == "?"
    assert b.adapt_sql("SELECT ? , ?") == "SELECT ? , ?"
    b.close()


def test_mysql_placeholder_converted():
    m = _mysql_shell()
    assert m.ph() == "%s"
    assert m.adapt_sql("INSERT INTO t (a,b) VALUES (?,?)") == \
        "INSERT INTO t (a,b) VALUES (%s,%s)"


def test_question_mark_in_string_literal_preserved():
    """★ 字符串字面量里的问号不能被替换。

    实测过的坑：`WHERE note LIKE '%?%'` 被盲目 replace
    变成 `'%%s%'` —— 查询语义完全变了，而且不报错。
    """
    m = _mysql_shell()
    out = m.adapt_sql("SELECT * FROM t WHERE note LIKE '%?%' AND a=?")
    assert "'%?%'" in out, "字面量里的问号被误替换"
    assert out.endswith("=%s"), "真正的占位符没被替换"


def test_escaped_quotes_handled():
    """含 '' 转义的单引号不能让状态机错乱。"""
    m = _mysql_shell()
    out = m.adapt_sql("SELECT 'it''s ?' , ?")
    assert "'it''s ?'" in out
    assert out.endswith("%s")


def test_double_quoted_identifier_handled():
    """MySQL 里双引号可能是标识符，里面的问号也不该换。"""
    m = _mysql_shell()
    out = m.adapt_sql('SELECT "col?" , ?')
    assert '"col?"' in out


def test_upsert_keyword_differs():
    assert "OR REPLACE" in SqliteBackend.__new__(SqliteBackend).upsert_keyword()
    assert _mysql_shell().upsert_keyword() == "REPLACE INTO"


def test_autoinc_differs():
    s = create_backend("sqlite", path=":memory:")
    assert "AUTOINCREMENT" in s.autoinc_pk()
    assert "AUTO_INCREMENT" in _mysql_shell().autoinc_pk()
    s.close()


def test_unknown_backend_rejected():
    with pytest.raises(DbError) as e:
        create_backend("oracle")
    assert "不支持" in str(e.value)


# ══ 二、SQLite 后端基本可用 ════════════════════════════
def test_sqlite_crud():
    b = create_backend("sqlite", path=":memory:")
    b.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    b.execute("INSERT INTO t (v) VALUES (?)", ("a",))
    b.execute("INSERT INTO t (v) VALUES (?)", ("b",))
    b.commit()
    assert b.fetchone("SELECT COUNT(*) FROM t")[0] == 2
    assert b.fetchall("SELECT v FROM t ORDER BY id") == [("a",), ("b",)]
    b.close()


def test_sqlite_wal_enabled(tmp_path):
    """WAL 模式必须开 —— 600 件/分下读写不能互斥。"""
    b = create_backend("sqlite", path=str(tmp_path / "t.db"))
    mode = b.fetchone("PRAGMA journal_mode")[0]
    assert str(mode).lower() == "wal"
    b.close()


# ══ 三、写入队列：批量、兜底、回灌 ════════════════════
def _mk_queue(tmp_path, main=None):
    if main is None:
        main = create_backend("sqlite", path=str(tmp_path / "main.db"))
        main.execute("CREATE TABLE jl (seq INTEGER, ok INTEGER, note TEXT)")
        main.commit()
    q = WriteQueue(
        main,
        insert_sql="INSERT INTO jl (seq, ok, note) VALUES (?,?,?)",
        fallback_path=str(tmp_path / "fb.db"),
        batch=10, flush_ms=100,
    )
    return q, main


def test_bulk_write_works(tmp_path):
    q, main = _mk_queue(tmp_path)
    for i in range(25):
        q.put((i, 1, f"n{i}"))
    q.flush()
    assert main.fetchone("SELECT COUNT(*) FROM jl")[0] == 25
    q.stop()


def test_put_is_fast(tmp_path):
    """★ 投递必须微秒级 —— 它跑在产线快车道上。"""
    q, _ = _mk_queue(tmp_path)
    t0 = time.perf_counter()
    for i in range(500):
        q.put((i, 1, "x"))
    dt = (time.perf_counter() - t0) / 500 * 1000
    assert dt < 0.2, f"单条投递 {dt:.3f}ms，偏慢"
    q.stop()


def test_fallback_when_main_db_broken(tmp_path):
    """★ 主库写不进去时，数据必须落到本地兜底，一条不丢。

    这是现场底线：MySQL 因任何原因挂，检测数据不能消失。
    """
    q, _ = _mk_queue(tmp_path)

    class Broken:
        """模拟掉线的 MySQL。"""
        def executemany(self, sql, seq):
            raise DbError("MySQL: server has gone away")

        def commit(self):
            raise DbError("MySQL: gone")

    q.main = Broken()
    for i in range(20):
        q.put((i, 1, f"n{i}"))
    q.flush()

    assert q.stats.fell_back >= 20, "没转兜底"
    n = q.fallback.fetchone("SELECT COUNT(*) FROM write_fallback")[0]
    assert n == 20, f"兜底只存了 {n}/20 条 —— 数据丢了"
    q.stop()


def test_replay_after_main_recovers(tmp_path):
    """★ 主库恢复后，兜底数据要自动补写回去。"""
    main = create_backend("sqlite", path=str(tmp_path / "main.db"))
    main.execute("CREATE TABLE jl (seq INTEGER, ok INTEGER, note TEXT)")
    main.commit()
    q = WriteQueue(main,
                   insert_sql="INSERT INTO jl (seq, ok, note) VALUES (?,?,?)",
                   fallback_path=str(tmp_path / "fb.db"),
                   batch=10, flush_ms=100)

    real = q.main

    class Broken:
        def executemany(self, sql, seq):
            raise DbError("down")

        def commit(self):
            raise DbError("down")

    q.main = Broken()
    for i in range(15):
        q.put((i, 1, "x"))
    q.flush()
    assert q.fallback.fetchone(
        "SELECT COUNT(*) FROM write_fallback")[0] == 15

    # 主库恢复
    q.main = real
    q._replay(limit=100)
    assert real.fetchone("SELECT COUNT(*) FROM jl")[0] == 15, "没回灌完整"
    assert q.fallback.fetchone(
        "SELECT COUNT(*) FROM write_fallback")[0] == 0, "回灌后兜底没清"
    q.stop()


def test_replay_keeps_data_on_failure(tmp_path):
    """★ 回灌失败不能删兜底记录 —— 数据比整洁重要。"""
    q, _ = _mk_queue(tmp_path)
    real = q.main

    class Broken:
        def executemany(self, sql, seq):
            raise DbError("still down")

        def commit(self):
            raise DbError("still down")

    q.main = Broken()
    q.put((1, 1, "x"))
    q.flush()
    assert q.fallback.fetchone(
        "SELECT COUNT(*) FROM write_fallback")[0] == 1

    q._replay()      # 主库还坏着
    assert q.fallback.fetchone(
        "SELECT COUNT(*) FROM write_fallback")[0] == 1, "回灌失败却删了数据"
    q.main = real
    q.stop()


def test_pending_counts_memory_and_fallback(tmp_path):
    """欠账数要能同时反映内存和兜底。"""
    q, _ = _mk_queue(tmp_path)
    q.put((1, 1, "x"))

    class Broken:
        def executemany(self, sql, seq):
            raise DbError("down")

        def commit(self):
            raise DbError("down")

    q.main = Broken()
    q.flush()
    assert q.pending() >= 1
    q.stop()


def test_stop_flushes_remaining(tmp_path):
    """★ 停止时要把缓冲冲干净，不能留尾巴。"""
    q, main = _mk_queue(tmp_path)
    q.start()
    for i in range(7):
        q.put((i, 1, "x"))
    q.stop()
    assert main.fetchone("SELECT COUNT(*) FROM jl")[0] == 7


def test_no_fallback_configured_still_works(tmp_path):
    """不配兜底库时不能崩（只是没有兜底能力）。"""
    main = create_backend("sqlite", path=str(tmp_path / "m.db"))
    main.execute("CREATE TABLE jl (seq INTEGER)")
    main.commit()
    q = WriteQueue(main, "INSERT INTO jl (seq) VALUES (?)",
                   fallback_path="", batch=5, flush_ms=100)
    q.put((1,))
    q.flush()
    assert main.fetchone("SELECT COUNT(*) FROM jl")[0] == 1
    q.stop()


def test_memory_overflow_spills_to_fallback(tmp_path):
    """内存队列满了要立刻落兜底，不能丢。"""
    main = create_backend("sqlite", path=str(tmp_path / "m.db"))
    main.execute("CREATE TABLE jl (seq INTEGER)")
    main.commit()
    q = WriteQueue(main, "INSERT INTO jl (seq) VALUES (?)",
                   fallback_path=str(tmp_path / "fb.db"),
                   batch=1000, flush_ms=10000, max_memory=10)
    ok = 0
    for i in range(30):
        if q.put((i,)):
            ok += 1
    assert ok <= 10, "内存上限没生效"
    n = q.fallback.fetchone("SELECT COUNT(*) FROM write_fallback")[0]
    assert n >= 20, f"超出的 {30-ok} 条应该进兜底，实际 {n}"
    q.stop()


def test_state_reports_health(tmp_path):
    """state 要能反映"有多少没写进去"。"""
    q, _ = _mk_queue(tmp_path)
    q.put((1, 1, "x"))
    st = q.state()
    for k in ("queued", "written", "fell_back", "replays", "failed"):
        assert k in st
    q.stop()


def test_healthy_main_never_uses_fallback(tmp_path):
    """★ 主库正常时，绝不能走到兜底。

    第一版 put() 在内存满时直接落兜底并返回 False ——
    问题不只是"数据进兜底"，而是**热路径上多了一次同步磁盘写**。
    主库好好的，却因为一时缓冲满就去写本地盘，这是设计错误。

    正确行为：满了先催后台去写，能腾出空间就正常收下。
    """
    main = create_backend("sqlite", path=str(tmp_path / "m.db"))
    main.execute("CREATE TABLE jl (seq INTEGER)")
    main.commit()
    q = WriteQueue(main, "INSERT INTO jl (seq) VALUES (?)",
                   fallback_path=str(tmp_path / "fb.db"),
                   batch=5, flush_ms=50, max_memory=20)
    q.start()
    for i in range(200):
        q.put((i,))
        if i % 20 == 0:
            time.sleep(0.02)
    q.stop()

    assert q.stats.fell_back == 0, (
        f"主库正常却用了 {q.stats.fell_back} 次兜底")
    assert main.fetchone("SELECT COUNT(*) FROM jl")[0] == 200
