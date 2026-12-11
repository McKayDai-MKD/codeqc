"""一键建基线：只取良品、样本不足就说、失败不破坏旧基线。

## 为什么这组测试重要

基线是「什么是正常」的定义。建错基线比没有基线更危险：

- 混进不良品 → 基线被拉低 → **之后真出问题也报不出来**（假正常）
- 样本不足硬建 → 分位数算不准 → 天天误报 → 操作工学会无视告警
- 建失败却把旧基线覆盖掉 → 连退回去的机会都没有

这三条都不会让程序崩，只会让系统"看起来在工作"。
"""

import json
import os

import pytest

from codeqc.capabilities.record import Record
from codeqc.engine.ui_server import UiState


class _FakeWorker:
    pass


@pytest.fixture
def env(tmp_path):
    """(record, ui_state) —— 干净的库和基线目录。"""
    db = str(tmp_path / "t.db")
    r = Record()
    r.setup({"db_path": db, "batch_size": 10, "flush_ms": 200})
    st = UiState.__new__(UiState)
    st.worker = _FakeWorker()
    st.web_dir = None
    st.record = None
    st.drift = None      # 惰性创建，但属性必须在（避免 AttributeError）
    st._record = lambda: r
    return r, st


def _feed(r, n_good=0, n_bad=0, cv=0.84):
    for i in range(n_good):
        r.run({"ok": True, "text": f"G{i}",
               "metrics": {"contrast_pcs": cv, "edge_sharpness": 0.63}}, {})
    for i in range(n_bad):
        r.run({"ok": False, "text": f"B{i}", "reason": "模糊",
               "ng_fields": ["sn"],
               "metrics": {"contrast_pcs": 0.60, "edge_sharpness": 0.44}}, {})
    r.flush()


# ── 只取良品 ────────────────────────────────────────────
def test_only_good_samples_used(env):
    """★ 基线只能用良品。

    混进不良品会把 p50 拉低。测试用「20 好 + 20 坏」，
    若正确只取良品，p50 应接近良品值 0.84；
    若混入，会被拉到 0.72 附近。
    """
    r, st = env
    _feed(r, n_good=20, n_bad=20)
    res = st._build_baseline(500, None, confirm=True)
    assert res["ok"], res.get("note")
    p50 = res["items"]["contrast_pcs"]["p50"]
    assert p50 == pytest.approx(0.84, abs=0.01), (
        f"p50={p50} —— 偏离良品值 0.84，说明混进了不良品")
    assert res["samples"] == 20, f"样本数应为 20（只要良品），实际 {res['samples']}"


def test_p10_not_polluted_by_bad(env):
    """p10 不能被不良品污染 —— 这是比 p50 更敏感的判据。"""
    r, st = env
    _feed(r, n_good=20, n_bad=20)
    res = st._build_baseline(500, None, confirm=True)
    assert res["items"]["contrast_pcs"]["p10"] > 0.80, (
        "p10 掉到 0.8 以下，不良品混进来了")


# ── 样本不足要说清 ──────────────────────────────────────
def test_no_data_gives_actionable_note(env):
    """完全没数据时，要说"先跑生产"，而不是空泛的失败。"""
    r, st = env
    res = st._build_baseline(500, None, confirm=True)
    assert not res["ok"]
    assert "良品" in res["note"], f"提示没有指导性：{res['note']}"


def test_too_few_samples_refused(env):
    """少于 5 个样本必须拒绝建 —— 分位数算不准，给了反而误导。"""
    r, st = env
    _feed(r, n_good=3)
    res = st._build_baseline(500, None, confirm=True)
    assert not res["ok"]
    assert res["samples"] == 3
    assert res["skipped"], "没有说明哪些指标被跳过"
    assert "5" in res["note"], f"提示里没提样本数阈值：{res['note']}"


def test_partial_dimensions_reported(env):
    """部分指标样本够、部分不够时，要明说跳过了哪些。"""
    r, st = env
    # 10 件有完整指标 + 2 件只有单个指标
    _feed(r, n_good=10)
    for i in range(2):
        r.run({"ok": True, "text": f"P{i}",
               "metrics": {"barcode_grade": 4.0}}, {})
    r.flush()
    res = st._build_baseline(500, None, confirm=True)
    assert res["ok"], res.get("note")
    assert "barcode_grade" in str(res["skipped"]), (
        "只有 2 个样本的 barcode_grade 应被跳过并说明")
    assert "barcode_grade" not in res["items"]


# ── 等级不参与 ──────────────────────────────────────────
def test_grades_excluded_from_baseline(env):
    """等级（_grade）不进基线 —— 它是 0-4 分档，均值没有物理意义。"""
    r, st = env
    for i in range(10):
        r.run({"ok": True, "text": f"S{i}",
               "metrics": {"contrast_pcs": 0.84},
               "metric_grades": {"contrast_pcs": 4.0}}, {})
    r.flush()
    res = st._build_baseline(500, None, confirm=True)
    assert "contrast_pcs" in res["items"]
    assert "contrast_pcs_grade" not in res["items"], "等级不该进基线"


