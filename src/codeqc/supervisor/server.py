"""上位机服务：拉取 + 汇总库 + 看板。

## 它和工控机是什么关系

    ┌────────────┐   只读拉取     ┌──────────────┐
    │ 工控机 × N │ ─────────────► │   上位机      │
    │ agent:8770 │   GET only     │ agent:8771   │
    └────────────┘                └──────────────┘
          │                              │
          └── 产线检测照常跑 ──          └── 挂了只影响看板

## ★ 最重要的一条：上位机可以整个删掉

删掉上位机，产线一行代码不用改、一个配置不用动。
这是"多一个服务"不变成"多一个风险"的前提。

所以这个模块**不允许**：
- 被工控机依赖（工控机不知道它存在）
- 下发任何写命令（只调 READONLY_PATHS）
- 存工控机没有的东西（不存单件明细、不存图片）

## 存什么

只存**汇总数字**，粒度到小时：
    device_id, hour, total, ok, ng, ng_rate, avg_ms, online_sec

不存单件明细 —— 那在工控机上，要看去那台机器看。
不存图片 —— 66–165 GB/天，上位机存不起也不该存。

## 界面

一个静态页 + 一个 JSON 接口。零构建、零 npm。
理由：上位机装在中控室，可能是个 Windows、可能没网。
前端要能是几个纯文件，双击就能开。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .puller import Puller


DEFAULT_PORT = 8771


class Store:
    """上位机的汇总库。只存小时粒度的数字。

    ★ 用 SQLite 而不是 MySQL：
      上位机只有几个数字在写（N 台设备 × 每小时 1 行），
      量级是"每天几十行"。MySQL 在这个量级上是纯负担。
      这和工控机不一样 —— 那边是 10 次/秒。
    """

    def __init__(self, path: str | Path):
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(self._path), check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS dev_hourly (
                device_id  TEXT NOT NULL,
                hour       TEXT NOT NULL,
                total      INTEGER NOT NULL DEFAULT 0,
                ng         INTEGER NOT NULL DEFAULT 0,
                avg_ms     REAL NOT NULL DEFAULT 0,
                online_sec INTEGER NOT NULL DEFAULT 0,
                updated    REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (device_id, hour)
            );
            CREATE TABLE IF NOT EXISTS dev_status (
                device_id  TEXT PRIMARY KEY,
                host       TEXT NOT NULL DEFAULT '',
                online     INTEGER NOT NULL DEFAULT 0,
                last_ok_at REAL NOT NULL DEFAULT 0,
                version    TEXT NOT NULL DEFAULT '',
                updated    REAL NOT NULL DEFAULT 0
            );
        """)
        self._db.commit()

    def upsert_hourly(self, device_id: str, hour: str, total: int,
                      ng: int, avg_ms: float, online_sec: int) -> None:
        with self._lock:
            self._db.execute("""
                INSERT INTO dev_hourly
                    (device_id,hour,total,ng,avg_ms,online_sec,updated)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(device_id,hour) DO UPDATE SET
                    total=excluded.total, ng=excluded.ng,
                    avg_ms=excluded.avg_ms, online_sec=excluded.online_sec,
                    updated=excluded.updated
            """, (device_id, hour, int(total), int(ng), float(avg_ms),
                  int(online_sec), time.time()))
            self._db.commit()

    def upsert_status(self, d: dict) -> None:
        with self._lock:
            self._db.execute("""
                INSERT INTO dev_status
                    (device_id,host,online,last_ok_at,version,updated)
                VALUES (?,?,?,?,?,?)
                ON CONFLICT(device_id) DO UPDATE SET
                    host=excluded.host, online=excluded.online,
                    last_ok_at=excluded.last_ok_at,
                    version=excluded.version, updated=excluded.updated
            """, (d["device_id"], d["host"], 1 if d["online"] else 0,
                  float(d["last_ok_at"]), d["version"], time.time()))
            self._db.commit()

    def recent_hours(self, hours: int = 24) -> list[dict]:
        with self._lock:
            rows = self._db.execute("""
                SELECT hour,
                       SUM(total) AS t, SUM(ng) AS n,
                       SUM(avg_ms*total) AS ms_sum
                FROM dev_hourly
                GROUP BY hour ORDER BY hour DESC LIMIT ?
            """, (int(hours),)).fetchall()
        out = []
        for h, t, n, ms in reversed(rows):
            t = t or 0
            out.append({
                "hour": h, "total": t, "ng": n or 0,
                "ng_rate": round((n or 0) / t, 4) if t else 0.0,
                "avg_ms": round((ms or 0) / t, 1) if t else 0.0,
            })
        return out

    def per_device(self, hours: int = 24) -> list[dict]:
        with self._lock:
            rows = self._db.execute("""
                SELECT device_id, SUM(total), SUM(ng), SUM(online_sec)
                FROM dev_hourly
                WHERE hour >= ?
                GROUP BY device_id ORDER BY device_id
            """, (_hour_key(time.time() - hours * 3600),)).fetchall()
        out = []
        for dev, t, n, onsec in rows:
            t = t or 0
            out.append({
                "device_id": dev, "total": t, "ng": n or 0,
                "ng_rate": round((n or 0) / t, 4) if t else 0.0,
                "online_hours": round((onsec or 0) / 3600, 1),
            })
        return out

    def statuses(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT device_id,host,online,last_ok_at,version "
                "FROM dev_status ORDER BY device_id").fetchall()
        return [{"device_id": r[0], "host": r[1], "online": bool(r[2]),
                 "last_ok_at": r[3], "version": r[4]} for r in rows]

    def close(self) -> None:
        with self._lock:
            try:
                self._db.close()
            except Exception:
                pass


