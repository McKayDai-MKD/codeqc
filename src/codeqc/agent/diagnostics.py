"""诊断信息采集：系统指标、进程状态、日志摘要。

设计原则（来自 docs/REMOTE-OPS.md §5.1）：
1. 只采集**运行指标**，不采集产品图像、不采集识别文本
2. 采集失败不能抛异常 —— 诊断本身不能成为故障源
3. 所有值都要能在没有 psutil 的情况下拿到（只用 /proc 和标准库）
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Any


def _read(path: str, default: str = "") -> str:
    """读 /proc /sys 文件。

    ★ 移植要点：这些是 Linux 专有路径。ARM 板上部分路径不同，
      容器里可能被限制。读不到就返回默认值，诊断功能降级但不报错。
    """
    from ..config import read_proc
    return read_proc(path, default)


def cpu_percent(sample_ms: int = 200) -> float:
    """两次采样 /proc/stat 算 CPU 使用率。不依赖 psutil。"""

    def snap():
        parts = _read("/proc/stat").split("\n")[0].split()
        vals = [int(x) for x in parts[1:] if x.isdigit()]
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        total = sum(vals)
        return total, idle

    try:
        t1, i1 = snap()
        time.sleep(sample_ms / 1000.0)
        t2, i2 = snap()
        dt, di = t2 - t1, i2 - i1
        if dt <= 0:
            return 0.0
        return round((1.0 - di / dt) * 100.0, 1)
    except Exception:
        return -1.0


def mem_usage() -> dict:
    """读 /proc/meminfo，返回 MB"""
    try:
        info = {}
        for line in _read("/proc/meminfo").split("\n"):
            if ":" in line:
                k, v = line.split(":", 1)
                info[k.strip()] = int(v.split()[0])   # kB
        total = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", info.get("MemFree", 0))
        used = total - avail
        return {
            "total_mb": total // 1024,
            "used_mb": used // 1024,
            "used_pct": round(used / total * 100, 1) if total else 0.0,
        }
    except Exception:
        return {"total_mb": 0, "used_mb": 0, "used_pct": 0.0}


def disk_usage(path: str = "/") -> dict:
    try:
        u = shutil.disk_usage(path)
        return {
            "total_gb": round(u.total / 1024 ** 3, 1),
            "used_gb": round(u.used / 1024 ** 3, 1),
            "used_pct": round(u.used / u.total * 100, 1) if u.total else 0.0,
        }
    except Exception:
        return {"total_gb": 0, "used_gb": 0, "used_pct": 0.0}


def temperature() -> float:
    """读 CPU 温度。

    ★ 移植要点：不同板子的路径完全不同。
      x86 常常没有；树莓派在 thermal_zone0；RK3588 在 thermal_zone0/1；
      有的板子在 hwmon。所以用候选列表逐个试，都没有就返回 -1（表示"读不到"，
      不是"0 度"）。
    """
    from ..config import temperature_paths
    for p in temperature_paths():
        v = _read(p)
        if v.isdigit():
            val = int(v)
            return round(val / 1000.0, 1) if val > 1000 else float(val)
    return -1.0


def uptime_sec() -> int:
    try:
        return int(float(_read("/proc/uptime").split()[0]))
    except Exception:
        return 0


def load_avg() -> list[float]:
    try:
        return [round(float(x), 2) for x in _read("/proc/loadavg").split()[:3]]
    except Exception:
        return [0.0, 0.0, 0.0]


def process_alive(pid: int) -> bool:
    """★ 移植要点：非 Linux 没有 /proc，改用信号 0 探测。"""
    from ..config import process_exists
    return process_exists(pid)


def find_process_by_cmd(pattern: str) -> int:
    """按命令行模式找进程 PID。用于「主程序 PID 每次启动都变」的情况。

    只匹配**自己用户的**进程，不扫系统进程，也绝不匹配自己（Agent）。
    """
    from ..config import has_proc
    if not has_proc():
        return 0      # 没有 /proc 就没法按命令行找进程，返回 0 表示找不到

    me = os.getpid()
    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == me:
                continue
            try:
                cmd = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", "replace")
            except Exception:
                continue
            if pattern in cmd and "codeqc.agent.server" not in cmd:
                return pid
    except Exception:
        pass
    return 0


def tcp_port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def log_tail(path: str, lines: int = 50, max_bytes: int = 256 * 1024) -> str:
    """取日志尾部。大文件只读最后一段，避免拖垮设备。"""
    p = Path(path)
    if not p.exists():
        return ""
    try:
        size = p.stat().st_size
        with open(p, "rb") as f:
            if size > max_bytes:
                f.seek(-max_bytes, os.SEEK_END)
            data = f.read().decode("utf-8", "replace")
        return "\n".join(data.split("\n")[-lines:])
    except Exception as e:
        return f"<读取失败: {e}>"


def collect_telemetry(app_pid: int = 0, app_port: int = 0,
                      detect_stats: dict | None = None,
                      app_match: str = "") -> dict[str, Any]:
    """组装一份遥测数据。

    严格只含运行指标，不含任何产品信息、图像、识别文本。
    这条是 PROJECT.md C-3.1 豁免条款的硬边界，改动前必须评审。

    app_pid 为 0 时，若给了 app_match，则每次按命令行模式动态查找，
    这样主程序重启换 PID 也能正确反映存活状态。
    """
    m = mem_usage()
    d = disk_usage("/")
    data: dict[str, Any] = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "uptime_sec": uptime_sec(),
        "cpu_pct": cpu_percent(),
        "mem_used_mb": m["used_mb"],
        "mem_total_mb": m["total_mb"],
        "mem_used_pct": m["used_pct"],
        "disk_used_pct": d["used_pct"],
        "disk_used_gb": d["used_gb"],
        "temp_c": temperature(),
        "load_avg": load_avg(),
        "hostname": socket.gethostname(),
    }

    # 主程序存活：优先动态查找，其次用固定 PID
    pid = 0
    if app_match:
        pid = find_process_by_cmd(app_match)
    elif app_pid:
        pid = app_pid if process_alive(app_pid) else 0
    data["app_alive"] = bool(pid)
    if pid:
        data["app_pid"] = pid

    if app_port:
        data["app_port_open"] = tcp_port_open("127.0.0.1", app_port)
    if detect_stats:
        for k in ("detect_count_last_1h", "ng_rate_last_1h", "avg_ms_last_1h"):
            if k in detect_stats:
                data[k] = detect_stats[k]
    return data
