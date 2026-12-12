"""多产品：基线按配方分开，换产品自动跟着走。

## 为什么必须有

多产品现场如果共用一份基线，会发生这件事：

  深色底的基线（对比度 0.86）拿去判浅色底（0.58）→ -32% 漂移
  → 屏幕上全线告警 → 操作工把告警关掉 → 以后再出真问题也没人看

**告警系统被用成摆设，最常见的原因就是它一直在报不该报的东西。**

所以"按配方隔离"不是锦上添花，是这套东西能不能用起来的前提。
"""

import os

import pytest

from codeqc.capabilities.baseline import Baseline
from codeqc.capabilities.drift import DriftMonitor
from codeqc.capabilities.record import Record
from codeqc.engine.ui_server import _safe_name

# 两个差异很大的产品（深色底 vs 浅色底）
A = {"contrast_pcs": 0.86, "ink_density": 0.97, "ocr_confidence": 0.94,
     "illumination_level": 212.0, "edge_sharpness": 0.65,
     "stroke_continuity": 0.99, "barcode_grade": 3.9}
B = {"contrast_pcs": 0.58, "ink_density": 0.72, "ocr_confidence": 0.79,
     "illumination_level": 175.0, "edge_sharpness": 0.48,
     "stroke_continuity": 0.93, "barcode_grade": 3.2}


@pytest.fixture
def env(tmp_path):
    r = Record()
    r.setup({"db_path": str(tmp_path / "t.db"), "batch_size": 20, "flush_ms": 200})
    for i in range(40):
        r.run({"ok": True, "text": f"A{i}", "metrics": A, "recipe": "深色底"}, {})
    for i in range(40):
        r.run({"ok": True, "text": f"B{i}", "metrics": B, "recipe": "浅色底"}, {})
    r.flush()
    for rc in ("深色底", "浅色底"):
        res = r.build_baseline(str(tmp_path / f"baseline-{rc}.json"),
                               limit=500, recipe=rc)
        assert res["ok"], res.get("note")
    return r, str(tmp_path)


# ── 基线按配方分开 ──────────────────────────────────────
def test_baselines_are_separate_files(env):
    """两个配方要落在两个文件里，且内容不同。"""
    r, d = env
    a = Baseline.load(os.path.join(d, "baseline-深色底.json"))
    b = Baseline.load(os.path.join(d, "baseline-浅色底.json"))
    assert a and b
    assert a.items["contrast_pcs"].p50 != b.items["contrast_pcs"].p50, \
        "两个配方的基线居然一样 —— 没隔离"


def test_build_uses_only_that_recipe(env):
    """建 A 的基线时不能混进 B 的样本。"""
    r, d = env
    a = Baseline.load(os.path.join(d, "baseline-深色底.json"))
    assert a.sample_count == 40, f"样本数 {a.sample_count} 说明混了别的配方"
    assert a.items["contrast_pcs"].p50 == pytest.approx(0.86, abs=0.01)


# ── 监控自动用对基线 ────────────────────────────────────
def test_monitor_uses_own_baseline(env):
    """两个配方各自判，都不该报漂移。"""
    r, d = env
    for rc, _ in (("深色底", A), ("浅色底", B)):
        m = DriftMonitor(recipes_dir=d, min_samples=20)
        m.set_recipe(rc)
        out = m.check(r, force=True)
        assert out["drifts"] == [], f"{rc} 误报：{out['drifts']}"


def test_wrong_baseline_would_explode(env):
    """对照组：**故意用错基线**必须报出一堆漂移。

    ★ 这条是"为什么必须隔离"的证据。
      如果这条测试有一天不报了，说明容差被放得太松，
      隔离也就失去意义了（放太松 → 真问题也报不出来）。
    """
    r, d = env
    a = Baseline.load(os.path.join(d, "baseline-深色底.json"))
    drifts = a.check(B)               # 深色底基线 判 浅色底数据
    assert len(drifts) >= 2, f"用错基线却几乎没报：{drifts}"
    keys = {x["key"] for x in drifts}
    assert "contrast_pcs" in keys
    assert "illumination_level" in keys


# ── 自动切换 ────────────────────────────────────────────
def test_auto_switches_on_product_change(env):
    """换产品时不需要人工操作，自动用上对应基线。

    ★ 现场不会有人记得"换产品前先点一下切换"。
      依赖人工的切换一定会漏，所以必须从数据自己判断。
    """
    r, d = env
    m = DriftMonitor(recipes_dir=d, min_samples=20)

    # 最近一条是浅色底
    m.check(r, force=True)
    assert m._active_recipe == "浅色底", f"没自动切到浅色底：{m._active_recipe}"

    # 再造深色底数据 → 应自动切回
    for i in range(20):
        r.run({"ok": True, "text": f"A2{i}", "metrics": A, "recipe": "深色底"}, {})
    r.flush()
    out = m.check(r, force=True)
    assert m._active_recipe == "深色底", f"没自动切回：{m._active_recipe}"
    assert out["drifts"] == [], f"切换后用错基线：{out['drifts']}"


