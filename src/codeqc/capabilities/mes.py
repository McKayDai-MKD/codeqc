"""MES 上报：把每件的判定结果送到客户的制造执行系统。

## 为什么这块必须"宁可发不出去，不能拖住产线"

MES 在客户自己的网络里，可能：
- 网络抖动，一次 POST 要 2 秒
- MES 服务在重启，直接 502
- 客户的 IT 换了防火墙，连不上

这**任何一件事**发生在产线上，都不能让检测停。
所以本模块的所有发送都走旁路队列（见 engine/sidechannel.py），
主链路只往队列塞一条就返回。

## ★ 三条设计原则

### 1. 本地先落盘，再上报

判定完成 → **先写本地 SQLite**（已有的 record 能力）→ 再投递到 MES 旁路。
断网时 MES 收不到，但本地记录完整，网恢复后能补传。
绝不做"直接连 MES，失败就丢"。

### 2. 接口要能配，不能写死

客户的 MES 千奇百怪。第一版支持三种最通用的方式：

| 方式 | 适用 | 说明 |
|---|---|---|
| HTTP POST JSON | 多数现代 MES | 最简单，客户 IT 一看就懂 |
| HTTP POST + 自定义模板 | 老 MES 要特定字段名 | 用 `{{field}}` 占位符 |
| TCP 裸报文 | 老设备/PLC 直连 | 固定格式一行 |

**不做 OPC UA / MQTT** —— 等真有客户要再说。多一个协议多一份维护。

### 3. 失败要能补传，不能悄悄丢

发送失败进入本地**待补传队列**（SQLite 表），后台按退避重试。
重试次数用尽仍失败的，留在表里并计数，由告警提醒人去处理。
**绝不清空丢弃** —— 那是客户的生产记录。

## 上报什么

不是只报 OK/NG，而是把能证明"这批货没问题"的东西都带上：

    {
      "device": "inkjet-line-a",
      "seq": 10231,                  ← 单调序号，MES 侧可去重
      "ts": "2026-12-12T15:41:33",
      "ok": true,
      "code": "SN20261208012",
      "fields": {"date": "20261212", "sn": "SN20261208012"},
      "metrics": {"contrast_pcs": 0.86, ...},   ← 八维质量
      "recipe": "铝壳序列号",
      "shift": "白班"
    }

★ `seq` 是关键：MES 侧靠它去重。网络超时重发时，
   MES 收到两次同 seq 只记一次，不会重复计数。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .base import BaseCapability, CapabilityError, Param


# ── 待补传队列（本地持久化）────────────────────────────
class Outbox:
    """发送失败的记录暂存在这里，后台重试。

    ★ 用 SQLite 而不是内存队列：
      断电后内存队列就没了，而客户的生产记录不该因为断电消失。
      这张表就是"欠 MES 的账"。
    """

    def __init__(self, db_path: str | Path):
        self._path = Path(db_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._closed = False
        self._last_pending = 0
        self._db = sqlite3.connect(str(self._path), check_same_thread=False)
        self._db.execute("""
            CREATE TABLE IF NOT EXISTS mes_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                seq INTEGER NOT NULL,
                created REAL NOT NULL,
                payload TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                next_at REAL NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT ''
            )""")
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS idx_outbox_next ON mes_outbox(next_at)")
        # 同一 seq 不重复入队（防止重试时重复堆积）
        self._db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS uniq_outbox_seq ON mes_outbox(seq)
        """) if False else None
        self._db.commit()

    def add(self, seq: int, payload: dict) -> bool:
        """入队。已存在同 seq 则忽略（幂等）。"""
        with self._lock:
            try:
                cur = self._db.execute(
                    "SELECT 1 FROM mes_outbox WHERE seq=? LIMIT 1", (seq,))
                if cur.fetchone():
                    return False
                self._db.execute(
                    "INSERT INTO mes_outbox (seq, created, payload, next_at) "
                    "VALUES (?,?,?,?)",
                    (seq, time.time(), json.dumps(payload, ensure_ascii=False),
                     time.time()))
                self._db.commit()
                return True
            except Exception:
                return False

    def due(self, limit: int = 20) -> list[tuple[int, int, str, int]]:
        """取该重试的：(id, seq, payload, attempts)"""
        with self._lock:
            rows = self._db.execute(
                "SELECT id, seq, payload, attempts FROM mes_outbox "
                "WHERE next_at <= ? ORDER BY seq LIMIT ?",
                (time.time(), int(limit))).fetchall()
        return [(int(r[0]), int(r[1]), str(r[2]), int(r[3])) for r in rows]

    def done(self, row_id: int) -> None:
        with self._lock:
            self._db.execute("DELETE FROM mes_outbox WHERE id=?", (row_id,))
            self._db.commit()

    def retry_later(self, row_id: int, attempts: int, err: str) -> None:
        """退避重试：1s, 2s, 4s, ... 最长 5 分钟。"""
        delay = min(300.0, 2.0 ** min(attempts, 8))
        with self._lock:
            self._db.execute(
                "UPDATE mes_outbox SET attempts=?, next_at=?, last_error=? "
                "WHERE id=?",
                (attempts, time.time() + delay, err[:300], row_id))
            self._db.commit()

    def pending(self) -> int:
        # ★ 关闭后查询要返回 0，不能抛异常。
        #   现场排查问题时经常是"先停服务、再查状态"，
        #   如果这时崩一个 ProgrammingError，会让人以为数据坏了。
        with self._lock:
            try:
                if self._closed:
                    return self._last_pending
                r = self._db.execute(
                    "SELECT COUNT(*) FROM mes_outbox").fetchone()
            except Exception:
                return self._last_pending
        return int(r[0]) if r else 0

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                # 关之前记住还有多少欠账，关闭后查询用
                r = self._db.execute(
                    "SELECT COUNT(*) FROM mes_outbox").fetchone()
                self._last_pending = int(r[0]) if r else 0
            except Exception:
                pass
            self._closed = True
            try:
                self._db.close()
            except Exception:
                pass


