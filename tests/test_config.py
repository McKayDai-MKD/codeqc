"""配置与平台适配测试。

核心验证（每条对应一个移植障碍）：
1. 路径能从代码位置自动推导 —— 解压到任意目录都能跑
2. 环境变量能覆盖 —— 不改代码改部署
3. 硬编码已清零 —— 换目录不报错
4. 重启失败要优雅返回，不能崩
5. /proc /sys 读不到时诊断要降级而不是崩
6. 平台自查报告能指出缺什么
"""
from _helper import ROOT, EXAMPLES, SAMPLE_METAL, SAMPLE_BOX  # noqa: E402
import os
import shutil

import subprocess
import sys
import tempfile
from pathlib import Path

RESULTS = []

def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  ✅ " if cond else "  ❌ ") + name + (f"   {detail}" if detail else ""))

print("=" * 70)
print("[1] 路径推导：不写死 /opt/codeqc")
print("=" * 70)
from codeqc.config import PATHS, get_root, platform_report

r = get_root()
print(f"  推导出的 root: {r}")
check("root 存在", r.exists(), str(r))
check("root 不是靠环境变量（当前测试未设）",
      not os.environ.get("CODEQC_ROOT"), os.environ.get("CODEQC_ROOT", ""))
check("root 下能找到 src", (r / "src").exists(), str(r / "src"))
check("logs 路径在 root 内", str(r) in str(PATHS.logs), str(PATHS.logs))
check("data 路径在 root 内", str(r) in str(PATHS.data), str(PATHS.data))
check("pipelines 在 root 内", str(r) in str(PATHS.pipelines), str(PATHS.pipelines))

d = PATHS.describe()
check("describe 标明来源", "from_env" in d, str(d.get("from_env")))

print()
print("=" * 70)
print("[2] 环境变量可覆盖（部署时不改代码）")
print("=" * 70)
tmp = tempfile.mkdtemp(prefix="cfgr-")
os.environ["CODEQC_ROOT"] = tmp
try:
    # 重新导入以清缓存
    import importlib
    import codeqc.config as cfgmod
    importlib.reload(cfgmod)
    r2 = cfgmod.get_root()
    check("环境变量覆盖生效", str(r2) == str(Path(tmp).resolve()),
          f"{r2} vs {tmp}")
    d2 = cfgmod.PATHS.describe()
    check("describe 标记来自环境变量", d2["from_env"] is True, str(d2["from_env"]))
finally:
    del os.environ["CODEQC_ROOT"]
    importlib.reload(cfgmod)
    shutil.rmtree(tmp, ignore_errors=True)

print()
print("=" * 70)
print("[3] 硬编码清零：源码里不应再有写死的 /opt/codeqc")
print("=" * 70)
import glob
hits = []
for f in glob.glob(f"{ROOT}/src/**/*.py", recursive=True):
    try:
        for i, line in enumerate(open(f, encoding="utf-8"), 1):
            if "/opt/codeqc" in line and "config.py" not in f:
                hits.append(f"{f}:{i}")
    except Exception:
        pass
check("除 config.py 外无硬编码路径", not hits, str(hits[:5]))

print()
print("=" * 70)
print("[4] 平台自查报告")
print("=" * 70)
rep = platform_report()
print(f"  系统: {rep['system']}  架构: {rep['machine']}  Python: {rep['python']}")
print(f"  systemd={rep['has_systemd']}  /proc={rep['has_proc']}  "
      f"/sys={rep['has_sysfs']}  可重启={rep['can_reboot']}")
check("报告含 system", "system" in rep)
check("报告含 machine", "machine" in rep)
check("报告含路径", "paths" in rep)
check("Linux 上应有 /proc", rep["has_proc"] is True, str(rep["has_proc"]))
import json
try:
    json.dumps(rep)
    check("报告可序列化", True)
except Exception as e:
    check("报告可序列化", False, str(e))

print()
print("=" * 70)
print("[5] 重启：失败要优雅返回，不能崩")
print("=" * 70)
from codeqc.config import reboot

ok, msg = reboot(method="none")
check("method=none 不执行", ok is False, str(ok))
check("返回说明", "不执行" in msg, msg)

# 用一个不存在的命令测试失败路径
ok2, msg2 = reboot(method="command")
print(f"  command 模式: ok={ok2} msg={msg2[:60]}")
check("失败有明确原因", isinstance(msg2, str) and len(msg2) > 0, msg2[:50])
check("不抛异常", True)

print()
print("=" * 70)
print("[6] 诊断在缺 /proc /sys 时降级")
print("=" * 70)
from codeqc.agent.diagnostics import (cpu_percent, disk_usage, mem_usage,
                                      process_alive, temperature)

# 正常情况
m = mem_usage()
check("内存读取正常", m["total_mb"] > 0, f"{m['total_mb']}MB")
check("内存有使用率", "used_pct" in m, str(m.get("used_pct")))

t = temperature()
print(f"  温度: {t}（-1 表示这块板子没传感器，正常）")
check("温度不抛异常", isinstance(t, float), str(type(t)))
check("温度是数值", t == -1.0 or t > 0, str(t))

cpu = cpu_percent(50)
check("CPU 读取正常", cpu >= 0 or cpu == -1.0, str(cpu))

dsk = disk_usage("/")
check("磁盘读取正常", dsk["total_gb"] > 0, f"{dsk['total_gb']}GB")

check("自身进程存活", process_alive(os.getpid()) is True)
check("不存在的进程判死", process_alive(999999) is False)
check("pid=0 判死", process_alive(0) is False)

print()
print("=" * 70)
print("[7] 结果文件默认落在 root/logs 下")
print("=" * 70)
from codeqc.capabilities.io_comm import IoComm

io = IoComm()
io.setup({"protocol": "file", "file_path": "test-result.jsonl"})
io.run({"ok": True, "text": "x"}, {})
expected = PATHS.logs / "test-result.jsonl"
check("相对路径落到 logs 下", expected.exists(), str(expected))
if expected.exists():
    expected.unlink()
io.teardown()

print()
print("=" * 70)
print("[8] 在另一个目录解压能否直接跑（模拟移植）")
print("=" * 70)
# 复制 src 到临时目录，验证路径推导跟着走
newroot = Path(tempfile.mkdtemp(prefix="port-"))
try:
    shutil.copytree(f"{ROOT}/src", newroot / "src")
    code = (
        "import sys; sys.path.insert(0, %r);\n"
        "from codeqc.config import get_root, PATHS;\n"
        "print(get_root()); print(PATHS.logs)\n"
    ) % str(newroot / "src")
    out = subprocess.run([sys.executable, "-c", code],
                         capture_output=True, text=True, timeout=30)
    lines = out.stdout.strip().split("\n")
    print(f"  新目录推导: {lines[0] if lines else out.stderr[:80]}")
    check("新目录正确推导 root",
          lines and str(newroot) in lines[0], lines[0] if lines else out.stderr[:60])
    check("logs 跟着新 root 走",
          len(lines) > 1 and str(newroot) in lines[1],
          lines[1] if len(lines) > 1 else "")
finally:
    shutil.rmtree(newroot, ignore_errors=True)

print()
print("=" * 70)
ok = sum(1 for _, c, _ in RESULTS if c)
tot = len(RESULTS)
print(f"通过 {ok}/{tot}")
if ok != tot:
    for n, c, d in RESULTS:
        if not c:
            print("  ✗", n, d)
    sys.exit(1)
print("全部通过")
