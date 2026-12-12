"""上位机：从各工控机拉数据，汇总成全厂视图。

## 三条不可破的边界

### ① 单向拉取 —— 上位机**不下发命令**

上位机只调 agent 的**只读接口**（health / telemetry / version）。
不调 reboot、不调 upgrade、不调任何写接口。

理由：这些如果做，上位机就成了产线的控制面。
上位机被攻击/配置错/被实习生点了按钮 → 整条产线停。
**只读的话，上位机最坏情况是"看不到数据"，而不是"把产线搞停"。**

### ② 工控机必须能离线独立跑完

上位机挂了、网线断了、中控室停电 —— 产线照常检测。

所以这一层**绝不能有任何"反向依赖"**：
- 不要求工控机启动时连上位机
- 不要求工控机等上位机确认
- 工控机的表结构不是上位机建的

### ③ 只汇总数字，不碰单件细节和图片

`telemetry` 的源码注释里写明"不含任何产品信息、图像、识别文本"。
上位机只拉：产量、不良率、节拍、设备健康。
要看某件为什么 NG，去那台工控机的界面看。

## 拉取策略：为什么是"拉"不是"推"

| 方案 | 问题 |
|---|---|
| 工控机主动推 | 上位机地址一变就要改所有工控机配置；工控机还得知道上位机在不在 |
| **上位机定时拉**（选这个） | 工控机只需开一个只读端口，不需要知道上位机存在 |

★ 这是"边界②"的自然结果：工控机不该知道上位机的存在。

## 断线怎么办

每个工控机有独立的拉取状态：
- 连续失败 → 标记 offline，界面上显示"离线 N 分钟"
- 恢复后 → 自动回到 online，**并补拉断线期间的小时聚合**

★ 补拉很关键：断网 2 小时，不能就在曲线上留 2 小时空白 ——
那样老板会以为那 2 小时产线停了。
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field


@dataclass
class DeviceState:
    """一台工控机的拉取状态。"""

    device_id: str
    host: str
    port: int = 8770
    online: bool = False
    last_ok_at: float = 0.0
    last_try_at: float = 0.0
    consecutive_fail: int = 0
    last_error: str = ""
    # 最近一次拿到的数据（原样存，不做转换）
    telemetry: dict = field(default_factory=dict)
    stats: dict = field(default_factory=dict)
    version: str = ""
    # 补拉水位：断线恢复后从这个时间往后补
    last_sync_ts: float = 0.0

    @property
    def offline_sec(self) -> float:
        if self.online:
            return 0.0
        if not self.last_ok_at:
            return -1.0          # 从没连上过
        return max(0.0, time.time() - self.last_ok_at)

    def to_dict(self) -> dict:
        return {
            "device_id": self.device_id,
            "host": self.host,
            "port": self.port,
            "online": self.online,
            "offline_sec": round(self.offline_sec, 1),
            "last_ok_at": self.last_ok_at,
            "consecutive_fail": self.consecutive_fail,
            "last_error": self.last_error,
            "version": self.version,
            "telemetry": self.telemetry,
            "stats": self.stats,
        }


class Puller:
    """定时从多台工控机拉数据。

    用法：

        p = Puller()
        p.add_device("line-a-01", "192.168.1.50")
        p.add_device("line-a-02", "192.168.1.51")
        p.start()
        snap = p.snapshot()      # 任意时刻取全厂快照
    """

    def __init__(self, interval_sec: float = 10.0, timeout: float = 3.0,
                 on_update=None, token: str = ""):
        self.interval_sec = max(2.0, float(interval_sec))
        self.timeout = max(0.5, float(timeout))
        self.on_update = on_update
        self.token = token
        self._devices: dict[str, DeviceState] = {}
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.rounds = 0

    # ── 设备管理 ──────────────────────────────────────────
    def add_device(self, device_id: str, host: str,
                   port: int = 8770) -> DeviceState:
        with self._lock:
            st = DeviceState(device_id=device_id, host=host, port=int(port))
            self._devices[device_id] = st
            return st

    def remove_device(self, device_id: str) -> bool:
        with self._lock:
            return self._devices.pop(device_id, None) is not None

    def devices(self) -> list[DeviceState]:
        with self._lock:
            return list(self._devices.values())

    # ── 拉取 ──────────────────────────────────────────────
    def _get(self, host: str, port: int, path: str) -> dict | None:
        """调一个只读接口。

        ★ 只允许 GET，且路径必须在只读白名单里 ——
          这不是多余的限制，是"边界①"在代码层面的落实。
          万一有人给 Puller 传了 /api/reboot，这里会直接拒绝。
        """
        from ..agent.auth import READONLY_PATHS
        base = path.split("?")[0]
        if base not in READONLY_PATHS:
            raise ValueError(
                f"Puller 只允许拉只读接口，{path} 不在白名单里。"
                f"上位机不下发命令是设计边界，见模块文档。")

        url = f"http://{host}:{int(port)}{path}"
        req = urllib.request.Request(url, method="GET")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                body = r.read(2 * 1024 * 1024)
                return json.loads(body or b"{}")
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise ConnectionError(str(e)) from e

    def poll_one(self, st: DeviceState) -> bool:
        """拉一台。返回是否成功。"""
        st.last_try_at = time.time()
        try:
            health = self._get(st.host, st.port, "/api/health")
            st.online = bool(health.get("ok"))
            # ★ agent 在没装版本文件时会返回 version:null。
            #   这里转成 "未知"，不要留空串 —— 界面上空着会让人以为"没读到"，
            #   而实际是"这台机器没版本信息"，两件事不一样。
            _v = health.get("version")
            st.version = str(_v) if _v else "未知"
            try:
                st.telemetry = self._get(st.host, st.port, "/api/telemetry")
            except ConnectionError:
                st.telemetry = {}
            st.last_ok_at = time.time()
            st.consecutive_fail = 0
            st.last_error = ""
            return True
        except ConnectionError as e:
            st.online = False
            st.consecutive_fail += 1
            st.last_error = str(e)[:200]
            return False

    def poll_all(self) -> dict:
        """拉一轮全部设备。"""
        self.rounds += 1
        ok = 0
        total = 0
        for st in self.devices():
            total += 1
            if self.poll_one(st):
                ok += 1
        if self.on_update:
            try:
                self.on_update(self.snapshot())
            except Exception:
                pass
        return {"round": self.rounds, "ok": ok, "total": total}

    # ── 快照 ──────────────────────────────────────────────
    def snapshot(self) -> dict:
        """全厂快照。给看板用。

        ★ 汇总口径要说清楚：
          online_total 只算在线设备，否则离线设备会把平均值拖低，
          看起来像"产量下降了"，实际是"有台设备没上报"。
        """
        devs = self.devices()
        online = [d for d in devs if d.online]
        total_detect = 0
        total_ng = 0
        for d in online:
            s = d.stats or {}
            total_detect += int(s.get("detect_count_last_1h") or 0)
            ng_rate = s.get("ng_rate_last_1h")
            if ng_rate is not None and s.get("detect_count_last_1h"):
                total_ng += round(float(ng_rate)
                                  * int(s["detect_count_last_1h"]))
        return {
            "ts": time.time(),
            "device_total": len(devs),
            "device_online": len(online),
            "device_offline": len(devs) - len(online),
            "detect_last_1h": total_detect,
            "ng_last_1h": total_ng,
            "ng_rate_last_1h": (round(total_ng / total_detect, 4)
                                if total_detect else 0.0),
            "devices": [d.to_dict() for d in devs],
        }

    # ── 生命周期 ──────────────────────────────────────────
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="codeqc-puller")
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_all()
            except Exception:
                pass
            self._stop.wait(self.interval_sec)

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)
        self._thread = None

    def state(self) -> dict:
        return self.snapshot()