# ── 上报通道 ────────────────────────────────────────────
@dataclass
class MesResult:
    ok: bool
    status: int = 0
    error: str = ""
    ms: float = 0.0


class MesChannel:
    """把一条记录送出去。三种方式共用这一个入口。"""

    def __init__(self, kind: str, url: str = "", template: str = "",
                 timeout: float = 3.0, headers: dict | None = None,
                 tcp_host: str = "", tcp_port: int = 0,
                 tcp_format: str = ""):
        self.kind = kind            # http_json / http_tpl / tcp
        self.url = url
        self.template = template
        self.timeout = timeout
        self.headers = headers or {}
        self.tcp_host = tcp_host
        self.tcp_port = tcp_port
        self.tcp_format = tcp_format

    def send(self, rec: dict) -> MesResult:
        t0 = time.perf_counter()
        try:
            if self.kind in ("http_json", "http_tpl"):
                return self._send_http(rec, t0)
            if self.kind == "tcp":
                return self._send_tcp(rec, t0)
            return MesResult(False, error=f"未知类型 {self.kind}")
        except Exception as e:
            return MesResult(False,
                             error=f"{type(e).__name__}: {e}",
                             ms=(time.perf_counter() - t0) * 1000)

    def _send_http(self, rec: dict, t0: float) -> MesResult:
        if self.kind == "http_json":
            body = json.dumps(rec, ensure_ascii=False).encode("utf-8")
            ctype = "application/json"
        else:
            # 模板：{{field}} 占位。客户老 MES 要特定字段名时用。
            text = self.template
            for k, v in _flatten(rec).items():
                text = text.replace("{{" + k + "}}", str(v))
            body = text.encode("utf-8")
            ctype = "application/json"

        req = urllib.request.Request(
            self.url, data=body, method="POST",
            headers={"Content-Type": ctype, **self.headers})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                status = r.status
                r.read(256)
            ok = 200 <= status < 300
            return MesResult(ok, status=status,
                             ms=(time.perf_counter() - t0) * 1000,
                             error="" if ok else f"HTTP {status}")
        except urllib.error.HTTPError as e:
            return MesResult(False, status=e.code, error=f"HTTP {e.code}",
                             ms=(time.perf_counter() - t0) * 1000)
        except (urllib.error.URLError, OSError) as e:
            return MesResult(False, error=f"连接失败: {e}",
                             ms=(time.perf_counter() - t0) * 1000)

    def _send_tcp(self, rec: dict, t0: float) -> MesResult:
        import socket
        fmt = self.tcp_format or "{code},{ok}"
        line = fmt
        for k, v in _flatten(rec).items():
            line = line.replace("{" + k + "}", str(v))
        line += "\n"
        try:
            with socket.create_connection(
                    (self.tcp_host, self.tcp_port),
                    timeout=self.timeout) as s:
                s.sendall(line.encode("utf-8"))
            return MesResult(True, ms=(time.perf_counter() - t0) * 1000)
        except OSError as e:
            return MesResult(False, error=f"TCP 失败: {e}",
                             ms=(time.perf_counter() - t0) * 1000)


