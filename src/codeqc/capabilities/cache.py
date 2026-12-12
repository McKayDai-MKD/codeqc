"""共享状态缓存：跨进程看同一份实时数据。

## Redis 在这套系统里的定位（想清楚再用）

★ **它不是数据库，不是队列，是缓存。**

这个定位决定了三条约束：
1. **丢了不心疼** —— 里面所有东西都能从 MySQL/本地重建
2. **不能当唯一数据源** —— 断电丢数据是可以接受的
3. **连不上必须降级** —— Redis 挂了，系统照常跑

## 它解决的具体问题

| 问题 | 不用 Redis | 用 Redis |
|---|---|---|
| 界面 500ms 轮询产量 | 每次都查 MySQL（10 次/秒 × N 个页面） | 读缓存，微秒级 |
| 主程序 + 守护进程看同一份状态 | 各存一份，对不上 | 同一份 |
| 多 Worker 汇总产量 | 要额外通信 | 直接 INCR |

## ★ 为什么不用 Redis 当消息队列

Redis 的 List/Stream 能当队列，但它**默认不保证不丢**（AOF everysec 会丢 1 秒）。
用"不保证不丢"的东西送"不能丢的数据"，是自找麻烦。

我们的写入路径用**本地队列 + MySQL + SQLite 兜底**（见 dbqueue.py），
这条路断电都不丢。Redis 只做"看一眼"的缓存。

## 降级策略

Redis 连不上时，所有读操作返回 None，调用方自己去查数据库。
**绝不能让 Redis 故障变成系统故障。**
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any


class RedisCache:
    """带降级的 Redis 缓存。

    所有方法在 Redis 不可用时都**不抛异常**，返回 None/False。
    调用方必须能处理"拿不到值"的情况。
    """

    def __init__(self, host: str = "127.0.0.1", port: int = 6379,
                 db: int = 0, password: str = "",
                 prefix: str = "codeqc:", socket_timeout: float = 0.5):
        self._prefix = prefix
        self._socket_timeout = socket_timeout
        self._cfg = dict(host=host, port=int(port), db=int(db),
                         password=password or None,
                         socket_timeout=socket_timeout,
                         socket_connect_timeout=socket_timeout,
                         decode_responses=True,
                         health_check_interval=30)
        self._r = None
        self._lock = threading.Lock()
        self._last_error = ""
        self._error_count = 0
        self._ok_count = 0
        self._connect()

    def _connect(self) -> bool:
        try:
            import redis
        except ImportError:
            self._last_error = "未安装 redis 客户端（pip install redis）"
            return False
        try:
            self._r = redis.Redis(**self._cfg)
            self._r.ping()
            return True
        except Exception as e:
            self._r = None
            self._last_error = f"{type(e).__name__}: {e}"
            return False

    def _key(self, k: str) -> str:
        return f"{self._prefix}{k}"

    # ── 基本操作：全部降级安全 ────────────────────────────
    def get(self, key: str) -> Any:
        if self._r is None:
            return None
        try:
            raw = self._r.get(self._key(key))
            self._ok_count += 1
            if raw is None:
                return None
            try:
                return json.loads(raw)
            except (ValueError, TypeError):
                return raw
        except Exception as e:
            self._fail(e)
            return None

    def set(self, key: str, value: Any, ttl: int = 60) -> bool:
        if self._r is None:
            return False
        try:
            body = json.dumps(value, ensure_ascii=False, default=str)
            self._r.setex(self._key(key), max(1, int(ttl)), body)
            self._ok_count += 1
            return True
        except Exception as e:
            self._fail(e)
            return False

    def incr(self, key: str, by: int = 1, ttl: int = 0) -> int | None:
        """原子自增。多进程汇总产量用这个。"""
        if self._r is None:
            return None
        try:
            k = self._key(key)
            with self._r.pipeline() as pipe:
                pipe.incrby(k, int(by))
                if ttl:
                    pipe.expire(k, int(ttl))
                res = pipe.execute()
            self._ok_count += 1
            return int(res[0])
        except Exception as e:
            self._fail(e)
            return None

    def delete(self, key: str) -> bool:
        if self._r is None:
            return False
        try:
            self._r.delete(self._key(key))
            return True
        except Exception as e:
            self._fail(e)
            return False

    def hset(self, name: str, mapping: dict, ttl: int = 300) -> bool:
        """存一份哈希（比如"当前在跑的配方 + 产量"）。"""
        if self._r is None:
            return False
        try:
            k = self._key(name)
            flat = {str(kk): json.dumps(vv, ensure_ascii=False, default=str)
                    for kk, vv in mapping.items()}
            with self._r.pipeline() as pipe:
                pipe.hset(k, mapping=flat)
                if ttl:
                    pipe.expire(k, int(ttl))
                pipe.execute()
            return True
        except Exception as e:
            self._fail(e)
            return False

    def hgetall(self, name: str) -> dict:
        if self._r is None:
            return {}
        try:
            d = self._r.hgetall(self._key(name)) or {}
            out = {}
            for kk, vv in d.items():
                try:
                    out[kk] = json.loads(vv)
                except (ValueError, TypeError):
                    out[kk] = vv
            return out
        except Exception as e:
            self._fail(e)
            return {}

    def _fail(self, e: Exception) -> None:
        """失败不抛，只记录。★ 调用方不需要 try。"""
        self._error_count += 1
        self._last_error = f"{type(e).__name__}: {e}"

    # ── 观测 ──────────────────────────────────────────────
    @property
    def available(self) -> bool:
        return self._r is not None

    def state(self) -> dict:
        return {
            "available": self.available,
            "ok": self._ok_count,
            "errors": self._error_count,
            "last_error": self._last_error,
        }

    def close(self) -> None:
        try:
            if self._r is not None:
                self._r.close()
        except Exception:
            pass
        self._r = None


class NullCache:
    """不装 Redis 时的替身。

    ★ 存在的意义：让业务代码不需要判断"有没有 Redis"。
      所有方法都是空实现，行为退化成"永远拿不到缓存"，
      调用方自然走数据库 —— 功能不少，只是慢一点。
    """

    available = False

    def get(self, key): return None
    def set(self, key, value, ttl=60): return False
    def incr(self, key, by=1, ttl=0): return None
    def delete(self, key): return False
    def hset(self, name, mapping, ttl=300): return False
    def hgetall(self, name): return {}
    def state(self): return {"available": False, "ok": 0, "errors": 0,
                             "last_error": "未启用"}
    def close(self): pass


def create_cache(kind: str = "auto", **kw):
    """工厂。auto：能连上就用，连不上退化成 NullCache。"""
    if (kind or "auto").lower() in ("none", "off", "null"):
        return NullCache()
    if (kind or "auto").lower() == "auto":
        c = RedisCache(**kw)
        return c if c.available else NullCache()
    return RedisCache(**kw)
