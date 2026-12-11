"""漂移监控：该判的时候判、不该报的时候不报、报完能自己消失。

## 为什么这组测试必须有

告警系统有三种典型退化，每一种都不报错、只是"安静地变没用"：

1. **报太多** → 人学会无视 → 真出事没人看
2. **报太少** → 漂到很严重才说 → 错过最佳处理时机
3. **不撤销** → 屏幕上挂着已经好了的问题 → 同样学会无视

这三种只能靠测试守：代码写得"能跑"，但阈值、窗口、恢复逻辑
偏一点，行为就完全不一样。
"""

import os
import time

import pytest

from codeqc.capabilities.drift import DriftMonitor
from codeqc.capabilities.record import Record

GOOD = {"contrast_pcs": 0.84, "edge_sharpness": 0.63,
        "stroke_continuity": 0.99, "ocr_confidence": 0.93,
        "illumination_level": 210.0, "barcode_grade": 3.9}


@pytest.fixture
def env(tmp_path):
    """干净库 + 已建好的基线。"""
    db = str(tmp_path / "t.db")
    r = Record()
    r.setup({"db_path": db, "batch_size": 20, "flush_ms": 200})
    for i in range(40):
        r.run({"ok": True, "text": f"G{i}", "metrics": GOOD}, {})
    r.flush()
    bp = str(tmp_path / "baseline.json")
    res = r.build_baseline(bp, limit=500)
    assert res["ok"], res.get("note")
    m = DriftMonitor(baseline_path=bp, min_samples=20, window_sec=3600)
    return r, m


def _feed(r, n, metrics):
    for i in range(n):
        r.run({"ok": True, "text": f"X{i}", "metrics": metrics}, {})
    r.flush()


# ── 不该报的时候不报 ────────────────────────────────────
def test_no_alerts_when_stable(env):
    """指标没变就不该有告警 —— 这是最基本的要求。"""
    r, m = env
    _feed(r, 40, GOOD)
    out = m.check(r, force=True)
    assert out["checked"]
    assert out["drifts"] == [], f"稳定数据报出了漂移：{out['drifts']}"
    assert out["alerts"] == []
    assert not m.box.active


def test_small_jitter_not_reported(env):
    """小幅抖动不能报 —— 否则操作工三天就学会无视通知。

    ±2% 的随机波动在实机上很常见，不该触发任何告警。
    """
    r, m = env
    jitter = dict(GOOD)
    jitter["contrast_pcs"] = 0.84 * 1.02      # +2%，远低于 12% 容差
    _feed(r, 40, jitter)
    out = m.check(r, force=True)
    assert out["drifts"] == [], f"2% 抖动被当成漂移：{out['drifts']}"


# ── 该报的时候要报 ──────────────────────────────────────
def test_reports_real_drift(env):
    """明显劣化必须报出来，且方向、严重度要对。"""
    r, m = env
    bad = dict(GOOD)
    bad["contrast_pcs"] = 0.62                 # -26%，远超 12% 容差
    _feed(r, 60, bad)
    out = m.check(r, force=True)
    keys = [d["key"] for d in out["drifts"]]
    assert "contrast_pcs" in keys, f"明显的对比度劣化没报：{keys}"
    d = [x for x in out["drifts"] if x["key"] == "contrast_pcs"][0]
    # ★ 注意幅度不是 -26%：判的是**最近一批的均值**，
    #   而窗口里混着建基线用的 40 件良品（0.84）和 60 件劣化（0.62），
    #   均值约 0.708 → 漂移约 -15.7%。
    #   这是设计如此：单件波动不该触发告警，只有整体下移才报。
    assert d["drift"] < -0.10, f"漂移方向或幅度不对：{d['drift']}"
    assert d["severity"] in ("medium", "high")


