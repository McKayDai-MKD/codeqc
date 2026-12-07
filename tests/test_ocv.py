"""OCV 判定测试。重点覆盖边界情况，尤其是"看起来对实际错"的场景。

测试思路来自真实样品：
  A 图 OCR 输出：2025102118:34 CD1163（粘连）
  要能正确切开并判定对错
"""
from _helper import ROOT, EXAMPLES, SAMPLE_METAL, SAMPLE_BOX  # noqa: E402
import sys
from pathlib import Path

from codeqc.capabilities.ocv import OCV, parse_rules

RESULTS = []

def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  ✅ " if cond else "  ❌ ") + name + (f"   {detail}" if detail else ""))

print("=" * 66)
print("[1] 规则解析")
print("=" * 66)
r = parse_rules("date=20\\d{6}:date;batch=CD\\d{4}:equal:CD1163")
check("解析出 2 条", len(r) == 2, f"{len(r)}")
check("第一条名 date", r[0].name == "date", r[0].name)
check("第一条 judge=date", r[0].judge == "date", r[0].judge)
check("第二条 expect=CD1163", r[1].expect == "CD1163", str(r[1].expect))

# 简写（无 judge）
r2 = parse_rules("weight=\\d+mL")
check("简写默认 format", r2[0].judge == "format", r2[0].judge)

# 正则里带冒号（时间格式）
r3 = parse_rules("time=\\d{2}:\\d{2}:format")
check("正则带冒号能解析", r3[0].pattern == "\\d{2}:\\d{2}", r3[0].pattern)
check("judge=format", r3[0].judge == "format", r3[0].judge)

# 空串
check("空规则返回空", parse_rules("") == [], "")

print()
print("=" * 66)
print("[2] 真实事故场景：字段粘连")
print("=" * 66)
o = OCV()
# A 图的真实 OCR 输出
glued = "2025102118:34 CD1163 保质期：3年"
out = o.run({"text": glued},
            {"rules": "date=20\\d{6}:date;time=\\d{2}:\\d{2}:format;batch=CD\\d{4}:equal:CD1163"})
print(f"  输入: {glued}")
print(f"  结果: ok={out['ok']}  reason={out['reason']}")
for f in out["fields"]:
    print(f"    {f['name']:6s} ok={f['ok']}  found={f['found']}  {f['reason']}")
check("粘连串可正确判定", out["ok"], out["reason"])
check("date 抽对", any(f["name"] == "date" and f["found"] == "20251021" for f in out["fields"]))
check("time 抽对", any(f["name"] == "time" and f["found"] == "18:34" for f in out["fields"]))
check("batch 抽对", any(f["name"] == "batch" and f["found"] == "CD1163" for f in out["fields"]))

print()
print("=" * 66)
print("[3] 该判 NG 的情况")
print("=" * 66)

# 3.1 漏印（字段完全不存在）—— A 图货号没检出就是这个情况
out = o.run({"text": glued}, {"rules": "goods=D\\d{6}:format"})
check("漏印判 NG", not out["ok"], out["reason"])
check("原因写明未找到", "未找到" in out["reason"], out["reason"])

# 3.2 批号错（内容不对）
out = o.run({"text": glued}, {"rules": "batch=CD\\d{4}:equal:CD9999"})
check("批号错判 NG", not out["ok"], out["reason"])

# 3.3 日期不合法（13 月）
out = o.run({"text": "20251301 产品批号"}, {"rules": "date=20\\d{6}:date"})
check("13 月判 NG", not out["ok"], out["reason"])

# 3.4 日期不合法（2 月 30 日）
out = o.run({"text": "20250230 产品"}, {"rules": "date=20\\d{6}:date"})
check("2月30日判 NG", not out["ok"], out["reason"])

# 3.5 日期太远未来
out = o.run({"text": "20991231 产品"}, {"rules": "date=20\\d{6}:date"})
check("未来 73 年判 NG", not out["ok"], out["reason"])

# 3.6 不在允许列表
out = o.run({"text": "线别：D"}, {"rules": "line=(A|B|C):in:A|B|C"})
check("不在列表判 NG", not out["ok"], out["reason"])

print()
print("=" * 66)
print("[4] 该判 OK 的情况（不能误判）")
print("=" * 66)

# 4.1 正常日期
out = o.run({"text": "20251021"}, {"rules": "date=20\\d{6}:date"})
check("正常日期判 OK", out["ok"], out["reason"])

