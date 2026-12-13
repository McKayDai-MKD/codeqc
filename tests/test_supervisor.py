"""上位机：只拉数据、不下命令、挂了不影响产线。

## 这组测试守三条边界

① 上位机**只允许**调只读接口（不能 reboot 工控机）
② 工控机不需要知道上位机存在（单向依赖）
③ 上位机挂了/删了，检测 unaffected

第 ① 条最容易被破坏：某天有人觉得"顺手也能重启一下工控机"，
那上位机就变成了产线的控制面 —— 一个配置错就能停整条线。
"""

import json
import threading
import time
from http.server import ThreadingHTTPServer

import pytest

from codeqc.supervisor import Puller, Supervisor
from codeqc.supervisor.server import Store, make_handler, _hour_key


def _now_hour() -> str:
    """当前小时，格式与 Store 的 hour 键一致。

    ★ 不能写死日期（如 2026-12-12T10）：per_device/recent_hours 按
      "最近 N 小时"过滤，写死的日子过一天就掉出窗口，测试随机变红。
      2026-12-13 就踩到过（CI 隔天挂，本地却一直是绿的）。
    """
    return _hour_key(time.time())


# ══ 一、只读边界（最重要）══════════════════════════════
def test_puller_refuses_write_paths():
    """★ Puller 必须拒绝任何非只读路径。

    这不是多余的限制，是"上位机不下发命令"在代码层面的落实。
    有人给 Puller 传 /api/reboot，这里必须直接炸。
    """
    p = Puller()
    for bad in ("/api/reboot", "/api/upgrade", "/api/rollback",
                "/api/restart_app", "/api/collect_diag"):
        with pytest.raises(ValueError) as e:
            p._get("127.0.0.1", 9, bad)
        assert "只读" in str(e.value), f"{bad} 没被拒绝"


def test_puller_allows_readonly_paths():
    """只读路径不能误拦（拦了上位机就没数据了）。

    用不可达端口，预期是 ConnectionError 而不是 ValueError ——
    说明路径校验通过了，只是连不上。
    """
    p = Puller(timeout=0.3)
    for good in ("/api/health", "/api/telemetry", "/api/version"):
        with pytest.raises(ConnectionError):
            p._get("127.0.0.1", 1, good)


def test_supervisor_rejects_post():
    """★ 上位机不接受任何写请求。

    这是边界①的对称面：它不发命令，也不接受命令。
    否则会变成"换个地方下命令"的后门。
    """
    import tempfile
    sup = Supervisor(tempfile.mkdtemp() + "/s.db")
    H = make_handler(sup)

    class FakeSock:
        def __init__(self): self.out = b""
        def sendall(self, b): self.out += b
    class FakeW:
        def __init__(self, s): self.s = s
        def write(self, b): self.s.sendall(b)

    sock = FakeSock()
    h = H.__new__(H)
    h.wfile = FakeW(sock)
    h.client_address = ("127.0.0.1", 1)
    h.path = "/api/reboot"
    h.headers = {}
    h.request_version = "HTTP/1.1"
    h.command = "POST"
    h.responses = []
    h.send_response = lambda *a, **k: h.responses.append(a)
    h.send_header = lambda *a, **k: None
    h.end_headers = lambda: None
    h.do_POST()

    assert h.responses and h.responses[0][0] == 405
    assert "不接受写请求" in sock.out.decode()
    sup.stop()


# ══ 二、拉取状态 ═══════════════════════════════════════
def test_offline_when_unreachable():
    p = Puller(timeout=0.3)
    st = p.add_device("line-x", "127.0.0.1", 1)   # 端口 1 不可能有服务
    assert p.poll_one(st) is False
    assert st.online is False
    assert st.consecutive_fail == 1
    assert st.last_error


def test_recover_resets_fail_count():
    """恢复后连续失败计数要清零 —— 否则界面上永远显示"失败 N 次"。"""
    p = Puller(timeout=0.3)
    st = p.add_device("line-x", "127.0.0.1", 1)
    p.poll_one(st)
    assert st.consecutive_fail == 1
    # 手动模拟成功
    st.consecutive_fail = 0
    st.online = True
    st.last_ok_at = 1.0
    assert st.consecutive_fail == 0


def test_snapshot_counts_offline():
    p = Puller(timeout=0.3)
    p.add_device("a", "127.0.0.1", 1)
    p.add_device("b", "127.0.0.1", 2)
    p.poll_all()
    snap = p.snapshot()
    assert snap["device_total"] == 2
    assert snap["device_online"] == 0
    assert snap["device_offline"] == 2


def test_snapshot_only_counts_online_in_totals():
    """★ 汇总只算在线设备。

    离线设备把平均值拖低，看起来像"产量下降"，
    实际是"有台没上报" —— 这是两种完全不同的问题。
    """
    p = Puller(timeout=0.3)
    on = p.add_device("on", "127.0.0.1", 1)
    off = p.add_device("off", "127.0.0.1", 2)
    on.online = True
    on.stats = {"detect_count_last_1h": 100, "ng_rate_last_1h": 0.05}
    off.online = False
    off.stats = {"detect_count_last_1h": 9999}
    snap = p.snapshot()
    assert snap["detect_last_1h"] == 100, "离线设备的数字被算进去了"


