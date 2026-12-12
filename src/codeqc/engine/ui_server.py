"""UI 服务：给网页界面提供的 HTTP 接口。

★ 为什么单独一个服务，而不是塞进 Agent：
  Agent 是运维用的（升级、遥测、远程命令），**故意只监听 127.0.0.1**。
  UI 是给人看的，可能要在局域网里打开（班组长用手机看）。

  两者混在一起会导致一个矛盾：要么 UI 打不开，要么把 Agent 暴露出去。
  所以分开：UI 服务监听 0.0.0.0，Agent 继续锁 127.0.0.1。

★ 安全边界（很重要，别搞错）：
  UI 服务只暴露「看状态」和「几个安全操作」（暂停/继续/切配方）。
  **不暴露升级、不暴露任意命令执行。** 那些只有 Agent 有，且只在本机。
  这样即使 UI 被局域网里任何人打开，也没法把设备改坏。

★ 前端设计原则（对应 UI-DESIGN.md）：
  1. 纯静态单页，无构建步骤（不引入 npm/打包）
  2. 轮询而不是 WebSocket —— 产线对实时性要求是「秒级」不是「毫秒级」
  3. 所有字段来自后端，前端不硬编码业务知识
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from .executor import REGISTRY, load_capability
from .worker import Worker


def _safe_name(s: str) -> str:
    r"""把配方名变成安全的文件名片段。

    ★ 配方名是用户填的，可能含 / \ : * ? " < > | 甚至中文。
      直接拼进路径会：①越权写到其它目录 ②Windows 上直接失败。
      保留中文但替换危险字符 —— 中文文件名在 Windows/Linux 都支持。
    """
    bad = set('\\/:*?"<>|')
    out = "".join("_" if c in bad else c for c in str(s))
    out = out.strip().strip(".")
    return out[:40] or "unnamed"


class UiState:
    """UI 服务的共享状态。"""

    def __init__(self, worker: Worker, web_dir: Path):
        self.worker = worker
        self.web_dir = Path(web_dir)
        self.record = None      # 由 start_ui_server 注入（如果流程里有 record 节点）
        self.drift = None       # 漂移监控（基线存在时才会工作）
        self.started_at = time.time()
        self._lock = threading.Lock()
        self._event_log: list[dict] = []      # 最近的判定事件（内存环形，最多 200 条）

    def push_event(self, rec: dict) -> None:
        with self._lock:
            self._event_log.append(rec)
            if len(self._event_log) > 200:
                del self._event_log[:len(self._event_log) - 200]

    def events(self, limit: int = 50) -> list[dict]:
        with self._lock:
            return list(self._event_log)[-limit:]

    def snapshot(self) -> dict:
        """给前端的一份完整状态。一次请求拿全，减少轮询次数。"""
        st = self.worker.state()
        s = st.get("stats") or {}
        last = st.get("last_result") or {}

        # 判定块要显示的核心信息
        verdict = None
        if last:
            verdict = {
                "ok": bool(last.get("ok")),
                "reason": last.get("reason") or "",
                "ng_fields": last.get("ng_fields") or [],
                "elapsed_ms": last.get("elapsed_ms") or 0,
            }

        return {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "running": st.get("running"),
            "paused": st.get("paused"),
            "mode": st.get("mode"),
            "pipeline": st.get("pipeline"),
            "trigger_source": st.get("trigger_source"),
            "uptime_sec": int(time.time() - self.started_at),
            "stats": {
                "frames": s.get("frames", 0),
                "ok": s.get("ok", 0),
                "ng": s.get("ng", 0),
                "errors": s.get("errors", 0),
                "ng_rate": s.get("ng_rate", 0.0),
                "avg_ms": s.get("avg_ms", 0.0),
                "fps": s.get("fps", 0.0),
                "trigger_timeouts": s.get("trigger_timeouts", 0),
                "last_error": s.get("last_error"),
            },
            "verdict": verdict,
        }

    def _record(self):
        """找到流程里的 record 实例。没有就返回 None。

        ★ 找的是 worker 当前的 Executor 里的实例。
          Executor 是懒加载的（setup 在第一次 run 时才调），
          所以流程没跑过时确实是空的 —— 这是正常的，不是 bug。
        """
        if self.record is not None:
            return self.record
        try:
            ex = getattr(self.worker, "_executor", None)
            if ex is None:
                return None
            for nid, inst in getattr(ex, "_instances", {}).items():
                if inst.__class__.__name__ == "Record":
                    self.record = inst
                    return inst
        except Exception:
            pass
        return None

    def _summary(self, hours: int = 8) -> dict:
        """KPI 汇总。

        ★ 2026-12-11：原来硬编码 8 小时 —— 页面上有 24h/3天/7天 按钮，
          但 KPI 卡片永远显示本班，用户看到的"只有当下"一半是这个原因。
          现在跟着 hours 走。
        """
        r = self._record()
        if r is None:
            return {"available": False,
                    "hint": "流程里没有 record 节点，统计数据不可用"}
        try:
            s = r.summary(since_ts=time.time() - int(hours) * 3600)
            s["available"] = True
            s["range_hours"] = int(hours)
            return s
        except Exception as e:
            return {"available": False, "hint": str(e)}

    def _current_recipe(self) -> str:
        """当前正在用的配方名。

        ★ 优先取"最近一条记录写的配方"，其次才是节点参数。
          因为流程输入里的 recipe 优先级更高、而参数不会跟着变，
          两者会不一致（实测：参数是「深色底」、数据里写着「浅色底」）。
          用错配方比不判更糟 —— 会持续误报，然后人把告警关掉。
        """
        r = self._record()
        if r is None:
            return ""
        try:
            last = r.last_recipe()
            if last:
                return last
        except Exception:
            pass
        try:
            p = getattr(r, "_params", {}) or {}
            return str(p.get("recipe") or "")
        except Exception:
            return ""

    def _recipe_list(self) -> dict:
        """有哪些配方可用（给建基线的下拉框）。"""
        r = self._record()
        if r is None:
            return {"recipes": [], "current": ""}
        try:
            return {"recipes": r.recipes(30), "current": self._current_recipe()}
        except Exception:
            return {"recipes": [], "current": ""}

    def _ensure_drift(self):
        """惰性创建漂移监控。基线路径跟记录库放一起。"""
        if self.drift is not None:
            return self.drift
        if self._record() is None:
            return None
        try:
            from ..capabilities.drift import DriftMonitor
            self.drift = DriftMonitor(
                baseline_path=str(self._baseline_path()),
                recipes_dir=str(self._baseline_path().parent))
            # 告警发送：从配置文件读，读不到就只写本地日志
            try:
                sender = self._make_sender()
                if sender is not None:
                    sender.start()
                    self.drift.sender = sender
            except Exception:
                pass      # 发送通道配错不能让监控起不来
        except Exception:
            return None
        return self.drift

    def _alert_config_path(self) -> Path:
        return self._baseline_path().parent / "alert.json"

    def _make_sender(self):
        """按配置文件建发送器。没有配置文件也返回一个（只写本地日志）。

        ★ 永远返回一个 sender，哪怕什么都没配：
          本地文件日志是"事后能查"的底线，不该因为没配 webhook 就丢掉。
        """
        from ..capabilities.alert_send import AlertSender, SenderConfig
        cfg = SenderConfig()
        cfg.log_path = str(self._baseline_path().parent / "alerts.jsonl")
        p = self._alert_config_path()
        if p.exists():
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                for k in ("webhook_url", "webhook_type", "smtp_host",
                          "smtp_user", "smtp_pass", "mail_from", "mail_to"):
                    if d.get(k):
                        setattr(cfg, k, str(d[k]))
                if d.get("smtp_port"):
                    cfg.smtp_port = int(d["smtp_port"])
                if "use_ssl" in d:
                    cfg.use_ssl = bool(d["use_ssl"])
                if "timeout" in d:
                    cfg.timeout = float(d["timeout"])
            except Exception:
                pass
        return AlertSender(cfg)

    def _alert_sender_stats(self) -> dict:
        self._ensure_drift()
        if self.drift is None or self.drift.sender is None:
            return {"running": False, "configured": False}
        st = self.drift.sender.stats()
        st["configured"] = True
        return st

    def _alert_test(self) -> dict:
        """发一条测试告警，验证通道是否真的通。"""
        self._ensure_drift()
        if self.drift is None or self.drift.sender is None:
            return {"ok": False, "hint": "没有发送器"}
        return self.drift.sender.test_channels()

    def _drift_snapshot(self) -> dict:
        """当前漂移告警状态。"""
        self._ensure_drift()
        if self.drift is None:
            return {"available": False,
                    "hint": "没有基线时不做漂移监控（先建基线）",
                    "active": [], "active_count": 0, "critical_count": 0}
        try:
            d = self.drift.snapshot()
            d["available"] = True
            return d
        except Exception as e:
            return {"available": False, "hint": str(e),
                    "active": [], "active_count": 0, "critical_count": 0}

    def _drift_set_recipe(self, recipe: str) -> dict:
        """界面手动选配方。会 pin 住，不被数据自动切走。"""
        self._ensure_drift()
        if self.drift is None:
            return {"ok": False, "hint": "没有基线监控"}
        self.drift.set_recipe(recipe, explicit=True)
        return {"ok": True, "recipe": recipe,
                "snapshot": self.drift.snapshot()}

    def _drift_check(self, force: bool) -> dict:
        """手动触发一次漂移判定（调试与"立即检查"按钮用）。"""
        self._ensure_drift()
        if self.drift is None or self._record() is None:
            return {"checked": False, "reason": "no_baseline"}
        try:
            return self.drift.check(self._record(), force=force)
        except Exception as e:
            return {"checked": False, "reason": f"error: {e}"}

    def _drift_ack(self, key: str) -> dict:
        self._ensure_drift()
        if self.drift is None:
            return {"ok": False, "hint": "没有基线"}
        ok = self.drift.acknowledge(key)
        return {"ok": ok}

    def _metric_latest(self, hours: int) -> dict:
        r = self._record()
        if r is None:
            return {"available": False, "hint": "没有 record 节点"}
        try:
            m = r.metric_latest(hours)
            m["available"] = bool(m)
            if not m:
                m["hint"] = "这段时间没有指标数据（可能是升级前的记录，或质量模块未启用）"
            return m
        except Exception as e:
            return {"available": False, "hint": str(e)}

    def _metric_trend(self, hours: int) -> dict:
        r = self._record()
        if r is None:
            return {"available": False, "dimensional": [], "series": []}
        try:
            t = r.metric_trend(hours)
            t["available"] = bool(t.get("series"))
            return t
        except Exception as e:
            return {"available": False, "dimensions": [], "series": [],
                    "hint": str(e)}

    def _history(self, limit: int, offset: int, date: str,
                 shift: str, only: str) -> dict:
        r = self._record()
        if r is None:
            return {"total": 0, "rows": [], "hint": "没有 record 节点"}
        try:
            return r.history(limit=limit, offset=offset, date=date,
                             shift=shift, only=only)
        except Exception as e:
            return {"total": 0, "rows": [], "error": str(e)}

    def _dates(self, days: int) -> dict:
        r = self._record()
        if r is None:
            return {"dates": []}
        try:
            return {"dates": r.available_dates(days)}
        except Exception:
            return {"dates": []}

    def _recent(self, limit: int, only_ng: bool) -> list:
        r = self._record()
        if r is None:
            return []
        try:
            return r.recent(limit=limit, only_ng=only_ng)
        except Exception:
            return []

    def _baseline_path(self, recipe: str = "") -> Path:
        """基线文件放在**记录库旁边**，按配方分文件。

        ★ 多产品现场必须按配方分开：
          A 产品的基线（比如深色底）拿去判 B 产品（浅色底），
          对比度、载墨量全线偏离 → 一直告警 → 人就把告警关掉了。
          这是"告警系统被用成摆设"的最常见起因。

        ★ 2026-12-11 修：原来用相对路径 ("baseline.json" / "logs/baseline.json")
          去找，而本仓库有"C 盘工作区是 D 盘目录联接"的历史问题，
          相对路径容易被解析到意料之外的地方（曾生成过 logs/logs/xx.db）。
          改成从 record 的实际 db 路径推导 —— 基线跟数据放一起，
          备份/迁移时只需要搬一个目录。
        """
        r = self._record()
        base = Path("logs")
        if r is not None:
            dbp = getattr(r, "_path", None)
            if dbp:
                base = Path(dbp).parent
        # 文件名带配方；空配方沿用旧名（兼容已有单基线部署）
        name = f"baseline-{_safe_name(recipe)}.json" if recipe else "baseline.json"
        return base / name

    def _baseline(self, recipe: str = "") -> dict:
        """读基线文件。找不到就返回空 —— 前端拿不到就不显示那一列。

        ★ 不要在这里造一个"默认基线"。假基线会让漂移判断看起来正常，
          而实际是"根本没建过基线" —— 这比不显示危险得多。
        """
        try:
            from ..capabilities.baseline import Baseline
            cand = self._baseline_path(recipe)
            if cand.exists():
                b = Baseline.load(cand)
                if b is not None:
                    return {"found": True, "file": str(cand),
                            "recipe": recipe,
                            "built_at": b.built_at,
                            "sample_count": b.sample_count,
                            "items": {k: {"p50": v.p50, "p10": v.p10,
                                          "p90": v.p90, "n": v.n}
                                      for k, v in b.items.items()}}
            return {"found": False, "file": str(cand), "recipe": recipe}
        except Exception as e:
            return {"found": False, "error": str(e), "recipe": recipe}

    def _build_baseline(self, limit: int, hours: int | None,
                        confirm: bool, recipe: str = "") -> dict:
        """一键建基线。

        ★ 必须显式确认（confirm=true），因为这会**覆盖已有基线**。
          覆盖之后"漂移告警"的参照物就变了 —— 老的问题会被当成新常态。
          这是个不该被误触的操作。
        """
        r = self._record()
        if r is None:
            return {"ok": False, "note": "流程里没有 record 节点，无法建基线"}
        if not confirm:
            return {"ok": False, "need_confirm": True,
                    "note": "会覆盖现有基线，请确认后再执行"}

        cur = self._baseline(recipe)
        # 覆盖前留一份备份 —— 建错了还能退回去
        backup = ""
        if cur.get("found"):
            try:
                src = Path(cur["file"])
                if src.exists():
                    bk = src.with_name(
                        src.stem + time.strftime("-%Y%m%d-%H%M%S") + src.suffix)
                    bk.write_bytes(src.read_bytes())
                    backup = str(bk)
            except Exception:
                backup = ""

        try:
            res = r.build_baseline(str(self._baseline_path(recipe)),
                                   limit=limit, hours=hours, recipe=recipe)
        except Exception as e:
            return {"ok": False, "note": f"建基线失败：{e}"}
        # 建完立刻让漂移监控重新加载 —— 否则要等 mtime 轮询，
        # 现场会觉得"建了没用"
        # ★ 用 getattr 而不是 self.drift：漂移监控是惰性创建的，
        #   而某些构造路径（测试里用 __new__ 绕过 __init__）没有这个属性。
        #   这里不该因为"还没建过监控"就抛异常把建基线一起拖垮。
        if getattr(self, "drift", None) is not None:
            try:
                self.drift.reload_baseline()
            except Exception:
                pass
        if backup:
            res["backup"] = backup
        res["overwritten"] = bool(cur.get("found"))
        return res

    def _hourly(self, hours: int) -> list:
        r = self._record()
        if r is None:
            return []
        try:
            return r.hourly(hours=hours)
        except Exception:
            return []



class UiHandler(BaseHTTPRequestHandler):
    state: UiState = None
    server_version = "codeqc-ui/0.1"

    # ── 工具 ──────────────────────────────────────
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, code: int, obj: Any) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode(),
                   "application/json; charset=utf-8")

    def _file(self, name: str) -> None:
        p = (self.state.web_dir / name).resolve()
        # 防目录穿越：必须还在 web_dir 下
        if not str(p).startswith(str(self.state.web_dir.resolve())) or not p.is_file():
            return self._json(404, {"error": "not found"})
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".ico": "image/x-icon",
        }.get(p.suffix, "application/octet-stream")
        self._send(200, p.read_bytes(), ctype)

    def log_message(self, fmt, *args):
        pass    # 不刷屏

    # ── GET ───────────────────────────────────────
    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._file("index.html")
        if path.startswith("/static/"):
            return self._file(path[len("/static/"):])
        if path == "/healthz":
            # ★ 给 Docker / 负载均衡用的存活探针。
            #   必须**不查数据库、不算统计** —— 它每 30 秒被调一次，
            #   查库会让探针本身变成负担，甚至拖慢产线。
            #   只回答"进程还活着、能响应 HTTP"。
            return self._json(200, {"ok": True,
                                    "ts": time.strftime("%Y-%m-%dT%H:%M:%S")})
        if path == "/api/readiness":
            # ★ 就绪探针：能接活了吗（数据库通了、流程加载了）。
            #   与 /healthz 分开：活着 ≠ 能干。
            #   Docker 的 healthcheck 用 /healthz（避免启动期反复重启），
            #   编排系统判断"能否开始送流量"用 /api/readiness。
            ready, why = True, ""
            try:
                r = self.state._record()
                if r is not None:
                    r.summary(since_ts=time.time() - 60)
            except Exception as e:
                ready, why = False, f"数据库不可用：{e}"
            return self._json(200 if ready else 503,
                              {"ready": ready, "reason": why})
        if path == "/api/state":
            return self._json(200, self.state.snapshot())
        if path == "/api/events":
            q = parse_qs(urlparse(self.path).query)
            n = int(q.get("limit", ["50"])[0])
            return self._json(200, {"events": self.state.events(min(n, 200))})
        if path == "/api/schema":
            return self._json(200, self._schema())
        if path == "/api/pipelines":
            return self._json(200, self._pipelines())
        if path == "/api/summary":
            q = parse_qs(urlparse(self.path).query)
            h = int(q.get("hours", ["8"])[0])
            return self._json(200, self.state._summary(max(1, min(h, 2160))))
        if path == "/api/metrics-latest":
            q = parse_qs(urlparse(self.path).query)
            h = int(q.get("hours", ["8"])[0])
            return self._json(200, self.state._metric_latest(max(1, min(h, 2160))))
        if path == "/api/metrics-trend":
            q = parse_qs(urlparse(self.path).query)
            h = int(q.get("hours", ["24"])[0])
            return self._json(200, self.state._metric_trend(max(1, min(h, 2160))))
        if path == "/api/history":
            q = parse_qs(urlparse(self.path).query)
            return self._json(200, self.state._history(
                limit=max(1, min(int(q.get("limit", ["50"])[0]), 200)),
                offset=max(0, int(q.get("offset", ["0"])[0])),
                date=q.get("date", [""])[0],
                shift=q.get("shift", [""])[0],
                only=q.get("only", [""])[0],
            ))
        if path == "/api/alerts/status":
            return self._json(200, self.state._alert_sender_stats())
        if path == "/api/forecast":
            self.state._ensure_drift()
            if self.state.drift is None:
                return self._json(200, {"available": False, "items": []})
            try:
                return self._json(200, {"available": True,
                                        "items": self.state.drift._forecast()})
            except Exception as e:
                return self._json(200, {"available": False,
                                        "items": [], "hint": str(e)})
        if path == "/api/drift":
            q = parse_qs(urlparse(self.path).query)
            rc = q.get("recipe", [None])[0]
            if rc is not None:
                self.state._drift_set_recipe(rc)
            return self._json(200, self.state._drift_snapshot())
        if path == "/api/drift/check":
            q = parse_qs(urlparse(self.path).query)
            force = q.get("force", ["0"])[0] in ("1", "true")
            return self._json(200, self.state._drift_check(force))
        if path == "/api/dates":
            q = parse_qs(urlparse(self.path).query)
            d = int(q.get("days", ["14"])[0])
            return self._json(200, self.state._dates(max(1, min(d, 90))))
        if path == "/api/recent":
            q = parse_qs(urlparse(self.path).query)
            n = int(q.get("limit", ["100"])[0])
            only_ng = q.get("ng", ["0"])[0] in ("1", "true")
            return self._json(200, {"rows": self.state._recent(min(n, 500), only_ng)})
        if path == "/api/export":
            return self._export()
        if path == "/api/hourly":
            q = parse_qs(urlparse(self.path).query)
            n = int(q.get("hours", ["24"])[0])
            return self._json(200, {"hours": self.state._hourly(min(n, 720))})
        if path == "/api/baseline":
            # 详情页要显示"跟基线比差多少"。没有基线文件就返回空，
            # 前端据此隐藏那一列 —— 不能编一个假基线出来。
            q = parse_qs(urlparse(self.path).query)
            rc = q.get("recipe", [None])[0]
            return self._json(200, self._baseline(
                rc if rc is not None else self.state._current_recipe()))
        if path == "/api/recipes":
            return self._json(200, self.state._recipe_list())
        if path == "/api/baseline/preview":
            # 建之前先看看"会用多少件、涉及哪些指标"，不落盘
            q = parse_qs(urlparse(self.path).query)
            n = int(q.get("limit", ["500"])[0])
            h = q.get("hours", [""])[0]
            hh = int(h) if h else None
            r = self.state._record()
            if r is None:
                return self._json(200, {"available": False, "note": "没有 record 节点"})
            rc = q.get("recipe", [None])[0]
            if rc is None:
                rc = self.state._current_recipe()
            rows = r.good_metric_rows(limit=max(5, min(n, 5000)),
                                      hours=hh, recipe=rc if rc else None)
            from ..capabilities.record import is_grade_key
            keys: dict[str, int] = {}
            for m in rows:
                for k, v in m.items():
                    # ★ 用 is_grade_key 而不是 endswith("_grade")：
                    #   barcode_grade 是**指标名**，不能被当成等级排除
                    if is_grade_key(k):
                        continue
                    if isinstance(v, (int, float)):
                        keys[k] = keys.get(k, 0) + 1
            return self._json(200, {
                "available": True, "samples": len(rows),
                "can_build": len(rows) >= 5,
                "dims": {k: {"n": c, "enough": c >= 5}
                         for k, c in sorted(keys.items())},
            })

        return self._json(404, {"error": "not found", "path": path})

    # ── POST ──────────────────────────────────────
    def do_POST(self):
        path = urlparse(self.path).path
        n = int(self.headers.get("Content-Length", 0) or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            body = {}

        w = self.state.worker
        if path == "/api/pause":
            w.pause()
            return self._json(200, {"ok": True, "paused": True})
        if path == "/api/resume":
            w.resume()
            return self._json(200, {"ok": True, "paused": False})
        if path == "/api/alerts/test":
            return self._json(200, self.state._alert_test())
        if path == "/api/drift/recipe":
            return self._json(200, self.state._drift_set_recipe(
                str(body.get("recipe", ""))))
        if path == "/api/drift/ack":
            return self._json(200, self.state._drift_ack(str(body.get("key", ""))))
        if path == "/api/baseline/build":
            # 建基线（POST，参数走 body）—— 会覆盖现有基线，须 confirm
            n = int(body.get("limit", 500) or 500)
            h = body.get("hours")
            confirm = body.get("confirm") in (True, 1, "1", "true", "yes")
            rc = body.get("recipe")
            if rc is None:
                rc = self.state._current_recipe()
            return self._json(200, self.state._build_baseline(
                limit=max(5, min(n, 5000)),
                hours=int(h) if h else None,
                confirm=confirm,
                recipe=str(rc or "")))
        if path == "/api/reload":
            # 强制重载流程（改完参数用）
            try:
                w._ensure_executor()
                return self._json(200, {"ok": True,
                                        "reload_count": w.reload_count})
            except Exception as e:
                return self._json(500, {"ok": False, "error": str(e)})
        if path == "/api/test":
            # 手动测一次（调试用）。只在暂停时允许，避免干扰生产计数。
            if not w._paused:
                return self._json(409, {"ok": False,
                                        "error": "请先暂停再手动测试"})
            r = w.process_once()
            return self._json(200, {"ok": True, "result": r})
        return self._json(404, {"error": "not found", "path": path})

    # ── 数据 ──────────────────────────────────────
    def _export(self) -> None:
        """导出 CSV。品质部要的，含明细。

        ★ 这个方法留在 handler 里，因为它直接操作 HTTP response。
          取数据的那部分仍走 state。
        """
        r = self.state._record()
        if r is None:
            return self._json(404, {"error": "没有 record 节点，无法导出"})
        import tempfile
        from ..capabilities.record import export_csv
        try:
            fd, path = tempfile.mkstemp(suffix=".csv")
            os.close(fd)
            res = export_csv(r, path, since_ts=time.time() - 30 * 86400)
            data = Path(path).read_bytes()
            os.unlink(path)
            fname = "检测记录_" + time.strftime("%Y%m%d_%H%M") + ".csv"
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition",
                             f'attachment; filename="{fname}"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            self._json(500, {"error": str(e)})

    def _schema(self) -> dict:
        """各能力单元的参数定义。前端据此自动生成表单。

        ★ 这是 base.py 里 Param 的 label/help 的直接消费者。
          所以那些「人话帮助」不是写着好看的，是界面上真会显示。
        """
        out = {}
        for name in sorted(REGISTRY):
            try:
                inst = load_capability(name)
                out[name] = [p.to_dict() for p in inst.schema()]
            except Exception as e:
                out[name] = {"error": str(e)}
        return out

    def _pipelines(self) -> dict:
        from ..config import PATHS
        items = []
        try:
            for p in sorted(PATHS.pipelines.glob("*.yaml")):
                items.append({"name": p.stem, "file": p.name})
        except Exception:
            pass
        return {"pipelines": items,
                "current": self.state.worker.pipeline_path.name}


def make_server(host: str, port: int, state: UiState) -> ThreadingHTTPServer:
    handler = type("BoundUi", (UiHandler,), {"state": state})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    return srv


def start_ui_server(worker: Worker, host: str = "0.0.0.0", port: int = 8080,
                    web_dir: str | Path | None = None) -> tuple[ThreadingHTTPServer, UiState]:
    """启动 UI 服务。返回 (server, state)，调用方负责 shutdown。"""
    from ..config import PATHS
    wd = Path(web_dir) if web_dir else PATHS.root / "web"
    state = UiState(worker, wd)

    # 把 Worker 的判定结果喂进事件流
    orig = worker.process_once

    def wrapped():
        r = orig()
        state.push_event({
            "ts": time.strftime("%H:%M:%S"),
            "ok": r.get("ok"),
            "reason": r.get("reason") or "",
            "ms": r.get("elapsed_ms"),
        })
        return r

    worker.process_once = wrapped      # 运行时挂钩，不改 Worker 本身

    srv = make_server(host, port, state)
    t = threading.Thread(target=srv.serve_forever, daemon=True, name="codeqc-ui")
    t.start()
    return srv, state


def serve_forever(host: str = "127.0.0.1", port: int = 8080,
                  pipeline: str | None = None,
                  should_stop: "threading.Event | None" = None) -> None:
    """常驻运行。生产入口，由 `codeqc serve` 调用。

    ★ 与 start_ui_server 的区别：
      start_ui_server 起的是**后台线程**（给调试和测试用），
      serve_forever 占用当前线程并阻塞 —— 它才是容器里的主进程。

    ★ 为什么必须阻塞在 serve_forever 上而不是 while True: sleep：
      http.server 的 serve_forever 内部用 select 等待，
      收到 shutdown 能立刻退出；而 sleep 循环最多要等一个周期。
      停机慢一个周期，队列里就多丢一批件。
    """
    from ..config import PATHS
    from ..engine.worker import Worker

    wd = PATHS.root / "web"
    w = None
    if pipeline:
        w = Worker(pipeline, mode="triggered")
    state = UiState(w, wd)
    srv = make_server(host, port, state)

    # 真正的收尾：先停 Worker（排空队列），再关服务
    def _shutdown():
        try:
            if w is not None:
                w.stop(timeout=10.0)
        except Exception:
            pass
        try:
            srv.shutdown()
        except Exception:
            pass

    t = None
    if should_stop is not None:
        def _watch():
            should_stop.wait()
            _shutdown()
        t = threading.Thread(target=_watch, daemon=True,
                             name="codeqc-stop-watch")
        t.start()

    try:
        srv.serve_forever(poll_interval=0.2)
    finally:
        if w is not None:
            try:
                w.stop(timeout=5.0)
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    """独立启动界面服务。

    用法：
      python -m codeqc.engine.ui_server --pipeline pipelines/example-metal.yaml
    """
    import argparse

    from .worker import Worker

    ap = argparse.ArgumentParser(
        prog="codeqc-ui",
        description="启动本地检测界面（生产页 / 统计页 / 参数页）")
    ap.add_argument("--pipeline", required=True, help="流程 YAML 路径")
    ap.add_argument("--host", default="0.0.0.0",
                    help="监听地址。默认 0.0.0.0 让局域网能看；只给本机用可设 127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--mode", default="free_running",
                    choices=["free_running", "triggered"])
    ap.add_argument("--interval-ms", type=int, default=0,
                    help="连续模式下两帧间隔；0=不停跑")
    ap.add_argument("--trigger-hz", type=float, default=1.0,
                    help="定时器触发频率（仅调试用）")
    a = ap.parse_args(argv)

    trig = None
    if a.mode == "triggered":
        from ..platform.base import TimerTrigger
        trig = TimerTrigger(a.trigger_hz)
        print("[WARN] 当前用定时器触发，仅限调试。"
              "产线必须接真实 PLC 触发，否则计件会不准。", flush=True)

    w = Worker(a.pipeline, mode=a.mode, interval_ms=a.interval_ms,
               trigger_hz=a.trigger_hz, trigger=trig)
    srv, state = start_ui_server(w, host=a.host, port=a.port)
    w.start()

    shown = "127.0.0.1" if a.host == "0.0.0.0" else a.host
    print(f"界面已启动： http://{shown}:{a.port}", flush=True)
    print("Ctrl+C 停止", flush=True)
    try:
        while True:
            time.sleep(5)
            s = state.snapshot()
            st = s["stats"]
            print(f"  帧={st['frames']} OK={st['ok']} NG={st['ng']} "
                  f"平均={st['avg_ms']}ms", flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        w.stop()
        srv.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
