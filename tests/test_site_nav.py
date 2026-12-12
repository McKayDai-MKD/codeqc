"""官网导航的结构与防复发约束。

## 为什么需要这组测试

2026-12-09 发现的问题：导航把 13 个一级项平铺一行。1280px 下
flex 收缩把每个链接压窄，而 `.nav a` 没设 white-space: nowrap ——
中文就**逐字换行**了：「界面」变成上下两个字的竖排，
「质量量化」折成「质量量/化」。

根因不是字号，是**菜单项太多 + 没有 nowrap**。

这组测试锁两件事：
1. 结构不回退（一级项数量有上限，分组的语义结构在）
2. nowrap 不许被删（这是复发的直接原因）
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "site" / "index.html"
CSS = ROOT / "site" / "assets" / "site.css"
JS = ROOT / "site" / "assets" / "site.js"


def _media_blocks(css: str, width: int) -> str:
    """提取**所有** max-width 媒体查询的内容，拼起来返回。

    ★ 两个坑都踩过：
      1. 不能用非贪婪正则匹配花括号 —— 媒体查询里嵌套规则块，
         非贪婪会在第一个 `}` 就停，抓到半截。
      2. **同名断点可能有好几个** —— 这个文件里 760px 就有两处
         （一处在 cmdline 附近，一处在移动端导航）。
         只取第一个会漏掉真正要找的规则。
    """
    out, pos = [], 0
    needle = f"@media (max-width: {width}px)"
    while True:
        start = css.find(needle, pos)
        if start < 0:
            break
        brace = css.find("{", start)
        depth, i = 0, brace
        end = None
        while i < len(css):
            if css[i] == "{":
                depth += 1
            elif css[i] == "}":
                depth -= 1
                if depth == 0:
                    end = i
                    break
            i += 1
        assert end is not None, f"{width}px 断点花括号没闭合"
        out.append(css[brace + 1:end])
        pos = end + 1
    assert out, f"找不到 {width}px 断点"
    return "\n".join(out)


def _nav_html() -> str:
    s = INDEX.read_text(encoding="utf-8")
    m = re.search(r"<nav class=\"nav\"[^>]*>(.*?)</nav>", s, re.S)
    assert m, "找不到 <nav class=\"nav\">"
    return m.group(1)


# ── 结构 ────────────────────────────────────────────────
def test_top_level_items_are_few():
    """一级可见项不能超过 6 个。

    ★ 这是防复发的硬指标。之前是 13 个 —— 再多几个下拉分组
      也救不回来，因为一级项本身就是"一屏能扫几眼"的上限。
    """
    nav = _nav_html()
    groups = len(re.findall(r'class="nav-grp"', nav))
    flats = len(re.findall(r'class="nav-flat', nav))
    total = groups + flats
    assert total <= 6, f"一级项 {total} 个（{groups} 组 + {flats} 直链），超过 6 个就该重组"


def test_uses_grouped_dropdowns():
    """必须用分组下拉，不是平铺一堆 <a>。"""
    nav = _nav_html()
    assert 'class="nav-grp"' in nav, "没有 .nav-grp 分组结构"
    assert 'class="nav-menu"' in nav, "没有 .nav-menu 下拉面板"
    assert nav.count('class="nav-btn"') >= 3, "组的个数少于 3 个，分得不够"


def test_every_section_is_reachable():
    """导航里的锚点必须真的存在于页面上 —— 否则点了没反应。"""
    s = INDEX.read_text(encoding="utf-8")
    hrefs = set(re.findall(r'href="(#[a-z-]+)"', _nav_html()))
    assert hrefs, "导航里没有任何锚点"
    for h in hrefs:
        sid = h[1:]
        assert f'id="{sid}"' in s, f"导航指向 {h}，但页面上没有 id=\"{sid}\""


def test_no_duplicate_anchor_links():
    """同一组菜单里，同一个锚点不该出现两次（分组重排时容易漏删旧的）。

    ★ 但"顶栏 CTA"和"下拉菜单项"指向同一区块是正常的 ——
      比如顶栏「快速开始」和菜单「部署形态」都指向 #start，
      这是两个入口，不是漏删。所以只在菜单组内查重。
    """
    nav = _nav_html()
    # 按下拉菜单分组切分，每组单独查重
    groups = re.findall(r'<div class="nav-menu"[^>]*>(.*?)</div>', nav, re.S)
    assert groups, "没找到任何下拉菜单组"
    for g in groups:
        hrefs = re.findall(r'href="(#[a-z-]+)"', g)
        dup = {h for h in hrefs if hrefs.count(h) > 1}
        assert not dup, f"同一组菜单里重复的锚点：{dup}"


# ── CSS 防复发 ──────────────────────────────────────────
def test_nav_has_nowrap():
    """导航容器必须有 white-space: nowrap。

    ★ 这是直接导致上次 bug 的原因。删了它会立刻复发：
      中文遇到 flex 收缩会逐字换行，而英文会按单词换 ——
      英文站点上看不出来，中文站点一眼就崩。
    """
    css = CSS.read_text(encoding="utf-8")
    m = re.search(r"\.nav \{([^}]*)\}", css)
    assert m, "找不到 .nav 规则"
    assert "white-space: nowrap" in m.group(1), (
        ".nav 缺 white-space: nowrap —— 中文会在窄屏逐字换行")


def test_nav_buttons_nowrap():
    """组按钮和直链也要 nowrap。"""
    css = CSS.read_text(encoding="utf-8")
    m = re.search(r"\.nav-btn, \.nav-flat \{([^}]*)\}", css)
    assert m, "找不到 .nav-btn, .nav-flat 规则"
    assert "white-space: nowrap" in m.group(1), "导航按钮缺 nowrap"


# ── 移动端 ──────────────────────────────────────────────
def test_mobile_flattens_dropdowns():
    """手机上没有 hover，下拉必须改成常驻展开的扁平列表。

    检查移动端媒体查询里是否把 .nav-menu 设成了 static + 可见。
    """
    css = CSS.read_text(encoding="utf-8")
    block = _media_blocks(css, 760)
    assert ".nav-menu" in block, "移动端没处理 .nav-menu"
    assert "position: static" in block, "移动端下拉应改 static（常驻展开）"
    assert "visibility: visible" in block, "移动端下拉面板应当可见"


def test_mobile_hides_group_underline():
    """手机端要隐藏组按钮的下划光条。

    那条线是桌面端表示"正在读这一组"，到手机上级名只是静态标题，
    横穿在文字上看起来像 bug（实测过）。
    """
    css = CSS.read_text(encoding="utf-8")
    m = re.search(r"\.nav-btn\.on::after \{ display: none; \}", css)
    assert m, "移动端没有关掉 .nav-btn.on::after"


# ── JS 行为 ─────────────────────────────────────────────
def test_js_handles_escape_and_outside_click():
    """下拉要能用 Esc 和点外部关闭 —— 否则会一直挂着挡内容。"""
    js = JS.read_text(encoding="utf-8")
    assert "Escape" in js, "没有 Esc 关闭"
    assert "closeAllGroups" in js, "没有统一的关闭函数"


def test_js_syncs_aria_expanded():
    """aria-expanded 要跟着开关同步，否则屏幕阅读器读到永远展开。"""
    js = JS.read_text(encoding="utf-8")
    assert 'aria-expanded' in js
    assert js.count('aria-expanded') >= 3, "aria-expanded 的读写点太少，可能没同步"


def test_js_scroll_highlight_uses_group():
    """滚动高亮要反映到组按钮上，不是只给看不见的子菜单项上色。"""
    js = JS.read_text(encoding="utf-8")
    assert "closest('.nav-grp')" in js or 'closest(".nav-grp")' in js, (
        "滚动高亮没有定位到组 —— 子菜单是关着的，高亮它没意义")
