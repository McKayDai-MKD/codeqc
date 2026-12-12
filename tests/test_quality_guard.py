"""提速质量守门工具：判定必须严格，不能宽容。

## 为什么测试要写得这么狠

这个工具的唯一价值是"拦住会降质量的优化"。
如果它本身判得松，那所有 A/B 对比都会通过，
它就变成了一张"我们验证过了"的空头支票 —— 比没有更糟。
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "tools"))

from quality_guard import (  # noqa: E402
    CompareResult, compare_runs, save_report, _norm_fields)


def _run(idx_fields: dict[int, dict]) -> list[dict]:
    return [{"index": i, "fields": f} for i, f in sorted(idx_fields.items())]


# ── 通过的情况 ──────────────────────────────────────────
def test_identical_passes():
    a = _run({0: {"sn": "A001"}, 1: {"sn": "A002"}})
    b = _run({0: {"sn": "A001"}, 1: {"sn": "A002"}})
    r = compare_runs(a, b, 2000, 500)
    assert r.ok
    assert r.identical == 2
    assert r.pass_rate == 1.0


def test_speedup_computed():
    a = _run({0: {"sn": "X"}})
    b = _run({0: {"sn": "X"}})
    r = compare_runs(a, b, time_a_ms=900, time_b_ms=300)
    assert r.speedup == pytest.approx(3.0)


def test_case_and_space_normalized():
    """大小写/空白不算差异 —— 但不做任何近似匹配。"""
    a = _run({0: {"sn": "a001"}})
    b = _run({0: {"sn": " A001 "}})
    r = compare_runs(a, b, 1, 1)
    assert r.ok, "大小写和空白不该判失败"


def test_fullwidth_normalized():
    """全角数字转半角（喷码有时会出全角）。"""
    assert _norm_fields({"d": "２０２６"})["d"] == "2026"


def test_both_empty_skipped():
    """两边都没识出 → 不计入判定（与优化无关）。"""
    a = _run({0: {}, 1: {"sn": "A"}})
    b = _run({0: {}, 1: {"sn": "A"}})
    r = compare_runs(a, b, 10, 5)
    assert r.both_empty == 1
    assert r.judged == 1
    assert r.ok, "有 1 个可比样本且一致，应通过"


# ── 必须失败的情况 ──────────────────────────────────────
def test_value_diff_fails():
    """★ 一个字段值不同就判失败。

    不允许"99% 一致就算过"：1000 件里 10 件错，
    产线上就是 10 件错的流出去。
    """
    a = _run({i: {"sn": f"A{i:03d}"} for i in range(100)})
    b = {i: {"sn": f"A{i:03d}"} for i in range(100)}
    b[42] = {"sn": "A999"}            # 只有一件不同
    r = compare_runs(a, _run(b), 1000, 200)
    assert not r.ok, "99/100 一致也不该通过"
    assert r.value_diff == 1
    assert r.pass_rate == pytest.approx(0.99)


def test_missed_is_failure():
    """★ 漏检必须失败，且单独计数。

    漏检比误检严重得多：误检会被操作工拦下，
    漏检直接流到客户手里。
    """
    a = _run({0: {"sn": "A001"}, 1: {"sn": "A002"}})
    b = _run({0: {"sn": "A001"}, 1: {}})      # B 漏了第 1 件
    r = compare_runs(a, b, 100, 50)
    assert not r.ok
    assert r.missed_by_b == 1


def test_missing_index_is_missed():
    """B 完全没有这一条记录，也算漏检。"""
    a = _run({0: {"sn": "A"}, 1: {"sn": "B"}})
    b = _run({0: {"sn": "A"}})                # 少了 index=1
    r = compare_runs(a, b, 100, 50)
    assert not r.ok
    assert r.missed_by_b == 1


def test_extra_recognized_not_failure():
    """B 多识出一个（A 没识出）不判失败，但要计数。

    多识一般无害（可能修正了 A 的漏检），
    但仍要记录，便于人判断是否引入了噪声。
    """
    a = _run({0: {}, 1: {"sn": "A"}})
    b = _run({0: {"sn": "NEW"}, 1: {"sn": "A"}})
    r = compare_runs(a, b, 100, 50)
    assert r.ok, "多识不该判失败"
    assert r.extra_by_b == 1


def test_no_comparable_samples_fails():
    """全是空结果 → 判失败。

    ★ 否则"把所有图都识别失败"也能通过测试 ——
      那是最极端的降质量，却拿满分。
    """
    a = _run({0: {}, 1: {}})
    b = _run({0: {}, 1: {}})
    r = compare_runs(a, b, 100, 10)
    assert not r.ok
    assert r.judged == 0


# ── 并行导致的顺序变化 ──────────────────────────────────
def test_order_does_not_matter():
    """按 index 对齐，不按列表顺序。

    ★ 流水线并行后结果顺序会变。如果按顺序比，
      会把"顺序不同"误判成"内容不同"。
    """
    a = _run({0: {"sn": "A"}, 1: {"sn": "B"}, 2: {"sn": "C"}})
    b = list(reversed(_run({0: {"sn": "A"}, 1: {"sn": "B"}, 2: {"sn": "C"}})))
    r = compare_runs(a, b, 300, 100)
    assert r.ok, "只是顺序变了，不该判失败"
    assert r.identical == 3


# ── 报告落盘 ────────────────────────────────────────────
def test_save_report_writes_evidence(tmp_path):
    """要留下证据文件，将来能回答"当时验证过吗"。"""
    a = _run({0: {"sn": "A"}})
    b = _run({0: {"sn": "A"}})
    r = compare_runs(a, b, 900, 300)
    p = tmp_path / "r.json"
    save_report(r, p, meta={"config": "onnx"})
    d = json.loads(p.read_text(encoding="utf-8"))
    assert d["ok"] is True
    assert d["speedup"] == pytest.approx(3.0)
    assert d["meta"]["config"] == "onnx"
    assert "at" in d, "要记时间戳"


def test_summary_mentions_failure_reason():
    """摘要要说清为什么没过，不能只说"不通过"。"""
    a = _run({0: {"sn": "A"}, 1: {"sn": "B"}})
    b = _run({0: {"sn": "A"}, 1: {}})
    r = compare_runs(a, b, 100, 50)
    s = r.summary()
    assert "不通过" in s
    assert "漏识" in s, f"没说明原因：{s}"
