"""record 模块测试。

重点验证（每条对应一个现场会出的问题）：
1. 攒批写入：不逐条 commit，但 flush 后一条不少
2. 分层保留：删明细后趋势还在
3. 写失败不阻断：磁盘/库出问题时只记日志，不抛给上层
4. 聚合正确：OK/NG/原因分类/耗时统计都要对
5. 按配方/班次区分，不能混在一起
"""
from _helper import ROOT, EXAMPLES, SAMPLE_METAL, SAMPLE_BOX  # noqa: E402
import os
import shutil

import sys
from pathlib import Path
import tempfile
import time

from codeqc.capabilities.record import Record, export_csv

RESULTS = []

def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  ✅ " if cond else "  ❌ ") + name + (f"   {detail}" if detail else ""))

TMP = tempfile.mkdtemp(prefix="rec-")
DB = os.path.join(TMP, "t.db")

def new_rec(**kw):
    r = Record()
    p = {"db_path": DB, "batch_size": 500, "flush_ms": 60000,
         "retain_days": 7, "recipe": "测试配方"}
    p.update(kw)
    r.setup(p)
    return r

print("=" * 70)
print("[1] 基本写入与聚合")
print("=" * 70)
r = new_rec()
N_OK, N_NG = 60, 8
for i in range(N_OK):
    r.run({"ok": True, "reason": "全部通过", "elapsed_ms": 900,
           "text": f"20251021 CD116{i:03d}"}, {})
for i in range(N_NG):
    r.run({"ok": False, "reason": "date: 不是合法日期",
           "ng_fields": ["date"], "elapsed_ms": 950,
           "text": "20251301"}, {})

check("写入不抛异常", True)
check("有缓冲（未落盘）", len(r._buf) == N_OK + N_NG, str(len(r._buf)))
r.flush()
check("flush 后缓冲清空", len(r._buf) == 0, str(len(r._buf)))
check("累计写入正确", r._written == N_OK + N_NG, str(r._written))

s = r.summary(since_ts=time.time() - 3600)
print(f"  统计: {s}")
check("总数正确", s["total"] == N_OK + N_NG, str(s["total"]))
check("OK 数正确", s["ok"] == N_OK, str(s["ok"]))
check("NG 数正确", s["ng"] == N_NG, str(s["ng"]))
check("NG 率正确", abs(s["ng_rate"] - N_NG / (N_OK + N_NG)) < 0.001,
      str(s["ng_rate"]))
check("NG 原因分类", s["ng_reasons"].get("date") == N_NG, str(s["ng_reasons"]))
check("平均耗时合理", 900 <= s["avg_ms"] <= 1000, str(s["avg_ms"]))
check("最大耗时正确", s["max_ms"] == 950, str(s["max_ms"]))

print()
print("=" * 70)
print("[2] 明细查询")
print("=" * 70)
rec = r.recent(limit=10)
check("返回 10 条", len(rec) == 10, str(len(rec)))
check("最新的在前", rec[0]["ts"] >= rec[-1]["ts"], f"{rec[0]['ts']} vs {rec[-1]['ts']}")
check("含必要字段", all(k in rec[0] for k in
                       ("ts", "ok", "reason", "ng_fields", "ms", "text")),
      str(sorted(rec[0].keys())))

ng_only = r.recent(limit=100, only_ng=True)
check("只看 NG 返回 8 条", len(ng_only) == N_NG, str(len(ng_only)))
check("全是 NG", all(not x["ok"] for x in ng_only))
check("NG 带字段", ng_only[0]["ng_fields"] == ["date"], str(ng_only[0]["ng_fields"]))

print()
print("=" * 70)
print("[3] 按配方区分（不能混）")
print("=" * 70)
r2 = new_rec(db_path=os.path.join(TMP, "t2.db"))
for _ in range(5):
    r2.run({"ok": True, "recipe": "配方A", "elapsed_ms": 800}, {})
for _ in range(3):
    r2.run({"ok": False, "recipe": "配方B", "ng_fields": ["batch"],
            "elapsed_ms": 900}, {})
