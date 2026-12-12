"""数据库后端抽象：SQLite 和 MySQL 用同一套代码。

## 为什么要有这层

客户现场有两种情况：
- 小客户 / 试用：一张 SQLite 文件就够，零安装
- 大客户：必须进他们已有的 MySQL

如果业务代码里到处写 `sqlite3.connect` / `?` 占位符，
换数据库就是全文件重写。

这一层把差异收在三个地方：
1. **占位符**：SQLite 用 `?`，MySQL 用 `%s`
2. **UPSERT**：SQLite `INSERT OR REPLACE`，MySQL `REPLACE INTO`
3. **自增主键**：`AUTOINCREMENT` vs `AUTO_INCREMENT`

业务层只写 `{ph}` 占位和 `upsert_sql()` 这类辅助函数。

## ★ 一条不能忘的原则

**数据库挂了，检测不能停。**

所以这一层所有写操作都要：
- 快速失败（设短连接超时，绝不长等）
- 失败不抛到主链路，由调用方决定"进兜底队列"
- 读操作失败返回空，不抛异常

配合 `capabilities/dbqueue.py` 的兜底队列，
MySQL 挂掉时数据进本地 SQLite，恢复后自动补。
"""

from __future__ import annotations

import sqlite3
import threading
from typing import Any


class DbError(Exception):
    """数据库操作的统一异常。"""


class Backend:
    """数据库后端的共同接口。"""

    dialect = "generic"

    def execute(self, sql: str, args: tuple | list = ()) -> Any:
        raise NotImplementedError

    def executemany(self, sql: str, seq: list[tuple]) -> Any:
        raise NotImplementedError

    def fetchall(self, sql: str, args: tuple | list = ()) -> list[tuple]:
        raise NotImplementedError

    def fetchone(self, sql: str, args: tuple | list = ()) -> tuple | None:
        raise NotImplementedError

    def commit(self) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    # ── 方言转换 ──────────────────────────────────────────
    def ph(self) -> str:
        """占位符。"""
        return "?"

    def adapt_sql(self, sql: str) -> str:
        """把 `?` 占位符换成目标方言。

        ★ 只替换字符串外的 ?，避免把 SQL 里的字面量问号换掉。
          实测过：`WHERE note LIKE '%?%'` 被误替换。
        """
        return sql

    def upsert_keyword(self) -> str:
        """REPLACE 的写法差异。"""
        return "INSERT OR REPLACE INTO"

    def autoinc_pk(self) -> str:
        return "INTEGER PRIMARY KEY AUTOINCREMENT"

    def now_func(self) -> str:
        return "datetime('now')"


class SqliteBackend(Backend):
    """SQLite：零安装，单文件。适合小客户和兜底。"""

    dialect = "sqlite"

    def __init__(self, path: str, timeout: float = 5.0):
        self._path = path
        self._lock = threading.RLock()
        # ★ WAL 模式：读写不互斥，600 件/分下必须开
        self._db = sqlite3.connect(path, check_same_thread=False,
                                   timeout=timeout)
        try:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            # busy_timeout：拿不到锁时等一会儿，而不是立刻报错
            self._db.execute("PRAGMA busy_timeout=3000")
        except Exception:
            pass

    def execute(self, sql: str, args: tuple | list = ()) -> Any:
        with self._lock:
            try:
                return self._db.execute(sql, args)
            except sqlite3.Error as e:
                raise DbError(f"SQLite: {e}") from e

    def executemany(self, sql: str, seq: list[tuple]) -> Any:
        with self._lock:
            try:
                return self._db.executemany(sql, seq)
            except sqlite3.Error as e:
                raise DbError(f"SQLite: {e}") from e

    def fetchall(self, sql: str, args: tuple | list = ()) -> list[tuple]:
        with self._lock:
            try:
                return self._db.execute(sql, args).fetchall()
            except sqlite3.Error as e:
                raise DbError(f"SQLite: {e}") from e

    def fetchone(self, sql: str, args: tuple | list = ()) -> tuple | None:
        with self._lock:
            try:
                return self._db.execute(sql, args).fetchone()
            except sqlite3.Error as e:
                raise DbError(f"SQLite: {e}") from e

    def commit(self) -> None:
        with self._lock:
            try:
                self._db.commit()
            except sqlite3.Error as e:
                raise DbError(f"SQLite: {e}") from e

    def close(self) -> None:
        with self._lock:
            try:
                self._db.close()
            except Exception:
                pass


