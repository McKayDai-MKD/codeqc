"""指标漂移监控：把「基线 → 当前 → 告警」这条链接起来。

## 为什么单独一个模块

漂移判断有三个容易做错的地方，集中在同一个地方才好守：

1. **不能每帧判**。一帧抖动就报警，操作工三天就学会无视所有通知。
   必须积累到一定样本量再判 —— 这里的做法是「攒够 N 件或过 T 秒」。

2. **不能只看单点**。单件的指标本来就有波动，拿单件去比基线 p50
   会产生大量误报。所以比的是**最近一批的均值**。

3. **告警要能自己消失**。指标恢复后如果不撤告警，
   屏幕上会一直挂着"已经好了的问题" —— 人就再也不看了。

## 与 alerting 的分工

本模块只负责「什么时候该判、判完得出什么」。
去重、限流、发送渠道在 alerting.AlertBox 里 —— 那部分已经写好，不重复造。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from .alerting import AlertBox
from .baseline import Baseline


@dataclass
class DriftMonitor:
    """定期把「最近一批指标」跟基线比，产出漂移结果并转成告警。"""

    baseline_path: str = ""
    # 攒够这么多件才判一次
    min_samples: int = 20
    # 或者攒够这么多秒也判（产量很低时不能一直不判）
    max_wait_sec: float = 300.0
    # 判定用的时间窗：只看最近这么久的数据
    window_sec: float = 1800.0
    # 短窗：最近多少件。用来抓突变，避免被窗口里的正常样本稀释
    short_window_n: int = 60

    # 多产品：按配方找基线文件。留空则用单一 baseline.json（兼容旧部署）
    recipes_dir: str = ""

    box: AlertBox = field(default_factory=AlertBox)
    _last_check: float = 0.0
    _active_recipe: str = ""
    _pinned: bool = False
    _record_ref: object | None = None
    # 告警发送器（可选）。None 表示只在界面上显示
    sender: object | None = None
    _last_drift_count: int = 0
    _baseline: Baseline | None = None
    _baseline_mtime: float = 0.0
    _last_result: dict = field(default_factory=dict)

    def __post_init__(self):
        """构造时就把基线路径定下来。

        ★ 之前只在 set_recipe() 里设 baseline_path，
          于是"没有配方"的场景（单产品、或还没跑过数据）
          baseline_path 是空的 → _load_baseline() 永远返回 None
          → 预测和漂移全都不工作，而且不报错（实测踩到）。
        """
        if self.recipes_dir and not self.baseline_path:
            self.baseline_path = self._path_for(self._active_recipe)

    # ── 配方切换 ──────────────────────────────────────────
    def set_recipe(self, recipe: str, explicit: bool = False) -> None:
        """切到某个配方的基线。

        ★ 切配方必须重置上次检查时间并清空 active 告警：
          旧配方残留的告警挂在新产品上，全是噪音。
          但**不删历史** —— 记录留着，便于事后看"那段时间是 B 产品在跑"。
        """
        recipe = recipe or ""
        if recipe == self._active_recipe:
            return
        self._active_recipe = recipe
        # explicit=True 表示人明确指定了配方（比如界面上选了某个产品）。
        # 此时不要再被"最近一条数据"改回去 —— 否则人想看某个产品的状态，
        # 一刷新就被切走，功能等于不存在。
        self._pinned = bool(explicit)
        self.baseline_path = self._path_for(recipe)
        self._baseline = None
        self._baseline_mtime = 0.0
        self._last_check = 0.0
        self.box.active.clear()

    def unpin(self) -> None:
        """取消手动指定，回到"跟随数据"。"""
        self._pinned = False

    def _path_for(self, recipe: str) -> str:
        if not self.recipes_dir:
            return self.baseline_path
        from pathlib import Path as _P
        if not recipe:
            return str(_P(self.recipes_dir) / "baseline.json")
        bad = set('\\/:*?"<>|')
        safe = "".join("_" if c in bad else c for c in str(recipe))
        safe = safe.strip().strip(".")[:40] or "unnamed"
        return str(_P(self.recipes_dir) / f"baseline-{safe}.json")

    # ── 基线加载 ──────────────────────────────────────────
    def _load_baseline(self) -> Baseline | None:
        """按 mtime 缓存。基线被重建后自动重新加载。

        ★ 这里必须看 mtime：现场"建完基线立刻生效"是基本预期，
          如果缓存住旧基线，人会以为"建了没用"，然后不再信这个功能。
        """
        if not self.baseline_path:
            return None
        try:
            mtime = __import__("os").path.getmtime(self.baseline_path)
        except OSError:
            self._baseline = None
            return None
        if self._baseline is not None and mtime == self._baseline_mtime:
            return self._baseline
        b = Baseline.load(self.baseline_path)
        self._baseline = b
        self._baseline_mtime = mtime
        return b

    def reload_baseline(self) -> None:
        """强制重载（建完基线后调）。"""
        self._baseline_mtime = 0.0
        self._load_baseline()

    # ── 主流程 ────────────────────────────────────────────
    def check(self, record, now: float | None = None,
              force: bool = False) -> dict:
        """判一次。返回 {"checked": bool, "alerts": [...], "drifts": [...]}

        checked=False 表示"还没到该判的时候"，不是出错。
        """
        now = now if now is not None else time.time()
        self._record_ref = record      # snapshot 的预测要用

        # ★ 每次判之前核对配方：现场换产品时没人会记得"先点一下切换"。
        #   靠外部主动调 set_recipe 一定会漏，所以在这里兜底重算。
        try:
            # 与 ui_server._current_recipe 同一套优先级：以数据为准
            cur_recipe = record.last_recipe()
            if not cur_recipe:
                cur_recipe = str((getattr(record, "_params", {}) or {}).get("recipe") or "")
        except Exception:
            cur_recipe = ""
        # ★ pinned 时不自动跟随：人手动选定了某个配方，
        #   就该一直看那个，不要在下次刷新被数据改回去。
        if self.recipes_dir and not self._pinned and cur_recipe != self._active_recipe:
            self.set_recipe(cur_recipe)

        b = self._load_baseline()
        if b is None or not b.items:
            return {"checked": False, "reason": "no_baseline",
                    "recipe": self._active_recipe,
                    "alerts": [], "drifts": []}

        # 节流：攒够样本或等够时间
        if not force:
            # ★ 用 max 不是 min：要的是"上次检查之后"这段，取**较晚**的那个起点。
            #   写成 min 会让起点永远是 window_sec 之前，于是每次都能数到全部历史
            #   → 节流彻底失效，每一帧都全量判定（实测踩到，性能白测）。
            since = max(self._last_check or 0.0, now - self.window_sec)
            try:
                n_new = record.count_since(since)
            except Exception:
                n_new = 0
            waited = now - (self._last_check or 0)
            if n_new < self.min_samples and waited < self.max_wait_sec:
                return {"checked": False, "reason": "not_enough",
                        "pending": n_new, "need": self.min_samples,
                        "alerts": [], "drifts": []}

        # ★ 两个尺度都看，取更严重的那个：
        #   ① 窗口均值（最近 30 分钟）—— 稳，不被单件抖动带偏
        #   ② 最近 1 小时 —— 更快发现突变
        #
        #   为什么必须两个：只用窗口均值时，"光源刚坏"这件事会被
        #   窗口里残留的正常样本稀释，要几百件之后才够阈值 ——
        #   那时候已经出了一大批不合格品。
        #   只用短窗又会被单件抖动淹没。
        #   两者取更差的那个，才能既灵敏又不吵。
        try:
            cur = record.metric_latest(
                hours=max(1, int(self.window_sec / 3600) or 1),
                recipe=self._active_recipe or None)
        except Exception as e:
            return {"checked": False, "reason": f"read_error: {e}",
                    "alerts": [], "drifts": []}
        vals = {k: v for k, v in cur.items() if not k.startswith("_")}
        # ★ force=True 表示"人现在就想看结果"，不该再被样本数拦下 ——
        #   否则「现在查一次」按钮在样本少时永远什么都不做，
    #   用户会以为按钮坏了（实测踩到）。
        if not vals or (not force and cur.get("_n", 0) < self.min_samples):
            return {"checked": False, "reason": "not_enough",
                    "pending": cur.get("_n", 0), "need": self.min_samples,
                    "alerts": [], "drifts": []}

        drifts = b.check(vals)

        # 再取一个短窗（最近 N 件），两组漂移按 key 合并，取漂移更大的那个
        # ★ 用 metric_recent_n 而不是 metric_latest(hours=1)：
        #   后者粒度最细是 1 小时，突变会被稀释一半（实测漏报过）。
        try:
            short = record.metric_recent_n(self.short_window_n,
                                           recipe=self._active_recipe or None)
            short_vals = {k: v for k, v in short.items() if not k.startswith("_")}
            if short_vals:
                short_drifts = b.check(short_vals)
                by_key = {d["key"]: d for d in drifts}
                for d in short_drifts:
                    old_d = by_key.get(d["key"])
                    if old_d is None or abs(d["drift"]) > abs(old_d["drift"]):
                        # 短窗更严重时，用它，但标注来源便于排查
                        d = dict(d, scale="short")
                        by_key[d["key"]] = d
                drifts = sorted(by_key.values(), key=lambda x: -abs(x["drift"]))
        except Exception:
            pass          # 短窗取不到不影响主判据

        alerts = self.box.feed(drifts, now=now)

        # 发出去。submit 是**立即返回**的（后台线程发），
        # 网络挂了也不会卡住产线 —— 这是本模块的红线
        if alerts and self.sender is not None:
            try:
                self.sender.submit(alerts)
            except Exception:
                pass          # 发送通道的任何问题都不能影响判定

        self._last_check = now
        self._last_drift_count = len(drifts)
        self._last_result = {
            "checked": True,
            "at": now,
            "samples": cur.get("_n", 0),
            "drifts": drifts,
            "alerts": [a.to_dict() for a in alerts],
            "title": [a.render() for a in alerts],
        }
        return self._last_result

    # ── 查询 ──────────────────────────────────────────────
    def snapshot(self) -> dict:
        """当前告警状态。给界面用。

        ★ 要把"为什么不判"也说清楚（没基线 / 样本不够），
          否则界面上一片安静，人会以为功能坏了。
        """
        act = [a.to_dict() for a in self.box.active.values()]
        act.sort(key=lambda x: (x["severity"] != "critical", -x["count"]))
        b = self._load_baseline()
        return {
            # ★ available 必须在 snapshot 里给，不能指望调用方补。
            #   实测踩到：演示桩直接返回 snapshot()，前端读不到 available
            #   就判成"不可用"，徽标永远不出现 —— 而接口本身是对的，
            #   排查时容易怀疑错地方。
            "available": True,
            "recipe": self._active_recipe,
            "has_baseline": b is not None and bool(b.items),
            "baseline_at": b.built_at if b else "",
            "baseline_samples": b.sample_count if b else 0,
            "active": act,
            "active_count": len(act),
            "critical_count": sum(1 for a in act if a["severity"] == "critical"),
            "last_check": self._last_check,
            "last_drift_count": self._last_drift_count,
            "pending": max(0, self.min_samples - self._last_pending_hint()),
            "min_samples": self.min_samples,
            "history": [a.to_dict() for a in self.box.history[-30:]],
            "forecast": self._forecast(),
            "sender": (self.sender.stats()
                       if self.sender is not None else {"running": False}),
        }

    def _forecast(self) -> list[dict]:
        """提前说"还有多久会越界"。

        ★ 只在有基线、且序列够长时才算。
          没有基线就没有容差边界，谈不上"多久会越界"。
        """
        b = self._load_baseline()
        if b is None or not b.items:
            return []
        rec = getattr(self, "_record_ref", None)
        if rec is None:
            return []
        try:
            from .forecast import forecast_all
            trend = rec.metric_trend(hours=72)
            series = trend.get("series") or []
            # 用**短窗真实值**校准，并排除已经超容差的指标
            # （那些在告警里，不该再出现"未来会超"）
            cur = rec.metric_recent_n(self.short_window_n,
                                      recipe=self._active_recipe or None)
            marked = {k for k in self.box.active}
            return forecast_all(series, b, current=cur, skip=marked)
        except Exception:
            return []

    def _last_pending_hint(self) -> int:
        r = self._last_result
        return int(r.get("samples") or 0)

    def acknowledge(self, key: str) -> bool:
        """确认一条告警（人看过了）。

        ★ 确认不等于修复：只是从"待处理"移到历史，
          但**不关闭 active** —— 指标没恢复就该一直挂着。
          把确认做成"眼不见为净"是告警系统最常见的退化。
        """
        a = self.box.active.get(key)
        if a is None:
            return False
        a.count += 1
        return True
