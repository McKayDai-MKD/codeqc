#!/usr/bin/env python3
"""把 docs/*.md 转成静态 HTML，产出 site/docs/ 下的文档站。

## 为什么零依赖

用 markdown / mistune 更省事，但：
  1. 部署机器上不一定装得上（现场工控机 pip 常受限）
  2. 只有几份文档、语法范围可控，自己写 200 行够用
  3. 这个脚本本身也成了"零依赖"这个承诺的一部分

## 支持的语法

只支持这些文档里**实际用到**的：
  - # ~ ####4 级标题
  - 段落、**粗体**、`行内代码`、[链接](url)
  - 无序列表（含嵌套一层）、有序列表
  - ``` 代码块（带语言标记）
  - | 表格 |
  - > 引用
  - --- 分隔线
  - ✅ ❌ 等符号原样保留

不支持的：图片、HTML 内联、脚注、任务列表。
遇到不支持的语法会原样输出，不会崩。

用法：
    python tools/build-docs.py
"""

from __future__ import annotations

import html
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
OUT = ROOT / "site" / "docs"

# 文档清单：文件名 → (标题, 一句话说明)
PAGES = [
    ("DIFFICULTIES.md", "四个难点", "真正卡住人的是什么，按难度排，逐个解决"),
    ("ARCHITECTURE.md", "架构", "三层结构、四接口、为什么这么分"),
    ("QUALITY-STANDARDS.md", "质量与标准", "我们的指标对到哪个标准，能声称到什么程度"),
    ("VERIFIER-INTEGRATION.md", "验码器对接", "等级归谁出、要不要买硬件、三条路径"),
    ("CALIBRATION-MAINTENANCE.md", "校准与维护", "要不要校准、多久维护一次、业界怎么做"),
    ("ALERTING.md", "上报与告警", "采集、趋势、告警三层怎么分，五条硬规则"),
    ("DOWNSTREAM.md", "结果往哪去", "PLC/MES/追溯平台，谁接收、我们支持到哪"),
    ("PORTING.md", "板型移植", "换一块板子要改什么，六个障碍按难度排"),
    ("UI-DESIGN.md", "界面设计", "三类使用者、防错设计、为什么只有三个按钮"),
    ("CAPABILITY-GAPS.md", "能力缺口", "**做不到什么**，以及为什么还没做"),
]

ORDER = {name: i for i, (name, _, _) in enumerate(PAGES)}

# ── 相关文档（正文内链）──────────────────────────────
# 为什么必须手工配：文档页原来只有侧栏目录（在 <aside> 里，不算正文内容），
# 正文之间零链接 —— mkeo-check 的 MKEO-S1-N1-L01 要求每页至少 2 条
# **正文内**入链，否则判定为阅读路径断裂。
#
# ★ 不搞"每页连全部九页"：那种全连接对读者没意义，只是刷数。
#   每组按真实阅读顺序配 3 条 —— 读这篇的人下一步最可能想知道什么。
RELATED = {
    "QUALITY-STANDARDS.md": ["VERIFIER-INTEGRATION.md", "CALIBRATION-MAINTENANCE.md", "ALERTING.md"],
    "VERIFIER-INTEGRATION.md": ["QUALITY-STANDARDS.md", "DOWNSTREAM.md", "CALIBRATION-MAINTENANCE.md"],
    "CALIBRATION-MAINTENANCE.md": ["BASELINE_PLACEHOLDER", "ALERTING.md", "QUALITY-STANDARDS.md"],
    "ALERTING.md": ["CALIBRATION-MAINTENANCE.md", "DOWNSTREAM.md", "QUALITY-STANDARDS.md"],
    "DOWNSTREAM.md": ["ALERTING.md", "QUALITY-STANDARDS.md", "UI-DESIGN.md"],
    "ARCHITECTURE.md": ["DIFFICULTIES.md", "PORTING.md", "UI-DESIGN.md"],
    "DIFFICULTIES.md": ["ARCHITECTURE.md", "CAPABILITY-GAPS.md", "PORTING.md"],
    "PORTING.md": ["ARCHITECTURE.md", "DIFFICULTIES.md", "CAPABILITY-GAPS.md"],
    "UI-DESIGN.md": ["ARCHITECTURE.md", "DOWNSTREAM.md", "DIFFICULTIES.md"],
    "CAPABILITY-GAPS.md": ["DIFFICULTIES.md", "QUALITY-STANDARDS.md", "PORTING.md"],
}
# 校准那篇要连 baseline（没有独立页，指向告警那篇里讲基线的段落）
RELATED["CALIBRATION-MAINTENANCE.md"] = [
    "ALERTING.md", "QUALITY-STANDARDS.md", "DOWNSTREAM.md"]

