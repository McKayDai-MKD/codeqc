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

import datetime
import html
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
OUT = ROOT / "site" / "docs"
GUIDES = ROOT / "content" / "guides"   # 面向搜索的长文（落地页）
OUT_GUIDES = ROOT / "site" / "guides"

# 文档清单：文件名 → (标题, 一句话说明)
#
# ★ 2026-12-14 改：标题从「内部文档名」改成「用户会搜的问法」。
#   起因：GSC 90 天只有 11 次曝光、0 点击，真正被搜到的词是
#   `avx2`、`standard quality` 这类噪声词，一个业务词都没有。
#   内容本身是厚的（每页 1–2 万字），问题是标题/breadcrumb 写成
#   「质量与标准 · codeqc 文档」—— 没人会拿这个去搜。
#   规则：标题 ≤30 字，前半句必须是用户的问法，品牌后缀去掉
#   （site name 由结构化数据承担，title 里重复等于浪费曝光位）。
PAGES = [
    ("DIFFICULTIES.md",
     "喷码检测为什么难落地：四个真实难点",
     "稳定性、不合格判定、打光成像、AI 认字，按难度排序，逐项写清当前状态和卡在哪。"),
    ("ARCHITECTURE.md",
     "喷码检测系统的架构怎么分层：七层与四个接口",
     "配置、编排、能力、推理、平台、表现、守护七层怎么分，换一块板子为什么只改一层。"),
    ("QUALITY-STANDARDS.md",
     "喷码不合格怎么判定：ISO 15415 / 29158 等级对照",
     "二维码、一维码、金属激光刻印、纯字符各按哪条标准判，A–F 等级怎么算，什么能声称什么不能。"),
    ("VERIFIER-INTEGRATION.md",
     "验码器要不要买：三条路径与合规等级归谁出",
     "ISO 验证为什么必须要验码器、几万到十几万差在哪、纯软件对账能做到什么程度。"),
    ("CALIBRATION-MAINTENANCE.md",
     "喷码检测设备要校准吗：漂移与维护周期",
     "不标定为什么不等于不用管，光源老化会让阈值失效，多久查一次、查什么。"),
    ("ALERTING.md",
     "喷码质量怎么监控上报：采集、趋势、告警三层",
     "三层各自负责什么，五条硬规则怎么定，为什么告警不能只看单件。"),
    ("DOWNSTREAM.md",
     "检测结果怎么给 PLC 和 MES：接口与边界",
     "Modbus、TCP、文件三种出信号方式，MES 与追溯平台谁接收，我们支持到哪一步。"),
    ("PORTING.md",
     "喷码检测怎么换硬件跑：六大移植障碍",
     "RK3588、Jetson、树莓派各卡在哪，四个接口要填什么，障碍按难度排。"),
    ("UI-DESIGN.md",
     "产线检测软件界面该怎么设计：三个按钮的理由",
     "操作工、工程师、老板三类人各自的界面，防错设计怎么做，为什么按钮要少。"),
    ("CAPABILITY-GAPS.md",
     "这套喷码检测系统做不到什么：能力缺口清单",
     "模糊判定、GigE 相机、配方热切换、真机长跑，逐条列出没做的和为什么没做。"),
]

ORDER = {name: i for i, (name, _, _) in enumerate(PAGES)}


# ── 时间信号（2026-12-14 新增）─────────────────────────
# ★ 为什么必须要：查线上 sitemap 时发现 12 个 URL **一条 lastmod 都没有**，
#   页面里也没有 article:modified_time。Google 判断「这页值不值得抓、
#   要不要重算」主要靠这两个信号，等于告诉它"这站永远不变"。
#   龟员外踩过同一个坑（改完内容、部署、purge 全绿，搜索引擎完全看不出变了）。
#
# ★ 日期只能有一个来源：源 md 文件的 mtime。
#   在 sitemap 的 <lastmod> 里另配一个日期、页面 meta 又写第三个，
#   就等于三处不一致 —— GSC 会挑最保守的那个，改内容等于白改。
def src_date(path: Path) -> str:
    """源文件最后修改日期 → YYYY-MM-DD。取 UTC，避免时区导致日期跳一天。"""
    ts = path.stat().st_mtime
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d")


