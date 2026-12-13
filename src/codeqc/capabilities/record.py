"""记录子系统：结果入库 + 统计查询。

★ 为什么分两个表（不是一张表全存）：
  按 68 件/分钟算，三班倒一天约 10 万条，一年 2000-3000 万条。
  每条再存 200 字节识别文本 ≈ 一年 5 GB。工控机 eMMC 只有 32-64 GB，
  还要留给模型、日志、系统。**全存明细必然爆盘。**

  所以分层：
    judge_log    明细，留 7 天（滚动删）。给"刚才这件为什么判 NG"用。
    stat_hourly  按小时聚合，留 2 年（一年才 8760 行）。给趋势用。
  明细删了，趋势还在 —— 这是分层保留的核心价值。

★ 三个工程决定：

  1. **攒批写入**：每 20 条或 1 秒落盘一次。
     逐条 commit 在 SD 卡/eMMC 上会严重磨损，而且慢（每件 +5~15ms）。
     代价：断电最多丢 1 秒数据（约 1 件）。这个交换值得。

  2. **写失败不阻断检测**：磁盘满、库损坏时只记日志。
     和 io_comm 的 fail_open 同理 —— 产线不能因为记账失败就停。

  3. **不存完整图像**：几十 GB，而且可能拍到工人脸/工牌，涉隐私。
     需要看图时用「保留最近 N 帧」（另做，不在本模块）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

from .base import BaseCapability, CapabilityError, Param


SCHEMA = """
CREATE TABLE IF NOT EXISTS judge_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL    NOT NULL,          -- unix 时间戳（便于范围查）
    ts_text     TEXT    NOT NULL,          -- 人类可读，导出用
    shift       TEXT    NOT NULL DEFAULT '',  -- 班次
    recipe      TEXT    NOT NULL DEFAULT '',  -- 配方名
    ok          INTEGER NOT NULL,          -- 1=合格 0=不合格
    reason      TEXT    NOT NULL DEFAULT '',
    ng_fields   TEXT    NOT NULL DEFAULT '',  -- 逗号分隔
    elapsed_ms  INTEGER NOT NULL DEFAULT 0,
    text_hash   TEXT    NOT NULL DEFAULT '',  -- 识别文本的短哈希，查重复
    text_head   TEXT    NOT NULL DEFAULT '',  -- 前 60 字
    -- ★ 2026-12-09 新增：指标快照（JSON）
    --   原来只有 ok/reason，八维指标算完就丢了。
    --   后果：操作工问"这件为什么 NG"，界面上答不出来 —— 只能看到 NG 两个大字。
    --   这正是"检测了个寂寞"的真实含义。
    metrics_json TEXT   NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_log_ts     ON judge_log(ts);
CREATE INDEX IF NOT EXISTS idx_log_ok     ON judge_log(ok, ts);
CREATE INDEX IF NOT EXISTS idx_log_recipe ON judge_log(recipe, ts);

CREATE TABLE IF NOT EXISTS stat_hourly (
    hour        TEXT NOT NULL,             -- 2026-12-07T09
    shift       TEXT NOT NULL DEFAULT '',
    recipe      TEXT NOT NULL DEFAULT '',
    total       INTEGER NOT NULL DEFAULT 0,
    ok          INTEGER NOT NULL DEFAULT 0,
    ng          INTEGER NOT NULL DEFAULT 0,
    ng_reasons  TEXT NOT NULL DEFAULT '{}', -- JSON: {"date": 3, "batch": 1}
    sum_ms      INTEGER NOT NULL DEFAULT 0,
    max_ms      INTEGER NOT NULL DEFAULT 0,
    -- ★ 2026-12-11 新增：指标小时聚合
    --   sum_metrics 存各指标的小时累加和，n_metrics 存有效样本数。
    --   均值 = sum / n。不直接存均值，因为均值不可再累加 ——
    --   跨小时汇总时把各小时均值再平均会算错（样本数不等时偏差很大）。
    sum_metrics TEXT NOT NULL DEFAULT '{}', -- JSON: {"contrast_pcs": 41.5, ...}
    n_metrics   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hour, shift, recipe)
);

CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);
"""


def _shift_of(ts: float) -> str:
    """按小时推断班次。

    ★ 班次定义因厂而异，这里是通用默认，实际部署应可配。
      早班 08-16，中班 16-00，夜班 00-08。
    """
    h = time.localtime(ts).tm_hour
    if 8 <= h < 16:
        return "早班"
    if 16 <= h < 24:
        return "中班"
    return "夜班"


# ★ 「等级键」的识别不能只靠后缀。
#   barcode_grade 本身就是一个**指标名**（条码可读性），
#   它天然以 "_grade" 结尾 —— 用 endswith("_grade") 会把整个指标误杀。
#   实测踩到：2 件 barcode_grade 的样本被当成等级项过滤掉，
#   表现是"这个维度明明有数据却从不出现在基线里"。
#
#   正确做法：等级键一定形如 "<某个已知指标>_grade"。
#   所以先把已知指标名列出来，判断「去掉 _grade 后是不是已知指标」。
METRIC_KEYS = {
    "contrast_pcs", "edge_sharpness", "stroke_continuity", "ink_density",
    "ocr_confidence", "char_height_cv", "position_offset",
    "barcode_grade",       # ← 名字里带 grade，但它是指标不是等级
    "illumination_level",
}


def is_grade_key(k) -> bool:
    """这个键是不是「某项指标的等级」。

    is_grade_key("contrast_pcs_grade") -> True
    is_grade_key("barcode_grade")      -> False   ← 它是指标本身
    """
    k = str(k)
    if not k.endswith("_grade"):
        return False
    # 去掉后缀后如果是已知指标名，说明这是「那个指标的等级」
    stem = k[:-len("_grade")]
    if stem in METRIC_KEYS:
        return True
    # 未知指标名（插件带来的自定义指标）也按等级处理，
    # 但 barcode_grade 这种"指标名本身以 grade 结尾"的情况已经排除了
    return stem != "" and stem not in METRIC_KEYS and _looks_like_metric(stem)


def _looks_like_metric(stem: str) -> bool:
    """保守判断：未知键一律当普通指标，不当等级。

    ★ 宁可少排除，也不要错杀 —— 错杀一个指标，它会静默消失，
      而多算一个等级，最多是均值不好看。
    """
    return False


def _hour_key(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H", time.localtime(ts))


_warned_mysql = False


def _warn_once_mysql_fallback(err: str) -> None:
    """MySQL 连不上时提示一次，然后降级到 SQLite。

    ★ 为什么降级而不是崩：
      用户配了 MySQL 但没启动它，而产线在等着跑。
      直接抛异常 = 整个检测起不来，这是最坏的结果。
      降级后：检测照常，数据写本地，用户看日志知道要修 MySQL。

    ★ 为什么只警告一次：
      每次 Record.setup 都会调这个，不限制会把日志刷爆。
      但也不能完全静默 —— 那用户永远不知道自己在用降级模式。
    """
    global _warned_mysql
    if _warned_mysql:
        return
    _warned_mysql = True
    print(f"[WARN] MySQL 不可用（{err}），已降级到本地 SQLite。"
          f"检测不受影响，但数据没写进 MySQL。请检查 CODEQC_DB_* 配置。",
          flush=True)


class Record(BaseCapability):
    name = "record"
    version = "0.1.0"

    def __init__(self):
        super().__init__()
        self._db: sqlite3.Connection | None = None
        self._buf: list[tuple] = []
        self._buf_hourly: dict[tuple, dict] = {}
        self._lock = threading.RLock()
        self._last_flush = 0.0
        self._fail_count = 0
        self._last_error = ""
        self._written = 0

    def schema(self) -> list[Param]:
        return [
            Param("device_id", "string", "default",
                  label="设备标识",
                  help="多工位时填工位号（如 line-a-01）。"
                       "单机部署留默认值 default。"
                       "★ 这个值会进每一条记录，改它等于换设备身份，"
                       "历史数据不会跟着改",
                  group="存储"),
            Param("db_path", "string", "records.db",
                  label="数据库文件",
                  help="结果存在哪。相对路径会放到 logs/ 下",
                  group="存储"),
            Param("retain_days", "number", 7, 1, 3650, 1, "天",
                  label="明细保留天数",
                  help="超过这个天数的明细会被删除。**聚合统计不受影响**，"
                       "趋势数据按 retain_years 保留",
                  group="存储"),
            Param("retain_years", "number", 2, 1, 20, 1, "年",
                  label="聚合保留年数",
                  help="按小时聚合的数据保留多久。一年只有 8760 行，可以留久些",
                  group="存储"),
            Param("batch_size", "number", 20, 1, 500, 1, "条",
                  label="攒批条数",
                  help="攒够多少条写一次盘。太小费磁盘，太大断电丢得多",
                  group="写入"),
            Param("flush_ms", "number", 1000, 100, 60000, 100, "ms",
                  label="落盘间隔",
                  help="最多等多久强制落盘一次。断电最多丢这段时间的数据",
                  group="写入"),
            Param("recipe", "string", "",
                  label="当前配方名",
                  help="记录到每条结果上，便于按配方统计。留空则从流程名取",
                  group="分类"),
            Param("shift_auto", "bool", True,
                  label="自动判班次",
                  help="按时间自动判断早/中/夜班（08-16/16-00/00-08）。"
                       "如果客户班次不同，先关掉并人工填",
                  group="分类"),
        ]

    # ── 生命周期 ────────────────────────────────────
    def setup(self, params: dict, ctx: dict | None = None) -> None:
        errs = self.validate(params)
        if errs:
            raise CapabilityError("参数不合法：" + "；".join(errs), "E_BAD_PARAM")
        p = {**{k.key: k.default for k in self.schema()}, **params}
        self._params = p
        # ★ 设备标识。环境变量优先于参数 ——
        #   容器部署时同一个镜像要在不同工位上跑，
        #   用环境变量注入比改 config 文件方便得多。
        self._device_id = (os.environ.get("CODEQC_DEVICE_ID")
                           or str(p.get("device_id") or "default")).strip() or "default"

        path = p["db_path"]
        if not os.path.isabs(path):
            from ..config import PATHS
            path = str(PATHS.logs / path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)

        # ★ 数据库后端按环境变量选，这样同一份代码能跑 L0（SQLite）
        #   和 L1（MySQL），不需要维护两个版本。
        #   默认 sqlite —— L0 用户 pip install 就能跑，不装任何外部服务。
        backend = (os.environ.get("CODEQC_DB") or "sqlite").strip().lower()

        actual = backend            # 实际生效的后端（降级后会变）
        if backend in ("mysql", "mariadb"):
            from .db import DbError, create_backend
            try:
                self._db = create_backend(
                    "mysql",
                    host=os.environ.get("CODEQC_DB_HOST", "127.0.0.1"),
                    port=int(os.environ.get("CODEQC_DB_PORT", "3306")),
                    user=os.environ.get("CODEQC_DB_USER", "codeqc"),
                    password=os.environ.get("CODEQC_DB_PASS", ""),
                    database=os.environ.get("CODEQC_DB_NAME", "codeqc"),
                )
                # 建表：只建表（CREATE TABLE IF NOT EXISTS），不含索引。
                # ★ 不能用 _schema.ddl("mysql")：它把索引也带上，而 MySQL 8.0
                #   不支持 CREATE INDEX IF NOT EXISTS，第二次启动时索引已存在，
                #   报 1061 Duplicate key → 整块抛 DbError → 静默降级到 SQLite。
                #   后果极其隐蔽：数据悄悄写进本地文件，界面还显示在 MySQL。
                from . import schema as _schema
                for stmt in _schema.tables_ddl("mysql").split(";"):
                    if stmt.strip():
                        try:
                            self._db.execute(stmt)
                        except Exception:
                            pass      # 表已存在（IF NOT EXISTS）不该让系统起不来
                # 索引：单独建，逐条容错。已存在(1061)、列暂缺(1054)都跳过，
                # 等迁移补完列后由下面的通用 index_ddl 段再兜一次。
                for stmt in _schema.index_ddl("mysql").split(";"):
                    if stmt.strip():
                        try:
                            self._db.execute(stmt)
                        except Exception:
                            pass
                self._db.commit()
            except DbError as e:
                # ★ MySQL 连不上时**不能直接崩** ——
                #   用户可能只是没启 MySQL，但产线在等着跑。
                #   降级到本地 SQLite 并明确告警，比整个系统起不来好。
                _warn_once_mysql_fallback(str(e))
                self._db = self._open_sqlite(path)
                # ★ actual 必须改成 sqlite：否则界面/遥测会显示"mysql"，
                #   运维以为数据写进 MySQL 了，实际在本地文件里 ——
                #   这是最坑的一种"看着正常"。
                actual = "sqlite(fallback)"
            except Exception as e:
                raise CapabilityError(f"无法连接 MySQL：{e}", "E_DB_OPEN")
        else:
            self._db = self._open_sqlite(path)

        # ★ 迁移必须在 self._db 赋值之后。
        #   顺序错了会静默失败 —— 见 _open_sqlite 里的注释。
        self._migrate()
        # ★ 索引在建表 + 迁移之后建 —— 否则老库上引用新列的索引建不出来。
        #   ★ 方言要按实际后端选：MySQL 8.0 不认 SQLite 的
        #     CREATE INDEX IF NOT EXISTS，用错方言索引一条都建不出来
        #     （虽然被 try 吞掉不崩，但查询会全表扫）。
        #   注意 actual 可能是 "sqlite(fallback)"，用 startswith 判断。
        idx_dialect = "mysql" if str(actual).startswith("mysql") else "sqlite"
        try:
            from . import schema as _schema2
            for stmt in _schema2.index_ddl(idx_dialect).split(";"):
                if stmt.strip():
                    try:
                        self._db.execute(stmt)
                    except Exception:
                        pass      # 索引建不出来不该让系统起不来
        except Exception:
            pass
        try:
            self._db.commit()
        except Exception:
            pass

        self._backend = actual
        self._path = path
        self._last_flush = time.time()
        self._ready = True

    # ── 数据库打开 ──────────────────────────────────
    def _open_sqlite(self, path: str):
        """打开 SQLite。L0 的路径，也是 MySQL 挂掉时的兜底。"""
        try:
            db = sqlite3.connect(path, check_same_thread=False, timeout=5.0)
            # WAL 模式：读写不互斥，查询时不影响写入
            db.execute("PRAGMA journal_mode=WAL")
            # NORMAL：比 FULL 快很多，断电可能丢最后几条（我们已经接受这个）
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("PRAGMA busy_timeout=3000")
            # ★ 建表用 schema.py 生成的（和 MySQL 同一份结构定义），
            #   不再用写死的 SCHEMA 常量 —— 那样改一处要改两处。
            from . import schema as _schema
            # ★ 建表只建表，不建索引。
            #   索引引用了 device_id 这类新列，老库上还没补列，
            #   一起执行会报 no such column（实测踩到）。
            #   顺序必须是：建表 → 迁移补列 → 建索引。
            db.executescript(_schema.tables_ddl("sqlite"))
            # ★ 这里**不能**调 self._migrate()。
            #   _open_sqlite 返回之后 self._db 才被赋值，
            #   在这里调的话 _migrate 操作的还是 None/旧连接，
            #   迁移静默失败（异常被 _migrate 的 try 吞掉）。
            #   实测后果：老库升级后没有新列，一插入就报 no such column。
            #   所以迁移放到 setup 里赋值之后统一调（见下）。
            db.commit()
            return db
        except Exception as e:
            raise CapabilityError(f"无法打开数据库 {path}：{e}", "E_DB_OPEN")

    # ── 写入 ────────────────────────────────────────
    def run(self, inputs: dict, params: dict, ctx: dict | None = None) -> dict:
        """把判定结果写进库。

        输入可以是 ocv 的输出（含 ok/reason/ng_fields/text），
        也可以是任意含 ok 的 dict。

        ★ 绝不因为输入缺字段就报错 —— 记录模块的职责是"能记就记"，
          不能成为流程里的故障点。
        """
        if self._db is None:
            raise CapabilityError("数据库未初始化", "E_DB_NOT_READY")

        p = {**{k.key: k.default for k in self.schema()},
             **self._params, **params}
        now = time.time()
        ok = bool(inputs.get("ok", False))
        reason = str(inputs.get("reason") or "")
        ng_fields = inputs.get("ng_fields") or []
        if isinstance(ng_fields, str):
            ng_fields = [x for x in ng_fields.split(",") if x]
        text = str(inputs.get("text") or "")[:60]
        elapsed = int(inputs.get("elapsed_ms") or inputs.get("total_ms") or 0)
        # ★ 指标快照：流程里 quality 节点的输出（metrics 字典）
        metrics = inputs.get("metrics") or {}
        if not isinstance(metrics, dict):
            metrics = {}
        # 等级字典（quality 节点输出 metric_grades 时带上）
        metric_grades = inputs.get("metric_grades") or {}

        recipe = str(inputs.get("recipe") or p.get("recipe") or "")
        shift = _shift_of(now) if p.get("shift_auto", True) else str(
            inputs.get("shift") or "")

        import hashlib
        th = hashlib.md5(text.encode("utf-8")).hexdigest()[:12] if text else ""

        # 指标快照。只存有值的、且限长度 —— 明细表要控制体积
        mj = ""
        if metrics:
            try:
                import json as _json
                slim = {k: round(v, 4) for k, v in metrics.items()
                        if isinstance(v, (int, float))}
                # ★ 等级也一起存（2026-12-09 补）
                #   只存数值的话，详情页"级"那一列永远是空 ——
                #   操作工看到的是一堆数字，不知道哪项踩线了。
                #   等级是 0.0-4.0，round 到 1 位够用。
                if isinstance(metric_grades, dict):
                    for gk, gv in metric_grades.items():
                        if not isinstance(gv, (int, float)):
                            continue
                        # ★ 判断的是 "<key>_grade" 在不在，不是 "<key>" ——
                        #   2026-12-09 写错过一次：写成 `gk not in slim`，
                        #   而 gk 本身就在 slim 里（它是数值那一项），
                        #   于是等级一条都没存进去，详情页"级"列全空。
                        gkey = gk + "_grade"
                        if gkey not in slim:
                            slim[gkey] = round(float(gv), 1)
                # ★ 不能直接对 JSON 字符串切片 —— 切出来半个 JSON 解析会失败，
                #   整条指标全丢，比不存更糟（看起来像"这件没指标"）。
                #   2026-12-09 实测：200 个指标时切片 → 读回来是 {}。
                #   正确做法是按条目累加，装不下就停止，保证 JSON 始终合法。
                LIMIT = 800
                kept: dict[str, float] = {}
                for k, v in slim.items():
                    trial = {**kept, k: v}
                    if len(_json.dumps(trial, ensure_ascii=False,
                                       separators=(",", ":"))) > LIMIT:
                        break
                    kept = trial
                mj = _json.dumps(kept, ensure_ascii=False, separators=(",", ":"))
            except Exception:
                mj = ""

        # ★ device_id 从 setup 参数来的（默认 default）。
        #   单机部署全程是 default，行为与加这一列之前完全一致。
        dev = self._device_id

        row = (dev, now, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
               shift, recipe, 1 if ok else 0, reason[:200],
               ",".join(str(x) for x in ng_fields)[:200], elapsed, th, text, mj)

        with self._lock:
            self._buf.append(row)
            # 更新内存聚合
            hk = (dev, _hour_key(now), shift, recipe)
            agg = self._buf_hourly.setdefault(hk, {
                "total": 0, "ok": 0, "ng": 0, "reasons": defaultdict(int),
                "sum_ms": 0, "max_ms": 0,
                # 指标累加器：sum 存累加和，用来算可再汇总的均值
                "sum_metrics": defaultdict(float), "n_metrics": 0,
            })
            agg["total"] += 1
            if ok:
                agg["ok"] += 1
            else:
                agg["ng"] += 1
                for f in ng_fields:
                    agg["reasons"][str(f)] += 1
                # 没给分项但有原因时，按原因首段归类
                if not ng_fields and reason:
                    head = reason.split(":")[0].strip()[:20]
                    agg["reasons"][head or "其他"] += 1
            agg["sum_ms"] += elapsed
            agg["max_ms"] = max(agg["max_ms"], elapsed)

            # ★ 指标累加（2026-12-11）
            #   只累加数值型、且排除 <key>_grade —— 等级是 0-4 的分档，
            #   它不该参与"均值"（2 和 4 平均成 3 是 A，但真实含义是"两件都过线"）。
            #   等级要看分布，不是均值。
            if metrics and isinstance(metrics, dict):
                any_num = False
                for mk, mv in metrics.items():
                    if isinstance(mv, (int, float)) and not is_grade_key(mk):
                        agg["sum_metrics"][mk] += float(mv)
                        any_num = True
                if any_num:
                    agg["n_metrics"] += 1

            should = (len(self._buf) >= int(p["batch_size"]) or
                      (now - self._last_flush) * 1000 >= int(p["flush_ms"]))
            if should:
                self._flush_locked()

        return {"recorded": True, "buffered": len(self._buf),
                "written": self._written,
                "db": self._path}

    def _migrate(self) -> None:
        """给老库补新列。

        ★ CREATE TABLE IF NOT EXISTS 对**已存在的表**是空操作 ——
          老库升级上来不会自动加列，插入就会报 "no such column"。
          现场升级时这个坑很致命：程序起不来，检测全停。

          策略：加列（ADD COLUMN 是 O(1) 操作，SQLite 支持且不重写数据）。
          不做"重建表"那套 —— 会丢历史数据。
        """
        want = {
            "judge_log": [
                ("metrics_json", "TEXT NOT NULL DEFAULT ''"),
                # ★ 2026-12-12：多工位需要设备维度。
                #   老库补这一列时默认 'default' —— 历史数据天然归属"默认设备"，
                #   不需要人工判断哪条是哪个工位（那时根本只有一台）。
                ("device_id", "TEXT NOT NULL DEFAULT 'default'"),
            ],
            "stat_hourly": [
                ("sum_metrics", "TEXT NOT NULL DEFAULT '{}'"),
                ("n_metrics", "INTEGER NOT NULL DEFAULT 0"),
                ("device_id", "TEXT NOT NULL DEFAULT 'default'"),
            ],
        }
        for table, cols in want.items():
            try:
                have = {r[1] for r in
                        self._db.execute(f"PRAGMA table_info({table})").fetchall()}
            except Exception:
                continue
            for name, decl in cols:
                if name in have:
                    continue
                try:
                    self._db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                except Exception:
                    # 加不上也不该让整个模块起不来 —— 记录模块不能变成故障点
                    pass

    # ── 设备过滤 ────────────────────────────────────
    def _dev_clause(self, device: str | None,
                    alias: str = "") -> tuple[str, list]:
        """生成设备过滤条件。

        ★ 三种语义，必须分清：

        | 传入 | 含义 | 用在哪 |
        |---|---|---|
        | None（默认） | **只看本机设备** | 工控机自己的界面 |
        | "line-a-01" | 看指定设备 | 上位机查某工位 |
        | "*" | **所有设备之和** | 上位机看全厂 |

        第一版写成"不传就看全部" —— 那会让单机部署的界面
        在多工位数据同步过来后突然显示别人的产量，
        而工控机操作工完全不知道发生了什么。这是不可接受的。
        """
        if device is None:
            return f"{alias}device_id = ?", [self._device_id]
        d = str(device).strip()
        if d in ("", "*", "all"):
            return "", []
        return f"{alias}device_id = ?", [d]

    def flush(self) -> dict:
        """强制落盘。停止服务、断电前调。"""
        with self._lock:
            self._flush_locked()
            return {"written": self._written,
                    "failed": self._fail_count,
                    "last_error": self._last_error}

    def _flush_locked(self) -> None:
        if not self._buf and not self._buf_hourly:
            return
        try:
            self._db.executemany(
                "INSERT INTO judge_log (device_id,ts,ts_text,shift,recipe,ok,"
                "reason,ng_fields,elapsed_ms,text_hash,text_head,metrics_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", self._buf)
            for (dvh, hour, shift, recipe), a in self._buf_hourly.items():
                # ★ 这里踩过一个坑，必须用「读-改-写」而不是 SQL 里直接拼 JSON：
                #   ng_reasons 是 JSON 文本，SQLite 的 UPSERT 无法对 JSON 内部键累加。
                #   第一版写成 ng_reasons=excluded.ng_reasons，
                #   结果**后一次 flush 把前一次的覆盖掉** ——
                #   实测 10 件 NG 只记到 5 件（batch_size=5，flushed 两次）。
                #   这种错很难发现：总数对，只有原因分布少。
                old = self._db.execute(
                    "SELECT ng_reasons,sum_metrics,n_metrics FROM stat_hourly "
                    "WHERE device_id=? AND hour=? AND shift=? AND recipe=?",
                    (dvh, hour, shift, recipe)).fetchone()
                merged: dict = {}
                if old and old[0]:
                    try:
                        merged = json.loads(old[0])
                    except Exception:
                        merged = {}
                for k, v in a["reasons"].items():
                    merged[k] = merged.get(k, 0) + int(v)

                # 指标同样读-改-写累加（JSON 里的键 SQLite 的 UPSERT 加不了）
                # ★ old 可能是 None（这一小时第一次写），必须先判空再取下标 ——
                #   写成 len(old) 会抛 TypeError，而 flush 的 except 会把它吞掉，
                #   表现是"数量记上了、指标一条没有"，很难查。
                if old is not None and len(old) > 1:
                    merged_m: dict = {}
                    if old[1]:
                        try:
                            merged_m = json.loads(old[1])
                        except Exception:
                            merged_m = {}
                    old_n = int(old[2] or 0)
                else:
                    merged_m, old_n = {}, 0
                for mk, mv in a["sum_metrics"].items():
                    merged_m[mk] = round(float(merged_m.get(mk, 0)) + float(mv), 4)

                self._db.execute(
                    "INSERT INTO stat_hourly (device_id,hour,shift,recipe,total,"
                    "ok,ng,ng_reasons,sum_ms,max_ms,sum_metrics,n_metrics) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(device_id,hour,shift,recipe) DO UPDATE SET "
                    "total=total+excluded.total, ok=ok+excluded.ok, "
                    "ng=ng+excluded.ng, sum_ms=sum_ms+excluded.sum_ms, "
                    "max_ms=MAX(max_ms, excluded.max_ms), "
                    "ng_reasons=excluded.ng_reasons, "
                    "sum_metrics=excluded.sum_metrics, "
                    "n_metrics=excluded.n_metrics",
                    (dvh, hour, shift, recipe, a["total"], a["ok"], a["ng"],
                     json.dumps(merged, ensure_ascii=False),
                     a["sum_ms"], a["max_ms"],
                     json.dumps(merged_m, ensure_ascii=False),
                     old_n + a["n_metrics"]))
            self._db.commit()
            self._written += len(self._buf)
            self._buf.clear()
            self._buf_hourly.clear()
            self._last_flush = time.time()
        except Exception as e:
            # ★ 写失败不能抛给上层 —— 产线不能因为记账失败就停
            self._fail_count += 1
            self._last_error = f"{type(e).__name__}: {e}"
            self._buf.clear()
            self._buf_hourly.clear()

    # ── 查询 ────────────────────────────────────────
    def summary(self, since_ts: float | None = None,
                recipe: str = "", device: str | None = None) -> dict:
        """当前统计。优先读聚合表（快），不够再读明细。

        device：None=本机，'*'=全厂合计，具体值=指定设备。
        """
        self.flush()
        since = since_ts or (time.time() - 8 * 3600)
        try:
            sql = ("SELECT SUM(total),SUM(ok),SUM(ng),SUM(sum_ms),MAX(max_ms) "
                   "FROM stat_hourly WHERE hour >= ?")
            args: list[Any] = [_hour_key(since)]
            dc, da = self._dev_clause(device)
            if dc:
                sql += " AND " + dc
                args.extend(da)
            if recipe:
                sql += " AND recipe=?"
                args.append(recipe)
            r = self._db.execute(sql, args).fetchone()
            total, ok, ng, sum_ms, max_ms = r or (0, 0, 0, 0, 0)
            total = total or 0
            ok = ok or 0
            ng = ng or 0
            return {
                "total": total, "ok": ok, "ng": ng,
                "ng_rate": round(ng / total, 4) if total else 0.0,
                "avg_ms": round((sum_ms or 0) / total, 1) if total else 0.0,
                "max_ms": max_ms or 0,
                "ng_reasons": self._reasons_since(since, recipe, device),
            }
        except Exception as e:
            return {"error": str(e), "total": 0, "ok": 0, "ng": 0}

    def _reasons_since(self, since: float, recipe: str = "",
                       device: str | None = None) -> dict:
        """按原因统计 NG。从聚合表的 JSON 里累加。"""
        out: dict[str, int] = defaultdict(int)
        try:
            sql = "SELECT ng_reasons FROM stat_hourly WHERE hour >= ?"
            _dc, _da = self._dev_clause(device)
            args: list[Any] = [_hour_key(since)]
            if _dc:
                sql += " AND " + _dc
                args.extend(_da)
            if recipe:
                sql += " AND recipe=?"
                args.append(recipe)
            for (js,) in self._db.execute(sql, args):
                try:
                    for k, v in json.loads(js or "{}").items():
                        out[k] += int(v)
                except Exception:
                    pass
        except Exception:
            pass
        return dict(sorted(out.items(), key=lambda x: -x[1]))

    def recent(self, limit: int = 100, only_ng: bool = False) -> list[dict]:
        """最近明细。给"刚才那件为什么 NG"看。"""
        self.flush()
        sql = ("SELECT ts_text,shift,recipe,ok,reason,ng_fields,elapsed_ms,"
               "text_head,metrics_json FROM judge_log")
        args: list[Any] = []
        if only_ng:
            sql += " WHERE ok=0"
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(int(limit))
        try:
            rows = self._db.execute(sql, args).fetchall()
        except Exception:
            return []
        out = []
        for r in rows:
            metrics = {}
            if r[8]:
                try:
                    import json as _json
                    metrics = _json.loads(r[8])
                except Exception:
                    metrics = {}
            out.append({
                "ts": r[0], "shift": r[1], "recipe": r[2],
                "ok": bool(r[3]), "reason": r[4],
                "ng_fields": [x for x in (r[5] or "").split(",") if x],
                "ms": r[6], "text": r[7],
                "metrics": metrics,
            })
        return out

    def hourly(self, hours: int = 24, device: str | None = None) -> list[dict]:
        """按小时趋势。给班组长看走势。"""
        self.flush()
        dc, da = self._dev_clause(device)
        try:
            rows = self._db.execute(
                "SELECT hour,SUM(total),SUM(ok),SUM(ng),SUM(sum_ms) "
                "FROM stat_hourly "
                + (f"WHERE {dc} " if dc else "")
                + "GROUP BY hour ORDER BY hour DESC LIMIT ?",
                (*da, int(hours))).fetchall()
        except Exception:
            return []
        out = []
        for h, t, o, n, s in reversed(rows):
            out.append({
                "hour": h, "total": t or 0, "ok": o or 0, "ng": n or 0,
                "ng_rate": round((n or 0) / t, 4) if t else 0.0,
                "avg_ms": round((s or 0) / t, 1) if t else 0.0,
            })
        return out

    def metric_trend(self, hours: int = 24) -> dict:
        """指标随时间的走势。

        返回 { "dimensions": [...], "series": [ {hour, n, <指标>: 均值, ...} ] }

        ★ 均值用「累加和 / 样本数」算，不是把各小时均值再平均 ——
          后者在样本数不等时会偏（上午 10 件、下午 500 件，
          简单平均会让 10 件那小时的影响力被放大 50 倍）。
        """
        self.flush()
        since = time.time() - int(hours) * 3600
        key = _hour_key(since)
        try:
            # ★ 不能用 SUM(sum_metrics) —— JSON 文本 SUM 恒为 0。
            #   按 (hour, shift, recipe) 取原始行，在 Python 里按小时合并。
            rows = self._db.execute(
                "SELECT hour,sum_metrics,n_metrics "
                "FROM stat_hourly WHERE hour >= ? ORDER BY hour",
                (key,)).fetchall()
        except Exception:
            return {"dimensions": [], "series": []}

        # 按小时合并（同一小时可能有多个班次/配方行）
        byhour: dict[str, dict] = {}
        dims: set[str] = set()
        for hour, sm, nm in rows:
            bucket = byhour.setdefault(hour, {"sum": {}, "n": 0})
            nn = int(nm or 0)
            if not sm or nn <= 0:
                continue
            try:
                sums = json.loads(sm)
            except Exception:
                continue
            for k, v in sums.items():
                bucket["sum"][k] = bucket["sum"].get(k, 0.0) + float(v)
            bucket["n"] += nn

        series = []
        for hour in sorted(byhour):
            b = byhour[hour]
            n = b["n"]
            m: dict = {}
            if n > 0:
                for k, v in b["sum"].items():
                    m[k] = round(v / n, 4)
                    dims.add(k)
            series.append({"hour": hour, "n": n, "metrics": m})

        # 维度顺序按"常见阅读顺序"排，不是字母序 ——
        # 操作工关心对比度/锐度这类"直接决定判 NG"的，照明这类设备项放后面
        prefer = ["contrast_pcs", "edge_sharpness", "stroke_continuity",
                  "ink_density", "ocr_confidence", "char_height_cv",
                  "barcode_grade", "position_offset", "illumination_level"]
        ordered = [k for k in prefer if k in dims] + sorted(dims - set(prefer))
        return {"dimensions": ordered, "series": series}

    def count_since(self, since_ts: float) -> int:
        """从某时刻起写了多少条。给漂移监控判断"攒够样本没有"用。

        ★ 必须查明细表按 ts 精确计数，不能查小时聚合表。
          聚合表的粒度是"小时"：传当前时刻进去，会把**整个小时**都算上，
          于是「刚判完、没有新数据」也会返回 100+，
          节流完全失效 —— 每一帧都全量判一次（实测踩到）。
        """
        try:
            r = self._db.execute(
                "SELECT COUNT(*) FROM judge_log WHERE ts >= ?",
                (float(since_ts),)).fetchone()
            return int((r[0] if r else 0) or 0)
        except Exception:
            return 0

    def last_recipe(self) -> str:
        """最近一条记录用的配方。

        ★ 这是判断"现在在做什么产品"最可靠的来源。
          不能只看节点参数 recipe：流程输入里带的 recipe 优先级更高，
          而参数不会跟着变 —— 实测两种来源会不一致。
          数据上"最后一条写了什么"，才是真实现场状态。
        """
        try:
            r = self._db.execute(
                "SELECT recipe FROM judge_log ORDER BY id DESC LIMIT 1").fetchone()
            return str((r[0] if r else "") or "")
        except Exception:
            return ""

    def recipes(self, days: int = 30) -> list[dict]:
        """有哪些配方，各自多少条、多少良品。

        给"按配方建基线"的界面用 —— 用户得先看到有哪些产品，
        才知道要给哪个建基线。
        """
        cut = time.time() - int(days) * 86400
        try:
            rows = self._db.execute(
                "SELECT COALESCE(NULLIF(recipe,''),'(未命名)') AS r, "
                "COUNT(*) AS n, SUM(CASE WHEN ok=1 THEN 1 ELSE 0 END) AS g "
                "FROM judge_log WHERE ts >= ? GROUP BY r ORDER BY n DESC",
                (cut,)).fetchall()
        except Exception:
            return []
        return [{"recipe": r, "total": int(n or 0), "good": int(g or 0)}
                for r, n, g in rows]

    def metric_recent_n(self, n: int = 50, recipe: str | None = None) -> dict:
        """最近 N 件的指标均值。给漂移监控的"短窗"用。

        ★ 为什么不能只用 metric_latest(hours)：
          它按**小时**聚合，粒度最细就是 1 小时。
          而"光源刚坏"这类突变，1 小时内可能只做了 30 件 ——
          拿一小时的均值去比，突变被前面正常样本稀释一半，报不出来。
          按件数取最近 N 件，才能真正反映"现在这一批"。
        """
        try:
            if recipe:
                rows = self._db.execute(
                    "SELECT metrics_json FROM judge_log "
                    "WHERE metrics_json != '' AND recipe = ? "
                    "ORDER BY id DESC LIMIT ?", (recipe, int(n))).fetchall()
            else:
                rows = self._db.execute(
                    "SELECT metrics_json FROM judge_log "
                    "WHERE metrics_json != '' ORDER BY id DESC LIMIT ?",
                    (int(n),)).fetchall()
        except Exception:
            return {}
        acc: dict[str, float] = {}
        cnt = 0
        for (mj,) in rows:
            try:
                m = json.loads(mj)
            except Exception:
                continue
            if not m:
                continue
            got = False
            for k, v in m.items():
                if is_grade_key(k) or not isinstance(v, (int, float)):
                    continue
                acc[k] = acc.get(k, 0.0) + float(v)
                got = True
            if got:
                cnt += 1
        if cnt <= 0 or not acc:
            return {}
        out = {k: round(v / cnt, 4) for k, v in acc.items()}
        out["_n"] = cnt
        return out

    def metric_latest(self, hours: int = 8, recipe: str | None = None) -> dict:
        """最近一段时间各指标的均值 + 样本数。给"指标态势卡"用。"""
        since = time.time() - int(hours) * 3600
        try:
            if recipe:
                rows = self._db.execute(
                    "SELECT sum_metrics,n_metrics,total,ng FROM stat_hourly "
                    "WHERE hour >= ? AND recipe = ?",
                    (_hour_key(since), recipe)).fetchall()
            else:
                rows = self._db.execute(
                    "SELECT sum_metrics,n_metrics,total,ng FROM stat_hourly "
                    "WHERE hour >= ?", (_hour_key(since),)).fetchall()
        except Exception:
            return {}
        if not rows:
            return {}

        # ★ 不能写 SUM(sum_metrics)：那是 JSON 文本，SQLite 的 SUM 对字符串
        #   一律当 0 —— 实测返回 0.0，指标全丢且不报错。
        #   必须逐行取出 JSON，在 Python 里累加。
        acc: dict[str, float] = {}
        n = total = ng = 0
        for sm, nm, t, g in rows:
            total += int(t or 0)
            ng += int(g or 0)
            nn = int(nm or 0)
            if not sm or nn <= 0:
                continue
            try:
                sums = json.loads(sm)
            except Exception:
                continue
            for k, v in sums.items():
                acc[k] = acc.get(k, 0.0) + float(v)
            n += nn
        if n <= 0 or not acc:
            return {}
        out = {k: round(v / n, 4) for k, v in acc.items()}
        out["_n"] = n
        out["_total"] = total
        out["_ng"] = ng
        return out

    def history(self, limit: int = 50, offset: int = 0,
                date: str = "", shift: str = "", only: str = "") -> dict:
        """历史记录分页查询。

        参数：
          date  —— "2026-12-11"（按天筛，留空=不限）
          shift —— 班次名（留空=不限）
          only  —— "ng" / "ok" / ""（不限）

        ★ 为什么不用 OFFSET 深翻：明细表最多留 7 天（retain_days），
          按 1 件/秒算约 60 万行，OFFSET 10 万之后就明显慢了。
          这里 limit 上限 200、且按 id 倒序，实际翻不了那么深 ——
          真要全量导出走 /api/export。
        """
        self.flush()
        where, args = [], []
        if date:
            # ts_text 是 "YYYY-MM-DD HH:MM:SS"，用前缀匹配能走索引吗？
            # 走不了，但明细表最多 7 天，全表扫也够快；不额外加索引避免写放大。
            where.append("ts_text LIKE ?")
            args.append(date + "%")
        if shift:
            where.append("shift = ?")
            args.append(shift)
        if only == "ng":
            where.append("ok = 0")
        elif only == "ok":
            where.append("ok = 1")
        w = (" WHERE " + " AND ".join(where)) if where else ""

        try:
            total = self._db.execute(
                f"SELECT COUNT(*) FROM judge_log{w}", args).fetchone()[0]
            rows = self._db.execute(
                "SELECT id,ts_text,shift,recipe,ok,reason,ng_fields,elapsed_ms,"
                f"text_head,metrics_json FROM judge_log{w} "
                "ORDER BY id DESC LIMIT ? OFFSET ?",
                args + [int(limit), int(offset)]).fetchall()
        except Exception as e:
            return {"total": 0, "rows": [], "error": str(e)}

        out = []
        for r in rows:
            metrics = {}
            if r[9]:
                try:
                    metrics = json.loads(r[9])
                except Exception:
                    metrics = {}
            out.append({
                "id": r[0], "ts": r[1], "shift": r[2], "recipe": r[3],
                "ok": bool(r[4]), "reason": r[5],
                "ng_fields": [x for x in (r[6] or "").split(",") if x],
                "ms": r[7], "text": r[8], "metrics": metrics,
            })
        return {"total": int(total or 0), "rows": out,
                "limit": int(limit), "offset": int(offset)}

    def available_dates(self, days: int = 14) -> list[dict]:
        """有记录的日子 + 每天的件数与 NG 数。给历史页的日期选择器用。"""
        try:
            rows = self._db.execute(
                "SELECT substr(ts_text,1,10) AS d, COUNT(*), "
                "SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END) "
                "FROM judge_log GROUP BY d ORDER BY d DESC LIMIT ?",
                (int(days),)).fetchall()
        except Exception:
            return []
        return [{"date": d, "total": t or 0, "ng": n or 0}
                for d, t, n in rows]

    def good_metric_rows(self, limit: int = 500,
                         hours: int | None = None,
                         recipe: str | None = None) -> list[dict]:
        """取最近一批**良品**的指标。给"一键建基线"用。

        ★ 只取 ok=1。混进不良品会把基线拉低 ——
          之后真出问题也报不出来，这比没有基线更危险。
        ★ recipe 给了就只取该配方 —— 多产品现场的关键：
          A 产品的基线不能拿去判 B 产品，否则全线误报。
        """
        where = ["ok = 1", "metrics_json != ''"]
        args: list[Any] = []
        if recipe is not None and recipe != "":
            where.append("recipe = ?")
            args.append(recipe)
        if hours:
            where.append("ts >= ?")
            args.append(time.time() - int(hours) * 3600)
        try:
            rows = self._db.execute(
                "SELECT metrics_json FROM judge_log WHERE "
                + " AND ".join(where) +
                " ORDER BY id DESC LIMIT ?", args + [int(limit)]).fetchall()
        except Exception:
            return []
        out = []
        for (mj,) in rows:
            try:
                m = json.loads(mj)
            except Exception:
                continue
            if m:
                out.append(m)
        return out

    def build_baseline(self, path: str, limit: int = 500,
                       hours: int | None = None,
                       substrate: str = "print",
                       recipe: str | None = None) -> dict:
        """从历史良品直接建基线并存盘。

        返回 {"ok": bool, "samples": n, "items": {...}, "note": str, "skipped": [...]}

        ★ 几个刻意的取舍：
        1. **只取良品**（ok=1）。混进不良品会拉低基线，之后真出问题报不出来。
        2. **少于 5 个样本不给单项基线**（沿用 Baseline.build 的规则）——
           分位数算不准，给了反而误导。
        3. **等级项（_grade）不进基线**。等级是 0-4 分档，不是连续量，
           它的"均值"没有物理意义，该看分布不该看均值。
        4. 明说**哪些指标因为样本不足被跳过**，而不是假装全都建好了。
        """
        from .baseline import Baseline, MetricBaseline
        import numpy as np

        rows = self.good_metric_rows(limit=limit, hours=hours, recipe=recipe)
        skipped: list[str] = []
        if not rows:
            return {"ok": False, "samples": 0, "items": {},
                    "note": ("配方「%s」没有良品记录，先跑一段生产再建基线"
                             % recipe) if recipe else
                            "没有良品记录，先跑一段生产再建基线",
                    "skipped": [], "recipe": recipe or ""}

        keys: dict[str, list[float]] = {}
        for m in rows:
            for k, v in m.items():
                if is_grade_key(k):
                    continue
                if isinstance(v, (int, float)):
                    keys.setdefault(k, []).append(float(v))

        b = Baseline()
        b.built_at = time.strftime("%Y-%m-%d %H:%M:%S")
        b.sample_count = len(rows)
        b.substrate = substrate
        for k, vals in keys.items():
            if len(vals) < 5:
                skipped.append(f"{k}（只有 {len(vals)} 个样本）")
                continue
            arr = np.array(vals, dtype=float)
            b.items[k] = MetricBaseline(
                key=k,
                p10=float(np.percentile(arr, 10)),
                p50=float(np.percentile(arr, 50)),
                p90=float(np.percentile(arr, 90)),
                n=len(vals),
            )
        if not b.items:
            msg = "所有指标样本都不足 5 个，建不出基线"
            if skipped:
                msg += "：" + "、".join(skipped)
            return {"ok": False, "samples": len(rows), "items": {},
                    "note": msg, "skipped": skipped}

        b.save(path)
        note = f"用 {len(rows)} 件良品建立"
        if recipe:
            note = f"配方「{recipe}」" + note
        if skipped:
            note += f"；{len(skipped)} 项样本不足已跳过"
        return {"ok": True, "samples": len(rows),
                "items": {k: {"p50": v.p50, "p10": v.p10, "p90": v.p90, "n": v.n}
                          for k, v in b.items.items()},
                "note": note, "skipped": skipped,
                "file": str(path), "built_at": b.built_at,
                "recipe": recipe or ""}

    def purge(self) -> dict:
        """删过期明细。保留聚合。启动时和每天调一次。"""
        p = self._params
        now = time.time()
        cut_log = now - int(p.get("retain_days", 7)) * 86400
        cut_stat = now - int(p.get("retain_years", 2)) * 365 * 86400
        removed_log = removed_stat = 0
        try:
            cur = self._db.execute("DELETE FROM judge_log WHERE ts < ?", (cut_log,))
            removed_log = cur.rowcount or 0
            cur2 = self._db.execute(
                "DELETE FROM stat_hourly WHERE hour < ?",
                (_hour_key(cut_stat),))
            removed_stat = cur2.rowcount or 0
            self._db.commit()
        except Exception as e:
            self._last_error = str(e)
        return {"removed_detail": removed_log, "removed_hourly": removed_stat}

    def stats(self) -> dict:
        return {"written": self._written, "buffered": len(self._buf),
                "failed": self._fail_count, "last_error": self._last_error,
                "db": getattr(self, "_path", "")}

    def teardown(self) -> None:
        try:
            self.flush()
        except Exception:
            pass
        if self._db:
            try:
                self._db.close()
            except Exception:
                pass
        self._db = None
        self._ready = False


def export_csv(rec: Record, path: str, since_ts: float | None = None) -> dict:
    """导出 CSV 给品质部。明细表，不是聚合。"""
    rec.flush()
    since = since_ts or (time.time() - 30 * 86400)
    rows = rec._db.execute(
        "SELECT ts_text,shift,recipe,ok,reason,ng_fields,elapsed_ms,text_head "
        "FROM judge_log WHERE ts >= ? ORDER BY id", (since,)).fetchall()
    import csv
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        wr = csv.writer(f)
        wr.writerow(["时间", "班次", "配方", "判定", "原因",
                     "不合格字段", "耗时ms", "识别文本"])
        for r in rows:
            wr.writerow([r[0], r[1], r[2], "OK" if r[3] else "NG",
                         r[4], r[5], r[6], r[7]])
    return {"rows": len(rows), "path": path}