r2.flush()
sa = r2.summary(since_ts=time.time() - 600, recipe="配方A")
sb = r2.summary(since_ts=time.time() - 600, recipe="配方B")
check("配方A 只统计自己", sa["total"] == 5, str(sa["total"]))
check("配方A 无 NG", sa["ng"] == 0, str(sa["ng"]))
check("配方B 只统计自己", sb["total"] == 3, str(sb["total"]))
check("配方B 有 NG", sb["ng"] == 3, str(sb["ng"]))
check("配方B 原因正确", sb["ng_reasons"].get("batch") == 3, str(sb["ng_reasons"]))
r2.teardown()

print()
print("=" * 70)
print("[4] 分层保留：删明细后趋势还在（核心验证）")
print("=" * 70)
r3 = new_rec(db_path=os.path.join(TMP, "t3.db"), retain_days=7)
for _ in range(20):
    r3.run({"ok": True, "elapsed_ms": 900}, {})
r3.flush()

# 手动把明细的时间戳改成 30 天前
old = time.time() - 30 * 86400
r3._db.execute("UPDATE judge_log SET ts=?", (old,))
r3._db.commit()
before_detail = r3._db.execute("SELECT COUNT(*) FROM judge_log").fetchone()[0]
check("有明细", before_detail == 20, str(before_detail))

purged = r3.purge()
print(f"  清理结果: {purged}")
after_detail = r3._db.execute("SELECT COUNT(*) FROM judge_log").fetchone()[0]
after_hourly = r3._db.execute("SELECT COUNT(*) FROM stat_hourly").fetchone()[0]
check("明细被删", after_detail == 0, str(after_detail))
check("聚合还在", after_hourly >= 1, str(after_hourly))

# 趋势还能查（小时聚合的时间是当前小时）
h = r3.hourly(24)
check("趋势可查", len(h) >= 1, str(len(h)))
check("趋势数字保留", h and h[-1]["total"] == 20, str(h[-1] if h else {}))
r3.teardown()

print()
print("=" * 70)
print("[5] 攒批写入：不逐条 commit")
print("=" * 70)
r4 = new_rec(db_path=os.path.join(TMP, "t4.db"), batch_size=10, flush_ms=60000)
for i in range(9):
    r4.run({"ok": True}, {})
# 9 条 < batch_size 10，应该还在缓冲
in_db = r4._db.execute("SELECT COUNT(*) FROM judge_log").fetchone()[0]
check("未到阈值不落盘", in_db == 0, f"库里有 {in_db} 条")
check("缓冲里有 9 条", len(r4._buf) == 9, str(len(r4._buf)))

r4.run({"ok": True}, {})   # 第 10 条触发落盘
in_db2 = r4._db.execute("SELECT COUNT(*) FROM judge_log").fetchone()[0]
check("到阈值立即落盘", in_db2 == 10, str(in_db2))
r4.teardown()

print()
print("=" * 70)
print("[6] 写失败不阻断检测（磁盘/库出问题）")
print("=" * 70)
r5 = new_rec(db_path=os.path.join(TMP, "t5.db"), batch_size=5)
# 模拟写失败：把表删掉
r5._db.execute("DROP TABLE judge_log")
r5._db.commit()
ok_all = True
for _ in range(12):
    try:
        r5.run({"ok": True}, {})
    except Exception as e:
        ok_all = False
        print(f"    第 __ 次抛异常: {type(e).__name__}: {e}")
        break
check("写失败不抛给上层", ok_all)
check("记录了失败次数", r5._fail_count > 0, str(r5._fail_count))
check("记录了错误原因", bool(r5._last_error), r5._last_error[:50])
print(f"    失败 {r5._fail_count} 次，最后错误: {r5._last_error[:60]}")
r5.teardown()

print()
print("=" * 70)
print("[7] 输入容错：缺字段也要能记")
print("=" * 70)
r6 = new_rec(db_path=os.path.join(TMP, "t6.db"))
cases = [
    ({"ok": True}, "只有 ok"),
    ({"ok": False, "reason": "某原因"}, "只有 ok+reason"),
    ({"ok": False, "ng_fields": "a,b"}, "ng_fields 是字符串"),
    ({}, "空输入（应记为 NG）"),
]
allok = True
for inp, tag in cases:
    try:
        r6.run(inp, {})
    except Exception as e:
        allok = False
        print(f"    ✗ {tag}: {e}")