META = {name: (title, desc) for name, title, desc in PAGES}


def related_html(cur: str) -> str:
    """渲染「相关文档」区块。正文内链，同时给读者一条真实的下一步路径。"""
    others = RELATED.get(cur) or []
    if not others:
        return ""
    items = []
    for name in others:
        if name not in META:
            continue
        slug = name[:-3]  # 去掉 .md
        title, desc = META[name]
        # desc 里可能有 **加粗** 标记，这里去掉，卡片里不用
        desc = desc.replace("**", "")
        items.append(
            f'      <a class="rel-card" href="/docs/{slug}/">'
            f'<span class="rel-k">{slug}</span>'
            f'<span class="rel-t">{title}</span>'
            f'<span class="rel-d">{desc}</span></a>')
    if not items:
        return ""
    # 「全部文档」入口：既是给读者的退路（读完了想看别的），
    # 也是 /docs/ 目录页的第二条正文入链 ——
    # MKEO-S1-N1-L01 要求每页至少 2 条正文内入链，
    # 目录页原来只有首页「延伸阅读」那一条。
    items.append(
        '      <a class="rel-card rel-all" href="/docs/">'
        '<span class="rel-k">index</span>'
        '<span class="rel-t">全部文档（十份）</span>'
        '<span class="rel-d">按主题浏览：架构、质量、对接、运维、能力缺口</span></a>')
    return (
        '\n    <div class="related-block">\n'
        '      <div class="related-head">相关文档</div>\n'
        '      <div class="related-grid">\n'
        + "\n".join(items) +
        '\n      </div>\n    </div>\n')





# ── 行内处理 ──────────────────────────────────────────
def inline(text: str) -> str:
    """处理行内语法。顺序很重要：先转义，再放行我们要的标签。"""
    # 先抽出行内代码，避免里面的 * _ 被当成强调
    codes: list[str] = []

    def stash(m):
        codes.append(m.group(1))
        return f"\x00{len(codes) - 1}\x00"

    text = re.sub(r"`([^`]+)`", stash, text)

    # 转义 HTML
    text = html.escape(text, quote=False)

    # 粗体 / 斜体
    text = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"<i>\1</i>", text)

    # 链接 [文本](url)
    def link(m):
        label, url = m.group(1), m.group(2)
        # 仓库内的 .md 链接：
        #   有对应文档页的 → 站内页面
        #   没有的（README / CONTRIBUTING 等）→ 指回 GitHub，不要留断链
        base = url.split("#")[0]
        frag = ("#" + url.split("#")[1]) if "#" in url else ""
        if base.endswith(".md"):
            target = Path(base).name
            if target in {p[0] for p in PAGES}:
                # ★ 规范形态是「带尾斜杠」（2026-12-14 统一）
                #   与 sitemap / canonical / _redirects 三处保持一致，
                #   否则每次点击都要多一跳 301，且 GSC 会把不带斜杠的
                #   判成「备用网页」而不收录。
                url = target.replace(".md", "") + "/" + frag
            else:
                url = f"https://github.com/McKayDai-MKD/codeqc/blob/main/{target}{frag}"
        return f'<a href="{url}">{label}</a>'

    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", link, text)

    # 还原行内代码
    def unstash(m):
        return f"<code>{html.escape(codes[int(m.group(1))], quote=False)}</code>"

    text = re.sub(r"\x00(\d+)\x00", unstash, text)
    return text


def slug(text: str) -> str:
    """标题 → 锚点。中文直接保留（浏览器支持），去掉标点。"""
    s = re.sub(r"[`*_]", "", text)
    s = re.sub(r"[^\w\u4e00-\u9fff\s-]", "", s)
    return re.sub(r"\s+", "-", s.strip()).lower()