def test_equipment_drift_reported(env):
    """照明变暗要报 —— 它通常意味着光源老化，不是产品质量问题。

    这个指标的价值在于「提前发现设备该维护了」，
    不报等于丢掉了这个能力。
    """
    r, m = env
    bad = dict(GOOD)
    bad["illumination_level"] = 165.0          # -21%，超 15% 容差
    # ★ 只喂 60 件就该报 —— 靠的是"短窗（最近 N 件）"判据。
    #   如果只按小时均值判，这 60 件会被建基线用的 40 件良品稀释成 -12.6%，
    #   低于 15% 容差 → 漏报，要几百件之后才报得出来，
    #   那时候已经出了一大批不合格品。
    _feed(r, 60, bad)
    out = m.check(r, force=True)
    assert any(d["key"] == "illumination_level" for d in out["drifts"]), \
        f"照明下降没报：{[d['key'] for d in out['drifts']]}"


def test_alert_has_actionable_hint(env):
    """告警必须带"先查哪里" —— 只说"漂了"等于没说。"""
    r, m = env
    bad = dict(GOOD)
    bad["contrast_pcs"] = 0.60
    _feed(r, 60, bad)
    out = m.check(r, force=True)
    assert out["alerts"], "没有形成告警"
    for a in out["alerts"]:
        assert a.get("hint"), f"{a['title']} 没有排查提示"


# ── 恢复 ────────────────────────────────────────────────
def test_alert_clears_when_recovered(env):
    """指标恢复后 active 必须清空。

    ★ 这条最重要：不撤销的告警会一直挂在屏幕上，
      人就再也不看了 —— 和没有告警系统一样。
    """
    r, m = env
    bad = dict(GOOD)
    bad["contrast_pcs"] = 0.60
    _feed(r, 60, bad)
    out = m.check(r, force=True)
    assert m.box.active, "先得产生告警"

    # 恢复到良品水平，且样本量足够把窗口内的劣化数据稀释掉
    _feed(r, 400, GOOD)
    m.window_sec = 60          # 只看最近 1 分钟，排除早期的劣化样本
    m._last_check = 0
    out = m.check(r, force=True)
    assert out["drifts"] == [], f"恢复后仍在报：{out['drifts']}"
    assert not m.box.active, f"恢复后告警没撤销：{list(m.box.active)}"


def test_recovery_produces_notification(env):
    """恢复时要产生一条"已恢复"，让人知道问题过去了。"""
    r, m = env
    bad = dict(GOOD)
    bad["contrast_pcs"] = 0.60
    _feed(r, 60, bad)
    m.check(r, force=True)

    _feed(r, 400, GOOD)
    m.window_sec = 60
    m._last_check = 0
    out = m.check(r, force=True)
    rec = [a for a in out.get("alerts", []) if not a.get("active", True)]
    assert rec, "恢复时没有产生恢复通知"


# ── 去重与限流 ──────────────────────────────────────────
def test_same_drift_not_repeated(env):
    """同一个问题反复出现时只算一条，不刷屏。"""
    r, m = env
    bad = dict(GOOD)
    bad["contrast_pcs"] = 0.60
    _feed(r, 60, bad)
    first = m.check(r, force=True)
    n_first = len(first["alerts"])

    for _ in range(3):
        _feed(r, 30, bad)
        again = m.check(r, force=True, )
    # 后续不该再有新告警（只累加 count）
    assert len(again["alerts"]) <= n_first
    assert len(m.box.active) <= n_first


# ── 节流 ────────────────────────────────────────────────
def test_skips_until_enough_samples(env):
    """样本不够时不判 —— 拿几件的数据比基线没有统计意义。"""
    r, m = env
    m.min_samples = 100
    m._last_check = time.time()      # 刚判过，计时器从此刻起
    _feed(r, 5, GOOD)
    out = m.check(r, now=time.time() + 1)
    assert not out["checked"], "样本远不够却判了"
    assert out.get("reason") == "not_enough"


