"""agent 的访问控制：只读随便看，写操作要 token。

## 为什么必须有这个

`agent` 原来只监听 `127.0.0.1`，理由写在代码里：

> 第一版升级包无签名，不允许暴露到所有网卡

这个判断是对的 —— 因为 **agent 当时完全没有鉴权**：
局域网里任何人 `POST /api/reboot` 就能重启产线机器，
`POST /api/upgrade` 就能装一个任意包。

但上位机要从**另一台机器**拉数据，就必须开放局域网。

## 解法：按操作的危险程度分级

| 类别 | 例子 | 要求 |
|---|---|---|
| **只读** | health / telemetry / version / stats | 局域网内匿名可访问 |
| **写操作** | restart_app / reboot / upgrade / rollback / recover | 必须带 token |

★ 为什么只读可以匿名：
  这些接口只返回运行指标（CPU/内存/磁盘/版本），
  源码注释里已明确"不含任何产品信息、图像、识别文本"。
  泄露的后果是"别人知道你机器忙不忙"，可接受。

★ 为什么写操作必须鉴权：
  后果是"别人能重启你的产线"或"能装任意包"。不可接受。

## token 怎么来的

首次启动自动生成一个随机 token 写到 `agent-token` 文件（权限 0600）。

★ 不写死在配置文件里：写死会进 git，等于公开。
★ 不用简单密码：产线网络常年在内网，但内网≠安全（U 盘、笔记本、访客 WiFi）。

## 兼容旧行为

默认 `bind = 127.0.0.1`（保持原样，最安全）。
要开放局域网必须显式指定 IP，且**必须**配有 token。
如果显式监听非 127 地址但没 token，**拒绝启动并说明原因** ——
不能静默降级成"监听成功但谁都能重启"。
"""

from __future__ import annotations

import hmac
import os
import secrets
import stat
from pathlib import Path


# 只读接口：局域网匿名可访问
READONLY_PATHS = frozenset({
    "/api/health",
    "/api/telemetry",
    "/api/version",
    "/api/diag",
    "/api/logs",
})

# 写操作：必须带 token
WRITE_PATHS = frozenset({
    "/api/stats",          # 检测主程序推送统计（本机，但仍走鉴权更一致）
    "/api/restart_app",
    "/api/reboot",
    "/api/collect_diag",
    "/api/recover",
    "/api/upgrade",
    "/api/rollback",
})


class AuthError(Exception):
    """鉴权失败。"""


def load_or_create_token(path: str | Path) -> str:
    """读 token，没有就生成一个。

    ★ 文件权限设成 0600：同机其他用户读不到。
      不设的话，普通用户能读到 root 的 token，等于没鉴权。
    """
    p = Path(path)
    if p.exists():
        try:
            tok = p.read_text(encoding="utf-8").strip()
            if tok:
                return tok
        except OSError:
            pass

    tok = secrets.token_urlsafe(32)
    p.parent.mkdir(parents=True, exist_ok=True)
    # 先建文件再写，避免中间状态被读到
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, tok.encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.chmod(str(p), stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    return tok


def _extract_token(headers: dict, query: str) -> str:
    """从请求头或 query 里取 token。

    三种写法都支持，因为不同调用方方便的方式不同：
    - `Authorization: Bearer <token>`（标准，推荐）
    - `X-Codeqc-Token: <token>`（简单，脚本好用）
    - `?token=<token>`（最方便，但会进日志，不推荐用于生产）
    """
    h = {k.lower(): v for k, v in headers.items()}
    auth = h.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    if h.get("x-codeqc-token"):
        return h["x-codeqc-token"].strip()
    for part in (query or "").split("&"):
        if part.startswith("token="):
            return part[6:]
    return ""


def check(
    method: str,
    path: str,
    headers: dict,
    query: str,
    token: str,
    remote: str,
    allow_anonymous_readonly: bool = True,
) -> tuple[bool, str]:
    """判这条请求该不该放行。

    返回 (是否放行, 原因)。原因是给人看的，会写进日志。

    ★ 用 hmac.compare_digest 而不是 ==：
      字符串比较是短路的，理论上能被计时攻击逐字节猜出来。
      token 校验这种地方用常量时间比较是基本要求。
    """
    p = (path or "").split("?")[0]

    # 本机永远放行（检测主程序通过 127.0.0.1 推统计，不该让它也带 token）
    if remote in ("127.0.0.1", "::1", ""):
        return True, "本机"

    is_read = method.upper() in ("GET", "HEAD")
    if is_read and p in READONLY_PATHS:
        return True, "只读接口"

    supplied = _extract_token(headers, query)
    if not supplied:
        if is_read and p not in READONLY_PATHS and allow_anonymous_readonly:
            # 未知的只读路径：不认识就拒绝，不要默认放行
            return False, f"未鉴权的未知接口 {p}"
        return False, "缺 token"

    if hmac.compare_digest(supplied, token):
        return True, "token 正确"
    return False, "token 错误"


def validate_bind(host: str, token_configured: bool) -> str:
    """校验监听地址是否安全。返回最终要用的 host。

    ★ 这是本模块最重要的一条：
      宁可起不来，也不能"起是起来了，但谁都能重启产线"。
    """
    if host in ("0.0.0.0", "::"):
        raise AuthError(
            "拒绝监听 0.0.0.0。\n"
            "  原因：这会把管理接口暴露到所有网卡，包括外网。\n"
            "  如果确实要开放局域网，请显式指定本机网卡 IP，例如\n"
            "      codeqc-agent --host 192.168.1.50\n"
            "  并且必须设置 CODEQC_AGENT_TOKEN（或让它自动生成）。")
    if host not in ("127.0.0.1", "::1", "localhost") and not token_configured:
        raise AuthError(
            f"监听 {host} 但没配置 token，拒绝启动。\n"
            "  原因：局域网内任何人都能调用 /api/reboot 重启这台机器。\n"
            "  解决办法：删掉 agent-token 文件让它重新生成，"
            "或设置环境变量 CODEQC_AGENT_TOKEN。")
    return host