# ── 块级解析 ──────────────────────────────────────────
def convert(md: str) -> tuple[str, list[tuple[int, str, str]]]:
    """返回 (html, 目录项列表[(级别, 文本, 锚点)])"""
    lines = md.split("\n")
    out: list[str] = []
    toc: list[tuple[int, str, str]] = []

    i = 0
    n = len(lines)
    in_code = False
    code_buf: list[str] = []
    code_lang = ""

    list_buf: list[str] = []
    list_ordered = False
    list_depth = 0

    def flush_list():
        nonlocal list_buf, list_ordered, list_depth
        if not list_buf:
            return
        tag = "ol" if list_ordered else "ul"
        out.append(f"<{tag}>")
        for item in list_buf:
            out.append(f"<li>{item}</li>")
        out.append(f"</{tag}>")
        list_buf = []
        list_depth = 0

    while i < n:
        ln = lines[i]

        # 代码块
        if ln.startswith("```"):
            if in_code:
                body = html.escape("\n".join(code_buf), quote=False)
                lang = f' data-lang="{code_lang}"' if code_lang else ""
                out.append(f"<pre{lang}><code>{body}</code></pre>")
                code_buf = []
                in_code = False
            else:
                flush_list()
                code_lang = ln[3:].strip()
                in_code = True
            i += 1
            continue

        if in_code:
            code_buf.append(ln)
            i += 1
            continue

        # 标题
        m = re.match(r"^(#{1,4})\s+(.*)$", ln)
        if m:
            flush_list()
            level = len(m.group(1))
            text = m.group(2).strip()
            sid = slug(text)
            if level == 1:
                # 一级标题由模板提供，正文里不再重复
                toc.append((1, text, sid))
                out.append(f'<h1 id="{sid}">{inline(text)}</h1>')
            else:
                toc.append((level, text, sid))
                out.append(f'<h{level} id="{sid}">{inline(text)}</h{level}>')
            i += 1
            continue

        # 表格
        if ln.strip().startswith("|") and i + 1 < n and re.match(r"^\|[\s:|-]+\|$", lines[i + 1].strip()):
            flush_list()
            header = [c.strip() for c in ln.strip().strip("|").split("|")]
            i += 2
            rows = []
            while i < n and lines[i].strip().startswith("|"):
                rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            out.append('<div class="table-wrap"><table><thead><tr>')
            for c in header:
                out.append(f"<th>{inline(c)}</th>")
            out.append("</tr></thead><tbody>")
            for r in rows:
                out.append("<tr>")
                for c in r:
                    out.append(f"<td>{inline(c)}</td>")
                out.append("</tr>")
            out.append("</tbody></table></div>")
            continue

        # 引用
        if ln.startswith(">"):
            flush_list()
            buf = []
            while i < n and lines[i].startswith(">"):
                buf.append(lines[i].lstrip("> ").rstrip())
                i += 1
            out.append("<blockquote>" + " ".join(inline(b) for b in buf if b) + "</blockquote>")
            continue

        # 分隔线
        if re.match(r"^-{3,}\s*$", ln.strip()):
            flush_list()
            out.append("<hr>")
            i += 1
            continue

        # 列表
        m = re.match(r"^(\s*)([-*]|\d+\.)\s+(.*)$", ln)
        if m:
            indent = len(m.group(1))
            ordered = m.group(2)[0].isdigit()
            if list_buf and (ordered != list_ordered or indent == 0 and list_depth > 0):
                flush_list()
            list_ordered = ordered
            list_depth = indent
            text = m.group(3)
            if indent >= 2:
                text = "&nbsp;&nbsp;&nbsp;&nbsp;" + inline(text)
            else:
                text = inline(text)
            list_buf.append(text)
            i += 1
            continue

        # 空行
        if not ln.strip():
            flush_list()
            i += 1
            continue

        # 段落（合并连续非空行）
        flush_list()
        para = [ln]
        i += 1
        while i < n and lines[i].strip() and not re.match(
            r"^(#{1,4}\s|```|>|\||\s*([-*]|\d+\.)\s|----)", lines[i]
        ):
            para.append(lines[i])
            i += 1
        out.append("<p>" + inline(" ".join(p.strip() for p in para)) + "</p>")

    flush_list()
    if in_code and code_buf:
        out.append(f"<pre><code>{html.escape(chr(10).join(code_buf), quote=False)}</code></pre>")

    return "\n".join(out), toc


# ── 模板 ──────────────────────────────────────────────
TPL = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · codeqc 文档</title>
<meta name="description" content="{desc}">
<link rel="canonical" href="https://codeqc.net/docs/{slug}/">
<link rel="icon" type="image/svg+xml" href="../assets/logo.svg">
<link rel="stylesheet" href="../assets/site.css">
<link rel="stylesheet" href="docs.css">
</head>
<body>

<header class="hdr">
  <div class="hdr-in">
    <div class="brand">
      <a href="/" class="brand-name">← codeqc</a>
      <span class="brand-tag">文档</span>
    </div>
    <nav class="nav" id="nav">
{nav}
    </nav>
    <button class="burger" id="burger" aria-label="菜单" aria-expanded="false">
      <svg viewBox="0 0 20 20" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round">
        <path d="M3 6h14M3 10h14M3 14h14"/>
      </svg>
    </button>
  </div>