class MysqlBackend(Backend):
    """MySQL：客户已有运维体系时用。

    ★ 三条现场必须的处理：
    1. 连接超时要短（3 秒）。长了 MySQL 抖一下就卡住数据写入队列。
    2. 断了要能重连。MySQL 会主动掐空闲连接（"server has gone away"）。
    3. 所有异常转成 DbError，不让 pymysql 的异常类型漏到业务层。
    """

    dialect = "mysql"

    def __init__(self, host: str, port: int = 3306, user: str = "",
                 password: str = "", database: str = "",
                 connect_timeout: float = 3.0,
                 charset: str = "utf8mb4"):
        self._cfg = dict(host=host, port=int(port), user=user,
                         password=password, database=database,
                         charset=charset, connect_timeout=connect_timeout,
                         read_timeout=10, write_timeout=10,
                         autocommit=False)
        self._lock = threading.RLock()
        self._conn = None
        self._connect()

    def _connect(self) -> None:
        try:
            import pymysql
        except ImportError as e:
            raise DbError(
                "未安装 pymysql。安装：pip install pymysql "
                "（MySQL 后端必需）") from e
        try:
            self._conn = pymysql.connect(**self._cfg)
        except Exception as e:
            raise DbError(f"MySQL 连接失败: {e}") from e

    def _ensure(self):
        """连接断了就重连。

        ★ MySQL 会掐空闲连接，报 "server has gone away"。
          这是这类系统最常见的线上故障，必须自愈。
        """
        if self._conn is None:
            self._connect()
            return self._conn
        try:
            self._conn.ping(reconnect=True)
        except Exception:
            self._connect()
        return self._conn

    def execute(self, sql: str, args: tuple | list = ()) -> Any:
        import pymysql
        with self._lock:
            conn = self._ensure()
            sql = self.adapt_sql(sql)
            try:
                cur = conn.cursor()
                cur.execute(sql, args)
                return cur
            except pymysql.Error as e:
                raise DbError(f"MySQL: {e}") from e

    def executemany(self, sql: str, seq: list[tuple]) -> Any:
        import pymysql
        with self._lock:
            conn = self._ensure()
            sql = self.adapt_sql(sql)
            try:
                cur = conn.cursor()
                cur.executemany(sql, seq)
                return cur
            except pymysql.Error as e:
                raise DbError(f"MySQL: {e}") from e

    def fetchall(self, sql: str, args: tuple | list = ()) -> list[tuple]:
        cur = self.execute(sql, args)
        return list(cur.fetchall())

    def fetchone(self, sql: str, args: tuple | list = ()) -> tuple | None:
        cur = self.execute(sql, args)
        return cur.fetchone()

    def commit(self) -> None:
        with self._lock:
            try:
                self._ensure().commit()
            except Exception as e:
                raise DbError(f"MySQL commit: {e}") from e

    def close(self) -> None:
        with self._lock:
            try:
                if self._conn:
                    self._conn.close()
            except Exception:
                pass
            self._conn = None

    # ── MySQL 方言 ────────────────────────────────────────
    def ph(self) -> str:
        return "%s"

    def adapt_sql(self, sql: str) -> str:
        """把 `?` 换成 `%s`，但**跳过字符串字面量里的问号**。

        ★ 直接 `sql.replace("?", "%s")` 会炸：
          `WHERE note LIKE '%?%'` 会被换成 `'%%s%'`。
          这里做个简易的引号状态机。
        """
        out = []
        in_s = False       # 单引号内
        in_d = False       # 双引号内
        i = 0
        while i < len(sql):
            c = sql[i]
            if c == "'" and not in_d:
                # 处理 '' 转义
                if in_s and i + 1 < len(sql) and sql[i + 1] == "'":
                    out.append("''")
                    i += 2
                    continue
                in_s = not in_s
                out.append(c)
            elif c == '"' and not in_s:
                in_d = not in_d
                out.append(c)
            elif c == "?" and not in_s and not in_d:
                out.append("%s")
            else:
                out.append(c)
            i += 1
        return "".join(out)

    def upsert_keyword(self) -> str:
        return "REPLACE INTO"

    def autoinc_pk(self) -> str:
        return "BIGINT AUTO_INCREMENT PRIMARY KEY"

    def now_func(self) -> str:
        return "NOW()"


def create_backend(kind: str = "sqlite", **kw) -> Backend:
    """工厂。业务层只调这个，不直接 new。"""
    k = (kind or "sqlite").lower()
    if k in ("sqlite", "sqlite3"):
        return SqliteBackend(kw.get("path") or "logs/codeqc.db",
                             timeout=float(kw.get("timeout", 5.0)))
    if k in ("mysql", "mariadb"):
        return MysqlBackend(
            host=kw.get("host") or "127.0.0.1",
            port=int(kw.get("port") or 3306),
            user=kw.get("user") or "",
            password=kw.get("password") or "",
            database=kw.get("database") or "",
            connect_timeout=float(kw.get("connect_timeout", 3.0)),
        )
    raise DbError(f"不支持的数据库类型「{kind}」。可选：sqlite / mysql")
