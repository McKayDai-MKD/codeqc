"""告警发送：发得出去、发不出去也不能拖累产线。

## 唯一红线

**发送失败绝不能影响产线。**

网络会断、SMTP 会超时、webhook 会 500。这些都必须是"告警没发出去"，
不是"检测停了"。现场一台机器一分钟 68 件，
一个 30 秒的 SMTP 超时就是 34 件没人检测。

所以这里的测试重点不是"能不能发成功"（那好测），
而是"发不出去的时候，调用方是不是依然瞬间返回"。
"""

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from codeqc.capabilities.alert_send import AlertSender, SenderConfig
from codeqc.capabilities.alerting import Alert, Severity


def _alert(key="k1", sev=Severity.WARNING, title="照明变暗 -20.8%"):
    now = time.time()
    return Alert(key=key, severity=sev, title=title,
                 detail="基线 210 → 现在 168", hint="先查光源",
                 first_seen=now, last_seen=now)


@pytest.fixture
def webhook():
    """本地假 webhook，记录收到的 payload。"""
    got = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length", 0))
            got.append(json.loads(self.rfile.read(n) or b"{}"))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    srv = HTTPServer(("127.0.0.1", 0), H)
    port = srv.server_port
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield port, got
    srv.shutdown()


# ── ★ 红线：不能阻塞调用方 ──────────────────────────────
def test_submit_returns_immediately(tmp_path):
    """★ submit 必须毫秒级返回，即使目标完全不可达。

    指向一个黑洞地址 + 10 秒超时。如果 submit 是同步的，
    这里会卡 10 秒以上 —— 产线上就是丢几十件。
    """
    cfg = SenderConfig(log_path=str(tmp_path / "a.jsonl"),
                       webhook_url="http://10.255.255.1:9/hook",
                       timeout=10.0, retries=1)
    s = AlertSender(cfg)
    t0 = time.perf_counter()
    s.submit([_alert()] * 5)
    dt = time.perf_counter() - t0
    assert dt < 0.2, f"submit 卡了 {dt:.2f}s —— 会拖住产线"


def test_queue_is_bounded(tmp_path):
    """队列满了要丢最旧的，不能无限堆积把内存吃光。

    ★ 断网时告警会一直发不出去。如果队列无界，
      跑一天就能把内存撑爆 —— 那时检测程序会崩，
      而崩掉的原因跟"告警发不出去"看起来毫无关系，极难排查。
    """
    s = AlertSender(SenderConfig(log_path=str(tmp_path / "a.jsonl")),
                    max_queue=3)
    for i in range(20):
        s.submit([_alert(key=f"k{i}")])
    assert s.pending() <= 3, f"队列涨到 {s.pending()}，没设上限"
    assert s.stats()["dropped"] > 0, "丢了的没记数"


# ── 本地日志：断网也有记录 ──────────────────────────────
def test_local_log_always_written(tmp_path):
    """★ 网络全断时本地日志照写 —— 这是事后能查的底线。"""
    p = str(tmp_path / "a.jsonl")
    s = AlertSender(SenderConfig(log_path=p,
                                webhook_url="http://10.255.255.1:9/x",
                                timeout=1.0, retries=0))
    s.start()
    s.submit([_alert()])
    time.sleep(2.5)
    s.stop()
    assert os.path.exists(p), "日志文件都没建"
    lines = open(p, encoding="utf-8").read().strip().split("\n")
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["title"] == "照明变暗 -20.8%"
    assert rec["severity"] == "warning"
    assert rec["key"] == "k1"


# ── webhook ─────────────────────────────────────────────
def test_webhook_delivers(tmp_path, webhook):
    """配了地址就真发出去。"""
    port, got = webhook
    s = AlertSender(SenderConfig(
        log_path=str(tmp_path / "a.jsonl"),
        webhook_url=f"http://127.0.0.1:{port}/hook"))
    s.start()
    s.submit([_alert()])
    for _ in range(40):
        if got:
            break
        time.sleep(0.1)
    s.stop()
    assert len(got) == 1, "webhook 没收到"
    assert got[0]["title"] == "照明变暗 -20.8%"


@pytest.mark.parametrize("url,kind", [
    ("https://oapi.dingtalk.com/robot/send?access_token=x", "dingtalk"),
    ("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x", "wecom"),
    ("https://open.feishu.cn/open-apis/bot/v2/hook/xxx", "feishu"),
    ("https://my-own-system.local/hook", "raw"),
])
def test_webhook_format_autodetect(url, kind):
    """三家群机器人的格式真的不一样，必须各自识别。

    ★ 用一套格式糊弄三家，结果是三家都不认，
      然后大家以为"webhook 功能坏了"。
      钉钉/企微用 msgtype，飞书用 msg_type —— 一个字之差。
    """
    s = AlertSender(SenderConfig(webhook_url=url))
    p = s._webhook_payload(_alert(), "文本")
    if kind == "feishu":
        assert p["msg_type"] == "text"
        assert "text" in p["content"] or "text" in p.get("content", {})
    elif kind in ("dingtalk", "wecom"):
        assert p["msgtype"] == "text"
        assert "content" in p["text"]
    else:
        assert p["key"] == "k1"
        assert p["severity"] == "warning"


