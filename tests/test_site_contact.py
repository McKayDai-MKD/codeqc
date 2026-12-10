"""联系方式与结构化数据的存在性检查。

## 为什么需要

2026-12-10 用户的观察：「这个网站现在似乎没有联系方式」。

核实后确实如此 —— 页脚只有 GitHub，全站**一个 mailto 都没有**，
也没有任何结构化数据。对工业客户来说这是硬伤：
- 想买的人不一定用 GitHub
- 搜索引擎/AI 引擎读不到"这家是谁、怎么联系"

这类"少了一整块"的缺失不会报错，只能靠人肉发现。
这组测试把它变成会失败的红灯。
"""

import json
import re
import pytest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "site" / "index.html"
DOCS = ROOT / "site" / "docs"

# 商务邮箱。改这个值时要同时改 site/index.html 与 build-docs.py
CONTACT_EMAIL = "mckay@codeqc.net"


def _html() -> str:
    return INDEX.read_text(encoding="utf-8")


# ── 联系方式 ────────────────────────────────────────────
def test_homepage_has_mailto():
    """首页必须有 mailto 链接。"""
    assert f"mailto:{CONTACT_EMAIL}" in _html(), (
        f"首页没有 mailto:{CONTACT_EMAIL} —— 客户找不到人")


def test_homepage_has_contact_section():
    """首页正文必须有独立的联系区块，不能只藏在页脚。

    ★ 页脚不算：那是"已经滚到底才看到"的位置，
      而"想联系你"是一个明确意图，值得一个能通过导航跳过去的锚点。
    """
    s = _html()
    assert 'id="contact"' in s, "没有 #contact 区块"
    # 该区块必须在 <main> 内（是正文，不是页脚）
    main = re.search(r"<main[^>]*>(.*?)</main>", s, re.S)
    assert main, "找不到 <main>"
    assert 'id="contact"' in main.group(1), "#contact 在 <main> 外面"


def test_contact_reachable_from_nav():
    """导航里要有通往联系区块的入口。"""
    nav = re.search(r'<nav class="nav"[^>]*>(.*?)</nav>', _html(), re.S)
    assert nav, "找不到 nav"
    assert 'href="#contact"' in nav.group(1), "导航里没有 #contact 入口"


def test_contact_section_has_email_text():
    """联系区块里要**明文显示**邮箱，不能只有一个 mailto href。

    ★ 现场人员要把邮箱抄给别人、存进通讯录，甚至打印出来。
      只有 href 的话，屏幕上看到的是「联系我们」四个字，抄不了。
    """
    s = _html()
    m = re.search(r'<section[^>]*id="contact".*?</section>', s, re.S)
    assert m, "找不到联系区块"
    assert CONTACT_EMAIL in m.group(0), "联系区块里没有明文邮箱"


def test_docs_footer_has_mailto():
    """文档页页脚也要有邮箱 —— 读者常常是从文档页开始看的。"""
    sample = DOCS / "ALERTING.html"
    assert sample.exists(), "文档页没生成"
    assert f"mailto:{CONTACT_EMAIL}" in sample.read_text(encoding="utf-8"), (
        "文档页页脚没有邮箱")


def test_all_docs_have_mailto():
    """全部文档页都要有，不允许漏页。"""
    missing = []
    for f in sorted(DOCS.glob("*.html")):
        if f.name == "index.html":
            continue
        if f"mailto:{CONTACT_EMAIL}" not in f.read_text(encoding="utf-8"):
            missing.append(f.name)
    assert not missing, f"这些文档页缺邮箱：{missing}"


# ── 结构化数据 ──────────────────────────────────────────
def _ld_json() -> dict:
    s = _html()
    m = re.search(r'<script type="application/ld\+json">(.*?)</script>', s, re.S)
    assert m, "首页没有 JSON-LD 结构化数据"
    return json.loads(m.group(1))


def test_ld_json_is_valid():
    """结构化数据的 JSON 必须能解析 —— 语法错等于没有。"""
    d = _ld_json()
    assert "@context" in d
    assert "@graph" in d


def test_ld_json_has_organization_with_email():
    """Organization 里要有 email。

    ★ 这是给搜索引擎和 AI 引擎看的"你是谁、怎么联系"。
      没有它，机器只能从正文里瞎猜，而且经常猜不到。
    """
    d = _ld_json()
    orgs = [x for x in d["@graph"] if x.get("@type") == "Organization"]
    assert orgs, "没有 Organization 节点"
    org = orgs[0]
    assert org.get("email") == CONTACT_EMAIL, f"Organization.email 不对：{org.get('email')}"
    assert org.get("name"), "Organization 缺 name"
    assert org.get("url"), "Organization 缺 url"


def test_ld_json_email_matches_page_email():
    """结构化数据里的邮箱必须和页面显示的一致。

    ★ 不一致的话，机器读到一个、人看到另一个 ——
      客户照机器读的发信会石沉大海，而且没人知道为什么。
    """
    d = _ld_json()
    org = [x for x in d["@graph"] if x.get("@type") == "Organization"][0]
    assert org["email"] in _html(), (
        f"结构化数据里的 {org['email']} 在页面上找不到")


def test_ld_json_has_software_application():
    """要有 SoftwareApplication 节点，说明这是什么东西。"""
    d = _ld_json()
    apps = [x for x in d["@graph"] if x.get("@type") == "SoftwareApplication"]
    assert apps, "没有 SoftwareApplication 节点"
    app = apps[0]
    assert app.get("license"), "缺 license"
    assert app.get("codeRepository"), "缺 codeRepository"