# 4.2 闰年 2 月 29
out = o.run({"text": "20240229"}, {"rules": "date=20\\d{6}:date"})
check("闰年 2/29 判 OK", out["ok"], out["reason"])

# 4.3 非闰年 2 月 29 应 NG
out = o.run({"text": "20250229"}, {"rules": "date=20\\d{6}:date"})
check("平年 2/29 判 NG", not out["ok"], out["reason"])

# 4.4 大小写不敏感（默认）——避免 O/0 类误判
out = o.run({"text": "cd1163"}, {"rules": "batch=CD\\d{4}:equal:CD1163"})
check("小写批号判 OK", out["ok"], out["reason"])

# 4.5 大小写敏感时应 NG
out = o.run({"text": "cd1163"}, {"rules": "batch=CD\\d{4}:equal:CD1163",
                                 "case_sensitive": True})
check("敏感模式下小写判 NG", not out["ok"], out["reason"])

# 4.6 多条规则全过
out = o.run({"text": "2025102118:34 CD1163 净含量：100mL 6976309552813"},
            {"rules": "date=20\\d{6}:date;batch=CD\\d{4}:format;"
                      "weight=\\d+mL:format;ean=\\d{13}:format"})
check("四条全过", out["ok"], out["reason"])

print()
print("=" * 66)
print("[7] 形近字容错（实测案例：D732120 被识别成 DT32120）")
print("=" * 66)

# 7.1 实测场景：7 认成 T
out = o.run({"text": "货号：DT32120"},
            {"rules": "goods=D\\d{6}:equal:D732120"})
print(f"  输入: 货号：DT32120  期望: D732120")
print(f"  结果: ok={out['ok']}  {out['fields'][0]['reason']}")
check("7->T 混淆应容忍", out["ok"], out["fields"][0]["reason"])

# 7.2 严格匹配时仍能通过
out = o.run({"text": "货号：D732120"},
            {"rules": "goods=D\\d{6}:equal:D732120"})
check("完全一致时通过", out["ok"], out["fields"][0]["reason"])

# 7.3 完全不同内容应判 NG（不能因为容错就全放行）
out = o.run({"text": "货号：X999999"},
            {"rules": "goods=D\\d{6}:equal:D732120"})
check("完全不同应判 NG", not out["ok"], out["fields"][0]["reason"][:40])

# 7.4 长度不同不算形近
out = o.run({"text": "货号：D73212"},
            {"rules": "goods=D\\d{6}:equal:D732120"})
check("长度不同应判 NG", not out["ok"], out["fields"][0]["reason"][:40])

# 7.5 多个形近字但不超半数可容忍（O->0, I->1）
out = o.run({"text": "编号：AO1X"}, {"rules": "code=A01X:equal:AO1X"})
check("0->O 单点混淆容忍", out["ok"], out["fields"][0]["reason"])

# 7.6 规则匹配失败但形近搜索能兜住
out = o.run({"text": "货号：DT32120"},
            {"rules": "goods=D\\d{6}:format"})
check("格式不符时形近搜索兜底", out["ok"], out["fields"][0]["reason"])

print()
print("=" * 66)
print("[5] 参数校验")
print("=" * 66)
check("缺规则报错", len(o.validate({})) > 0, str(o.validate({}))[:40])
check("非法正则报错", len(o.validate({"rules": "a=[unclosed"})) > 0,
      str(o.validate({"rules": "a=[unclosed"}))[:50])
check("合法规则通过", o.validate({"rules": "date=20\\d{6}:date"}) == [],
      str(o.validate({"rules": "date=20\\d{6}:date"})))

print()
print("=" * 66)
print("[6] 输入异常")
print("=" * 66)
for bad, tag in [({}, "无输入"), ({"text": 123}, "非字符串")]:
    try:
        o.run(bad, {"rules": "a=.+"})
        check(f"{tag} 应抛异常", False, "未抛异常")
    except Exception as e:
        check(f"{tag} 正确抛异常", True, type(e).__name__)

print()
print("=" * 66)
ok = sum(1 for _, c, _ in RESULTS if c)
tot = len(RESULTS)
print(f"通过 {ok}/{tot}")
if ok != tot:
    print("失败项:")
    for n, c, d in RESULTS:
        if not c:
            print("  ✗", n, d)
    sys.exit(1)
print("全部通过")
