"""`codeqc quality` 命令：能跑完，不崩。

## 为什么要有

这条命令是给客户"拿一张图试试"用的 —— 是产品第一次被人摸到的地方。
它之前在最后一行崩（`rep.letter`），而前面整张指标表都已经打出来了，
所以看输出的人会以为"体检单出来了"，但其实退出码非 0、脚本调用会失败。

这类"前面都对、最后一行炸"的 bug 最容易漏：肉眼看输出没问题。
"""

import sys

import pytest

from codeqc.capabilities.quality import QualityReport, to_letter


def test_quality_report_has_no_letter_attr():
    """★ 钉住根因：letter 在 Metric 上，不在 QualityReport 上。

    如果哪天有人给 QualityReport 加了 letter 属性，这条会失败，
    提醒他去看 cli.py 那处调用是不是还需要改。
    """
    assert not hasattr(QualityReport(), "letter"), (
        "QualityReport 现在有 letter 了 —— 请确认 cli.py 的 to_letter() 调用是否还合适")


def test_to_letter_covers_range():
    """to_letter 要覆盖 0–4 全档，不能有空档。"""
    for g in (0.0, 1.0, 2.0, 3.0, 4.0):
        assert to_letter(g) in "ABCDF", f"{g} → {to_letter(g)}"
    assert to_letter(4.0) == "A"
    assert to_letter(0.0) == "F"


def test_cli_quality_runs_without_crash(tmp_path, capsys):
    """跑一遍完整命令，必须正常返回（不抛异常）。"""
    from codeqc.cli import main

    img = "examples/sample-box.jpg"
    import os
    if not os.path.exists(img):
        pytest.skip("示例图不在")

    argv = sys.argv[:]
    try:
        sys.argv = ["codeqc", "quality", img]
        rc = main()
    finally:
        sys.argv = argv

    out = capsys.readouterr().out
    assert "总等级" in out, "没打出总等级那一行"
    assert "AttributeError" not in out
    # main 正常结束应返回 None 或 0
    assert rc in (None, 0)


def test_cli_quality_verbose(tmp_path, capsys):
    """--verbose 也要能跑完（多打一段标准依凭）。"""
    from codeqc.cli import main
    import os
    img = "examples/sample-box.jpg"
    if not os.path.exists(img):
        pytest.skip("示例图不在")

    argv = sys.argv[:]
    try:
        sys.argv = ["codeqc", "quality", img, "--verbose"]
        rc = main()
    finally:
        sys.argv = argv
    out = capsys.readouterr().out
    assert "标准依凭" in out
    assert rc in (None, 0)