def test_force_bypasses_throttle(env):
    """force=True 要能立即判，给人"现在查一次"用。"""
    r, m = env
    m.min_samples = 1000
    m._last_check = time.time()
    out = m.check(r, force=True)
    assert out["checked"], "强制检查没生效"


def test_no_baseline_means_no_check(tmp_path):
    """没有基线时不做判断，且要给出原因而不是静默。"""
    db = str(tmp_path / "t.db")
    r = Record()
    r.setup({"db_path": db, "batch_size": 20, "flush_ms": 200})
    _feed(r, 30, GOOD)
    m = DriftMonitor(baseline_path=str(tmp_path / "nope.json"))
    out = m.check(r, force=True)
    assert not out["checked"]
    assert out.get("reason") == "no_baseline"


# ── 基线热更新 ──────────────────────────────────────────
def test_baseline_reloaded_after_rebuild(env, tmp_path):
    """重建基线后监控要立刻用新基线。

    ★ 缓存住旧基线会让人以为"建了没用"，然后不再信这个功能。
    """
    r, m = env
    bad = dict(GOOD)
    bad["contrast_pcs"] = 0.60
    _feed(r, 60, bad)
    out1 = m.check(r, force=True)
    assert out1["drifts"], "先要有漂移"

    # 把「劣化后的值」当成新基线（模拟现场重新定标）
    bp = str(tmp_path / "baseline.json")
    tmp = Record()
    tmp.setup({"db_path": str(tmp_path / "tmp.db"), "batch_size": 20, "flush_ms": 200})
    _feed(tmp, 60, bad)
    tmp.build_baseline(bp, limit=500)

    m.reload_baseline()
    # ★ 重新定标后仍可能报小幅漂移：窗口里还混着建基线用的良品数据。
    #   这里验的是"用的是新基线"——若还用旧基线，漂移会是 -20% 量级；
    #   用新基线后应该是 +15% 量级（旧良品相对新基线偏高）。
    out2 = m.check(r, force=True)
    d2 = [x for x in out2["drifts"] if x["key"] == "contrast_pcs"]
    if d2:
        assert d2[0]["drift"] > 0, (
            f"重新定标后方向应反过来（旧良品相对新基线偏高），"
            f"实际 {d2[0]['drift']} —— 说明还在用旧基线")
        assert abs(d2[0]["drift"]) < 0.35, "幅度太大，可能是旧基线"


# ── snapshot ────────────────────────────────────────────
def test_snapshot_has_available_flag(env):
    """snapshot 必须自带 available。

    ★ 回归：之前 available 由调用方补，而演示桩直接返回 snapshot()，
      前端读不到就判成不可用 —— 徽标永远不出现，且接口本身没问题，
      排查时容易怀疑错方向。
    """
    r, m = env
    s = m.snapshot()
    assert s.get("available") is True
    assert s["has_baseline"] is True
    assert "active" in s and "active_count" in s


def test_snapshot_counts_critical(env):
    """严重数要单独给，徽标文案依赖它。"""
    r, m = env
    bad = dict(GOOD)
    bad["contrast_pcs"] = 0.40      # 远超 2 倍容差 → high
    _feed(r, 60, bad)
    m.check(r, force=True)
    s = m.snapshot()
    assert s["active_count"] >= 1
    assert s["critical_count"] >= 1, f"没有识别出严重项：{s['active']}"


def test_ack_does_not_hide_active(env):
    """"我看到了"只记录，不能把 active 撤掉。

    ★ 确认做成"眼不见为净"是告警系统最常见的退化：
      人点一下就消失，指标还在漂，但没人再被打扰。
    """
    r, m = env
    bad = dict(GOOD)
    bad["contrast_pcs"] = 0.60
    _feed(r, 60, bad)
    m.check(r, force=True)
    key = list(m.box.active)[0]
    assert m.acknowledge(key)
    assert key in m.box.active, "确认后 active 被撤掉了 —— 指标还在漂就被藏起来了"