</header>

<div class="docs-wrap">
  <aside class="docs-side">
    <div class="side-title">本页目录</div>
    <ul class="side-toc">
{toc}
    </ul>
  </aside>

  <main id="main">
    <article class="docs-body">
      <div class="docs-kicker">{kicker}</div>
{body}
    </article>
  </main>
</div>

<footer class="ft">
  <div class="wrap">
    <div class="ft-bottom">
      <span>© 2026 MKD Studio</span>
      <span>·</span>
      <a href="https://github.com/McKayDai-MKD/codeqc">GitHub</a>
      <span>·</span>
      <a href="mailto:mckay@codeqc.net?subject=codeqc%20%E5%92%A8%E8%AF%A2">mckay@codeqc.net</a>
      <span class="sp"></span>
      <span>Apache-2.0</span>
    </div>
  </div>
</footer>


</body>
</html>
"""

# 目录高亮 + 移动端折叠脚本。
# 不能塞进 TPL 模板里 —— JS 里的 { } 会被 str.format 当成占位符。
TOC_SCRIPT = """
<script>
(function () {
  var links = [].slice.call(document.querySelectorAll('.side-toc a'));
  if (!links.length) return;
  var targets = links.map(function (a) {
    return document.getElementById(decodeURIComponent(a.getAttribute('href').slice(1)));
  });
  var ticking = false;
  function sync() {
    ticking = false;
    var line = 120, cur = 0;
    for (var i = 0; i < targets.length; i++) {
      if (targets[i] && targets[i].getBoundingClientRect().top <= line) cur = i;
    }
    links.forEach(function (a, i) { a.classList.toggle('on', i === cur); });
  }
  window.addEventListener('scroll', function () {
    if (!ticking) { ticking = true; requestAnimationFrame(sync); }
  }, { passive: true });
  sync();

  // 手机上目录会占满一屏，默认收起，点标题展开
  var side = document.querySelector('.docs-side');
  var title = document.querySelector('.side-title');
  if (side && title && window.matchMedia('(max-width: 900px)').matches) {
    side.setAttribute('data-open', '0');
    title.addEventListener('click', function () {
      side.setAttribute('data-open', side.getAttribute('data-open') === '0' ? '1' : '0');
    });
  }
})();
</script>
"""


DOCS_CSS = """/* 文档站样式：在官网视觉系统上做减法，正文优先 */
.docs-wrap {
  max-width: 1180px; margin: 0 auto; padding: 32px var(--gap) 64px;
  display: grid; grid-template-columns: 210px minmax(0, 1fr); gap: 40px;
  position: relative; z-index: 1;
}

/* 左侧目录 */
.docs-side { position: sticky; top: calc(var(--header-h) + 24px); align-self: start; }
.side-title {
  font-family: var(--mono); font-size: 10.5px; color: var(--c-faint);
  letter-spacing: .08em; text-transform: uppercase; margin-bottom: 10px;
}
.side-toc { margin: 0; padding: 0; list-style: none; border-left: 1px solid var(--c-line); }
.side-toc li { margin: 0; }
.side-toc a {
  display: block; padding: 4px 0 4px 12px; font-size: 12.5px;
  color: var(--c-dim); text-decoration: none; border-left: 2px solid transparent;
  margin-left: -1px; line-height: 1.5;
}
.side-toc a:hover { color: var(--c-text); border-left-color: var(--c-line2); }
.side-toc a.on { color: var(--c-signal); border-left-color: var(--c-signal); }
.side-toc a.d2 { padding-left: 12px; }
.side-toc a.d3 { padding-left: 22px; font-size: 12px; color: var(--c-faint); }
.side-toc a.d4 { padding-left: 30px; font-size: 11.5px; color: var(--c-faint); }

