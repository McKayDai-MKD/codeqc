"""文档里写的测试数字，必须跟真实测试数对得上。

## 为什么必须有

2026-12-14 盘点时发现：README 写 490 项、官网还挂着更早的 487，
而实际 `pytest --collect-only` 是 492 项 —— 仓库里**没有任何东西**
盯着这个数字，所以每加一批测试它就悄悄漂一次。

对评估方来说这不是小事：README 教你「跑完应该看到 492 passed」，
你跑出来 489 passed + 3 skipped（Windows 本机，POSIX 权限那一条会跳过），
或更早基线的 490/2，会先怀疑「是不是我环境不对」，而不是怀疑文档过时。

口径：pytest 收集到的测试项（含 skip）。这是各平台一致、当场可复算的数。

★ 本文件自己也在 `tests/` 下被收集（3 条），会进 `--collect-only` 的总数，
  所以断言按「声明值 == 收集数 - 本文件条数」比较，约掉自我指涉。
  **以后往本文件加/删 test_，SELF_TESTS 要同步改**，否则全队测试会变红。
"""

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
INDEX = ROOT / "site" / "index.html"
GUIDE = ROOT / "site" / "guides" / "inkjet-ocv-line-speed" / "index.html"
SELF_TESTS = 3   # 本文件里的 test_* 函数数，改本文件要同步

_COLLECT_RE = re.compile(r"(\d+)\s+tests?\s+collected")


def _collected() -> int:
    """跑一次 --collect-only，取 pytest 报的收集数。"""
    r = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/", "--collect-only", "-q"],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    out = (r.stdout or "") + "\n" + (r.stderr or "")
    m = _COLLECT_RE.search(out)
    assert m, f"拿不到 pytest 收集数：\n{out[-800:]}"
    return int(m.group(1))


def _claimed_counts(text: str) -> list[int]:
    """从文档里抓「当前有多少项测试」的声明数字。

    只匹配带上下文的关键词，避免把「17 项 SHA256」「32 项回归」这类别的数字当测试数。
    """
    out: list[int] = []
    out += [int(x) for x in re.findall(r"(\d+)\s*passed", text)]
    out += [int(x) for x in re.findall(r"\| pytest 风格 \| (\d+) 项", text)]
    out += [int(x) for x in re.findall(r"能力单元，(\d+) 项测试", text)]
    out += [int(x) for x in re.findall(r"跑过 (\d+) 项自动化测试", text)]
    out += [int(x) for x in re.findall(r"(\d+) 项 pytest", text)]
    out += [int(x) for x in re.findall(r"跑完 (\d+) 项", text)]
    out += [int(x) for x in re.findall(r'class="m-v">(\d+)<span class="unit">项</span></div>', text)]
    return out


def test_readme_test_count_is_current():
    """README 里每一处「N 项测试 / N passed」都要等于当前收集数。"""
    n = _collected() - SELF_TESTS
    # 历史真机验收那行写的是当次基线的 490，不是现在，不参与比对
    text = re.sub(r"ESXi 真机验收[^\n]*", "", README.read_text(encoding="utf-8"))
    claims = _claimed_counts(text)
    assert len(claims) >= 5, f"README 里没找到足够的测试数字声明，可能正则过时：{claims}"
    stale = sorted({c for c in claims if c != n})
    assert not stale, f"README 测试数字过时：{stale}，实际应为 {n} 项"


def test_site_and_guide_counts_match_collected():
    """官网首页和落地页里的「N 项 / N passed」也要是同一个数。"""
    n = _collected() - SELF_TESTS
    for path in (INDEX, GUIDE):
        text = re.sub(r"ESXi 真机验收[^\n]*", "", path.read_text(encoding="utf-8"))
        claims = _claimed_counts(text)
        assert claims, f"{path.relative_to(ROOT)} 里没找到测试数字"
        stale = sorted({c for c in claims if c != n})
        assert not stale, (
            f"{path.relative_to(ROOT)} 的测试数字过时：{stale}，实际应为 {n} 项")


def test_no_ancient_count_left():
    """275 / 440 / 487 这些历史遗留数字不许再出现在对外文案里。"""
    for path in (README, INDEX, GUIDE):
        text = path.read_text(encoding="utf-8")
        for old in ("275 passed", "440 项", "487 项", "487 passed"):
            assert old not in text, f"{path.relative_to(ROOT)} 还留着历史数字「{old}」"