def newest(*paths: Path) -> str:
    """一组文件里最新的那个日期。"""
    got = [src_date(p) for p in paths if p.exists()]
    return max(got) if got else datetime.datetime.now(
        datetime.timezone.utc).strftime("%Y-%m-%d")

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

# ── 锚点表（2026-12-14 新增）──────────────────────────
# 首页各板块的真实 id。`/#quality` 这类锚点原来只是"点了滚过去"，
# 对搜索引擎没有语义 —— 换成 /guides/<slug>/ 的落地页之后，
# 锚点才第一次有了页面可指。
HOME_ANCHORS = {"skill": "quality"}


def _first_anchor(md_text: str) -> str:
    """从源 md 里取第一个二级标题当锚点，给老链接兜底。"""
    for ln in md_text.split("\n"):
        m = re.match(r"^##\s+(.*)$", ln)
        if m:
            return slug(m.group(1))
    return ""


# ── 落地页 front matter ────────────────────────────────
# 不用 YAML 库（这个脚本的承诺就是零依赖），格式故意做得极简：
#
#   ---
#   slug: inkjet-pass-fail-criteria
#   title: 页面标题（就是 <title>，≤30 字）
#   desc: meta description（≤80 字）
#   h1: 正文大标题（可以比 title 长、更口语）
#   lede: 首段导语，支持行内语法
#   related: slug-a, slug-b
#   ---
#
# 正文从 `---` 之后开始。只支持单行 k:v，多行值不支持 —— 够用就行。
def read_front(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    meta: dict[str, str] = {}
    if not text.startswith("---"):
        return meta
    end = text.find("\n---", 3)
    if end < 0:
        return meta
    for ln in text[3:end].split("\n"):
        if ":" in ln:
            k, v = ln.split(":", 1)
            meta[k.strip()] = v.strip()
    if meta.get("related"):
        meta["related"] = [s.strip() for s in meta["related"].split(",") if s.strip()]
    return meta


def read_body(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        return text
    end = text.find("\n---", 3)
    if end < 0:
        return text
    return text[end + 4:].lstrip("\n")


def home_modified() -> str:
    """首页没有源 md，用它的直接产物 + 站点样式里最新的那个当日期。

    取的是「影响首页内容的文件」而不是构建时间 —— 构建跑一百次，
    日期不该变，否则 lastmod 就变成了"每次部署都在更新"，
    Google 会认定这个信号不可信并直接忽略。
    """
    cands = [ROOT / "site" / "index.html", ROOT / "site" / "assets" / "site.css"]
    return newest(*cands)


def article_ld(kind: str, title: str, desc: str, url: str,
               modified: str, crumb: tuple[str, str], site_name: str = "codeqc") -> str:
    """Article / TechArticle + BreadcrumbList 结构化数据（2026-12-14 新增）。

    ★ 为什么面包屑要手写而不是靠主题模板：这个站是零依赖纯手写 HTML，
      没有框架帮忙注入。而面包屑是 Google 判断「文档站有没有层级」最便宜的信号 ——
      10 个页面的站不加层级，就只是个 10 个孤岛。
    """
    import json as _json
    data = {
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": kind,
                "headline": title,
                "description": desc,
                "url": url,
                "mainEntityOfPage": {"@type": "WebPage", "@id": url},
                "dateModified": modified,
                "inLanguage": "zh-CN",
                "author": {"@type": "Organization", "name": "MKD Studio",
                           "url": "https://codeqc.net/"},
                "publisher": {"@type": "Organization", "name": "MKD Studio",
                              "url": "https://codeqc.net/"},
            },
            {
                "@type": "BreadcrumbList",
                "itemListElement": [
                    {"@type": "ListItem", "position": 1, "name": "首页",
                     "item": "https://codeqc.net/"},
                    {"@type": "ListItem", "position": 2, "name": crumb[0],
                     "item": "https://codeqc.net" + crumb[1]},
                    {"@type": "ListItem", "position": 3, "name": title,
                     "item": url},
                ],
            },
        ],
    }
    return ('<script type="application/ld+json">\n'
            + _json.dumps(data, ensure_ascii=False, indent=1)
            + '\n</script>')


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
<title>{title}</title>
<meta name="description" content="{desc}">
<link rel="canonical" href="https://codeqc.net/docs/{slug}/">
<meta property="article:modified_time" content="{modified}">
<meta property="og:type" content="article">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{desc}">
<meta property="og:url" content="https://codeqc.net/docs/{slug}/">
<meta property="og:site_name" content="codeqc">
<meta property="og:locale" content="zh_CN">
<meta name="twitter:card" content="summary_large_image">
<link rel="icon" type="image/svg+xml" href="/assets/logo.svg">
<link rel="stylesheet" href="/assets/site.css">
<link rel="stylesheet" href="/docs/docs.css">
{ldjson}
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


