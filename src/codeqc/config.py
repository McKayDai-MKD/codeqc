"""运行时配置：所有路径与平台相关设置从这里取，不再硬编码。

★ 为什么需要这个（移植障碍清单 §3 第 4、5、6 条）：

  原代码里 4 处写死 `/opt/codeqc`，1 处直接 `os.system("sudo reboot")`。
  换一块板子、换个安装目录，这些地方全要改，而且容易漏。

  现在改成：所有路径集中在这里，按优先级取值：
    1. 环境变量 CODEQC_ROOT
    2. 配置文件（如果存在）
    3. 从当前文件推导（包所在目录往上两级）
    4. 兜底 /opt/codeqc

  ★ 第 3 条是关键：默认值不再写死，而是**从代码自己所在的位置推导**。
    这样解压到任何目录都能直接跑，不用必须先装到 /opt/codeqc。

★ 平台差异也在这里收敛：
    reboot / 温度读取 / 进程判断 这些在不同系统上做法不同，
   统一走这里的函数，各平台实现各管一段。
"""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path


def _derive_root() -> Path:
    """推导根目录。

    本文件在 <root>/src/codeqc/config.py，
    所以往上两级是 <root>。这是"解压即用"的关键。
    """
    here = Path(__file__).resolve()
    # src/codeqc/config.py -> src/codeqc -> src -> <root>
    candidate = here.parent.parent.parent
    return candidate


def get_root() -> Path:
    """取根目录。优先级：环境变量 > 推导值。"""
    env = os.environ.get("CODEQC_ROOT")
    if env:
        p = Path(env).expanduser().resolve()
        if p.exists():
            return p
    derived = _derive_root()
    if derived.exists():
        return derived
    return Path("/opt/codeqc")


class Paths:
    """所有运行时路径。每次访问都重新算，便于测试里改环境变量。"""

    @property
    def root(self) -> Path:
        return get_root()

    @property
    def data(self) -> Path:
        return Path(os.environ.get("CODEQC_DATA", str(self.root / "data")))

    @property
    def logs(self) -> Path:
        return Path(os.environ.get("CODEQC_LOGS", str(self.root / "logs")))

    @property
    def pipelines(self) -> Path:
        return Path(os.environ.get("CODEQC_PIPELINES", str(self.root / "pipelines")))

    @property
    def releases(self) -> Path:
        return self.root / "releases"

    @property
    def staging(self) -> Path:
        return self.root / "staging"

    def ensure(self) -> None:
        """创建必需目录。启动时调一次。"""
        for p in (self.logs, self.pipelines):
            try:
                p.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass

    def default_result_file(self) -> str:
        return str(self.logs / "results.jsonl")

    def describe(self) -> dict:
        return {
            "root": str(self.root),
            "data": str(self.data),
            "logs": str(self.logs),
            "pipelines": str(self.pipelines),
            "from_env": bool(os.environ.get("CODEQC_ROOT")),
        }


PATHS = Paths()


# ══ 平台相关操作 ═══════════════════════════════════════
def is_linux() -> bool:
    return platform.system().lower() == "linux"


def has_systemd() -> bool:
    return is_linux() and shutil.which("systemctl") is not None


