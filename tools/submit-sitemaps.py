#!/usr/bin/env python3
"""把 sitemap 提交到 Google Search Console 与 Bing Webmaster，并报告状态。

## 为什么单独写成脚本

手动提交过一次就懂了：两家 API 的坑完全不同，重走一遍要 40 分钟。

### Google 的坑
- oauth2.googleapis.com 直连超时、走环境变量里的代理（64947）返回 **502**
- 只有 Clash 7897 能通。所以这里**多代理依次尝试**，不写死一个
- 服务账号要有 siteFullUser 权限才能提交（只读权限会 403）

### Bing 的坑
- `SubmitFeed` 不能把参数放 query string（会返回 InvalidParameter）
- 必须 POST JSON body：{"siteUrl": ..., "feedUrl": ...}
- 空 body 会 411（要求 Content-Length）
- POST 不带 -d 时 curl 会自己加长度，但 Python 侧要显式传 b""

用法：
    python tools/submit-sitemaps.py                    # 查状态
    python tools/submit-sitemaps.py --submit           # 提交并复查
    python tools/submit-sitemaps.py --site sc-domain:example.com --sitemap https://example.com/sitemap.xml
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

WS = Path(__file__).resolve().parent.parent.parent.parent
GSC_KEY = WS / "growth-platform" / "config" / "gsc.json"
BING_KEY = WS / "growth-platform" / "config" / "bing.json"

DEFAULT_SITE = "sc-domain:codeqc.net"
DEFAULT_SITEMAP = "https://codeqc.net/sitemap.xml"
GSC_SCOPE = "https://www.googleapis.com/auth/webmasters"


# ── 多代理 ────────────────────────────────────────────
def openers():
    """依次尝试：Clash 7897 → 环境变量 → 直连。

    ★ 顺序不能反。环境变量里的 HTTPS_PROXY 常是别的工具留下的，
      实测连 oauth2.googleapis.com 回 502 tunnel failed。
    """
    cands = ["http://127.0.0.1:7897"]
    env = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if env:
        cands.append(env)
    out = []
    for px in dict.fromkeys(cands):
        out.append((px, urllib.request.build_opener(
            urllib.request.ProxyHandler({"https": px, "http": px}))))
    # 直连必须显式传空 ProxyHandler，否则默认 opener 还会读环境变量
    out.append(("direct", urllib.request.build_opener(urllib.request.ProxyHandler({}))))
    return out


# ── Google ────────────────────────────────────────────
def _b64(b: bytes) -> bytes:
    return base64.urlsafe_b64encode(b).rstrip(b"=")


def gsc_token(sa: dict) -> str:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    now = int(time.time())
    header = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claim = _b64(json.dumps({
        "iss": sa["client_email"],
        "scope": GSC_SCOPE,
        "aud": "https://oauth2.googleapis.com/token",
        "iat": now, "exp": now + 3600,
    }).encode())
    signing_input = header + b"." + claim
    pk = serialization.load_pem_private_key(sa["private_key"].encode(), password=None)
    sig = pk.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    assertion = (signing_input + b"." + _b64(sig)).decode()

    data = urllib.parse.urlencode({
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "assertion": assertion,
    }).encode()

    last = None
    for name, op in openers():
        try:
            req = urllib.request.Request("https://oauth2.googleapis.com/token", data=data)
            r = json.load(op.open(req, timeout=25))
            print(f"    取 token via {name}")
            return r["access_token"]
        except Exception as e:
            last = e
            print(f"    {name} 失败: {type(e).__name__} {str(e)[:60]}")
    raise RuntimeError(f"所有通道都取不到 token: {last}")


def gsc_api(path: str, tok: str, method="GET", payload=None):
    req = urllib.request.Request(
        "https://www.googleapis.com/webmasters/v3" + path,
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
        data=json.dumps(payload).encode() if payload else None,
        method=method)
    for name, op in openers():
        try:
            r = op.open(req, timeout=30)
            body = r.read().decode()
            return json.loads(body) if body.strip() else {"_ok": True, "_status": r.status}
        except urllib.error.HTTPError as e:
            return {"_error": e.code, "_body": e.read().decode()[:200]}
        except Exception:
            continue
    return {"_error": "all proxies failed"}


# ── Bing ──────────────────────────────────────────────
def bing_api(endpoint: str, key: str, site: str, feed: str | None = None) -> dict:
    if feed:
        # ★ 必须 JSON body，query string 会 InvalidParameter
        url = f"https://ssl.bing.com/webmaster/api.svc/json/{endpoint}?apikey={key}"
        data = json.dumps({"siteUrl": site, "feedUrl": feed}).encode()
        method = "POST"
    else:
        url = (f"https://ssl.bing.com/webmaster/api.svc/json/{endpoint}"
               f"?siteUrl={urllib.parse.quote(site, safe='')}&apikey={key}")
        data, method = b"", "GET"

    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    for name, op in openers():
        try:
            r = op.open(req, timeout=40)
            body = r.read().decode()
            return json.loads(body) if body.strip() else {}
        except urllib.error.HTTPError as e:
            return {"_error": e.code, "_body": e.read().decode()[:200]}
        except Exception:
            continue
    return {"_error": "all proxies failed"}


# ── 主流程 ────────────────────────────────────────────
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--site", default=DEFAULT_SITE)
    ap.add_argument("--sitemap", default=DEFAULT_SITEMAP)
    ap.add_argument("--bing-site", default=None, help="Bing 的 siteUrl，默认从 sitemap 推")
    ap.add_argument("--submit", action="store_true", help="真的提交，不加只查状态")
    a = ap.parse_args()

    bing_site = a.bing_site or (a.sitemap.split("/sitemap")[0] + "/")

    # ── Google ──
    print("\n=== Google Search Console ===")
    sa = json.load(open(GSC_KEY, encoding="utf-8"))
    tok = gsc_token(sa)
    q = urllib.parse.quote(a.site, safe="")

    perm = gsc_api(f"/sites/{q}", tok)
    if "_error" in perm:
        print(f"  ❌ 读属性失败: {perm}")
        return 1
    level = perm.get("permissionLevel")
    print(f"  属性: {perm.get('siteUrl')}  权限: {level}")
    if level in ("siteRestrictedUser",):
        print("  ⚠ 只读权限，无法提交 sitemap")

    if a.submit and level != "siteRestrictedUser":
        feed = urllib.parse.quote(a.sitemap, safe="")
        r = gsc_api(f"/sites/{q}/sitemaps/{feed}", tok, method="PUT")
        if r.get("_ok"):
            print(f"  ✅ sitemap 已提交（HTTP {r.get('_status')}）")
        else:
            print(f"  ❌ 提交失败: {r}")

    d = gsc_api(f"/sites/{q}/sitemaps", tok)
    sms = (d or {}).get("sitemap", [])
    print(f"  已登记 sitemap: {len(sms)} 个")
    for m in sms:
        print(f"    {m.get('path')}  lastSubmitted={m.get('lastSubmitted')}")
        for c in m.get("contents", []):
            print(f"      {c.get('type')}: {c.get('submitted')} 条")
        print(f"      errors={m.get('errors')} warnings={m.get('warnings')}")

    # ── Bing ──
    print("\n=== Bing Webmaster ===")
    bkey = json.load(open(BING_KEY, encoding="utf-8"))["api_key"]

    sites = bing_api("GetUserSites", bkey, bing_site).get("d", [])
    urls = [s.get("Url") for s in sites]
    if bing_site not in urls:
        print(f"  ❌ 站点未添加: {bing_site}（现有 {len(urls)} 个）")
        return 1
    print(f"  ✅ 站点已添加（共 {len(urls)} 个）")

    if a.submit:
        r = bing_api("SubmitFeed", bkey, bing_site, a.sitemap)
        if "_error" in r:
            print(f"  ❌ 提交失败: {r}")
        else:
            print(f"  ✅ sitemap 已提交")

    feeds = bing_api("GetFeeds", bkey, bing_site).get("d", [])
    print(f"  已登记 sitemap: {len(feeds)} 个")
    for f in feeds:
        print(f"    {f.get('Url')}")
        print(f"      status={f.get('Status')} urls={f.get('UrlCount')}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