def test_webhook_failure_recorded(tmp_path):
    """发失败要记下来，不能静默。

    ★ 配了 webhook 但一直失败，界面一切正常，
      人以为"出事会有人收到"，其实没人收到 ——
      这比压根没配更危险。
    """
    s = AlertSender(SenderConfig(
        log_path=str(tmp_path / "a.jsonl"),
        webhook_url="http://10.255.255.1:9/hook",
        timeout=0.5, retries=0))
    s.start()
    s.submit([_alert()])
    for _ in range(50):
        if s.stats()["failed"]:
            break
        time.sleep(0.1)
    s.stop()
    st = s.stats()
    assert st["failed"] >= 1, "失败了却没记"
    assert st["last_error"], "没记错误原因"


# ── 自检 ────────────────────────────────────────────────
def test_selftest_reports_per_channel(tmp_path, webhook):
    """通道自检要逐条给出通/不通。

    没有这个，现场只能等真出事才知道 webhook 配错了。
    """
    port, got = webhook
    s = AlertSender(SenderConfig(
        log_path=str(tmp_path / "a.jsonl"),
        webhook_url=f"http://127.0.0.1:{port}/hook"))
    r = s.test_channels()
    assert r["channels"]["log"] is True
    assert r["channels"]["webhook"] is True
    assert r["channels"]["email"] is False      # 没配
    assert r["ok"] is True


def test_selftest_reports_failure_reason(tmp_path):
    """自检失败要给出原因，不能只说"失败"。"""
    s = AlertSender(SenderConfig(
        log_path=str(tmp_path / "a.jsonl"),
        webhook_url="http://10.255.255.1:9/x",
        timeout=0.3, retries=0))
    r = s.test_channels()
    assert r["channels"]["webhook"] is False
    assert "webhook" in r["errors"]
    assert r["errors"]["webhook"]


# ── 配置 ────────────────────────────────────────────────
def test_only_log_still_works(tmp_path):
    """什么都不配也能用 —— 只写本地日志。"""
    p = str(tmp_path / "a.jsonl")
    s = AlertSender(SenderConfig(log_path=p))
    r = s.test_channels()
    assert r["channels"]["log"] is True
    assert s.stats()["webhook"] is False
    assert s.stats()["email"] is False


def test_no_config_no_crash(tmp_path):
    """完全空配置不能崩。"""
    s = AlertSender(SenderConfig())
    s.start()
    s.submit([_alert()])
    time.sleep(0.6)
    s.stop()
    assert s.stats()["failed"] == 0


# ── 集成：漂移告警会走到发送 ────────────────────────────
def test_drift_triggers_send(tmp_path, webhook):
    """漂移监控产生告警时要真的投给发送器。"""
    from codeqc.capabilities.drift import DriftMonitor
    from codeqc.capabilities.record import Record

    port, got = webhook
    GOOD = {"contrast_pcs": 0.84, "illumination_level": 210.0,
            "ocr_confidence": 0.93, "ink_density": 0.96,
            "edge_sharpness": 0.63, "stroke_continuity": 0.99,
            "barcode_grade": 3.9}
    r = Record()
    r.setup({"db_path": str(tmp_path / "t.db"),
             "batch_size": 20, "flush_ms": 200})
    for i in range(40):
        r.run({"ok": True, "text": f"G{i}", "metrics": GOOD}, {})
    r.flush()
    bp = str(tmp_path / "baseline.json")
    assert r.build_baseline(bp, limit=500)["ok"]

    sender = AlertSender(SenderConfig(
        log_path=str(tmp_path / "a.jsonl"),
        webhook_url=f"http://127.0.0.1:{port}/hook"))
    sender.start()

    m = DriftMonitor(baseline_path=bp, min_samples=20, window_sec=3600)
    m.sender = sender

    bad = dict(GOOD); bad["illumination_level"] = 160.0
    for i in range(80):
        r.run({"ok": True, "text": f"B{i}", "metrics": bad}, {})
    r.flush()
    out = m.check(r, force=True)
    assert out["alerts"], "先要产生告警"

    for _ in range(50):
        if got:
            break
        time.sleep(0.1)
    sender.stop()
    assert got, "告警没投给发送器"
