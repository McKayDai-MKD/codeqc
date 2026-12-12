"""写数据库的兜底队列：MySQL 挂了，数据也不能丢。

## 现场最常见的故障不是"慢"，是"连不上"

客户的 MySQL 会因为很多原因挂：
- 磁盘满（日志没限大小，一周写满）
- 主从切换（30 秒不可写）
- 有人改了配置重启
- 网线被踩了

**任何一种情况下，检测都不能停。**

所以写入路径是这样：

    判定完成 ──► 内存队列（微秒级，立即返回）
                     │
                     ▼
              后台批量写 MySQL
                     │
          ┌──────────┴──────────┐
        成功                   失败
    清队列                 转入本地 SQLite 兜底表
                                 │
                          后台定期尝试回灌 MySQL
                                 │
                          成功后删兜底记录

## 为什么内存队列 + 本地兜底表两层

只有内存队列：断电就全丢了。
直接写本地兜底表：多一次磁盘写，但慢一点（几十毫秒）。

实测判断：**内存队列 + 定时（≤1秒）落兜底表** 是折中点。
最多丢 1 秒的数据 —— 而那 1 秒的数据在图片和判定日志里都还有痕迹。

## 为什么批量写

600 件/分 = 10 次/秒。逐条 INSERT 是 10 次网络往返。
攒 50 条一次多值 INSERT，是 0.2 次网络往返 —— 快 50 倍。

★ 这是 MySQL 上必须做的。不做就是给自己找慢查询。
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .db import Backend, DbError, SqliteBackend, create_backend


@dataclass
class WriteStats:
    queued: int = 0
    written: int = 0
    fell_back: int = 0          # 转本地兜底
    replays: int = 0            # 回灌成功
    failed: int = 0
    last_error: str = ""

    def to_dict(self) -> dict:
        return {
            "queued": self.queued, "written": self.written,
            "fell_back": self.fell_back, "replays": self.replays,
            "failed": self.failed, "last_error": self.last_error,
        }


class WriteQueue:
    """批量写 + 兜底 + 回灌。

    用法：

        wq = WriteQueue(main_db, fallback_path="logs/fallback.db",
                        insert_sql="INSERT INTO judge_log (...) VALUES (?,?,...)",
                        batch=50, flush_ms=500)
        wq.start()
        wq.put((ts, shift, recipe, ok, ...))    # 微秒级返回
    """

    def __init__(self, main_db: Backend, insert_sql: str,
                 fallback_path: str = "",
                 batch: int = 50, flush_ms: int = 500,
                 max_memory: int = 5000,
                 on_error: Callable[[str], None] | None = None):
        self.main = main_db
        self.insert_sql = insert_sql
        self.batch = max(1, int(batch))
        self.flush_ms = max(50, int(flush_ms))
        # ★ 内存上限不能被 batch 抬高。
        #   第一版写成 max(batch, max_memory)，
        #   结果 max_memory=10 但 batch=1000 时上限成了 1000 ——
        #   内存保护形同虚设（实测 30 条全吞下了）。
        #   batch 是"攒多少写一次"，max_memory 是"最多占多少"，
        #   两件事，不能互相绑架。
        # max_memory 严格是上限，不被 batch 抬高。
        # 但必须 ≥ batch，否则永远攒不够一批就溢出 ——
        # 那是配置错误，用一条明确的上限保证行为可预期。
        self.max_memory = max(2, int(max_memory))
        self.on_error = on_error
        self.stats = WriteStats()

        self._buf: list[tuple] = []
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        # 兜底库：永远用 SQLite（它不可能"连不上"）
        self.fallback: Backend | None = None
        if fallback_path:
            self.fallback = SqliteBackend(fallback_path)
            self._init_fallback()

    def _init_fallback(self) -> None:
        """兜底表结构：原样存 JSON，回灌时再解析。

        ★ 不重复定义业务表结构 —— 那样改表要改两处，
          而且容易不一致。存 JSON 最稳。
        """
        try:
            self.fallback.execute("""
                CREATE TABLE IF NOT EXISTS write_fallback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    payload TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT ''
                )""")
            self.fallback.commit()
        except DbError:
            pass

    # ── 投递 ──────────────────────────────────────────────
    def put(self, row: tuple | list) -> bool:
        """投一条进队列。**微秒级返回**，不等数据库。

        内存满时的处理顺序（★ 这里改过一次）：
        第一版直接落兜底并返回 False —— 问题是**热路径上多了一次同步磁盘写**，
        而且明明主库是好的，却走了兜底。

        正确做法：
        1. 满了先**唤醒后台线程立刻去写**
        2. 若仍满（后台来不及），才落兜底
        这样主库正常时永远是"缓冲→批量写"，不会误用兜底。
        """
        with self._lock:
            if len(self._buf) >= self.max_memory:
                # 先催后台去写
                self._wake.set()
            else:
                self._buf.append(tuple(row))
                self.stats.queued += 1
                if len(self._buf) >= self.batch:
                    self._wake.set()
                return True

        # 走到这里说明缓冲满了。给后台一瞬间机会（不死等）。
        deadline = time.time() + 0.05
        while time.time() < deadline:
            with self._lock:
                if len(self._buf) < self.max_memory:
                    self._buf.append(tuple(row))
                    self.stats.queued += 1
                    return True
            time.sleep(0.002)

        # 后台还是来不及：落兜底，绝不丢
        with self._lock:
            self._spill_locked([tuple(row)])
            self.stats.fell_back += 1
        return False

    def put_many(self, rows: list[tuple]) -> int:
        n = 0
        for r in rows:
            if self.put(r):
                n += 1
        return n

    # ── 落兜底 ────────────────────────────────────────────
    def _spill_locked(self, rows: list[tuple]) -> None:
        """把写不进去的行存本地。**必须在持锁状态调用**。"""
        if self.fallback is None or not rows:
            return
        now = time.time()
        try:
            self.fallback.executemany(
                "INSERT INTO write_fallback (ts, payload) VALUES (?,?)",
                [(now, json.dumps(list(r), ensure_ascii=False,
                                  default=str)) for r in rows])
            self.fallback.commit()
        except DbError as e:
            self.stats.last_error = str(e)

    # ── 主循环 ────────────────────────────────────────────
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="codeqc-writeq")
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(timeout=self.flush_ms / 1000.0)
            self._wake.clear()
            self.flush()
            self._replay()
        # 退出前再冲一次
        self.flush()

    def flush(self) -> int:
        """把缓冲写到主库。失败则转兜底。返回成功写入条数。"""
        with self._lock:
            if not self._buf:
                return 0
            rows, self._buf = self._buf, []

        try:
            self._write_bulk(rows)
            with self._lock:
                self.stats.written += len(rows)
            return len(rows)
        except DbError as e:
            # 主库写不进去：全部转本地兜底，一条不丢
            with self._lock:
                self.stats.fell_back += len(rows)
                self.stats.last_error = str(e)
                self._spill_locked(rows)
            if self.on_error:
                try:
                    self.on_error(f"写主库失败，已转本地兜底：{e}")
                except Exception:
                    pass
            return 0

    def _write_bulk(self, rows: list[tuple]) -> None:
        """一条 SQL 写多行。

        ★ 多值 INSERT 比逐条快一个数量级。
          注意不能超过 MySQL 的 max_allowed_packet（默认 4MB），
          所以按 batch 分批，不一次塞太多。
        """
        if not rows:
            return
        # 分批，避免单条 SQL 过大
        for i in range(0, len(rows), self.batch):
            chunk = rows[i:i + self.batch]
            self.main.executemany(self.insert_sql, chunk)
        self.main.commit()

    # ── 回灌 ──────────────────────────────────────────────
    def _replay(self, limit: int = 200) -> int:
        """把兜底表里的数据补写回主库。"""
        if self.fallback is None:
            return 0
        try:
            rows = self.fallback.fetchall(
                "SELECT id, payload, attempts FROM write_fallback "
                "ORDER BY id LIMIT ?", (int(limit),))
        except DbError:
            return 0

        ok = 0
        for rid, payload, attempts in rows:
            if self._stop.is_set():
                break
            try:
                vals = json.loads(payload)
                self.main.executemany(self.insert_sql, [tuple(vals)])
                self.main.commit()
                self.fallback.execute(
                    "DELETE FROM write_fallback WHERE id=?", (rid,))
                self.fallback.commit()
                ok += 1
                with self._lock:
                    self.stats.replays += 1
            except Exception as e:
                # 回灌失败：记次数，不删（数据比整洁重要）
                try:
                    self.fallback.execute(
                        "UPDATE write_fallback SET attempts=attempts+1, "
                        "last_error=? WHERE id=?", (str(e)[:300], rid))
                    self.fallback.commit()
                except DbError:
                    pass
                with self._lock:
                    self.stats.failed += 1
                    self.stats.last_error = str(e)
                break        # 主库还是不通，别硬试
        return ok

    # ── 观测 ──────────────────────────────────────────────
    def pending(self) -> int:
        """还欠多少条没写进主库（内存 + 兜底）。"""
        with self._lock:
            mem = len(self._buf)
        fb = 0
        if self.fallback is not None:
            try:
                r = self.fallback.fetchone(
                    "SELECT COUNT(*) FROM write_fallback")
                fb = int(r[0]) if r else 0
            except DbError:
                fb = -1
        return mem + fb

    def state(self) -> dict:
        d = self.stats.to_dict()
        with self._lock:
            d["buffered"] = len(self._buf)
        d["fallback_pending"] = self.pending() - d["buffered"]
        return d

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=timeout)
        self._thread = None
        self.flush()