# ── 页脚布局 ────────────────────────────────────────────
def test_footer_columns_match_blocks():
    """页脚网格列数必须 ≥ 区块数，否则最后一块会被挤到第二行。

    ★ 2026-12-10 实测踩到：加了「联系」区块后没同步列数
      （原来是 repeat(3, 1fr) + 品牌 = 4 列），
      第 5 块被挤到第二行最左边，孤零零一个，很难看。
      这种问题不报错，只能看出来 —— 所以用测试钉住。
    """
    s = _html()
    ft = re.search(r'<div class="ft-in">(.*?)<div class="ft-bottom">', s, re.S)
    assert ft, "找不到 .ft-in"
    blocks = len(re.findall(r'<h4>', ft.group(1))) + 1  # +1 是品牌块

    css = (ROOT / "site" / "assets" / "site.css").read_text(encoding="utf-8")
    m = re.search(r"\.ft-in \{ display: grid; grid-template-columns: ([^;]+);", css)
    assert m, "找不到 .ft-in 网格定义"
    decl = m.group(1)

    # 解析 "1.5fr repeat(4, 1fr)" → 5
    cols = 0
    for tok in decl.split():
        r = re.match(r"repeat\((\d+),", tok)
        if r:
            cols += int(r.group(1))
        elif not tok.startswith("repeat"):
            cols += 1
    assert cols >= blocks, (
        f"页脚有 {blocks} 个区块，但网格只有 {cols} 列 —— 最后一块会被挤到第二行")


def test_footer_contact_column_exists():
    """页脚必须有「联系」这一列。"""
    s = _html()
    ft = re.search(r'<div class="ft-in">(.*?)<div class="ft-bottom">', s, re.S)
    assert "<h4>联系</h4>" in ft.group(1), "页脚没有「联系」列"


# ── ★ 线上验证：CF 邮箱混淆会静默改写 mailto ──────────────
# 这个测试跑线上，默认跳过（离线/CI 没网时不该失败）。
# 手动跑：pytest tests/test_site_contact.py -k live --run-live
@pytest.mark.skipif(
    not __import__("os").environ.get("CODEQC_LIVE"),
    reason="线上检查，设 CODEQC_LIVE=1 才跑")
def test_live_no_email_obfuscation():
    """线上 HTML 里不能出现 Cloudflare 的邮箱混淆痕迹。

    ★ 2026-12-10 真实踩到的坑：
      Cloudflare 有个默认开启的「Email Address Obfuscation」，
      会把页面上的 mailto: 改写成
        <a href="/cdn-cgi/l/email-protection#加密串">
        <span class="__cf_email__">[email&#160;protected]</span>
      后果：
        1. 客户点击 mailto 失效
        2. 页面显示变成 [email protected]
        3. mkeo-check 这类机器读取读不到真实邮箱
      而**本地文件是对的、preview 域名是对的**，只有主站被改写 ——
      所以本地测试全绿，线上是坏的。必须直连主站查。
    """
    import urllib.request
    req = urllib.request.Request(
        "https://codeqc.net/", headers={"User-Agent": "codeqc-test"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    html = opener.open(req, timeout=25).read().decode("utf-8", "replace")

    assert "email-protection" not in html, (
        "Cloudflare 邮箱混淆已打开 —— 到 CF 后台关掉 "
        "Scrape Shield → Email Address Obfuscation")
    assert "__cf_email__" not in html, "页面仍有 CF 混淆占位元素"
    assert f"mailto:{CONTACT_EMAIL}" in html, "线上 mailto 链接丢失"
    assert html.count(CONTACT_EMAIL) >= 3, "线上明文邮箱太少，可能被改写"


# ── ★ 邮箱域名必须真的能收信 ────────────────────────────
@pytest.mark.skipif(
    not __import__("os").environ.get("CODEQC_LIVE"),
    reason="DNS 查询，设 CODEQC_LIVE=1 才跑")
def test_contact_email_domain_has_mx():
    """邮箱域名必须有 MX 记录。

    ★ 2026-12-10：把联系邮箱从 mckay@mk-service.cn 改成 mckay@codeqc.net 时，
      发现 codeqc.net **一条 MX 都没有** —— 页面上写着邮箱，客户一发就退回。
      这比"没有联系方式"更糟：客户发了信以为我们会回，等一周没动静。

      上线前必须先建好收信通道（本次用 CF Email Routing 转发到旧邮箱）。
      这条测试查 DNS，本地文件改对了也拦不住。
    """
    # ★ 用 dnspython 风格的手写查询不现实，这里用系统解析器；
    #   若解析器不通就 skip（不能因为本机网络问题报红 —— 那是假警报）。
    import socket
    import struct

    domain = CONTACT_EMAIL.split("@")[1]

    def query_mx(name: str, timeout: float = 8.0):
        """最小 DNS 查询：只问 MX（type 15），返回记录数。"""
        # 找一个可用解析器：优先系统 /etc/resolv.conf 太麻烦，
        # 直接用 socket 读系统配置拿到的 nameserver 不可靠，
        # 所以依次试常见公共 DNS。
        servers = ["223.5.5.5", "119.29.29.29", "8.8.8.8"]
        qid = 0x1234
        q = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)
        for part in name.split("."):
            q += bytes([len(part)]) + part.encode()
        q += b"\x00" + struct.pack(">HH", 15, 1)

        for srv in servers:
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.settimeout(timeout)
                sock.sendto(q, (srv, 53))
                data, _ = sock.recvfrom(2048)
                sock.close()
                # ancount 在偏移 6，2 字节
                ancount = struct.unpack(">H", data[6:8])[0]
                return ancount
            except Exception:
                continue
        return None

    ancount = query_mx(domain)
    if ancount is None:
        pytest.skip("DNS 解析不通（本机网络问题），跳过")

    assert ancount > 0, (
        f"{domain} 没有 MX 记录 —— "
        "邮箱收不到信，上线等于让客户白写信")