DOCS_CSS = """/* 文档站样式：在官网视觉系统上做减法，正文优先 */.docs-wrap {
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
/* ★ 2026-12-14 修：max-width:76ch 在手机上会把正文撑到 ~540px，
   而 grid 的 minmax(0,1fr) 只给了 359px —— 76ch 以本体字号算，
   于是内容溢出到屏幕外（body.scrollWidth 616 > 视口 375）。
   加 width:100% 让它在窄屏收缩，76ch 只在宽屏起作用。 */
.docs-body { min-width: 0; width: 100%; max-width: 76ch; }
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
  /* ★ 2026-12-14：长串（命令、路径、DPM 报告代码）默认不换行，
     在手机上会把整个正文撑出屏幕 —— 实测一个 CODE 元素宽 576px，
     视口只有 375px。允许任意位置断行，代价是长命令折成两行，
     比内容跑到屏幕外看不到要好得多。 */
  font-size: 12.5px; background: var(--c-panel2); border: 1px solid var(--c-line);
  border-radius: 3px; padding: 1px 5px; color: var(--c-signal);
  overflow-wrap: anywhere; word-break: break-word;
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
.docs-body .table-wrap { overflow-x: auto; margin: 16px 0; border: 1px solid var(--c-line); border-radius: 5px; max-width: 100%; }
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
  /* ★ 2026-12-14：手机上 grid 变单列后，还要保证 grid item 不会
     被内容撑宽。minmax(0,1fr) 只约束列，item 自己的 min-width 仍可能
     是 auto —— 显式写 0 才彻底断掉这条撑宽链。 */
  .docs-wrap { grid-template-columns: minmax(0, 1fr); gap: 18px; }
  .docs-wrap > * { min-width: 0; }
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


# ── 落地页模板（2026-12-14 新增）────────────────────────
# 刻意跟文档页长得不一样：文档页是「手册」，落地页是「一篇文章」。
# 差别在于顶部有一个 h1 + 导语（文档页的 h1 来自正文第一行，
# 落地页的 h1 来自 front matter 的 h1 字段，更像"标题党但不失真"）。
GUIDE_TPL = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<meta name="description" content="{desc}">
<link rel="canonical" href="https://codeqc.net/guides/{slug}/">
<meta property="article:modified_time" content="{modified}">
<meta property="og:type" content="article">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{desc}">
<meta property="og:url" content="https://codeqc.net/guides/{slug}/">
<meta property="og:site_name" content="codeqc">
<meta property="og:locale" content="zh_CN">
<meta property="og:image" content="https://codeqc.net/assets/og-cover.jpg">
<meta name="twitter:card" content="summary_large_image">
<link rel="icon" type="image/svg+xml" href="/assets/logo.svg">
<link rel="stylesheet" href="/assets/site.css">
<link rel="stylesheet" href="/guides/docs.css">
{ldjson}
</head>
<body>

<header class="hdr">
  <div class="hdr-in">
    <div class="brand">
      <a href="/" class="brand-name">← codeqc</a>
      <span class="brand-tag">指南</span>
    </div>
    <nav class="nav" id="nav">
      <a class="nav-flat" href="/guides/">全部指南</a>
      <a class="nav-flat" href="/docs/">文档</a>
      <a class="nav-flat" href="/">首页</a>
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
      <div class="docs-kicker">指南 · codeqc</div>
      <h1>{h1}</h1>
      <p class="guide-lede">{lede}</p>
      <p class="guide-meta">最后更新 {modified}</p>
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

GUIDE_INDEX_TPL = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>喷码检测指南：判定标准、DPM、节拍与选型</title>
<meta name="description" content="一页回答一个问题：喷码怎么判不合格、金属件为什么不能套 15415、产线节拍怎么算、开源和商业方案差在哪。">
<link rel="canonical" href="https://codeqc.net/guides/">
<meta property="article:modified_time" content="{modified}">
<link rel="icon" type="image/svg+xml" href="/assets/logo.svg">
<link rel="stylesheet" href="/assets/site.css">
<link rel="stylesheet" href="/guides/docs.css">
{ldjson}
</head>
<body>

<header class="hdr">
  <div class="hdr-in">
    <div class="brand">
      <a href="/" class="brand-name">← codeqc</a>
      <span class="brand-tag">指南</span>
    </div>
    <nav class="nav" id="nav">
      <a class="nav-flat" href="/docs/">文档</a>
      <a class="nav-flat" href="/">首页</a>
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
    <span class="sec-kicker">Guides</span>
    <h1 style="margin:12px 0 10px">一页回答一个问题</h1>
    <p style="color:var(--c-dim);max-width:58ch;margin:0 0 32px">
      文档讲"为什么这么设计"，指南讲"这活具体怎么办"。
      每篇都给数字、给标准出处、给做不到的地方 —— 没有一句是"视情况而定"。
    </p>
    <div class="doc-cards">
{cards}    </div>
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

# 落地页独有的两条样式，追加进 docs.css（一起复制到 /guides/）
GUIDE_CSS = """
/* 落地页专属 */
.guide-lede {
  font-size: 16.5px; line-height: 1.85; color: var(--c-text);
  margin: 0 0 10px; padding-left: 14px;
  border-left: 2px solid var(--c-signal);
}
.guide-meta {
  font-family: var(--mono); font-size: 11.5px; color: var(--c-faint);
  margin: 0 0 28px;
}
"""


def main() -> int:
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)

    # 文档站自己的样式
    (OUT / "docs.css").write_text(DOCS_CSS + GUIDE_CSS, encoding="utf-8")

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
                '      <a class="nav-flat" href="/guides/">指南</a>\n'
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
        modified = src_date(src)
        slug_name = name.replace(".md", "")

        # 侧栏目录：一级标题本身就是页面标题，跳过
        toc_items = []
        for lvl, text, sid in toc:
            if lvl == 1:
                continue
            toc_items.append(f'<li><a href="#{sid}" class="d{lvl}">{inline(text)}</a></li>')

        # 面包屑 + Article 结构化数据（2026-12-14 新增）
        # 为什么加：只有 Organization + SoftwareApplication 的站，
        # Google 很难判断「这是一个有层级的文档站」，面包屑是最便宜的层级信号。
        ld = article_ld(kind="TechArticle", title=title, desc=desc,
                        url=f"https://codeqc.net/docs/{slug_name}/",
                        modified=modified, crumb=("文档", "/docs/"))

        # 顺序很重要：先 format 再注入 script。
        # 反过来的话 TOC_SCRIPT 里的 { } 会被 format 当成占位符，
        # 报 "expected ':' after conversion specifier"。
        page = TPL.format(
            title=html.escape(title),
            desc=html.escape(desc),
            modified=modified,
            ldjson=ld,
            nav=nav_html(name),
            toc="\n".join("      " + x for x in toc_items) or '<li><span class="muted">（无小节）</span></li>',
            kicker=f"docs / {name}",
            slug=slug_name,
            # 正文末尾追加「相关文档」——正文内链，同时给读者真实的下一步
            body=body + related_html(name),
        ).replace("</body>",
                  # ★ 文档页也要加载 site.js（2026-12-09 加）：
                  #   导航改成分组下拉后，开关逻辑在 site.js 里。
                  #   不加载的话文档页的下拉点不开，看着像坏的。
                  '<script src="/assets/site.js"></script>\n'
                  + TOC_SCRIPT + "</body>")
        # ★ 同时产出两种路径：
        #   X.html          → 本地双击、任意静态托管都能直接打开
        #   X/index.html    → 无扩展名访问（/docs/X），CF Pages 与 py http.server 都认
        #
        # 只写无扩展名会让本地预览 404（python -m http.server 不做重写），
        # 只写 .html 会让链接多一跳 308。两种都铺，谁都不用猜。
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

    docs_index_modified = newest(*[DOCS / n for n, _t, _d in PAGES])

    index_html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>文档 · codeqc</title>
<meta name="description" content="codeqc 文档：架构、质量与标准、验码器对接、校准维护、告警、结果去向、移植、界面设计、能力缺口">
<link rel="canonical" href="https://codeqc.net/docs/">
<meta property="article:modified_time" content="{docs_index_modified}">
<meta property="og:type" content="website">
<meta property="og:title" content="codeqc 文档：架构、标准、对接、移植、能力缺口">
<meta property="og:description" content="十份文档说清这套喷码检测系统为什么这么设计，以及哪里还不行。">
<meta property="og:url" content="https://codeqc.net/docs/">
<meta property="og:site_name" content="codeqc">
<meta property="og:locale" content="zh_CN">
<link rel="icon" type="image/svg+xml" href="/assets/logo.svg">
<link rel="stylesheet" href="/assets/site.css">
<link rel="stylesheet" href="/docs/docs.css">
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
        index_html.replace("{docs_index_modified}", docs_index_modified)
                  .replace("</body>", TOC_SCRIPT + "</body>"), encoding="utf-8")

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

    # ── 落地页（content/guides/*.md）────────────────────
    # ★ 2026-12-14 新增。为什么要有这一层：
    #   文档页是「内部工程文档直译」——标题是"质量与标准""架构"，
    #   内容是给要改代码的人看的。GSC 90 天 11 次曝光、0 点击，
    #   真正被搜到的词是 avx2 / standard quality 这类噪声词。
    #   落地页不一样：一页回答一个具体问题，标题就是用户的问法，
    #   内容从文档里抽、重组，带场景、带数字、带"做不到什么"。
    #   两者不重复：文档页讲"为什么这么设计"，落地页讲"你这事怎么办"。
    guides_built = []
    if GUIDES.exists():
        OUT_GUIDES.mkdir(parents=True, exist_ok=True)
        gmeta_all = {}
        for gpath in sorted(GUIDES.glob("*.md")):
            gmeta = read_front(gpath)
            gmeta_all[gmeta.get("slug", "")] = gmeta
            if not gmeta.get("slug"):
                print(f"  ⚠ {gpath.name} 缺 slug，跳过")
                continue
            gslug = gmeta["slug"]
            gbody, gtoc = convert(read_body(gpath))

            gtoc_items = []
            for lvl, text, sid in gtoc:
                if lvl == 1:
                    continue
                gtoc_items.append(f'<li><a href="#{sid}" class="d{lvl}">{inline(text)}</a></li>')

            gmodified = src_date(gpath)
            gurl = f"https://codeqc.net/guides/{gslug}/"
            gld = article_ld(kind="Article",
                             title=gmeta.get("title", ""),
                             desc=gmeta.get("desc", ""),
                             url=gurl, modified=gmodified,
                             crumb=("指南", "/guides/"))

            # 落地页底部：读完这篇下一步最可能看什么。正文内链。
            sibs = [(s, gmeta_all.get(s, {}).get("h1")
                     or gmeta_all.get(s, {}).get("title", s))
                    for s in gmeta.get("related", []) if s in gmeta_all]
            if not sibs:
                sibs = [(s, m.get("h1") or m.get("title", s))
                        for s, m in gmeta_all.items() if s and s != gslug][:3]
            back = (
                '\n    <div class="related-block">\n'
                '      <div class="related-head">接着往下看</div>\n'
                '      <div class="related-grid">\n'
                + "".join(
                    f'      <a class="rel-card" href="/guides/{s}/">'
                    f'<span class="rel-k">{s}</span>'
                    f'<span class="rel-t">{html.escape(t)}</span></a>\n'
                    for s, t in sibs)
                + '      <a class="rel-card rel-all" href="/docs/">'
                  '<span class="rel-k">docs</span>'
                  '<span class="rel-t">全部文档（十份）</span>'
                  '<span class="rel-d">讲"为什么这么设计"和"哪里还不行"</span></a>\n'
                '      </div>\n    </div>\n')

            gpage = GUIDE_TPL.format(
                title=html.escape(gmeta.get("title", "")),
                desc=html.escape(gmeta.get("desc", "")),
                modified=gmodified,
                ldjson=gld,
                h1=html.escape(gmeta.get("h1", gmeta.get("title", ""))),
                lede=inline(gmeta.get("lede", "")),
                toc="\n".join("      " + x for x in gtoc_items)
                    or '<li><span class="muted">（无小节）</span></li>',
                body=gbody + back,
                slug=gslug,
            ).replace("</body>",
                      '<script src="/assets/site.js"></script>\n' + TOC_SCRIPT + "</body>")
            gsub = OUT_GUIDES / gslug
            gsub.mkdir(exist_ok=True)
            (gsub / "index.html").write_text(gpage, encoding="utf-8")
            (OUT_GUIDES / f"{gslug}.html").write_text(gpage, encoding="utf-8")
            guides_built.append((gslug, len(gpage), gmodified, gmeta))

        if guides_built:
            gcards = "".join(
                f'      <a class="doc-card" href="{gslug}/">\n'
                f'        <div class="dc-k">{gmod}</div>\n'
                f'        <div class="dc-t">{html.escape(m.get("h1") or m.get("title", gslug))}</div>\n'
                f'        <div class="dc-d">{html.escape(m.get("desc", ""))}</div>\n'
                f'      </a>\n'
                for gslug, _sz, gmod, m in guides_built)
            gidx_mod = max(m for _s, _z, m, _m in guides_built)
            gidx = GUIDE_INDEX_TPL.format(
                ldjson=article_ld(
                    kind="CollectionPage",
                    title="喷码检测指南：判定标准、DPM、节拍与选型",
                    desc="一页回答一个问题：喷码怎么判不合格、金属件为什么不能套 15415、"
                         "每秒要检几件才够、开源和商业方案差在哪。",
                    url="https://codeqc.net/guides/", modified=gidx_mod,
                    crumb=("指南", "/guides/")),
                modified=gidx_mod,
                cards=gcards)
            idx_out = OUT_GUIDES / "index.html"
            idx_out.write_text(gidx, encoding="utf-8")
            # 样式复用文档站的，避免再养一份 CSS
            shutil.copy(OUT / "docs.css", OUT_GUIDES / "docs.css")
            print(f"  落地页       {len(guides_built)} 篇 → {OUT_GUIDES}")

    # ── sitemap.xml ──
    # 手写容易漏页，这里从 PAGES 直接生成，改文档自动跟着变
    BASE = "https://codeqc.net"
    # ★ 2026-12-14：全部加上 lastmod。原来 12 个 URL 一条都没有，
    #   Google 看不到「内容更新过」的信号，等于告诉它这站永远不变。
    #   日期来源只有一个：源 md 的 mtime（见 src_date）。
    urls = [(f"{BASE}/", "1.0", "weekly", home_modified())]
    urls.append((f"{BASE}/docs/", "0.9", "weekly", docs_index_modified))
    for name, title, _ in PAGES:
        if (DOCS / name).exists():
            # ★ 带尾斜杠（2026-12-09 改）
            #   页面产物是 X/index.html，无扩展名访问时浏览器和各类爬虫
            #   会把 /docs/X 归一成 /docs/X/。sitemap 里写哪种形态，
            #   决定了"谁算同一页"——写不带斜杠的话，
            #   MKEO-S1-N1-L01 这类按归一化路径做键的检查会把所有站内
            #   指向文档页的链接判成"目标不存在"，入链永远是 0。
            #   CF Pages 两种形态都返 200，所以统一用带斜杠的规范形态。
            urls.append((f"{BASE}/docs/{name.replace('.md', '')}/", "0.8", "monthly",
                         src_date(DOCS / name)))

    # 落地页（如果这一轮生成了）
    if guides_built:
        urls.append((f"{BASE}/guides/", "0.9", "weekly",
                     max(m for _s, _z, m, _m in guides_built)))
        for gslug, _sz, gmod, _m in guides_built:
            urls.append((f"{BASE}/guides/{gslug}/", "0.8", "monthly", gmod))

    items = []
    for loc, pri, freq, lastmod in urls:
        items.append(
            f"  <url>\n"
            f"    <loc>{loc}</loc>\n"
            f"    <lastmod>{lastmod}</lastmod>\n"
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
    # 落地页同样三种形态归一。guides 是这一轮新增的目录，
    # 不写这三行的话 /guides/x、/guides/x.html 会和 /guides/x/ 同时 200，
    # 重演 12-14 文档区那次「整批判成备用网页」的事故。
    #
    # ★ 坑：原来是 f"...".ljust(37)，靠写字宽对齐。文档名短（≤26 字符）
    #   时对齐有效，但 guides 的 slug 长达 40 字符（如
    #   inkjet-ocv-open-source-vs-commercial），ljust 不截断也不补负号，
    #   结果是「/guides/x.html/guides/x/301」整条粘连成一行 —— CF 把
    #   第一个字段当路径、第二个字段当成 "/guides/x/301"（斜杠后带 301
    #   字样），于是线上出现 302 跳到 ".../x/301" 这种坏地址。
    #   Windows 本地测不出来，因为 _redirects 只在 CF 侧解析。
    #   改成先算最宽字段再 pad，长度不再依赖文件名。
    _rrows = []
    for name, _title, _desc in PAGES:
        if (DOCS / name).exists():
            s = name.replace(".md", "")
            _rrows.append((f"/docs/{s}.html", f"/docs/{s}/"))
            _rrows.append((f"/docs/{s}", f"/docs/{s}/"))
    for gslug, _sz, _mod, _m in guides_built:
        _rrows.append((f"/guides/{gslug}.html", f"/guides/{gslug}/"))
        _rrows.append((f"/guides/{gslug}", f"/guides/{gslug}/"))
    if _rrows:
        _w1 = max(len(a) for a, _b in _rrows) + 2
        _w2 = max(len(b) for _a, b in _rrows) + 2
        for a, b in _rrows:
            redirects.append(a.ljust(_w1) + b.ljust(_w2) + "301")
    redirects += [
        "",
        "# ── 静态资源与文档站放行（必须排在 301 之后）──",
        "/assets/*      /assets/:splat      200",
        "/docs/*        /docs/:splat        200",
        "/guides/*      /guides/:splat      200",
        "/robots.txt    /robots.txt         200",
        "/sitemap.xml   /sitemap.xml        200",
        "",
        "# 百度站长验证文件：校验器既不跟跳转也不接受重写，必须真是「路径 = 文件名+.html」",
        "/baidu_verify_codeva-8C5uJCEuXz.html  /baidu_verify_codeva-8C5uJCEuXz.html  200",
        "",
        "# IndexNow key 文件（Bing / Yandex 快速收录校验用，正文必须是 key 本身）",
        "/44b17413d88f486db641e823d76d1060d3991c1b.txt  /44b17413d88f486db641e823d76d1060d3991c1b.txt  200",
        "",
        "# 不设 /* 兜底：原先的 /* → /index.html 200 让任意垃圾路径都返回 200 首页，",
        "# 制造大量软 404。删掉后交给站点根 404.html，由 CF Pages 自动返回 404。",
        "# 首页是纯静态单页（无 pushState/history 路由），不受影响。",
    ]
    (ROOT / "site" / "_redirects").write_text("\n".join(redirects) + "\n", encoding="utf-8")
    print(f"  _redirects   {len(PAGES) * 2 + len(guides_built) * 2} 条规范化 301")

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