check("各种残缺输入都能记", allok)
r6.flush()
check("四条都写进去了", r6._written == 4, str(r6._written))
last = r6.recent(1)[0]
check("空输入记为 NG", last["ok"] is False, str(last["ok"]))
r6.teardown()

print()
print("=" * 70)
print("[8] CSV 导出")
print("=" * 70)
r7 = new_rec(db_path=os.path.join(TMP, "t7.db"))
for i in range(5):
    r7.run({"ok": i % 2 == 0, "reason": "测试" if i % 2 else "",
            "elapsed_ms": 900, "text": f"行{i}"}, {})
r7.flush()
csvp = os.path.join(TMP, "out.csv")
res = export_csv(r7, csvp)
check("导出成功", res["rows"] == 5, str(res["rows"]))
check("文件存在", os.path.exists(csvp))
content = open(csvp, encoding="utf-8-sig").read()
check("有表头", "时间" in content and "判定" in content, content[:50])
check("有 6 行（含表头）", len(content.strip().split("\n")) == 6,
      str(len(content.strip().split("\n"))))
r7.teardown()

print()
print("=" * 70)
print("[9] 班次判断")
print("=" * 70)
from codeqc.capabilities.record import _shift_of
import datetime
def ts_of(h):
    d = datetime.datetime(2026, 12, 7, h, 0, 0)
    return d.timestamp()
check("9 点是早班", _shift_of(ts_of(9)) == "早班", _shift_of(ts_of(9)))
check("17 点是中班", _shift_of(ts_of(17)) == "中班", _shift_of(ts_of(17)))
check("2 点是夜班", _shift_of(ts_of(2)) == "夜班", _shift_of(ts_of(2)))
check("8 点算早班", _shift_of(ts_of(8)) == "早班", _shift_of(ts_of(8)))
check("0 点算夜班", _shift_of(ts_of(0)) == "夜班", _shift_of(ts_of(0)))

print()
print("=" * 70)
print("[10] 多次 flush 时 NG 原因必须累加（不能覆盖）")
print("=" * 70)
# ★ 这个测试守住一个隐蔽 bug：
#   聚合表的 ng_reasons 是 JSON 文本，第一版直接 =excluded.ng_reasons，
#   导致后一次 flush 覆盖前一次。表现是「总数对、原因分布少」。
#   实测案例：10 件 NG 只记到 5 件（batch_size=5，flush 两次）
r8 = new_rec(db_path=os.path.join(TMP, "t8.db"), batch_size=5, flush_ms=60000)
for i in range(10):
    r8.run({"ok": False, "ng_fields": ["date"], "reason": "date: 错"}, {})
    if (i + 1) % 5 == 0:
        r8.flush()      # 强制两次落盘
s8 = r8.summary(since_ts=time.time() - 3600)
print(f"  NG 总数={s8['ng']}  原因分布={s8['ng_reasons']}")
check("NG 总数正确", s8["ng"] == 10, str(s8["ng"]))
check("原因累加不覆盖", s8["ng_reasons"].get("date") == 10,
      f"应为 10，实际 {s8['ng_reasons'].get('date')}")

# 多种原因混合也要对
r9 = new_rec(db_path=os.path.join(TMP, "t9.db"), batch_size=3, flush_ms=60000)
kinds = ["date", "batch", "sn"]
expect = {}
for i in range(30):
    k = kinds[i % 3]
    r9.run({"ok": False, "ng_fields": [k]}, {})
    if (i + 1) % 3 == 0:
        r9.flush()
    expect[k] = expect.get(k, 0) + 1
s9 = r9.summary(since_ts=time.time() - 3600)
print(f"  多原因: {s9['ng_reasons']}  期望: {expect}")
check("多原因各自正确", s9["ng_reasons"] == expect,
      f"{s9['ng_reasons']} vs {expect}")
check("原因之和等于 NG 总数", sum(s9["ng_reasons"].values()) == s9["ng"],
      f"{sum(s9['ng_reasons'].values())} vs {s9['ng']}")
r8.teardown(); r9.teardown()

shutil.rmtree(TMP, ignore_errors=True)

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
