"""质量量化能力单元：接进流水线、失败不拖判定、输出可直接入库。

## 为什么有这个测试

`quality.py` 早就能算八维指标，但它长期**没有作为能力单元接入流水线** ——
界面上有指标态势，真实跑流程时却不算。

这个文件守三件事：
1. 接得上（能注册、能实例化、能跑出数）
2. **算失败不影响判定**（质量是附加信息，不是判定依据）
3. 输出格式对（metrics 扁平、等级项分开、barcode_grade 不被误排除）
"""

import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")

from codeqc.capabilities.quality_cap import Quality  # noqa: E402
from codeqc.engine.executor import REGISTRY, load_capability  # noqa: E402


def _img():
    """造一张有清晰字符的图（不依赖外部文件）。"""
    img = np.full((300, 900, 3), 235, np.uint8)
    cv2.putText(img, "SN20261212AB", (60, 170),
                cv2.FONT_HERSHEY_SIMPLEX, 2.2, (25, 25, 25), 6, cv2.LINE_AA)
    return img


# ── 接得上 ──────────────────────────────────────────────
def test_registered_in_pipeline():
    """必须能在注册表里找到 —— 否则流水线里根本用不上。"""
    assert "quality" in REGISTRY
    c = load_capability("quality")
    assert isinstance(c, Quality)


def test_schema_is_complete():
    """参数要能配（现场要能关掉慢指标）。"""
    keys = {p.key for p in Quality().schema()}
    for k in ("scenario", "substrate", "enable", "auto_roi"):
        assert k in keys, f"缺参数 {k}"


def test_runs_and_produces_metrics():
    """跑一次要真的产出指标。"""
    q = Quality()
    q.setup({"auto_roi": True})
    out = q.run({"image": _img()}, {}, {})
    assert out["ok"] is True
    m = out.get("metrics") or {}
    assert "contrast_pcs" in m
    assert "edge_sharpness" in m
    assert all(isinstance(v, (int, float)) for v in m.values())


# ── ★ 算失败不能拖累判定 ────────────────────────────────
def test_no_image_does_not_fail_verdict():
    """没有图时不能抛异常，也不能判 ok=False。

    ★ 质量指标是**附加信息**。它算不出来，
      判定该怎么走还怎么走 —— 不能因此把合格品判成 NG。
    """
    q = Quality()
    q.setup({})
    out = q.run({"image": None}, {}, {})
    assert out["ok"] is True, "没图就把判定带崩了"


def test_broken_input_does_not_raise():
    """传个坏图也不能抛异常。"""
    q = Quality()
    q.setup({})
    out = q.run({"image": "not-an-image"}, {}, {})
    assert out["ok"] is True


def test_compute_error_is_reported_not_fatal(monkeypatch):
    """内部计算抛异常时，只报 note，不改变 ok。"""
    from codeqc.capabilities import quality as Q

    def boom(*a, **k):
        raise RuntimeError("模拟算崩")

    monkeypatch.setattr(Q, "evaluate", boom)
    q = Quality()
    q.setup({})
    out = q.run({"image": _img()}, {}, {})
    assert out["ok"] is True, "计算崩了却把判定带崩"
    assert "失败" in out.get("note", "")


# ── 输出格式 ────────────────────────────────────────────
def test_metrics_merged_into_inputs():
    """默认要把指标合并回 inputs 的 metrics。

    这样 record 和 mes 不用再转换就能直接拿到。
    """
    q = Quality()
    q.setup({"auto_roi": True})
    out = q.run({"image": _img(),
                 "metrics": {"ocr_confidence": 0.93}}, {}, {})
    m = out["metrics"]
    assert "contrast_pcs" in m, "新算的没合并进去"
    assert m.get("ocr_confidence") == 0.93, "上游已有的指标被覆盖了"


def test_grades_kept_separate():
    """等级项要单独放，不能混进 metrics。

    ★ 混进去会让基线/漂移把"等级"当成"指标"参与统计，
      量纲完全不同，算出来的漂移毫无意义。
    """
    q = Quality()
    q.setup({"auto_roi": True})
    out = q.run({"image": _img()}, {}, {})
    g = out.get("metric_grades") or {}
    m = out["metrics"]
    for k in g:
        assert m.get(k) is None, f"{k} 同时出现在 metrics 和 grades"


def test_standalone_mode():
    """standalone 模式下不合并，只给独立的 metrics。"""
    q = Quality()
    q.setup({"auto_roi": True, "attach_to": "standalone"})
    out = q.run({"image": _img(), "metrics": {"other": 1.0}}, {}, {})
    assert "other" not in out["metrics"], "standalone 不该合并上游指标"


def test_barcode_grade_treated_as_test_metric():
    """★ barcode_grade 是指标名，不是等级项。

    之前踩过：用 `endswith('_grade')` 判断等级项，
    把 barcode_grade 误排除了，导致条码可读性一直缺失。
    """
    from codeqc.capabilities.record import is_grade_key
    assert is_grade_key("contrast_pcs_grade") is True
    assert is_grade_key("barcode_grade") is False, (
        "barcode_grade 被当成等级项排除了 —— 这个坑踩过一次")


# ── 参数 ────────────────────────────────────────────────
def test_enable_filters_metrics():
    """enable 只算指定项 —— 600 件/分下用来省时间。"""
    q = Quality()
    q.setup({"auto_roi": True, "enable": "contrast_pcs"})
    out = q.run({"image": _img()}, {}, {})
    m = out.get("metrics") or {}
    assert "contrast_pcs" in m
    assert "edge_sharpness" not in m, "enable 没起过滤作用"


def test_bad_ref_box_ignored():
    """参考位置格式不对要忽略，不能崩。"""
    q = Quality()
    q.setup({"ref_box": "这不是坐标"})
    out = q.run({"image": _img()}, {}, {})
    assert out["ok"] is True


def test_ref_box_parsed():
    """正常格式的参考位置要能解析。"""
    q = Quality()
    q.setup({"ref_box": "10,20,100,50", "auto_roi": True})
    out = q.run({"image": _img()}, {}, {})
    assert out["ok"] is True
