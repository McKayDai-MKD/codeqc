"""Agent 集成测试：启动真实 HTTP 服务，验证各接口。

关键验证点：
1. Agent 能独立启动和响应
2. 拒绝监听 0.0.0.0（安全约束）
3. 遥测不含任何敏感字段
4. 审计日志真的写了
5. 各接口的错误处理不崩溃
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  ✅ " if cond else "  ❌ ") + name + (f"   {detail}" if detail else ""))


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def req(port, path, method="GET", body=None, timeout=3):
    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method)
    if data:
        r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            raw = resp.read().decode()
            try:
                return resp.status, json.loads(raw)
            except Exception:
                return resp.status, raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, raw
    except Exception as e:
        return 0, str(e)


def main():
    root = Path(tempfile.mkdtemp(prefix="codeqc-agent-"))
    port = free_port()
    logfile = root / "app.log"
    logfile.write_text("line1\nline2\nERROR something failed\nline4\n")

    print(f"测试目录: {root}")
    print(f"监听端口: {port}")

    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")

    proc = subprocess.Popen(
        [sys.executable, "-m", "codeqc.agent.server",
         "--host", "127.0.0.1", "--port", str(port),
         "--root", str(root), "--log", str(logfile)],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )

    # 等待启动
    up = False
    for _ in range(50):
        code, _ = req(port, "/api/health", timeout=1)
        if code == 200:
            up = True
            break
        time.sleep(0.2)

    try:
        print("\n[1] 启动与健康检查")
        check("服务已启动", up)
        if not up:
            print(proc.stdout.read() if proc.stdout else "")
            return 1
        code, body = req(port, "/api/health")
        check("health 返回 200", code == 200, str(code))
        check("含 agent_uptime_sec", "agent_uptime_sec" in (body or {}), str(body)[:60])

        print("\n[2] 遥测")
        code, tel = req(port, "/api/telemetry")
        check("telemetry 返回 200", code == 200, str(code))
        need = ["ts", "uptime_sec", "cpu_pct", "mem_used_mb", "disk_used_pct", "hostname"]
        missing = [k for k in need if k not in (tel or {})]
        check("必需字段齐全", not missing, f"缺 {missing}" if missing else "")
        # 关键：不能含敏感字段
        forbidden = ["image", "text", "ocr", "result", "product", "customer", "sn"]
        bad = [k for k in (tel or {}) if any(f in k.lower() for f in forbidden)]
        check("不含敏感字段", not bad, f"发现 {bad}" if bad else "")
        check("cpu_pct 是数值", isinstance((tel or {}).get("cpu_pct"), (int, float)),
              str((tel or {}).get("cpu_pct")))

        print("\n[3] 版本信息")
        code, ver = req(port, "/api/version")
        check("version 返回 200", code == 200, str(code))
        check("含 current 字段", "current" in (ver or {}), str(ver)[:60])

        print("\n[4] 日志读取")
        code, logs = req(port, "/api/logs")
        check("logs 返回 200", code == 200, str(code))
        check("能读到 ERROR 行", "ERROR" in str(logs), str(logs)[:40].replace("\n", "|"))

        print("\n[5] 统计推送（只接受数值）")
        code, _ = req(port, "/api/stats", "POST", {
            "detect_count_last_1h": 3600,
            "ng_rate_last_1h": 0.021,
            "avg_ms_last_1h": 187,
            "evil_text_field": "这是不该被接受的文本",
        })
        check("stats 接受", code == 200, str(code))
        code, tel2 = req(port, "/api/telemetry")
        check("统计已合并", (tel2 or {}).get("detect_count_last_1h") == 3600,
              str((tel2 or {}).get("detect_count_last_1h")))
        check("文本字段被丢弃", "evil_text_field" not in (tel2 or {}),
              str([k for k in (tel2 or {}) if "evil" in k]))

        print("\n[6] 错误处理")
        code, _ = req(port, "/api/nonexistent")
        check("未知路径 404", code == 404, str(code))
        code, r = req(port, "/api/upgrade", "POST", {})
        check("缺参数报 400", code == 400, str(code))
        code, r = req(port, "/api/upgrade", "POST", {"package": "/no/such.pkg"})
        check("包不存在不崩溃", code == 200 and not r.get("ok"), str(r)[:50])
        code, r = req(port, "/api/restart_app", "POST", {})
        check("无 pid 时优雅拒绝", code == 400, str(code))
        code, r = req(port, "/api/rollback", "POST", {})
        check("无版本时回滚优雅失败", code == 200 and not r.get("ok"), str(r)[:50])

        print("\n[7] 诊断包")
        code, diag = req(port, "/api/diag")
        check("diag 返回 200", code == 200, str(code))
        check("含 telemetry", "telemetry" in (diag or {}))
        check("含 log_tail", "log_tail" in (diag or {}))

        print("\n[8] 审计日志")
        audit = root / "audit.log"
        check("审计文件已创建", audit.exists())
        if audit.exists():
            content = audit.read_text(encoding="utf-8")
            check("记录了 upgrade 失败", '"upgrade"' in content, content[:80].replace("\n", "|"))
            check("记录了 rollback", '"rollback"' in content)
            check("每条含 remote", '"remote"' in content)

        print("\n[9] 拒绝监听 0.0.0.0（安全约束）")
        p2 = free_port()
        proc2 = subprocess.Popen(
            [sys.executable, "-m", "codeqc.agent.server",
             "--host", "0.0.0.0", "--port", str(p2), "--root", str(root)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        time.sleep(2.0)
        # 若真监听了 0.0.0.0，从本机非回环地址也能连
        try:
            s = socket.socket()
            s.settimeout(1)
            s.connect(("127.0.0.1", p2))
            connected = True
            s.close()
        except Exception:
            connected = False
        proc2.terminate()
        try:
            out2 = proc2.communicate(timeout=3)[0]
        except Exception:
            out2 = ""
        check("0.0.0.0 被拒绝", "拒绝监听 0.0.0.0" in out2, out2[:120].replace("\n", "|"))
        check("改监听 127.0.0.1（仅回环可用）", connected,
              "仍可通过回环访问，说明降级成功" if connected else "未启动")

    finally:
        proc.terminate()
        try:
            proc.communicate(timeout=5)
        except Exception:
            proc.kill()
        import shutil
        shutil.rmtree(root, ignore_errors=True)

    ok = sum(1 for _, c, _ in RESULTS if c)
    tot = len(RESULTS)
    print("\n" + "=" * 56)
    print(f"通过 {ok}/{tot}")
    if ok != tot:
        print("失败项:")
        for n, c, d in RESULTS:
            if not c:
                print("  ✗", n, d)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