def test_last_recipe_beats_param(env):
    """当前配方以"最近一条数据"为准，不是节点参数。

    ★ 实测过两者会不一致：流程输入里带的 recipe 优先，
      而参数不会跟着变。用参数判断会一直用错基线。
    """
    r, d = env
    r._params["recipe"] = "深色底"        # 参数说深色底
    for i in range(5):
        r.run({"ok": True, "text": f"X{i}", "metrics": B,
               "recipe": "浅色底"}, {})    # 数据实际是浅色底
    r.flush()
    assert r.last_recipe() == "浅色底"
    m = DriftMonitor(recipes_dir=d, min_samples=20)
    m.check(r, force=True)
    assert m._active_recipe == "浅色底", "跟着参数走错了"


def test_switching_clears_active_alerts(env):
    """切配方要清掉旧配方的 active 告警。

    ★ 旧产品的问题挂在产品上，全是噪音，
      而且会让人误以为新产品出问题了。
    """
    r, d = env
    m = DriftMonitor(recipes_dir=d, min_samples=20)
    m.set_recipe("深色底")
    # 造深色底劣化 → 报警
    bad = dict(A); bad["illumination_level"] = 150.0
    for i in range(80):
        r.run({"ok": True, "text": f"D{i}", "metrics": bad, "recipe": "深色底"}, {})
    r.flush()
    m.check(r, force=True)
    assert m.box.active, "先要产生告警"

    # 换成浅色底
    for i in range(20):
        r.run({"ok": True, "text": f"L{i}", "metrics": B, "recipe": "浅色底"}, {})
    r.flush()
    m.check(r, force=True)
    assert not m.box.active, "切产品后旧告警还在"


# ── 无基线时的提示要指明配方 ────────────────────────────
def test_missing_baseline_names_the_recipe(env):
    """某个配方没建基线时，要说是哪个配方缺。"""
    r, d = env
    m = DriftMonitor(recipes_dir=d, min_samples=20)
    # ★ 手动指定要带 explicit=True：否则自动跟随会立刻把它改回去，
    #   人就永远看不到"这个配方缺基线"这个状态。
    m.set_recipe("第三个产品", explicit=True)
    out = m.check(r, force=True)
    assert not out["checked"]
    assert out.get("reason") == "no_baseline"
    assert out.get("recipe") == "第三个产品", "没说清是哪个配方缺基线"


# ── 文件名安全 ──────────────────────────────────────────
def test_recipe_name_sanitized():
    """配方名含路径字符时不能写到别的目录去。"""
    assert "/" not in _safe_name("../../etc/passwd")
    assert "\\" not in _safe_name("a\\b")
    assert _safe_name("") == "unnamed"
    assert _safe_name("..") == "unnamed"


def test_recipe_name_keeps_chinese():
    """中文配方名要保留 —— 现场就是用中文命名的。"""
    assert _safe_name("深色底-客户甲") == "深色底-客户甲"


def test_unsafe_recipe_does_not_escape_dir(tmp_path):
    """带 ../ 的配方名不能把基线写到 tmp 目录之外。"""
    m = DriftMonitor(recipes_dir=str(tmp_path))
    p = m._path_for("../../evil")
    assert str(tmp_path) in p, f"基线跑到目录外面了：{p}"


# ── recipes 列表 ────────────────────────────────────────
def test_recipes_listing(env):
    """要能列出有哪些配方、各自多少良品。"""
    r, _ = env
    lst = r.recipes(30)
    names = {x["recipe"] for x in lst}
    assert "深色底" in names and "浅色底" in names
    for x in lst:
        assert x["good"] == 40, f"{x['recipe']} 良品数不对：{x['good']}"


# ── 手动指定 vs 自动跟随 ────────────────────────────────
def test_explicit_recipe_is_pinned(env):
    """手动指定配方后，不能被"最近一条数据"自动改回去。

    ★ 人会选定某个产品看它的状态。如果下次刷新就被自动切走，
      "选产品"这个功能等于不存在 —— 而且比没有更烦人。
    """
    r, d = env
    m = DriftMonitor(recipes_dir=d, min_samples=20)
    m.set_recipe("深色底", explicit=True)     # 人明确选了深色底
    # 最近一条数据是浅色底
    m.check(r, force=True)
    assert m._active_recipe == "深色底", (
        f"手动选择被自动跟随覆盖了：{m._active_recipe}")


def test_unpin_returns_to_follow(env):
    """取消手动指定后，回到跟随数据。"""
    r, d = env
    m = DriftMonitor(recipes_dir=d, min_samples=20)
    m.set_recipe("深色底", explicit=True)
    m.check(r, force=True)
    assert m._active_recipe == "深色底"

    m.unpin()
    m.check(r, force=True)
    assert m._active_recipe == "浅色底", "unpin 后没回到跟随"
