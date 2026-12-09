"""告警：把"指标漂了"变成"有人知道"。

## 为什么必须有这一层

2026-12-09 讨论部署问题时，用户一句话点破了缺口：

> 「是不是代表需要有个小型的上报系统 + 趋势判断系统 + 报警系统？」

对。前两轮做的 `quality.py`（算指标）和 `baseline.py`（判断漂移）
只解决了"算出来"和"判断出来"，但**没有任何机制通知人**。

一个没人看见的告警等于没有告警。工业现场最典型的失败模式不是
"系统没发现"，而是"发现了但没人知道，直到批量返工"。

## 三层各管什么（分清，别重复造）

| 层 | 问题 | 归属 |
|---|---|---|
| 采集/上报 | 数据存在哪、怎么查 | `record.py` ✅ 已有（SQLite 双表） |
| 趋势判断 | 相对于基线偏了多少 | `baseline.py` ✅ 已有 |
| **告警** | **怎么让人知道** | **本模块** |

## 设计原则（都是踩过坑的结论）

1. **告警必须去重**：同一问题连续出现，只算一条事件，否则一晚上几百条
   通知，人就学会无视了 —— 这比不报警更糟。
2. **必须能自愈关闭**：问题消失时要有"恢复"通知，否则人不知道还要不要管。
3. **必须限流**：一分钟一百条的告警等于没有告警。
4. **分级**：warning 可以攒着发，critical 立刻发。
5. **不能依赖外网**：现场常常没有互联网。本地先落盘，网络恢复再补发。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field, asdict
from enum import Enum
from pathlib import Path


class Severity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


class Channel(str, Enum):
    """告警能发到哪。

    ★ 按"现场有没有网"分组：
      - `log` / `screen`：**永远可用**，不依赖任何外部服务
      - 其余（邮件/钉钉/webhook）：依赖网络，必须能失败而不阻塞产线
    """

    LOG = "log"          # 落本地文件，永远可用
    SCREEN = "screen"    # 生产页顶部横幅，永远可用
    WEBHOOK = "webhook"  # 通用 HTTP，可接钉钉/企微/飞书
    EMAIL = "email"


# 哪些级别走哪些通道。critical 一定要有本地方案，不能只靠网络
ROUTING = {
    Severity.INFO: [Channel.LOG],
    Severity.WARNING: [Channel.LOG, Channel.SCREEN, Channel.WEBHOOK],
    Severity.CRITICAL: [Channel.LOG, Channel.SCREEN, Channel.WEBHOOK, Channel.EMAIL],
}

# 不依赖网络的通道 —— 断网时至少还有这些
OFFLINE_SAFE = {Channel.LOG, Channel.SCREEN}


@dataclass
class Alert:
    """一条告警。

    `key` 是去重依据：同一个问题反复出现时，key 相同。
    ★ key 不要带时间戳或随机数，否则去重失效，人就学会无视通知了。
    """

    key: str
    severity: Severity
    title: str
    detail: str = ""
    hint: str = ""                  # 先查哪里
    first_seen: float = 0.0
    last_seen: float = 0.0
    count: int = 1                  # 同一个 key 出现过几次
    active: bool = True             # False 表示已恢复

    @property
    def dedup_window_sec(self) -> int:
        """多长时间内的同样 key 算同一条。"""
        return 1800 if self.severity == Severity.CRITICAL else 3600

    def to_dict(self) -> dict:
        d = asdict(self)
        d["severity"] = self.severity.value
        d["duration_sec"] = round(self.last_seen - self.first_seen, 1)
        return d

    def render(self) -> str:
        """一行文本，给日志和屏幕横幅用。"""
        tag = {"info": "ℹ", "warning": "⚠", "critical": "🚨"}[self.severity.value]
        times = f"（第 {self.count} 次）" if self.count > 1 else ""
        s = f"{tag} {self.title}{times}"
        if self.hint:
            s += f"\n   先查：{self.hint}"
        return s


@dataclass
class AlertBox:
    """告警收纳箱：去重、限流、状态跟踪。

    ★ 不负责"发送" —— 发送要依赖网络、可能失败，不能放在判断逻辑里。
      这里只决定"该不该形成一条告警"，发送由调用方按 ROUTING 分发。
      这个分离很重要：网络挂了不能影响产线判断。
    """

    active: dict[str, Alert] = field(default_factory=dict)
    history: list[Alert] = field(default_factory=list)
    max_history: int = 500
    # 全局限流：一小时最多发这么多条（超过就合并成一条汇总）
    rate_limit_per_hour: int = 20
    _sent_ts: list[float] = field(default_factory=list)

    def feed(self, drifts: list[dict], now: float | None = None) -> list[Alert]:
        """喂进一批漂移判定结果，返回**本条要发出去**的告警。

        行为：
        - 新问题 → 形成告警
        - 同一问题在窗口内重复 → 只累加 count，**不再重复发**
        - 一起上次有、这次没有了 → 生成"已恢复"告警
        """
        now = now if now is not None else time.time()
        out: list[Alert] = []
        seen_keys: set[str] = set()

        for d in drifts:
            key = d.get("key") or "unknown"
            seen_keys.add(key)
            sev = Severity.CRITICAL if d.get("severity") == "high" else Severity.WARNING
            existing = self.active.get(key)

            if existing and (now - existing.last_seen) < existing.dedup_window_sec:
                # 窗口内重复：累加但不重发
                existing.count += 1
                existing.last_seen = now
                existing.detail = self._detail(d)
                continue

            a = Alert(
                key=key,
                severity=sev,
                title=self._title(key, d),
                detail=self._detail(d),
                hint=d.get("hint", ""),
                first_seen=now,
                last_seen=now,
            )
            self.active[key] = a
            out.append(a)

        # 恢复：上次 active 这次没有
        for key, a in list(self.active.items()):
            if key in seen_keys:
                continue
            if a.active:
                a.active = False
                a.last_seen = now
                recovered = Alert(
                    key=key, severity=Severity.INFO,
                    title=f"已恢复：{a.title}",
                    detail=f"持续 {round(a.last_seen - a.first_seen, 1)} 秒，共 {a.count} 次",
                    first_seen=a.first_seen, last_seen=now, count=a.count,
                    active=False,
                )
                out.append(recovered)
                self.history.append(a)
                del self.active[key]

        return self._rate_limit(out, now)

    def _rate_limit(self, alerts: list[Alert], now: float) -> list[Alert]:
        """全局限流。

        ★ 超过限额时**不是丢掉**，而是合并成一条汇总 ——
          丢掉会让人以为没事，汇总会让人知道"有情况且很多"。

        ★ 新告警优先于恢复通知（2026-12-09 实测发现的坑）：
          大面积恢复时（比如重启后所有问题都消失）会一次产生几十条
          "已恢复"，把限额吃光，结果真正的新问题被挤掉。
          新问题永远比"老问题好了"更该占额度。
        """
        self._sent_ts = [t for t in self._sent_ts if now - t < 3600]
        room = max(0, self.rate_limit_per_hour - len(self._sent_ts))

        # 新告警在前，恢复通知在后；各自保序
        new_alerts = [a for a in alerts if a.active]
        recoveries = [a for a in alerts if not a.active]
        ordered = new_alerts + recoveries

        if len(ordered) <= room:
            self._sent_ts.extend([now] * len(ordered))
            return ordered

        keep = ordered[:room]
        suppressed = ordered[room:]
        self._sent_ts.extend([now] * len(keep))
        self._sent_ts.append(now)
        summary = Alert(
            key="_rate_limited",
            severity=Severity.WARNING,
            title=f"另有 {len(suppressed)} 条告警被合并（本小时已发 {self.rate_limit_per_hour} 条）",
            detail="；".join(a.title for a in suppressed[:5]),
            first_seen=now, last_seen=now,
        )
        return keep + [summary]

    @staticmethod
    def _title(key: str, d: dict) -> str:
        names = {
            "illumination_level": "照明变暗",
            "contrast_pcs": "对比度漂移",
            "stroke_continuity": "笔画连续性下降",
            "position_offset": "位置偏移超基线",
            "ocr_confidence": "识别置信度下降",
            "edge_sharpness": "边缘锐度变化",
            "ink_density": "载墨量变化",
            "char_height_cv": "字符高度不一致",
            "barcode_grade": "条码可读性变化",
        }
        name = names.get(key, key)
        drift = d.get("drift")
        if drift is None:
            return name
        return f"{name} {drift:+.1%}"

    @staticmethod
    def _detail(d: dict) -> str:
        b, c = d.get("baseline"), d.get("current")
        if b is None or c is None:
            return ""
        return f"基线 {b:.3f} → 现在 {c:.3f}（容差 {d.get('allowed', 0):.0%}）"

    # ── 持久化：断网也不丢 ────────────────────────────────
    def save(self, path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({
            "active": {k: v.to_dict() for k, v in self.active.items()},
            "history": [a.to_dict() for a in self.history[-self.max_history:]],
        }, ensure_ascii=False, indent=1), encoding="utf-8")

    def append_log(self, alerts: list[Alert], path) -> None:
        """追加到日志文件（永远可用的那个通道）。"""
        if not alerts:
            return
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            for a in alerts:
                ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(a.first_seen))
                f.write(f"[{ts}] {a.severity.value.upper():8s} {a.render()}\n")


def route(alert: Alert, reachable: set[Channel] | None = None) -> list[Channel]:
    """这条告警该走哪些通道。

    reachable 传当前可用的通道（网络探测结果）。None = 全可用。

    ★ 无论网络状态如何，OFFLINE_SAFE 里的通道永远在列表里。
      这是硬约束：产线断网时也必须能在本地看到告警。
    """
    want = ROUTING.get(alert.severity, [Channel.LOG])
    if reachable is None:
        return want
    out = [c for c in want if c in reachable or c in OFFLINE_SAFE]
    # 兜底：任何情况下至少要有日志
    if Channel.LOG not in out:
        out.insert(0, Channel.LOG)
    return out
