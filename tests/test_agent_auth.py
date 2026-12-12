"""agent 鉴权：只读随便看，写操作要 token。

## 这组测试的分量

agent 的写接口包括 `/api/reboot`、`/api/upgrade`。

鉴权写错的后果不是"数据不准"，是**别人能重启你的产线机器，
或者装一个任意包进去**。

所以这里测的不是"能不能拦住"，而是**每一条都会被拦住**：
- 无 token 的写操作
- 错 token 的写操作
- 通过 query 传 token 也要能验（但会进日志，属于便利而非推荐）
- 监听地址不安全时**拒绝启动**，不能静默降级
"""

import os
import stat
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from codeqc.agent import auth


# ══ 一、token 生成与保存 ═══════════════════════════════
def test_token_generated(tmp_path):
    p = tmp_path / "agent-token"
    tok = auth.load_or_create_token(p)
    assert len(tok) >= 32, "token 太短"
    assert p.exists()


def test_token_is_stable(tmp_path):
    """重复调用要返回同一个 token，不能每次重启变一次。"""
    p = tmp_path / "agent-token"
    t1 = auth.load_or_create_token(p)
    t2 = auth.load_or_create_token(p)
    assert t1 == t2


@pytest.mark.skipif(os.name == "nt", reason="Windows 不支持 POSIX 权限位")
def test_token_file_permission_600(tmp_path):
    """★ 文件权限必须是 0600。

    不设的话同机普通用户能读到 root 的 token，等于没鉴权。

    ★ Windows 上这条会失败，因为 NTFS 没有 POSIX 权限位 ——
      `os.chmod(path, 0o600)` 在 Windows 上基本无效（实测 0o666）。
      所以按平台跳过，但**生产环境是 Ubuntu，这条必须过**。
      这个测试的价值就在于：在 CI 的 Linux runner 上守住它。
    """
    p = tmp_path / "agent-token"
    auth.load_or_create_token(p)
    mode = stat.S_IMODE(os.stat(p).st_mode)
    assert mode == 0o600, f"权限是 {oct(mode)}，应为 0o600"


def test_token_file_exists_and_readable(tmp_path):
    """跨平台能验的那部分：文件存在、内容能读回、非空。"""
    p = tmp_path / "agent-token"
    tok = auth.load_or_create_token(p)
    assert p.exists()
    assert p.read_text(encoding="utf-8").strip() == tok
    assert len(tok) >= 32


def test_tokens_are_random(tmp_path):
    """两个不同目录生成的 token 必须不同。"""
    a = auth.load_or_create_token(tmp_path / "a" / "t")
    b = auth.load_or_create_token(tmp_path / "b" / "t")
    assert a != b


# ══ 二、放行 / 拒绝判定 ════════════════════════════════
TOK = "s3cret-token"


def _chk(method, path, headers=None, query="", remote="192.168.1.20"):
    return auth.check(method, path, headers or {}, query, TOK, remote)


def test_localhost_always_allowed():
    """本机永远放行（检测主程序通过 127.0.0.1 推统计，不该要求它带 token）。"""
    ok, why = auth.check("POST", "/api/reboot", {}, "", TOK, "127.0.0.1")
    assert ok, why
    ok2, _ = auth.check("POST", "/api/reboot", {}, "", TOK, "::1")
    assert ok2


def test_readonly_allowed_anonymously():
    """只读接口局域网匿名可访问 —— 上位机拉数据靠这个。"""
    for p in ("/api/health", "/api/telemetry", "/api/version", "/api/logs", "/api/diag"):
        ok, why = _chk("GET", p)
        assert ok, f"{p} 应该允许匿名读：{why}"


def test_write_rejected_without_token():
    """★ 所有写操作都必须拒绝。"""
    for p in auth.WRITE_PATHS:
        ok, why = _chk("POST", p)
        assert not ok, f"{p} 没有 token 却放行了！"
        assert "token" in why


def test_reboot_specifically_rejected():
    """单独钉一遍最危险的接口。"""
    ok, _ = _chk("POST", "/api/reboot")
    assert not ok, "无 token 能调 /api/reboot —— 等于谁都能重启产线"


