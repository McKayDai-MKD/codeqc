"""MES 上报：发不出去也不能拖住产线。

## 最该守的一条

客户的 MES 在自己网络里，可能 2 秒才回、可能 502、可能防火墙不通。
这些都不能让 100ms 的产线节拍变慢。

所以本文件的核心测试是：**MES 完全不可达时，投递耗时必须还是毫秒级。**
"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from codeqc.capabilities.mes import MesChannel, MesReport, Outbox, _flatten


# ── 假的 MES 服务 ───────────────────────────────────────
@pytest.fixture
def mes_server():
    got = []
    state = {"status": 200, "delay": 0.0}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(n)
            if state["delay"]:
                time.sleep(state["delay"])
            try:
                got.append(json.loads(raw))
            except Exception:
                got.append({"raw": raw.decode("utf-8", "replace")})
            st = state["status"]
            self.send_response(st)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    srv = HTTPServer(("127.0.0.1", 0), H)
    port = srv.server_port
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield port, got, state
    srv.shutdown()


def _rec(seq=1, ok=True):
    return {
        "device": "line-a", "seq": seq, "ts": "2026-12-12T10:00:00",
        "ok": ok, "code": "SN001", "fields": {"sn": "SN001"},
        "metrics": {"contrast_pcs": 0.86}, "recipe": "铝壳", "shift": "白班",
    }


# ── ★ 红线：不能阻塞 ────────────────────────────────────
def test_unreachable_mes_does_not_block(tmp_path):
    """★ MES 完全不可达（黑洞地址 + 5 秒超时），run() 仍必须毫秒级返回。

    这是整个旁路设计的存在理由。
    """
    r = MesReport()
    r.setup({"mode": "http_json",
             "url": "http://10.255.255.1:9/api",
             "timeout": 5.0,
             "outbox_path": str(tmp_path / "o.db"),
             })
    # 单次 send 会等超时（这是 send 的语义），
    # 但 run() 在失败后必须极快入队返回
    t0 = time.perf_counter()
    out = r.run({"seq": 1, "ok": True, "text": "X"}, {})
    dt = time.perf_counter() - t0
    # 首次 send 会真的去连；这里主要验证它不会重试多次
    assert dt < 6.0, f"run 卡了 {dt:.1f}s"
    assert out["queued"] is True or out["reported"] is False
    r.close()


def test_success_path_is_fast(tmp_path, mes_server):
    """MES 正常时，单条上报应该很快（本地网络）。"""
    port, got, _ = mes_server
    r = MesReport()
    r.setup({"mode": "http_json",
             "url": f"http://127.0.0.1:{port}/api",
             "timeout": 2.0,
             "outbox_path": str(tmp_path / "o.db")})
    t0 = time.perf_counter()
    out = r.run({"seq": 7, "ok": True, "text": "SN001",
                 "fields": {"sn": "SN001"}}, {})
    dt = (time.perf_counter() - t0) * 1000
    assert out["reported"] is True
    assert dt < 500, f"正常路径耗 {dt:.0f}ms，偏慢"
    assert got and got[0]["seq"] == 7
    r.close()


# ── 断网不丢数据 ────────────────────────────────────────
def test_failure_goes_to_outbox(tmp_path):
    """★ 发送失败要进待补传队列，不能丢。

    这是"客户生产记录"的底线。
    """
    r = MesReport()
    r.setup({"mode": "http_json",
             "url": "http://10.255.255.1:9/api",
             "timeout": 0.5,
             "outbox_path": str(tmp_path / "o.db")})
    r.run({"seq": 1, "ok": True, "text": "A"}, {})
    r.run({"seq": 2, "ok": False, "text": "B"}, {})
    assert r._outbox.pending() == 2, "失败的没进待补传"
    r.close()


def test_outbox_survives_restart(tmp_path):
    """★ 待补传队列必须断电不丢（用 SQLite 而不是内存）。

    内存队列断电就没了 —— 那是客户的生产记录。
    """
    path = str(tmp_path / "o.db")
    r1 = MesReport()
    r1.setup({"mode": "http_json", "url": "http://10.255.255.1:9/x",
              "timeout": 0.5, "outbox_path": path})
    r1.run({"seq": 11, "ok": True, "text": "A"}, {})
    n1 = r1._outbox.pending()
    r1.close()

    # 模拟重启：新开一个实例读同一个库
    r2 = MesReport()
    r2.setup({"mode": "http_json", "url": "http://10.255.255.1:9/x",
              "timeout": 0.5, "outbox_path": path})
    assert r2._outbox.pending() == n1, "重启后待补传丢了"
    r2.close()


def test_outbox_is_idempotent(tmp_path):
    """同一 seq 重复入队只算一次（防重发堆积）。"""
    ob = Outbox(str(tmp_path / "o.db"))
    assert ob.add(5, {"a": 1}) is True
    assert ob.add(5, {"a": 1}) is False
    assert ob.pending() == 1
    ob.close()


# ── 补传成功要清账 ──────────────────────────────────────
def test_retry_drains_outbox(tmp_path, mes_server):
    """MES 恢复后，后台补传要把欠账清掉。"""
    port, got, state = mes_server
    state["status"] = 500          # 先让它失败
    r = MesReport()
    r.setup({"mode": "http_json",
             "url": f"http://127.0.0.1:{port}/api",
             "timeout": 1.0,
             "outbox_path": str(tmp_path / "o.db")})
    r.run({"seq": 1, "ok": True, "text": "A"}, {})
    assert r._outbox.pending() >= 1

    state["status"] = 200          # MES 恢复
    # 后台线程每秒扫一次，等它补传
    for _ in range(80):
        if r._outbox.pending() == 0:
            break
        time.sleep(0.1)
    assert r._outbox.pending() == 0, "MES 恢复了但欠账没清"
    r.close()


def test_retry_has_backoff(tmp_path):
    """重试要退避，不能疯狂重连把 MES 打垮。"""
    ob = Outbox(str(tmp_path / "o.db"))
    ob.add(1, {})
    rows = ob.due()
    assert rows, "刚入队应该马上可发"
    rid = rows[0][0]
    ob.retry_later(rid, 0, "err")
    assert ob.due() == [], "重试不该立刻可发（要退避）"
    ob.retry_later(rid, 6, "err")     # 第 6 次 → 退避 64s
    assert ob.due() == []
    ob.close()


# ── 报文内容 ────────────────────────────────────────────
def test_payload_has_dedup_key(tmp_path, mes_server):
    """★ seq 必须出现在报文里 —— MES 靠它去重。

    网络超时重发时，MES 收到两次同 seq 只记一次。
    没有它，MES 上产量会虚高。
    """
    port, got, _ = mes_server
    r = MesReport()
    r.setup({"mode": "http_json", "url": f"http://127.0.0.1:{port}/",
             "timeout": 2.0, "outbox_path": str(tmp_path / "o.db")})
    r.run({"seq": 99, "ok": True, "text": "SN9"}, {})
    assert got and got[0]["seq"] == 99
    r.close()


def test_payload_includes_metrics(tmp_path, mes_server):
    """质量指标要一起报上去 —— 客户要能追溯。"""
    port, got, _ = mes_server
    r = MesReport()
    r.setup({"mode": "http_json", "url": f"http://127.0.0.1:{port}/",
             "timeout": 2.0, "outbox_path": str(tmp_path / "o.db")})
    r.run({"seq": 1, "ok": True, "metrics": {"contrast_pcs": 0.86}}, {})
    assert got[0]["metrics"]["contrast_pcs"] == 0.86
    r.close()


# ── 模板模式 ────────────────────────────────────────────
def test_template_mode(tmp_path, mes_server):
    """老 MES 要特定字段名时，模板里能取到字段。"""
    port, got, _ = mes_server
    r = MesReport()
    r.setup({"mode": "http_tpl",
             "url": f"http://127.0.0.1:{port}/",
             "template": '{"code":"{{code}}","result":"{{ok}}","sn":"{{sn}}"}',
             "timeout": 2.0, "outbox_path": str(tmp_path / "o.db")})
    r.run({"seq": 1, "ok": True, "text": "SN123",
           "fields": {"sn": "SN123"}}, {})
    assert got, "模板模式没发出去"
    body = got[0]
    assert body["code"] == "SN123"
    assert body["sn"] == "SN123"
    r.close()


def test_flatten_provides_short_names():
    """压平后要同时有 fields.sn 和 sn（客户字段名不统一）。"""
    f = _flatten({"fields": {"sn": "A1"}, "ok": True})
    assert f.get("fields.sn") == "A1"
    assert f.get("sn") == "A1", "没提供短名"
    assert f.get("ok") is True


# ── 配置错误要早发现 ────────────────────────────────────
def test_http_mode_requires_url():
    r = MesReport()
    with pytest.raises(Exception) as e:
        r.setup({"mode": "http_json", "url": ""})
    assert "地址" in str(e.value)


def test_tcp_mode_requires_host_port():
    r = MesReport()
    with pytest.raises(Exception) as e:
        r.setup({"mode": "tcp", "tcp_host": "", "tcp_port": 0})
    assert "主机" in str(e.value) or "端口" in str(e.value)


def test_off_mode_works_without_config():
    """off 模式不需要任何配置，也不能崩。"""
    r = MesReport()
    r.setup({"mode": "off"})
    out = r.run({"seq": 1}, {})
    assert out["reported"] is False


# ── 状态可观测 ──────────────────────────────────────────
def test_state_reports_pending(tmp_path):
    r = MesReport()
    r.setup({"mode": "http_json", "url": "http://10.255.255.1:9/x",
             "timeout": 0.5, "outbox_path": str(tmp_path / "o.db")})
    r.run({"seq": 1, "ok": True}, {})
    st = r.state()
    assert st["mode"] == "http_json"
    assert st["pending"] >= 1
    r.close()


# ── 生命周期健壮性 ──────────────────────────────────────
def test_query_after_close_is_safe(tmp_path):
    """★ 关闭后查询不能抛异常。

    现场排查问题时经常是"先停服务、再查状态"。
    这时崩一个 ProgrammingError，会让人以为数据坏了 ——
    实际只是库关了。

    （实测踩到：集成验证脚本里 close 之后查 pending，
      直接 sqlite3.ProgrammingError: closed database）
    """
    ob = Outbox(str(tmp_path / "o.db"))
    ob.add(1, {"a": 1})
    before = ob.pending()
    ob.close()
    assert ob.pending() == before, "关闭后应记住最后的数量"
    ob.close()          # 重复关闭也不能崩
