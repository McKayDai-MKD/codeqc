"""Agent 主服务：HTTP API + 遥测 + 远程命令 + 升级入口。

设计要点（docs/REMOTE-OPS.md）：
1. **独立进程** —— 与检测主程序隔离。主程序崩了 Agent 还活着
2. **唯一对外入口** —— 只监听一个端口
3. **默认只监听局域网** —— 出厂绑定 127.0.0.1 或局域网地址，不监听 0.0.0.0（PROJECT.md C-3.2a）
4. **所有命令都记审计** —— 谁、何时、从哪来、做什么、结果
"""
from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

from ..config import PATHS, reboot as platform_reboot
from . import auth as _auth
from .diagnostics import collect_telemetry, log_tail
from .upgrade import UpgradeAgent

DEFAULT_PORT = 8770


class AuditLog:
    """审计日志。所有关键操作都写这里，不可关闭。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def write(self, action: str, result: str, detail: str = "", remote: str = "") -> None:
        rec = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "action": action,
            "result": result,
            "detail": detail[:500],
            "remote": remote,
        }
        line = json.dumps(rec, ensure_ascii=False)
        with self._lock:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        _append_stdout(f"[AUDIT] {action} {result} {detail[:80]}")


def _append_stdout(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


class AgentState:
    """Agent 的运行时状态，供各 handler 共享"""

    def __init__(self, root: str | Path, app_pid: int = 0, app_port: int = 0,
                 log_path: str = "", app_match: str = ""):
        self.root = Path(root)
        self.app_pid = app_pid
        self.app_port = app_port
        self.log_path = log_path
        self.app_match = app_match
        self.started_at = time.time()
        self.audit = AuditLog(self.root / "audit.log")
        self.upgrader = UpgradeAgent(self.root)
        self._detect_stats: dict = {}
        self.detect_lock = threading.Lock()
        # ★ 鉴权 token。由 run() 注入；直接构造 state 时为空表示不鉴权（仅测试用）。
        self.token: str = ""

    def set_detect_stats(self, stats: dict) -> None:
        """由检测主程序通过本地接口更新统计。只接受纯数值。"""
        allowed = {"detect_count_last_1h", "ng_rate_last_1h", "avg_ms_last_1h"}
        with self.detect_lock:
            for k, v in stats.items():
                if k in allowed and isinstance(v, (int, float)):
                    self._detect_stats[k] = v

    def get_detect_stats(self) -> dict:
        with self.detect_lock:
            return dict(self._detect_stats)


class Handler(BaseHTTPRequestHandler):
    state: AgentState = None          # 由工厂注入
    server_version = "codeqc-agent/0.1"

    # ── 工具 ──────────────────────────────────────────
    def _json(self, code: int, obj) -> None:
        body = json.dumps(obj, ensure_ascii=False, indent=1).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _text(self, code: int, s: str) -> None:
        body = s.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _remote(self) -> str:
        return self.client_address[0] if self.client_address else ""

    def _guard(self, method: str) -> bool:
        """统一鉴权。返回 True = 放行，False = 已回 401。

        ★ 放在 do_GET / do_POST 的最前面，而不是每个分支里各判一次。
          分支里判迟早会漏一个（新增接口最容易忘），
          而漏掉的那个恰好可能是 /api/upgrade。
        """
        st = self.state
        if not st.token:
            # 没配 token：只可能是本机直连或测试。本机放行，其余拒绝。
            if self._remote() in ("127.0.0.1", "::1", ""):
                return True
            self._json(403, {"ok": False,
                             "error": "agent 未配置 token，拒绝远程访问"})
            return False

        ok, why = _auth.check(
            method=method,
            path=self.path,
            headers=dict(self.headers),
            query=self.path.split("?", 1)[1] if "?" in self.path else "",
            token=st.token,
            remote=self._remote(),
        )
        if not ok:
            # ★ 鉴权失败要审计：谁、从哪来、试了什么。
            #   这是入侵检测的唯一线索。
            try:
                st.audit.write(f"auth_deny:{method}", "fail", why,
                               self._remote())
            except Exception:
                pass
            self._json(401, {"ok": False, "error": "未授权", "reason": why})
            return False
        return True

    def log_message(self, fmt, *args):
        # 不打印每个请求，太吵；只打关键操作（已在 AuditLog 里）
        pass

    # ── GET ───────────────────────────────────────────
    def do_GET(self):
        p = self.path.split("?")[0]
        st = self.state
        if not self._guard("GET"):
            return

        if p == "/api/health":
            self._json(200, {
                "ok": True,
                "agent_uptime_sec": int(time.time() - st.started_at),
                "version": st.upgrader.current_version(),
            })

        elif p == "/api/telemetry":
            self._json(200, collect_telemetry(
                app_pid=st.app_pid, app_port=st.app_port,
                detect_stats=st.get_detect_stats(), app_match=st.app_match))

        elif p == "/api/version":
            self._json(200, {
                "current": st.upgrader.current_version(),
                "previous": st.upgrader.previous_version(),
                "state": st.upgrader._read_state(),
            })

        elif p == "/api/logs":
            n = 50
            q = self.path.split("?")
            if len(q) > 1 and "lines=" in q[1]:
                try:
                    n = max(1, min(500, int(q[1].split("lines=")[1].split("&")[0])))
                except ValueError:
                    pass
            txt = log_tail(st.log_path, n) if st.log_path else "<未配置日志路径>"
            self._text(200, txt)

        elif p == "/api/diag":
            # 诊断包（第一版直接返回 JSON，不打包 zip）
            self._json(200, {
                "telemetry": collect_telemetry(st.app_pid, st.app_port, st.get_detect_stats(), st.app_match),
                "version": {
                    "current": st.upgrader.current_version(),
                    "previous": st.upgrader.previous_version(),
                },
                "log_tail": log_tail(st.log_path, 200) if st.log_path else "",
                "audit_tail": log_tail(str(st.audit.path), 100),
            })

        else:
            self._json(404, {"error": "not found", "path": p})

    # ── POST ──────────────────────────────────────────
    def do_POST(self):
        p = self.path.split("?")[0]
        st = self.state
        # ★ 鉴权必须在读 body 之前 ——
        #   否则未授权的人可以发一个 100MB 的 body 把内存灌爆。
        if not self._guard("POST"):
            return
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw) if raw else {}
        except Exception:
            body = {}

        if p == "/api/restart_app":
            # 重启检测主程序。Agent 自己不重启。
            if not st.app_pid:
                st.audit.write("restart_app", "fail", "未配置主程序 PID", self._remote())
                return self._json(400, {"ok": False, "error": "未配置主程序 PID"})
            ok, msg = _restart_process(st.app_pid)
            st.audit.write("restart_app", "ok" if ok else "fail", msg, self._remote())
            self._json(200 if ok else 500, {"ok": ok, "message": msg})

        elif p == "/api/reboot":
            st.audit.write("reboot", "accepted", "设备将重启", self._remote())
            ok, msg = platform_reboot()
            self._json(200 if ok else 500,
                       {"ok": ok, "message": msg,
                        "note": "命令返回后设备可能在数秒内断开"})
            # 延迟 1 秒再执行，确保响应发出去
            def _do_reboot():
                ok, msg = platform_reboot()
                st.audit.write("reboot", "ok" if ok else "fail", msg, "system")
            threading.Timer(1.0, _do_reboot).start()

        elif p == "/api/collect_diag":
            st.audit.write("collect_diag", "ok", "", self._remote())
            self._json(200, {
                "ok": True,
                "telemetry": collect_telemetry(st.app_pid, st.app_port, st.get_detect_stats(), st.app_match),
                "log_tail": log_tail(st.log_path, 200) if st.log_path else "",
            })

        elif p == "/api/stats":
            # 检测主程序推送统计
            st.set_detect_stats(body)
            self._json(200, {"ok": True})

        elif p == "/api/recover":
            # 启动或手动触发断电恢复
            r = st.upgrader.recover()
            st.audit.write("recover", "ok" if r.ok else "fail", r.message, self._remote())
            self._json(200, {"ok": r.ok, "message": r.message,
                             "rolled_back": r.rolled_back})

        elif p == "/api/upgrade":
            pkg = body.get("package")
            if not pkg:
                return self._json(400, {"ok": False, "error": "缺 package 参数"})
            r = st.upgrader.upgrade(pkg)
            st.audit.write("upgrade", "ok" if r.ok else "fail",
                           f"{r.from_version}->{r.to_version} {r.message}", self._remote())
            self._json(200, {
                "ok": r.ok, "message": r.message,
                "from": r.from_version, "to": r.to_version,
                "rolled_back": r.rolled_back, "elapsed_ms": r.elapsed_ms,
                "steps": r.steps,
            })

        elif p == "/api/rollback":
            r = st.upgrader.rollback()
            st.audit.write("rollback", "ok" if r.ok else "fail", r.message, self._remote())
            self._json(200, {"ok": r.ok, "message": r.message, "to": r.to_version})

        else:
            self._json(404, {"error": "not found", "path": p})


def _restart_process(pid: int) -> tuple[bool, str]:
    """重启指定 PID 的进程。这里只做最保守的：发 SIGTERM，由 systemd 拉起。"""
    try:
        if not Path(f"/proc/{pid}").exists():
            return False, f"进程 {pid} 不存在"
        os.kill(pid, 15)   # SIGTERM
        return True, f"已向 {pid} 发送 SIGTERM，等待 systemd 拉起"
    except PermissionError:
        return False, "无权限操作该进程"
    except Exception as e:
        return False, str(e)


def make_server(host: str, port: int, state: AgentState) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"state": state})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    return srv


def run(host: str = "127.0.0.1", port: int = DEFAULT_PORT,
        root: str | None = None, app_pid: int = 0, app_port: int = 0,
        log_path: str = "", app_match: str = "") -> None:
    state = AgentState(root=root, app_pid=app_pid, app_port=app_port,
                       log_path=log_path, app_match=app_match)

    # 确保日志目录存在（否则日志接口返回空）
    if log_path:
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)

    # 启动即做一次断电恢复
    r = state.upgrader.recover()
    _append_stdout(f"[BOOT] 断电恢复检查: {r.message}")

    # ── 鉴权与监听地址 ────────────────────────────────
    # ★ 顺序很重要：先定 token，再校验监听地址。
    #   反过来会出现"地址校验通过但 token 为空 → 谁都能重启"。
    token_path = Path(root or PATHS.root) / "agent-token"
    env_tok = os.environ.get("CODEQC_AGENT_TOKEN", "").strip()
    if env_tok:
        state.token = env_tok
        has_token = True
        _append_stdout("[BOOT] 使用环境变量里的 token")
    else:
        try:
            state.token = _auth.load_or_create_token(token_path)
            has_token = True
            _append_stdout(f"[BOOT] token 文件：{token_path}")
        except OSError as e:
            state.token = ""
            has_token = False
            _append_stdout(f"[WARN] token 生成失败：{e}")

    # 局域网访问必须有 token，否则拒绝启动。
    # ★ 不静默降级成 127.0.0.1：那样现场会以为"开放成功了"，
    #   实际上是上位机一直连不上，查半天。
    try:
        host = _auth.validate_bind(host, has_token)
    except _auth.AuthError as e:
        _append_stdout(f"[FATAL] {e}")
        raise SystemExit(2)

    srv = make_server(host, port, state)
    _append_stdout(f"[BOOT] Agent 监听 {host}:{port}  版本={state.upgrader.current_version()}")
    if host not in ("127.0.0.1", "localhost", "::1"):
        _append_stdout(f"[BOOT] 已开放局域网。写操作需带 token，"
                       f"只读接口（health/telemetry/version）匿名可访问")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        _append_stdout("[STOP] 收到中断，退出")
    finally:
        srv.server_close()


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--root", default=None,
                    help="安装根目录。默认从代码位置自动推导，也可用环境变量 CODEQC_ROOT")
    ap.add_argument("--app-pid", type=int, default=0)
    ap.add_argument("--app-port", type=int, default=0)
    ap.add_argument("--log", default="")
    ap.add_argument("--app-match", default="",
                    help="主程序命令行特征串，用于动态发现 PID")
    ap.add_argument("--allow-lan", action="store_true",
                    help="开放局域网访问（会自动要求 token）。"
                         "不加此参数时只监听 127.0.0.1")
    ap.add_argument("--token-file", default="",
                    help="token 文件路径，默认 <root>/agent-token")
    a = ap.parse_args()
    run(a.host, a.port, a.root or str(PATHS.root), a.app_pid, a.app_port,
        a.log or str(PATHS.logs / "app.log"), a.app_match)