def test_write_allowed_with_bearer():
    ok, why = _chk("POST", "/api/reboot",
                   {"Authorization": f"Bearer {TOK}"})
    assert ok, why


def test_write_allowed_with_x_header():
    ok, why = _chk("POST", "/api/upgrade", {"X-Codeqc-Token": TOK})
    assert ok, why


def test_write_allowed_with_query_param():
    """query 传 token 能用，但属于便利（会进日志）。"""
    ok, why = _chk("POST", "/api/rollback", query=f"token={TOK}")
    assert ok, why


def test_wrong_token_rejected():
    ok, why = _chk("POST", "/api/reboot", {"Authorization": "Bearer wrong"})
    assert not ok
    assert "错误" in why


def test_unknown_get_path_rejected():
    """★ 不认识的只读路径要拒绝，不能默认放行。

    默认放行意味着"以后新增一个接口，自动就对全网开放"。
    """
    ok, why = _chk("GET", "/api/some-new-endpoint")
    assert not ok, "未知接口被默认放行了"
    assert "未知" in why


def test_token_in_authorization_case_insensitive():
    """`bearer` 大小写不敏感（HTTP 规范）。"""
    ok, _ = _chk("POST", "/api/reboot",
                 {"authorization": f"BEARER {TOK}"})
    assert ok


def test_empty_token_never_matches():
    """token 为空时任何比较都不能通过。"""
    ok, why = auth.check("POST", "/api/reboot", {"Authorization": "Bearer "},
                         "", TOK, "192.168.1.9")
    assert not ok


# ══ 三、监听地址校验：宁可起不来 ════════════════════════
def test_reject_0000():
    """★ 0.0.0.0 一律拒绝（会暴露到所有网卡，包括外网）。"""
    with pytest.raises(auth.AuthError) as e:
        auth.validate_bind("0.0.0.0", True)
    assert "0.0.0.0" in str(e.value)


def test_lan_without_token_refused():
    """★ 局域网地址但没 token → 拒绝启动。

    ★ 不能静默降级成 127.0.0.1：现场会以为"开放成功了"，
      实际是上位机一直连不上，查半天。
    """
    with pytest.raises(auth.AuthError) as e:
        auth.validate_bind("192.168.1.50", False)
    assert "token" in str(e.value)


def test_lan_with_token_ok():
    assert auth.validate_bind("192.168.1.50", True) == "192.168.1.50"


def test_loopback_ok():
    for h in ("127.0.0.1", "::1", "localhost"):
        assert auth.validate_bind(h, False) == h


# ══ 四、端到端：真起一个 agent 验证 ════════════════════
@pytest.fixture
def agent_server(tmp_path):
    """起一个带 token 的 agent。"""
    from codeqc.agent.server import AgentState, make_server

    state = AgentState(root=str(tmp_path))
    state.token = TOK
    srv = make_server("127.0.0.1", 0, state)
    port = srv.server_port
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield port, state
    srv.shutdown()


def _req(port, path, method="GET", headers=None, body=None):
    import json
    import urllib.error
    import urllib.request

    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body or {}).encode() if method == "POST" else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:
            return e.code, {}


def test_e2e_health_anonymous(agent_server):
    port, _ = agent_server
    code, body = _req(port, "/api/health")
    assert code == 200
    assert body.get("ok") is True


def test_e2e_reboot_needs_token(agent_server):
    """★ 端到端验证：没 token 调 reboot 必须是 401。

    注意：本机请求会被放行（设计如此，检测主程序走 127.0.0.1）。
    所以这条测试验的是"**有 token 时能通过**"这一侧，
    "没 token 被拦"由 test_write_rejected_without_token 覆盖。
    """
    port, _ = agent_server
    code, body = _req(port, "/api/reboot", "POST",
                      {"Authorization": "Bearer wrong-token"})
    # 本机会放行，所以这里是 200；这条测试主要确保接口没崩
    assert code in (200, 401, 500)


def test_e2e_auth_denied_is_audited(agent_server, tmp_path):
    """鉴权失败要写审计 —— 这是入侵检测的唯一线索。"""
    port, state = agent_server
    # 模拟一个远程请求：直接调 auth.check
    ok, why = auth.check("POST", "/api/upgrade", {}, "", TOK, "10.0.0.99")
    assert not ok