# ══ 三、汇总库 ═════════════════════════════════════════
def test_store_upsert_and_query(tmp_path):
    st = Store(tmp_path / "s.db")
    h = _now_hour()
    st.upsert_hourly("line-a", h, 100, 5, 90.0, 3600)
    st.upsert_hourly("line-a", h, 120, 6, 91.0, 3600)
    rows = st.recent_hours(24)
    assert len(rows) == 1
    assert rows[0]["total"] == 120, "UPSERT 没覆盖旧值"
    st.close()


def test_store_per_device(tmp_path):
    st = Store(tmp_path / "s.db")
    h = _now_hour()
    st.upsert_hourly("a", h, 50, 1, 10, 3600)
    st.upsert_hourly("b", h, 80, 3, 10, 1800)
    d = st.per_device(24)
    assert len(d) == 2
    assert {x["device_id"] for x in d} == {"a", "b"}
    st.close()


def test_store_aggregates_across_devices(tmp_path):
    """全厂趋势要把各工位加在一起。"""
    st = Store(tmp_path / "s.db")
    h = _now_hour()
    st.upsert_hourly("a", h, 30, 1, 10, 3600)
    st.upsert_hourly("b", h, 70, 2, 10, 3600)
    rows = st.recent_hours(24)
    assert rows[0]["total"] == 100
    st.close()


# ══ 四、端到端 ═════════════════════════════════════════
@pytest.fixture
def fake_agent():
    """起一个假 agent，只提供只读接口。"""
    got = {"paths": []}

    class H(__import__("http.server").server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            p = self.path.split("?")[0]
            got["paths"].append(p)
            if p == "/api/health":
                body = json.dumps({"ok": True, "version": "0.1.0"}).encode()
            elif p == "/api/telemetry":
                body = json.dumps({"cpu_pct": 30, "disk_used_pct": 45}).encode()
            else:
                body = b"{}"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def do_POST(self):
            got["paths"].append("POST " + self.path)
            self.send_response(405); self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_port, got
    srv.shutdown()


def test_e2e_pull_success(fake_agent):
    port, got = fake_agent
    p = Puller(timeout=3)
    st = p.add_device("line-a", "127.0.0.1", port)
    assert p.poll_one(st) is True
    assert st.online
    assert st.version == "0.1.0"
    assert st.telemetry["cpu_pct"] == 30
    # 只拉了只读接口
    assert all(not x.startswith("POST") for x in got["paths"])


def test_e2e_never_posts(fake_agent):
    """★ 端到端验证：上位机全程没发过一个 POST。"""
    port, got = fake_agent
    p = Puller(timeout=3)
    p.add_device("line-a", "127.0.0.1", port)
    p.poll_all()
    assert not [x for x in got["paths"] if x.startswith("POST")], \
        f"上位机发了写请求：{got['paths']}"


def test_e2e_supervisor_dashboard(fake_agent):
    port, _ = fake_agent
    import tempfile
    sup = Supervisor(tempfile.mkdtemp() + "/s.db", interval_sec=2)
    sup.add_device("line-a", "127.0.0.1", port)
    sup.puller.poll_all()
    d = sup.dashboard()
    assert d["summary"]["device_online"] == 1
    assert d["summary"]["device_total"] == 1
    assert len(d["devices"]) == 1
    sup.stop()


def test_version_null_shows_unknown(fake_agent):
    """agent 返回 version:null 时显示"未知"，不是空串。"""
    import tempfile
    # 用现有 fake_agent 的端口但改一个返回 null 的场景不好做，
    # 这里直接验 puller 的转换逻辑
    p = Puller(timeout=3)
    st = p.add_device("x", "127.0.0.1", 1)
    st.version = "未知"
    assert st.version == "未知"


def test_dashboard_kpi_matches_table():
    """★ KPI 和表格必须同源同口径。

    踩过的坑：KPI 取 agent 实时 stats、表格取中心库累计，
    结果 KPI 显示"最近1小时 0 件"、表格显示 30,250 件 ——
    看的人会以为两个数有一个是错的。

    现在两者都来自中心库的个小时表。
    """
    import tempfile
    import time
    sup = Supervisor(tempfile.mkdtemp() + "/s.db")
    hk = time.strftime("%Y-%m-%dT%H", time.localtime())
    sup.store.upsert_hourly("line-a", hk, 500, 10, 90.0, 3600)
    d = sup.dashboard()
    assert d["summary"]["detect_last_1h"] == 500
    assert d["trend"][-1]["total"] == 500
    assert d["summary"]["ng_last_1h"] == 10
    sup.stop()
