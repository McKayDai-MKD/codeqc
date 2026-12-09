"""验码器对接的测试。

核心不是测函数对不对，是**锁住几条不许越界的承诺**：
- 代码里不能有「我们出等级」这条路
- 来源不明的等级不许当可信证据
- 样本不够时不许给一个好听的结论
"""

import pytest

from codeqc.capabilities.verifier import (
    ExternalGrade, GradeSource, IntegrationMode, NEEDS_HARDWARE, MIN_PAIRS,
    VerifierDevice, VerifierInterface, describe_capability, reconcile,
)


# ── 铁律：我们自己不出等级 ─────────────────────────────────
def test_grade_source_has_no_self_option():
    """枚举里绝不能有「codeqc 出等级」这个值。

    这条测试看着多余，作用是防未来：某天有人想加
    `GradeSource.CODEQC = "codeqc"`，这里会先红。
    """
    values = {m.value for m in GradeSource}
    assert "codeqc" not in values
    assert not any("codeqc" in v for v in values), f"不许出现自家出等级的来源：{values}"


def test_describe_capability_always_admits_we_cannot_grade():
    for mode in IntegrationMode:
        d = describe_capability(mode)
        assert d["we_produce_grade"] is False, f"{mode} 竟然说我们能出等级"
        assert d["why_not"], "必须给出为什么出不了"


def test_no_mode_claims_we_own_the_grade():
    for mode in IntegrationMode:
        d = describe_capability(mode)
        assert "我们出" not in d["claim"], d["claim"]
        assert "验码器" in d["grade_owner"]


# ── 三条路径的硬件归属必须说清 ───────────────────────────────
def test_report_import_needs_no_hardware():
    """纯软件路径：不买硬件，用客户已有的验码器报告。"""
    assert NEEDS_HARDWARE[IntegrationMode.REPORT_IMPORT] is False
    d = describe_capability(IntegrationMode.REPORT_IMPORT)
    assert d["needs_hardware"] is False
    assert "不需要" in d["hardware_hint"] or "已有" in d["hardware_hint"]


def test_hardware_direct_needs_hardware():
    assert NEEDS_HARDWARE[IntegrationMode.HARDWARE_DIRECT] is True
    d = describe_capability(IntegrationMode.HARDWARE_DIRECT)
    assert d["needs_hardware"] is True
    assert "校准" in d["hardware_hint"], "接硬件必须提醒校准责任"


def test_none_mode_needs_nothing():
    assert NEEDS_HARDWARE[IntegrationMode.NONE] is False


# ── 等级记录的可信度 ────────────────────────────────────────
def _good_grade(**kw):
    base = dict(grade=3.5, letter="A", source=GradeSource.VERIFIER_HARDWARE,
                standard="ISO/IEC 15415", calibrated_at="2026-12-01")
    base.update(kw)
    return ExternalGrade(**base)


def test_complete_grade_is_trustworthy():
    assert _good_grade().trustworthy is True


@pytest.mark.parametrize("kw,why", [
    ({"source": GradeSource.UNKNOWN}, "来源不明"),
    ({"standard": ""}, "没写标准"),
    ({"calibrated_at": ""}, "不知道上次校准时间"),
])
def test_incomplete_grade_not_trustworthy(kw, why):
    g = _good_grade(**kw)
    assert g.trustworthy is False, f"{why} 的记录不该被当成证据"


def test_manual_grade_with_full_info_is_trustworthy():
    """手工录入只要信息齐全也算可信 —— 但要标来源是 manual。"""
    g = _good_grade(source=GradeSource.MANUAL)
    assert g.trustworthy is True
    assert g.to_dict()["source"] == "manual"


def test_dpm_grade_should_carry_illumination():
    """DPM 等级必须带照明角度，否则等级不可复现。"""
    g = _good_grade(standard="ISO/IEC TR 29158", illumination="30Q")
    assert g.illumination == "30Q"
    # 没写的也能构造出来，但 trustworthy 不看这一项 —— 由上层按标准类型校验
    g2 = _good_grade(standard="ISO/IEC TR 29158")
    assert g2.illumination == ""


# ── 对账：样本不够不许给好听的结论 ──────────────────────────
def test_reconcile_refuses_on_too_few_pairs():
    r = reconcile([0.9, 0.8, 0.7], [4.0, 3.5, 3.0])
    assert r.verdict == "insufficient"
    assert r.agreement is None, "样本不够时不许给出一个相关系数"
    assert str(MIN_PAIRS) in r.note


def test_reconcile_detects_consistent_trend():
    ours = [0.9, 0.85, 0.8, 0.75, 0.7, 0.65, 0.6, 0.55, 0.5]
    ext = [4.0, 4.0, 3.5, 3.5, 3.5, 2.5, 2.5, 2.5, 1.5]
    r = reconcile(ours, ext)
    assert r.verdict == "consistent"
    assert r.agreement >= 0.75


def test_reconcile_detects_inconsistency():
    """两边反着走 —— 这该被指出来，因为它意味着我们的指标设计错了。"""
    ours = [0.5, 0.6, 0.7, 0.8, 0.85, 0.9, 0.92, 0.95, 0.97]
    ext = [4.0, 3.5, 3.5, 2.5, 2.5, 1.5, 1.5, 1.0, 0.5]
    r = reconcile(ours, ext)
    assert r.verdict == "inconsistent"
    assert "改指标" in r.note or "有问题" in r.note, r.note


def test_reconcile_flat_series_is_insufficient():
    r = reconcile([0.9] * 10, [4.0] * 10)
    assert r.verdict == "insufficient"


# ── 设备元信息 ──────────────────────────────────────────────
def test_device_defaults_to_cheapest_interface():
    """默认接口必须是文件导出 —— 零协议风险，应该先做这条。"""
    d = VerifierDevice()
    assert d.interface == VerifierInterface.FILE_EXPORT
    assert d.needs_calibration is True, "任何验码器都要校准，不能默认 False"


def test_device_to_dict():
    d = VerifierDevice(model="DataMan 475V", vendor="Cognex",
                       interface=VerifierInterface.RS232,
                       standards=("ISO/IEC 15415", "ISO/IEC 15416"))
    out = d.to_dict()
    assert out["interface"] == "rs232"
    assert "ISO/IEC 15415" in out["standards"]