/* 正文 */
.docs-kicker {
  font-family: var(--mono); font-size: 11px; color: var(--c-signal);
  letter-spacing: .08em; text-transform: uppercase; margin-bottom: 6px;
}
.docs-body { min-width: 0; max-width: 76ch; }
.docs-body h1 {
  font-size: clamp(24px, 3.2vw, 34px); margin: 0 0 22px;
  letter-spacing: -.02em; line-height: 1.25;
}
.docs-body h2 {
  font-size: 20px; margin: 40px 0 14px; padding-top: 18px;
  border-top: 1px solid var(--c-line);
}
.docs-body h3 { font-size: 16px; margin: 26px 0 10px; color: var(--c-text); }
.docs-body h4 { font-size: 14px; margin: 20px 0 8px; color: var(--c-dim); }
.docs-body p { margin: 12px 0; color: var(--c-dim); line-height: 1.8; }
.docs-body b { color: var(--c-text); }
.docs-body ul, .docs-body ol { margin: 12px 0; padding-left: 22px; color: var(--c-dim); }
.docs-body li { margin: 6px 0; line-height: 1.75; }
.docs-body code {
  font-size: 12.5px; background: var(--c-panel2); border: 1px solid var(--c-line);
  border-radius: 3px; padding: 1px 5px; color: var(--c-signal);
}
.docs-body pre {
  margin: 16px 0; padding: 14px 16px; overflow-x: auto;
  background: var(--c-void); border: 1px solid var(--c-line); border-radius: 5px;
  font-size: 12.5px; line-height: 1.75;
}
.docs-body pre code { background: none; border: none; padding: 0; color: var(--c-dim); }
.docs-body blockquote {
  margin: 16px 0; padding: 10px 16px;
  border-left: 2px solid var(--c-signal);
  background: rgba(61,220,151,.04); color: var(--c-dim);
}
.docs-body blockquote p { margin: 0; }
.docs-body hr { margin: 32px 0; border: none; border-top: 1px solid var(--c-line); }
.docs-body .table-wrap { overflow-x: auto; margin: 16px 0; border: 1px solid var(--c-line); border-radius: 5px; }
.docs-body table { width: 100%; border-collapse: collapse; font-size: 13px; min-width: 460px; }
.docs-body th {
  text-align: left; padding: 9px 12px; background: var(--c-panel2);
  font-family: var(--mono); font-size: 11px; font-weight: 500; color: var(--c-faint);
  border-bottom: 1px solid var(--c-line2);
}
.docs-body td { padding: 9px 12px; border-bottom: 1px solid var(--c-line); color: var(--c-dim); }
.docs-body tr:last-child td { border-bottom: none; }
.docs-body a { color: var(--c-info); }

