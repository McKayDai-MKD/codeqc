"""告警模块测试。

锁住的都是"会让人无视告警"的错误：
- 同一问题重复发（一晚几百条 → 人学会无视）
- 恢复后不通知（人不知道还要不要管）
- 超限时把告警丢掉（让人以为没事）
- 断网时本地也看不到（产线断网是常态）
"""

import time

import pytest

from codeqc.capabilities.alerting import (
    OFFLINE_SAFE, ROUTING, Alert, AlertBox, Channel, Severity, route,
)


def _drift(key="illumination_level", drift=-0.25, severity="medium", hint="先查光源"):
    return {"key": key, "baseline": 212.0, "current": 159.0,
            "drift": drift, "allowed": 0.15, "severity": severity, "hint": hint}


# ── 去重：这是最重要的一条 ──────────────────────────────
def test_same_problem_does_not_repeat_within_window():
    """同一个问题反复出现，只发一次。

    ★ 这是告警系统最容易犯的错：每帧都报一次，一晚上几百条通知，
      人就学会无视了 —— 这比不报警更糟。
    """
    box = AlertBox()
    t = 1000.0
    first = box.feed([_drift()], now=t)
    assert len(first) == 1

    for i in range(1, 50):           # 后面 49 次
        again = box.feed([_drift()], now=t + i * 10)
        assert again == [], f"第 {i+1} 次不该重复发"

    a = box.active["illumination_level"]
    assert a.count == 50, "重复次数要累加，只是不发通知"


def test_repeats_after_window_do_fire_again():
    """超过去重窗口后允许再发一次 —— 否则问题一直没好也没人知道。"""
    box = AlertBox()
    box.feed([_drift()], now=1000.0)
    later = box.feed([_drift()], now=1000.0 + 3700)   # 超过 1 小时
    assert len(later) == 1


def test_different_problems_both_fire():
    box = AlertBox()
    out = box.feed([_drift("illumination_level"), _drift("position_offset")], now=1000.0)
    assert len(out) == 2


# ── 恢复 ────────────────────────────────────────────────
def test_recovery_generates_notice():
    """问题消失要发恢复通知，否则人不知道还要不要管。"""
    box = AlertBox()
    box.feed([_drift()], now=1000.0)
    rec = box.feed([], now=1200.0)
    assert len(rec) == 1
    assert rec[0].active is False
    assert "已恢复" in rec[0].title
    assert "illumination_level" not in box.active


def test_recovery_only_once():
    box = AlertBox()
    box.feed([_drift()], now=1000.0)
    box.feed([], now=1100.0)          # 恢复
    again = box.feed([], now=1200.0)  # 再喂空
    assert again == [], "恢复只该通知一次"


# ── 限流 ────────────────────────────────────────────────
def test_rate_limit_merges_not_drops():
    """超过每小时上限时，**合并**而不是丢弃。

    ★ 丢掉会让人以为没事，合并会让人知道"有情况而且很多"。
    """
    box = AlertBox(rate_limit_per_hour=5)
    drifts = [_drift(f"metric{i}") for i in range(12)]
    out = box.feed(drifts, now=1000.0)
    assert len(out) == 6, "5 条 + 1 条汇总"
    assert any("合并" in a.title for a in out), out


def test_rate_limit_recovers_next_hour():
    """限流按小时滑动窗口，过期即恢复额度。

    ★ 顺带锁住"新告警优先于恢复通知"：这里 a0..a9 全部消失会生成 10 条
      恢复通知，若它们占用额度，b0/b1 两条新告警就会被挤掉。
      新问题永远比"老问题好了"更该占额度。
    """
    box = AlertBox(rate_limit_per_hour=3)
    box.feed([_drift(f"a{i}") for i in range(10)], now=1000.0)
    out = box.feed([_drift(f"b{i}") for i in range(2)], now=1000.0 + 3700)
    titles = [a.title for a in out]
    assert any(t.startswith("b0") for t in titles), f"新告警被挤掉了：{titles}"
    assert any(t.startswith("b1") for t in titles), f"新告警被挤掉了：{titles}"


# ── 通道路由：断网也必须能看到 ──────────────────────────
def test_offline_safe_channels_always_present():
    """断网时至少要有本地日志和屏幕横幅。

    产线断网是常态，不能因为发不出去就什么都看不到。
    """
    a = Alert("k", Severity.CRITICAL, "测试")
    channels = route(a, reachable=set())        # 一个通道都不可用
    assert Channel.LOG in channels, "断网必须有本地日志"
    assert all(c in OFFLINE_SAFE for c in channels), channels


def test_critical_goes_to_more_channels_than_info():
    crit = route(Alert("k", Severity.CRITICAL, "x"))
    info = route(Alert("k", Severity.INFO, "x"))
    assert len(crit) > len(info)
    assert Channel.EMAIL in crit
    assert Channel.EMAIL not in info


def test_webhook_failure_does_not_block_log():
    """网络通道不可用时，本地通道仍然在 —— 互不影响。"""
    a = Alert("k", Severity.WARNING, "x")
    with_net = route(a, reachable={Channel.LOG, Channel.SCREEN, Channel.WEBHOOK})
    without = route(a, reachable={Channel.LOG, Channel.SCREEN})
    assert Channel.WEBHOOK in with_net
    assert Channel.WEBHOOK not in without
    assert Channel.LOG in without and Channel.SCREEN in without


# ── 渲染与落盘 ──────────────────────────────────────────
def test_render_includes_hint():
    a = Alert("k", Severity.WARNING, "照明变暗 -25.0%", hint="先查光源")
    s = a.render()
    assert "照明变暗" in s
    assert "先查" in s and "光源" in s, "告警必须带'先查哪里'"


def test_title_shows_drift_percent():
    box = AlertBox()
    out = box.feed([_drift(drift=-0.253)], now=1000.0)
    assert "-25" in out[0].title


def test_append_log_writes_lines(tmp_path):
    box = AlertBox()
    out = box.feed([_drift()], now=time.time())
    p = tmp_path / "alerts.log"
    box.append_log(out, p)
    assert p.exists()
    text = p.read_text(encoding="utf-8")
    assert "WARNING" in text or "CRITICAL" in text
    assert "先查" in text


def test_save_snapshot(tmp_path):
    box = AlertBox()
    box.feed([_drift()], now=1000.0)
    p = tmp_path / "state.json"
    box.save(p)
    import json
    d = json.loads(p.read_text(encoding="utf-8"))
    assert "illumination_level" in d["active"]
    assert d["active"]["illumination_level"]["count"] == 1


# ── 设计约束 ────────────────────────────────────────────
def test_every_severity_has_offline_channel():
    """任何级别都必须有不依赖网络的通道。"""
    for sev in Severity:
        chans = set(ROUTING[sev])
        assert chans & OFFLINE_SAFE, f"{sev} 缺少离线通道"


def test_alert_key_has_no_timestamp():
    """key 不能带时间戳 —— 否则去重失效。"""
    box = AlertBox()
    box.feed([_drift()], now=1000.0)
    k = list(box.active)[0]
    assert k == "illumination_level"
    assert not any(c.isdigit() and len(k) > 20 for c in k)