# ── 短窗：抓突变 ────────────────────────────────────────
def test_short_window_catches_sudden_drop(env):
    """光源突然变暗时，几十件内就该报，不能等几百件。

    ★ 这是"双尺度"的存在意义：
      窗口均值稳但迟钝，短窗灵敏但会抖。
      两者取更差的那个，才既灵敏又不吵。
      如果只留窗口均值，这条会失败（-12.6% < 15% 容差）。
    """
    r, m = env
    bad = dict(GOOD)
    bad["illumination_level"] = 165.0        # 相对基线 -21%
    _feed(r, 60, bad)                         # 只喂 60 件
    out = m.check(r, force=True)
    assert any(d["key"] == "illumination_level" for d in out["drifts"]), (
        f"60 件内没抓到光源衰减：{[d['key'] for d in out['drifts']]}")


def test_short_window_marks_scale(env):
    """短窗判出来的要标 scale=short，便于排查"为什么这次报得早"。"""
    r, m = env
    bad = dict(GOOD)
    bad["illumination_level"] = 160.0
    _feed(r, 60, bad)
    out = m.check(r, force=True)
    d = [x for x in out["drifts"] if x["key"] == "illumination_level"]
    assert d, "没报"
    assert d[0].get("scale") == "short", (
        f"短窗项没标 scale：{d[0]}")


def test_metric_recent_n_ignores_grades(env):
    """短窗取均值时也要排除等级项。"""
    r, _ = env
    r.run({"ok": True, "text": "Z",
           "metrics": {"contrast_pcs": 0.84},
           "metric_grades": {"contrast_pcs": 4.0}}, {})
    r.flush()
    v = r.metric_recent_n(10)
    assert "contrast_pcs" in v
    assert "contrast_pcs_grade" not in v


def test_metric_recent_n_barcode_included(env):
    """barcode_grade 是指标，短窗均值里必须有它（不能又被当等级排除）。"""
    r, _ = env
    v = r.metric_recent_n(10)
    assert "barcode_grade" in v, "barcode_grade 被误排除了"


# ── ★ 节流必须真的生效（性能相关） ───────────────────────
def test_throttle_actually_skips(env):
    """判过一次后，没有新数据就不该再判。

    ★ 2026-12-11 实测踩到两个错，叠起来让节流完全失效：
      1. count_since 查的是小时聚合表 → 传当前时刻也返回整小时的总数，
         "没有新数据"被算成"有 100 件新数据"。
      2. since 用 min(last_check, now-window) → 起点永远是窗口开头，
         每次都能数到全部历史。
      结果：**每一帧都全量判定**。功能上没错，但产线上是持续开销，
      而且性能测试会得出"每次 0.7ms"的错误结论（其实该更少）。
    """
    r, m = env
    m.min_samples = 20
    m.window_sec = 1800
    m.max_wait_sec = 300

    assert m.check(r)["checked"] is True, "第一次该判"
    # 没有新数据 → 必须跳过
    out = m.check(r)
    assert not out["checked"], "没有新数据却判了 —— 节流失效"
    assert out.get("reason") == "not_enough"


def test_throttle_waits_for_min_samples(env):
    """新增件数不够就不判，够了才判。"""
    r, m = env
    m.min_samples = 20
    m.max_wait_sec = 300
    m.check(r)

    _feed(r, 5, GOOD)
    assert not m.check(r)["checked"], "只新增 5 件就判了（阈值 20）"

    _feed(r, 25, GOOD)
    assert m.check(r)["checked"], "累计 30 件够了却没判"


def test_count_since_uses_precise_timestamp(env):
    """count_since 必须按 ts 精确计数，不能按小时桶。

    ★ 按小时桶时，传"当前时刻"会返回整小时的总数，
      这是节流失效的第一个原因。
    """
    import time as _t
    r, _ = env
    now = _t.time()
    assert r.count_since(now) == 0, (
        f"传当前时刻应返回 0，实际 {r.count_since(now)} —— 又按小时桶算了")