def _hour_key(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H", time.localtime(ts))


class Supervisor:
    """上位机的核心：拉取 + 落库。"""

    def __init__(self, db_path: str | Path, interval_sec: float = 10.0,
                 token: str = ""):
        self.store = Store(db_path)
        self.puller = Puller(interval_sec=interval_sec, token=token,
                             on_update=self._on_update)
        self.started_at = time.time()

    def _on_update(self, snap: dict) -> None:
        """每轮拉取后落库。

        ★ 注意用 **本机时钟的小时**，不是工控机报上来的。
          工控机时钟可能不准（工控机常年不联网校时），
          用它的小时会算出跨机器的时间空洞。
        """
        hk = _hour_key(time.time())
        for d in snap.get("devices", []):
            self.store.upsert_status(d)
            stats = d.get("stats") or {}
            if not d.get("online"):
                continue
            total = int(stats.get("detect_count_last_1h") or 0)
            rate = stats.get("ng_rate_last_1h")
            ng = round(float(rate) * total) if (rate is not None and total) else 0
            avg = float(stats.get("avg_ms_last_1h") or 0)
            # 在线时长按拉取间隔累加（近似）
            self.store.upsert_hourly(d["device_id"], hk, total, ng, avg,
                                     int(self.puller.interval_sec))

    def add_device(self, device_id: str, host: str, port: int = 8770):
        return self.puller.add_device(device_id, host, port)

    def start(self) -> None:
        self.puller.start()

    def stop(self) -> None:
        self.puller.stop()
        self.store.close()

    def dashboard(self) -> dict:
        """看板数据。一次给全，前端不用多次请求。

        ★ 口径统一很重要：
          第一版 KPI 取 agent 推的实时 stats，表格取中心库累计 ——
          结果 KPI 显示"最近1小时 0 件"、表格显示 30,250 件，
          看的人会以为两个数有一个是错的。

          现在统一用**中心库**（小时表）的最近一小时，
          和表格同源，数字一定对得上。
          agent 的实时 stats 只在设备详情里展示。
        """
        snap = self.puller.snapshot()
        trend = self.store.recent_hours(24)
        last = trend[-1] if trend else {}
        return {
            "ts": snap["ts"],
            "uptime_sec": round(time.time() - self.started_at),
            "summary": {
                "device_total": snap["device_total"],
                "device_online": snap["device_online"],
                "device_offline": snap["device_offline"],
                # 统一用中心库口径，与下面的 trend / per_device 同源
                "detect_last_1h": int(last.get("total") or 0),
                "ng_last_1h": int(last.get("ng") or 0),
                "ng_rate_last_1h": float(last.get("ng_rate") or 0.0),
                "hour": last.get("hour") or "",
            },
            "devices": snap["devices"],
            "trend": trend,
            "per_device": self.store.per_device(24),
        }


# ── HTTP 服务 ───────────────────────────────────────────
def make_handler(sup: Supervisor):
    web_dir = Path(__file__).parent / "web"

    class H(BaseHTTPRequestHandler):
        server_version = "codeqc-supervisor/0.1"

        def log_message(self, *a):
            pass

        def _json(self, code: int, obj) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _file(self, p: Path) -> None:
            if not p.exists() or not p.is_file():
                return self._json(404, {"error": "not found"})
            ctype = {
                ".html": "text/html; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".js": "application/javascript; charset=utf-8",
                ".png": "image/png", ".jpg": "image/jpeg",
                ".svg": "image/svg+xml",
            }.get(p.suffix, "application/octet-stream")
            body = p.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            p = self.path.split("?")[0]
            if p == "/healthz":
                return self._json(200, {"ok": True})
            if p == "/api/dashboard":
                return self._json(200, sup.dashboard())
            if p == "/api/devices":
                return self._json(200, {"devices": sup.puller.snapshot()["devices"]})
            if p in ("/", "/index.html"):
                return self._file(web_dir / "index.html")
            # 静态文件（只允许 web 目录下的）
            safe = p.lstrip("/").replace("..", "")
            return self._file(web_dir / safe)

        def do_POST(self):
            # ★ 上位机不收任何写请求。
            #   这是"边界①：不下发命令"的对称面 ——
            #   它既不接受命令，也不发命令。
            self._json(405, {"error": "上位机不接受写请求",
                             "hint": "改设备请去那台工控机的 agent"})

    return H


def serve(host: str = "0.0.0.0", port: int = DEFAULT_PORT,
          db_path: str = "data/supervisor.db",
          devices: list[tuple] | None = None,
          interval_sec: float = 10.0,
          token: str = "",
          should_stop: threading.Event | None = None) -> None:
    sup = Supervisor(db_path, interval_sec=interval_sec, token=token)
    for d in (devices or []):
        sup.add_device(*d)
    sup.start()

    srv = ThreadingHTTPServer((host, port), make_handler(sup))
    srv.daemon_threads = True
    print(f"上位机已启动：http://{host}:{port}  "
          f"设备 {len(sup.puller.devices())} 台", flush=True)

    def _watch():
        should_stop.wait()
        try:
            srv.shutdown()
        except Exception:
            pass

    if should_stop is not None:
        threading.Thread(target=_watch, daemon=True).start()

    try:
        srv.serve_forever(poll_interval=0.2)
    finally:
        sup.stop()