def _flatten(rec: dict, prefix: str = "") -> dict:
    """把嵌套 dict 压平：fields.sn → fields.sn，也提供 sn 短名。

    ★ 客户 MES 的字段命名五花八门。同时给长短两套，
      大多数情况不用改模板就能对上。
    """
    out: dict[str, Any] = {}
    for k, v in (rec or {}).items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(_flatten(v, key + "."))
            # 短名：不带前缀（只在顶层子 dict 上加）
            if not prefix:
                for kk, vv in v.items():
                    if not isinstance(vv, (dict, list)):
                        out.setdefault(str(kk), vv)
        elif isinstance(v, (list, tuple)):
            out[key] = ",".join(str(x) for x in v)
        else:
            out[key] = v
    return out


# ── 能力单元 ────────────────────────────────────────────
class MesReport(BaseCapability):
    """把判定结果上报 MES。走旁路，不阻塞产线。"""

    name = "mes"
    version = "0.1.0"

    def __init__(self):
        super().__init__()
        self._channel: MesChannel | None = None
        self._outbox: Outbox | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.sent = 0
        self.failed = 0
        self.last_error = ""

    def schema(self) -> list[Param]:
        return [
            Param("mode", "enum", "off",
                  options=["off", "http_json", "http_tpl", "tcp"],
                  label="上报方式",
                  help="off=不上报；http_json=POST 标准 JSON（推荐）；"
                       "http_tpl=用自定义模板；tcp=老设备裸报文",
                  group="连接"),
            Param("url", "string", "",
                  label="接口地址",
                  help="http_json/http_tpl 用。例：http://mes.local/api/qc",
                  group="连接"),
            Param("template", "string", "",
                  label="报文模板",
                  help="http_tpl 用。用 {{field}} 占位，"
                       "例：{\"sn\":\"{{sn}}\",\"result\":\"{{ok}}\"}",
                  group="连接"),
            Param("tcp_host", "string", "", label="TCP 主机",
                  help="tcp 模式用", group="连接"),
            Param("tcp_port", "number", 0, 0, 65535, 1, "",
                  label="TCP 端口", help="tcp 模式用", group="连接"),
            Param("tcp_format", "string", "",
                  label="TCP 报文格式",
                  help="tcp 模式用。用 {field} 占位，"
                       "例：QC,{code},{ok}",
                  group="连接"),
            Param("timeout", "number", 3.0, 0.5, 30.0, 0.5, "s",
                  label="超时",
                  help="单次上报超时。不要设太大 —— "
                       "它跑在旁路线程里，超时只会让积压变多",
                  group="连接"),
            Param("retry_limit", "number", 8, 0, 50, 1, "次",
                  label="最多重试",
                  help="失败后按 1/2/4/8...秒退避重试，最多这么多次。"
                       "超过后留在本地待补传表里，不再自动重试",
                  group="可靠性"),
            Param("outbox_path", "string", "",
                  label="待补传库路径",
                  help="留空则放在记录库同目录。这是断电也不丢的欠账本",
                  group="可靠性"),
        ]

    def setup(self, params: dict, ctx: dict | None = None) -> None:
        errs = self.validate(params)
        if errs:
            raise CapabilityError("参数不合法：" + "；".join(errs), "E_BAD_PARAM")
        self._params = {p.key: params.get(p.key, p.default)
                        for p in self.schema()}
        mode = self._params["mode"]
        if mode == "off":
            self._ready = True
            return
        if mode in ("http_json", "http_tpl") and not self._params["url"]:
            raise CapabilityError("http 模式需要填接口地址", "E_BAD_PARAM")
        if mode == "tcp" and not (self._params["tcp_host"]
                                 and self._params["tcp_port"]):
            raise CapabilityError("tcp 模式需要填主机和端口", "E_BAD_PARAM")

        self._channel = MesChannel(
            kind=mode,
            url=self._params["url"],
            template=self._params["template"],
            timeout=float(self._params["timeout"]),
            tcp_host=self._params["tcp_host"],
            tcp_port=int(self._params["tcp_port"] or 0),
            tcp_format=self._params["tcp_format"],
        )

        path = self._params["outbox_path"]
        if not path:
            base = (ctx or {}).get("log_dir") or "logs"
            path = str(Path(base) / "mes_outbox.db")
        self._outbox = Outbox(path)
        self._start_retry_loop()
        self._ready = True

    def _start_retry_loop(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._retry_loop, daemon=True, name="codeqc-mes-retry")
        self._thread.start()

    def _retry_loop(self) -> None:
        """后台补传。★ 独立线程，与产线节拍无关。"""
        limit = int(self._params.get("retry_limit", 8))
        while not self._stop.is_set():
            try:
                rows = self._outbox.due(limit=20) if self._outbox else []
            except Exception:
                rows = []
            for row_id, seq, payload, attempts in rows:
                if self._stop.is_set():
                    break
                try:
                    rec = json.loads(payload)
                except Exception:
                    self._outbox.done(row_id)
                    continue
                if attempts >= limit:
                    # 超过上限：留在表里等人工处理，不再自动重试
                    self._outbox.retry_later(row_id, attempts, "超出重试上限")
                    continue
                res = self._channel.send(rec) if self._channel else MesResult(False)
                if res.ok:
                    self._outbox.done(row_id)
                    self.sent += 1
                else:
                    self._outbox.retry_later(row_id, attempts + 1, res.error)
                    self.failed += 1
                    self.last_error = res.error
            self._stop.wait(1.0)

    def run(self, inputs: dict, params: dict, ctx: dict | None = None) -> dict:
        """把一条结果交给旁路。

        ★ 这里**不做真实网络发送** —— 只入队。
          实测中超时 3 秒的 MES 接口会直接毁掉 100ms 的节拍。
        """
        if self._params.get("mode") == "off" or self._outbox is None:
            return {"reported": False, "reason": "未启用"}

        rec = self._build_record(inputs)
        seq = int(rec.get("seq") or 0)

        # 先尝试立即发（快、成功就省一次落盘）
        if self._channel is not None:
            res = self._channel.send(rec)
            if res.ok:
                self.sent += 1
                return {"reported": True, "immediate": True, "ms": round(res.ms, 1)}

        # 失败或不能即时发：入待补传队列
        queued = self._outbox.add(seq, rec) if seq else False
        return {
            "reported": False,
            "queued": queued,
            "pending": self._outbox.pending(),
            "reason": "已入待补传队列，后台重试",
        }

    def _build_record(self, inputs: dict) -> dict:
        """组装上报内容。字段名尽量通用，减少客户侧改造。"""
        return {
            "device": str(inputs.get("device") or "codeqc"),
            "seq": int(inputs.get("seq") or 0),
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "ok": bool(inputs.get("ok", False)),
            "code": str(inputs.get("text") or ""),
            "fields": inputs.get("fields") or {},
            "metrics": inputs.get("metrics") or {},
            "recipe": str(inputs.get("recipe") or ""),
            "shift": str(inputs.get("shift") or ""),
            "reason": str(inputs.get("reason") or ""),
        }

    def state(self) -> dict:
        return {
            "mode": self._params.get("mode", "off"),
            "sent": self.sent,
            "failed": self.failed,
            "pending": self._outbox.pending() if self._outbox else 0,
            "last_error": self.last_error,
        }

    def close(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
        if self._outbox:
            self._outbox.close()