# ── 确认与覆盖保护 ──────────────────────────────────────
def test_requires_confirm(env):
    """不确认不许建 —— 会覆盖旧基线，不该被误触。"""
    r, st = env
    _feed(r, n_good=10)
    res = st._build_baseline(500, None, confirm=False)
    assert not res["ok"]
    assert res.get("need_confirm"), "没有要求确认"


def test_overwrite_leaves_backup(env):
    """覆盖旧基线时要留备份 —— 建错了还能退回去。"""
    r, st = env
    _feed(r, n_good=10)
    first = st._build_baseline(500, None, confirm=True)
    assert first["ok"]
    assert not first["overwritten"], "第一次建不该标成'覆盖'"

    _feed(r, n_good=5, cv=0.90)
    second = st._build_baseline(500, None, confirm=True)
    assert second["ok"]
    assert second["overwritten"], "第二次应标成'覆盖'"
    assert second.get("backup"), "覆盖时没留备份"
    assert os.path.exists(second["backup"]), f"备份文件不存在：{second['backup']}"


def test_failed_rebuild_keeps_old_baseline(env):
    """★ 建失败不能破坏已有基线。

    这是最危险的一种失败：数据被清理了、基线也丢了，
    等于"系统忽然不知道什么是正常"，而且没人发现。
    """
    r, st = env
    _feed(r, n_good=20)
    first = st._build_baseline(500, None, confirm=True)
    assert first["ok"]
    before = st._baseline()
    p50_before = before["items"]["contrast_pcs"]["p50"]

    # 删掉所有数据，模拟"数据被清理后重建"
    r._db.execute("DELETE FROM judge_log")
    r._db.commit()

    res = st._build_baseline(500, None, confirm=True)
    assert not res["ok"], "没数据却建成功了？"

    after = st._baseline()
    assert after["found"], "旧基线被弄没了"
    assert after["items"]["contrast_pcs"]["p50"] == p50_before, "旧基线被改了"


# ── 路径 ────────────────────────────────────────────────
def test_baseline_next_to_db(env, tmp_path):
    """基线文件要放在**记录库旁边**，不能随机落在工作目录。"""
    r, st = env
    _feed(r, n_good=10)
    res = st._build_baseline(500, None, confirm=True)
    assert res["ok"]
    p = st._baseline_path()
    assert p.parent == tmp_path, f"基线放在了 {p.parent}，应在 {tmp_path}"
    assert p.exists()


def test_preview_counts_per_dimension(env):
    """预览要给出每个维度的样本数，让人在建之前就知道会不会跳过。"""
    r, st = env
    _feed(r, n_good=8, n_bad=5)
    rows = r.good_metric_rows(limit=500)
    assert len(rows) == 8, "预览取的不是良品"
    keys = {}
    for m in rows:
        for k, v in m.items():
            if not str(k).endswith("_grade") and isinstance(v, (int, float)):
                keys[k] = keys.get(k, 0) + 1
    assert keys["contrast_pcs"] == 8


# ── ★ barcode_grade 不是等级，是指标 ────────────────────
def test_barcode_grade_is_a_metric_not_a_grade():
    """`barcode_grade`（条码可读性）是指标名，不能被当成等级过滤掉。

    ★ 2026-12-11 实测踩到：三处代码都用 `endswith("_grade")` 判断等级，
      而 barcode_grade 天然以 "_grade" 结尾 —— 整个指标被误杀。
      表现是"这个维度明明有样本，却从不出现在基线里"，且不报错。
    """
    from codeqc.capabilities.record import is_grade_key

    assert not is_grade_key("barcode_grade"), "barcode_grade 是指标，不是等级"
    assert is_grade_key("contrast_pcs_grade"), "contrast_pcs_grade 是等级"
    assert is_grade_key("illumination_level_grade")
    assert not is_grade_key("contrast_pcs")
    assert not is_grade_key("ocr_confidence")


def test_barcode_grade_enters_baseline(env):
    """实际验证：barcode_grade 有足够样本时必须进基线。"""
    r, st = env
    for i in range(10):
        r.run({"ok": True, "text": f"S{i}",
               "metrics": {"contrast_pcs": 0.84, "barcode_grade": 3.8}}, {})
    r.flush()
    res = st._build_baseline(500, None, confirm=True)
    assert res["ok"], res.get("note")
    assert "barcode_grade" in res["items"], (
        "barcode_grade 没进基线 —— 又被当成等级排除了")
    assert res["items"]["barcode_grade"]["p50"] == pytest.approx(3.8, abs=0.01)


def test_frontend_grade_key_matches_backend():
    """前端的 isGradeKey 必须和后端 is_grade_key 判定一致。

    ★ 不一致会出矛盾：详情页显示 8 项，指标态势显示 7 项，
      而且没人说得清哪去了。
    """
    import re
    from pathlib import Path as _P
    src = (_P(__file__).resolve().parent.parent / "web" / "app.js").read_text(
        encoding="utf-8")
    # 前端用的是 METRIC_NAMES 里有没有去掉后缀的那个键
    assert "isGradeKey" in src, "前端没有 isGradeKey"
    assert "slice(-6) !== '_grade'" in src or "slice(-6) !== \"_grade\"" in src, (
        "前端的后缀判断不是 6 个字符（_grade），逻辑可能变了")