@media (max-width: 900px) {
  .docs-wrap { grid-template-columns: 1fr; gap: 18px; }
  .docs-side { position: static; }

  /* ★ 手机上目录会占满一屏，正文被挤到看不见的地方。
     收成一行可折叠：默认只显示"本页目录 ▾"，点了才展开。 */
  .side-title {
    cursor: pointer; user-select: none; margin-bottom: 0;
    display: flex; align-items: center; gap: 6px;
    padding: 8px 0; border-bottom: 1px solid var(--c-line);
  }
  .side-title::after {
    content: "▾"; margin-left: auto; font-size: 12px;
    transition: transform .15s;
  }
  .docs-side[data-open="0"] .side-title::after { transform: rotate(-90deg); }
  .docs-side[data-open="0"] .side-toc { display: none; }

  .side-toc {
    columns: 2; column-gap: 16px;
    border-left: none; padding-top: 8px;
  }
  .side-toc a { border-left: none; padding-left: 0; }
}
@media (max-width: 560px) {
  .side-toc { columns: 1; }
}
"""


def main() -> int:
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)

    # 文档站自己的样式
    (OUT / "docs.css").write_text(DOCS_CSS, encoding="utf-8")

    # 全部页面的导航（每页都带，方便横向跳）
    def nav_html(cur: str) -> str:
        """文档页导航。

        ★ 2026-12-09 重构：原来把 11 份文档平铺在导航里，
          跟首页犯了同一个错 —— 一级项太多，窄屏中文会逐字换行。
          改成两组下拉：整站导航（回首页各板块）+ 文档列表（当前这份高亮）。
        """
        # 文档列表按主题分成两簇，跟首页的语义分组保持一致
        core = ["QUALITY-STANDARDS.md", "VERIFIER-INTEGRATION.md",
                "CALIBRATION-MAINTENANCE.md", "ALERTING.md", "DOWNSTREAM.md"]
        eng = ["ARCHITECTURE.md", "DIFFICULTIES.md", "PORTING.md",
               "UI-DESIGN.md", "CAPABILITY-GAPS.md"]

        def doc_links(names, cur_name):
            out = []
            for nm in names:
                if nm not in META or not (DOCS / nm).exists():
                    continue
                if nm == cur_name:
                    continue  # 当前页不列自己
                t, d = META[nm]
                slug = nm.replace(".md", "")
                out.append(f'<a href="{slug}"><b>{t}</b><span>'
                           f'{d.replace("**", "")}</span></a>')
            return out

        docs_items = (doc_links(core, cur) + doc_links(eng, cur))

        site_items = [
            '<a href="/#screenshot"><b>界面</b><span>操作工看到的那一屏</span></a>',
            '<a href="/#quality"><b>质量量化</b><span>八维指标与 ISO 分档</span></a>',
            '<a href="/#maintenance"><b>部署维护</b><span>基线、漂移、维护周期</span></a>',
            '<a href="/#downstream"><b>结果去向</b><span>PLC / MES / 追溯</span></a>',
            '<a href="/#start"><b>快速开始</b><span>装起来要哪几步</span></a>',
        ]

        docs_grp = (
            '      <div class="nav-grp">\n'
            '        <button class="nav-btn" aria-expanded="false" aria-haspopup="true">'
            '文档<span class="nav-caret"></span></button>\n'
            '        <div class="nav-menu">\n          '
            + "\n          ".join(docs_items) +
            '\n        </div>\n      </div>')
        site_grp = (
            '      <div class="nav-grp">\n'
            '        <button class="nav-btn" aria-expanded="false" aria-haspopup="true">'
            '回到首页<span class="nav-caret"></span></button>\n'
            '        <div class="nav-menu">\n          '
            + "\n          ".join(site_items) +
            '\n        </div>\n      </div>')

        return (docs_grp + "\n"
                '      <a class="nav-flat" href="/">首页</a>\n'
                + site_grp)

    built = []
    for name, title, desc in PAGES:
        src = DOCS / name
        if not src.exists():
            print(f"  ⚠ 缺少 {name}，跳过")
            continue
        md = src.read_text(encoding="utf-8")
        body, toc = convert(md)

        # 侧栏目录：一级标题本身就是页面标题，跳过
        toc_items = []
        for lvl, text, sid in toc:
            if lvl == 1:
                continue
            toc_items.append(f'<li><a href="#{sid}" class="d{lvl}">{inline(text)}</a></li>')

        # 顺序很重要：先 format 再注入 script。
        # 反过来的话 TOC_SCRIPT 里的 { } 会被 format 当成占位符，
        # 报 "expected ':' after conversion specifier"。
        page = TPL.format(
            title=title,
            desc=html.escape(desc),
            nav=nav_html(name),
            toc="\n".join("      " + x for x in toc_items) or '<li><span class="muted">（无小节）</span></li>',
            kicker=f"docs / {name}",
            slug=name.replace(".md", ""),
            # 正文末尾追加「相关文档」——正文内链，同时给读者真实的下一步
            body=body + related_html(name),
        ).replace("</body>",
                  # ★ 文档页也要加载 site.js（2026-12-09 加）：
                  #   导航改成分组下拉后，开关逻辑在 site.js 里。
                  #   不加载的话文档页的下拉点不开，看着像坏的。
                  '<script src="../assets/site.js"></script>\n'
                  + TOC_SCRIPT + "</body>")
        # ★ 同时产出两种路径：
        #   X.html          → 本地双击、任意静态托管都能直接打开
        #   X/index.html    → 无扩展名访问（/docs/X），CF Pages 与 py http.server 都认
        #
        # 只写无扩展名会让本地预览 404（python -m http.server 不做重写），
        # 只写 .html 会让链接多一跳 308。两种都铺，谁都不用猜。
        slug_name = name.replace(".md", "")
        out = OUT / f"{slug_name}.html"
        out.write_text(page, encoding="utf-8")
        sub = OUT / slug_name
        sub.mkdir(exist_ok=True)
        (sub / "index.html").write_text(page, encoding="utf-8")
        built.append((out.name, len(page)))

    # 文档首页：列出四份
    cards = []
    for name, title, desc in PAGES:
        if not (DOCS / name).exists():
            continue
        cards.append(
            f'      <a class="doc-card" href="{name.replace(".md", "")}/">\n'
            f'        <div class="dc-k">{name}</div>\n'
            f'        <div class="dc-t">{title}</div>\n'
            f'        <div class="dc-d">{html.escape(desc)}</div>\n'
            f'      </a>'
        )

    index_html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>文档 · codeqc</title>
<meta name="description" content="codeqc 文档：架构、质量与标准、验码器对接、校准维护、告警、结果去向、移植、界面设计、能力缺口">
<link rel="canonical" href="https://codeqc.net/docs/">
<link rel="icon" type="image/svg+xml" href="../assets/logo.svg">
<link rel="stylesheet" href="../assets/site.css">
<link rel="stylesheet" href="docs.css">
</head>
<body>

<header class="hdr">
  <div class="hdr-in">
    <div class="brand">
      <a href="/" class="brand-name">← codeqc</a>
      <span class="brand-tag">文档</span>
    </div>
    <nav class="nav" id="nav">
{nav_html("")}
    </nav>
    <button class="burger" id="burger" aria-label="菜单" aria-expanded="false">
      <svg viewBox="0 0 20 20" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round">
        <path d="M3 6h14M3 10h14M3 14h14"/>
      </svg>
    </button>
  </div>
</header>

<main class="docs-home">
  <div class="wrap">
    <span class="sec-kicker">Documentation</span>
    <h1 style="margin:12px 0 10px">十份文档，说清这套东西</h1>
    <p style="color:var(--c-dim);max-width:56ch;margin:0 0 32px">
      不重复 README 的内容。这里是「为什么这么设计」和「哪里还不行」。
      能力缺口那一份是缺陷清单 —— 建议先看它。
    </p>
    <div class="doc-cards">
{chr(10).join(cards)}
    </div>
  </div>
</main>

<footer class="ft">
  <div class="wrap">
    <div class="ft-bottom">
      <span>© 2026 MKD Studio</span>
      <span>·</span>
      <a href="https://github.com/McKayDai-MKD/codeqc">GitHub</a>
      <span>·</span>
      <a href="mailto:mckay@codeqc.net?subject=codeqc%20%E5%92%A8%E8%AF%A2">mckay@codeqc.net</a>
      <span class="sp"></span>
      <span>Apache-2.0</span>
    </div>
  </div>
</footer>

</body>
</html>
"""
    (OUT / "index.html").write_text(
        index_html.replace("</body>", TOC_SCRIPT + "</body>"), encoding="utf-8")

    # 文档首页的卡片样式，追加到 docs.css
    with open(OUT / "docs.css", "a", encoding="utf-8") as f:
        f.write("""
/* 文档首页卡片 */
.docs-home { padding: 56px 0 72px; position: relative; z-index: 1; }
.doc-cards { display: grid; grid-template-columns: repeat(2, 1fr); gap: 1px; background: var(--c-line); border: 1px solid var(--c-line); border-radius: 5px; overflow: hidden; }
.doc-card {
  display: block; padding: 22px 20px; background: var(--c-panel);
  text-decoration: none; transition: background .14s;
}
.doc-card:hover { background: var(--c-panel2); text-decoration: none; }
.dc-k { font-family: var(--mono); font-size: 10.5px; color: var(--c-faint); margin-bottom: 8px; }
.dc-t { font-size: 17px; font-weight: 650; color: var(--c-text); margin-bottom: 6px; }
.dc-d { font-size: 13px; color: var(--c-dim); line-height: 1.6; }
@media (max-width: 700px) { .doc-cards { grid-template-columns: 1fr; } }
""")

    # ── sitemap.xml ──
    # 手写容易漏页，这里从 PAGES 直接生成，改文档自动跟着变
    BASE = "https://codeqc.net"
    urls = [(f"{BASE}/", "1.0", "weekly")]
    urls.append((f"{BASE}/docs/", "0.9", "weekly"))
    for name, title, _ in PAGES:
        if (DOCS / name).exists():
            # ★ 带尾斜杠（2026-12-09 改）
            #   页面产物是 X/index.html，无扩展名访问时浏览器和各类爬虫
            #   会把 /docs/X 归一成 /docs/X/。sitemap 里写哪种形态，
            #   决定了"谁算同一页"——写不带斜杠的话，
            #   MKEO-S1-N1-L01 这类按归一化路径做键的检查会把所有站内
            #   指向文档页的链接判成"目标不存在"，入链永远是 0。
            #   CF Pages 两种形态都返 200，所以统一用带斜杠的规范形态。
            urls.append((f"{BASE}/docs/{name.replace('.md', '')}/", "0.8", "monthly"))

    items = []
    for loc, pri, freq in urls:
        items.append(
            f"  <url>\n"
            f"    <loc>{loc}</loc>\n"
            f"    <changefreq>{freq}</changefreq>\n"
            f"    <priority>{pri}</priority>\n"
            f"  </url>"
        )
    sitemap = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(items) +
        "\n</urlset>\n"
    )
    (ROOT / "site" / "sitemap.xml").write_text(sitemap, encoding="utf-8")
    print(f"  sitemap.xml  {len(urls)} 个 URL")

    # ── _redirects：文档页 URL 规范化（2026-12-14）──
    # 事故背景：同一篇文档曾有 /docs/X、/docs/X/、/docs/X.html 三个 200 地址，
    #   GSC 把 sitemap 提交的「带斜杠」版本判为「备用网页（有适当的规范标记）」，
    #   10 篇文档全部不入索引 —— 文档区实际等于未被收录。
    #
    # ★ 为什么必须逐条穷举，不能用通配：
    #   1) 占位符名只允许 [A-Za-z]\w*，写 /docs/:slug.html 时
    #      "slug.html" 不是合法占位符名，整条规则会被静默忽略；
    #   2) /docs/:slug → /docs/:slug/ 会把带斜杠的请求一并匹配上，
    #      造成无限 301（redirects 无论资源是否存在都会执行）。
    #   文档数量有限，从 PAGES 直接生成最稳：加一篇文档自动多两行。
    redirects = [
        "# ★ 本文件由 tools/build-docs.py（build_docs）自动生成，勿手改。",
        "#   文档页规范形态 = /docs/X/（带尾斜杠），与 sitemap / canonical / 站内链接一致。",
        "#   其余两种形态（无斜杠、.html）一律 301 到规范形态，消除重复页。",
        "",
    ]
    for name, _title, _desc in PAGES:
        if not (DOCS / name).exists():
            continue
        s = name.replace(".md", "")
        redirects.append(f"/docs/{s}.html".ljust(37) + f"/docs/{s}/".ljust(34) + "301")
        redirects.append(f"/docs/{s}".ljust(37) + f"/docs/{s}/".ljust(34) + "301")
    redirects += [
        "",
        "# ── 静态资源与文档站放行（必须排在 301 之后）──",
        "/assets/*      /assets/:splat      200",
        "/docs/*        /docs/:splat        200",
        "/robots.txt    /robots.txt         200",
        "/sitemap.xml   /sitemap.xml        200",
        "",
        "# 百度站长验证文件：校验器既不跟跳转也不接受重写，必须真是「路径 = 文件名+.html」",
        "/baidu_verify_codeva-8C5uJCEuXz.html  /baidu_verify_codeva-8C5uJCEuXz.html  200",
        "",
        "# 不设 /* 兜底：原先的 /* → /index.html 200 让任意垃圾路径都返回 200 首页，",
        "# 制造大量软 404。删掉后交给站点根 404.html，由 CF Pages 自动返回 404。",
        "# 首页是纯静态单页（无 pushState/history 路由），不受影响。",
    ]
    (ROOT / "site" / "_redirects").write_text("\n".join(redirects) + "\n", encoding="utf-8")
    print(f"  _redirects   {len(PAGES) * 2} 条规范化 301")

    # ── 404.html ──
    # 删掉 `/* → /index.html 200` 兜底后，不存在的路径由 CF Pages 交给 404.html
    # 并返回真 404。之前没有这个文件，会落到平台默认的素白页面。
    # robots.txt 里早有 `Disallow: /404.html`，说明本来就规划要它。
    notfound = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>页面不存在 · codeqc</title>