def reboot(method: str = "auto") -> tuple[bool, str]:
    """重启设备。必须能优雅失败 —— 没权限时给明确原因，不要崩。

    method:
      auto    优先 systemctl，其次 reboot 命令
      systemd 强制用 systemctl
      command 用 reboot 命令
      none    不执行（只返回说明，用于测试和"只读模式"）

    ★ 原代码是 `os.system("sudo reboot")`。问题：
      - 依赖 sudo 且免密
      - 失败时没有任何反馈（os.system 返回值被丢掉）
      - 换到没有 systemd 的系统（容器、精简 ARM 系统）直接失效
    """
    if method == "none":
        return False, "已配置为不执行重启（method=none）"

    cmds: list[list[str]] = []
    if method in ("auto", "systemd") and has_systemd():
        cmds.append(["systemctl", "reboot"])
    if method in ("auto", "command"):
        if shutil.which("reboot"):
            cmds.append(["reboot"])
        cmds.append(["shutdown", "-r", "now"])

    if not cmds:
        return False, f"找不到可用的重启命令（系统 {platform.system()}）"

    last_err = ""
    for cmd in cmds:
        try:
            # ★ 不能用 text=True 让 Python 猜编码。
            #   中文 Windows 上系统命令输出是 GBK，
            #   而 Python 3.12 的 subprocess 内部按 UTF-8 解码，
            #   会抛 UnicodeDecodeError 且发生在**子线程**里 ——
            #   主流程完全看不到，只在 pytest 里冒一条
            #   "PytestUnhandledThreadExceptionWarning"（实测踩到）。
            #   显式给 errors="replace"：乱码好过崩，反正只用来取错误信息。
            r = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=10, errors="replace")
            if r.returncode == 0:
                return True, "重启命令已执行"
            last_err = (r.stderr or r.stdout or "").strip() or f"退出码 {r.returncode}"
        except FileNotFoundError:
            last_err = f"命令不存在：{cmd[0]}"
        except PermissionError:
            last_err = f"无权限执行 {cmd[0]}"
        except subprocess.TimeoutExpired:
            last_err = f"{cmd[0]} 超时"

    # 把常见失败翻译成人话，省得现场工程师猜
    hint = ""
    low = last_err.lower()
    if "interactive authentication" in low or "authentication required" in low:
        hint = ("（需要密码认证。自动化环境里无法输入密码。"
                "解决办法：配置 sudo 免密，或让服务以 root 运行，"
                "或用 systemd 的 systemctl reboot）")
    elif "permission denied" in low or "无权限" in last_err:
        hint = "（进程权限不足。建议用 systemd 以 root 启动，或给 sudo 免密权限）"
    elif "command not found" in low or "命令不存在" in last_err:
        hint = "（系统里没有重启命令。精简系统需要自己实现或改用硬件看门狗）"
    return False, f"重启失败：{last_err}{hint}"


def read_proc(path: str, default: str = "") -> str:
    """读 /proc 或 /sys 下的文件。

    ★ 为什么包一层：这些路径是 Linux 专有的。
      非 Linux（或容器里被限制）读不到，不能让诊断功能整体挂掉。
      读不到就返回默认值，诊断功能降级但不报错。
    """
    try:
        return Path(path).read_text().strip()
    except (OSError, UnicodeDecodeError):
        return default


def has_proc() -> bool:
    return Path("/proc/stat").exists()


def has_sysfs() -> bool:
    return Path("/sys/class").exists()


def temperature_paths() -> list[str]:
    """温度传感器的候选路径。不同板子不一样，所以是列表。"""

    cands = [
        "/sys/class/thermal/thermal_zone0/temp",
        "/sys/class/hwmon/hwmon0/temp1_input",
        "/sys/class/hwmon/hwmon1/temp1_input",
    ]
    # ARM 板子常见 rockchip / sunxi
    for zone in range(1, 3):
        cands.append(f"/sys/class/thermal/thermal_zone{zone}/temp")
    return cands


def process_exists(pid: int) -> bool:
    """判断进程是否存在。非 Linux 用不同方法。"""
    if pid <= 0:
        return False
    if has_proc():
        return Path(f"/proc/{pid}").exists()
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def platform_report() -> dict:
    """平台能力自查。移植到新板子时第一件事就是看这个。"""
    return {
        "system": platform.system(),
        "machine": platform.machine(),
        "python": sys.version.split()[0],
        "is_linux": is_linux(),
        "has_systemd": has_systemd(),
        "has_proc": has_proc(),
        "has_sysfs": has_sysfs(),
        "can_reboot": shutil.which("systemctl") is not None
                      or shutil.which("reboot") is not None,
        "paths": PATHS.describe(),
    }