<meta name="robots" content="noindex">
<link rel="icon" type="image/svg+xml" href="/assets/logo.svg">
<link rel="stylesheet" href="/assets/site.css">
<style>
.nf{max-width:620px;margin:0 auto;padding:110px 24px;text-align:center}
.nf code{font-size:13px;opacity:.75}
.nf h1{font-size:26px;margin:0 0 14px;letter-spacing:-.01em}
.nf p{font-size:15px;line-height:1.75;opacity:.72;margin:0 0 26px}
.nf a{display:inline-block;padding:10px 20px;margin:0 6px;
  border:1px solid currentColor;border-radius:5px;text-decoration:none;font-size:14px}
</style>
</head>
<body>
<div class="nf">
  <p><code>404</code></p>
  <h1>这个地址没有对应的页面</h1>
  <p>可能是链接输错了，或者这一页已经改名。<br>站内可访问的内容都在文档目录里。</p>
  <a href="/">回首页</a>
  <a href="/docs/">看文档</a>
</div>
</body>
</html>
"""
    (ROOT / "site" / "404.html").write_text(notfound, encoding="utf-8")
    print("  404.html     已生成")

    print(f"已生成 {len(built)} 个文档页 + 1 个索引 → {OUT}")
    for name, size in built:
        print(f"  {name:24s} {size:>7,} B")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
