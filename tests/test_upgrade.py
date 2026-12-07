"""升级代理测试：重点验证原子切换、回滚、断电恢复。

注意：本测试会创建符号链接，Windows 需要管理员权限，必须在 Linux 上跑。
详见 log/S1.5-实现记录.md。

测试设计原则：**每个用例自己搭干净环境**，不依赖上一个用例留下的状态。
第一版测试就是因为共享状态导致误报，改成了独立环境。
"""
import hashlib
import io
import json
import os
import platform as pl
import shutil
import sys
import tarfile
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from codeqc.agent.upgrade import UpgradeAgent

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("  ✅ " if cond else "  ❌ ") + name + (f"   {detail}" if detail else ""))


def make_package(path: Path, version: str, platform: str = None, files=None) -> Path:
    """构造测试升级包。payload_sha256 的计算方式必须与 agent 一致（按名排序拼内容）。"""
    if platform is None:
        platform = f"{pl.system().lower()}-{pl.machine()}"
    files = files or {"app.py": f"# version {version}\n"}
    h = hashlib.sha256()
    for name in sorted(files):
        h.update(files[name].encode())
    manifest = {
        "product": "codeqc", "version": version, "platform": platform,
        "payload_sha256": h.hexdigest(),
    }
    with tarfile.open(path, "w:gz") as tf:
        def add(name, data):
            b = data.encode()
            ti = tarfile.TarInfo(name)
            ti.size = len(b)
            tf.addfile(ti, io.BytesIO(b))
        add("manifest.json", json.dumps(manifest, indent=1))
        for n, c in files.items():
            add(f"payload/{n}", c)
    return path


def fresh_env(tag=""):
    """每个用例一个干净目录"""
    return Path(tempfile.mkdtemp(prefix=f"codeqc-{tag}-"))


# ── 用例 ──────────────────────────────────────────────
def t01_fresh_install():
    print("\n[1] 首次安装")
    root = fresh_env("t1")
    try:
        ag = UpgradeAgent(root)
        r = ag.upgrade(make_package(root / "p.tgz", "1.0.0"))
        check("升级成功", r.ok, r.message)
        check("current = 1.0.0", ag.current_version() == "1.0.0", str(ag.current_version()))
        check("previous 为空", ag.previous_version() is None, str(ag.previous_version()))
        check("app.py 已就位", (root / "current" / "app.py").exists())
        check("staging 已清空", len(list((root / "staging").glob("*"))) == 0)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def t02_second_upgrade():
    print("\n[2] 升级 1.0.0 → 1.1.0")
    root = fresh_env("t2")
    try:
        ag = UpgradeAgent(root)
        ag.upgrade(make_package(root / "a.tgz", "1.0.0"))
        r = ag.upgrade(make_package(root / "b.tgz", "1.1.0"))
        check("升级成功", r.ok, r.message)
        check("current = 1.1.0", ag.current_version() == "1.1.0", str(ag.current_version()))
        check("previous = 1.0.0", ag.previous_version() == "1.0.0", str(ag.previous_version()))
        check("两版目录都在", all((root / "releases" / v).exists() for v in ("1.0.0", "1.1.0")))
    finally:
        shutil.rmtree(root, ignore_errors=True)


def t03_rollback():
    print("\n[3] 手动回滚")
    root = fresh_env("t3")
    try:
        ag = UpgradeAgent(root)
        ag.upgrade(make_package(root / "a.tgz", "1.0.0"))
        ag.upgrade(make_package(root / "b.tgz", "1.1.0"))
        r = ag.rollback()
        check("回滚成功", r.ok, r.message)
        check("current = 1.0.0", ag.current_version() == "1.0.0", str(ag.current_version()))
        check("previous = 1.1.0（可再回滚回去）", ag.previous_version() == "1.1.0", str(ag.previous_version()))
        check("内容正确", (root / "current" / "app.py").read_text().strip() == "# version 1.0.0")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def t04_bad_platform():
    print("\n[4] 平台不匹配")
    root = fresh_env("t4")
    try:
        ag = UpgradeAgent(root)
        ag.upgrade(make_package(root / "a.tgz", "1.0.0"))
        before = ag.current_version()
        r = ag.upgrade(make_package(root / "bad.tgz", "1.2.0", platform="linux-aarch64"))
        check("拒绝执行", not r.ok, r.message[:40])
        check("版本未变", ag.current_version() == before, str(ag.current_version()))
        check("未产生新版本目录", not (root / "releases" / "1.2.0").exists())
    finally:
        shutil.rmtree(root, ignore_errors=True)


def t05_corrupt_payload():
    print("\n[5] payload 校验失败")
    root = fresh_env("t5")
    try:
        ag = UpgradeAgent(root)
        ag.upgrade(make_package(root / "a.tgz", "1.0.0"))
        before = ag.current_version()
        good = make_package(root / "g.tgz", "1.3.0")
        broken = root / "broken.tgz"
        with tarfile.open(good, "r:gz") as src, tarfile.open(broken, "w:gz") as dst:
            for m in src.getmembers():
                data = src.extractfile(m).read() if m.isfile() else None
                if m.name == "manifest.json":
                    man = json.loads(data)
                    man["payload_sha256"] = "0" * 64
                    data = json.dumps(man).encode()
                    m.size = len(data)
                dst.addfile(m, io.BytesIO(data) if data is not None else None)
        r = ag.upgrade(broken)
        check("校验失败被拒", not r.ok and "校验失败" in r.message, r.message[:50])
        check("版本未变", ag.current_version() == before, str(ag.current_version()))
    finally:
        shutil.rmtree(root, ignore_errors=True)


def t06_same_version_rejected():
    print("\n[6] 重复安装同版本应拒绝")
    root = fresh_env("t6")
    try:
        ag = UpgradeAgent(root)
        ag.upgrade(make_package(root / "a.tgz", "1.0.0"))
        r = ag.upgrade(make_package(root / "a2.tgz", "1.0.0"))
        check("拒绝同版本", not r.ok and "已是该版本" in r.message, r.message[:40])
    finally:
        shutil.rmtree(root, ignore_errors=True)


def t07_health_fail_auto_rollback():
    print("\n[7] 健康检查失败 → 自动回滚")
    root = fresh_env("t7")
    try:
        ag = UpgradeAgent(root)
        ag.upgrade(make_package(root / "a.tgz", "1.0.0"))
        ag.upgrade(make_package(root / "b.tgz", "1.1.0"))
        before = ag.current_version()          # 1.1.0

        # 新 agent，健康检查永远失败
        ag2 = UpgradeAgent(root, health_check=lambda p: False)
        r = ag2.upgrade(make_package(root / "c.tgz", "1.5.0"))
        check("判定失败", not r.ok, r.message[:40])
        check("已自动回滚", r.rolled_back, f"rolled_back={r.rolled_back}")
        check("回到升级前版本", ag2.current_version() == before, str(ag2.current_version()))
    finally:
        shutil.rmtree(root, ignore_errors=True)


def t08_power_loss_not_switched():
    print("\n[8] 断电恢复：升级中途，尚未切换")
    root = fresh_env("t8")
    try:
        ag = UpgradeAgent(root)
        ag.upgrade(make_package(root / "a.tgz", "1.0.0"))
        # 模拟断电：状态写着 upgrading，但软链没动
        ag._write_state(stage="upgrading", from_version="1.0.0", to_version="2.0.0")
        # 制造残留 staging
        (root / "staging" / "leftover").mkdir(parents=True)
        r = ag.recover()
        check("安全中止", r.ok and "中止" in r.message, r.message)
        check("版本仍是 1.0.0", ag.current_version() == "1.0.0", str(ag.current_version()))
        check("残留 staging 已清理", len(list((root / "staging").glob("*"))) == 0)
        check("状态已改为 aborted", ag._read_state().get("stage") == "aborted",
              ag._read_state().get("stage"))
    finally:
        shutil.rmtree(root, ignore_errors=True)


def t09_power_loss_switched_unhealthy():
    print("\n[9] 断电恢复：已切换但新版本不健康 → 回滚")
    root = fresh_env("t9")
    try:
        ag = UpgradeAgent(root)
        ag.upgrade(make_package(root / "a.tgz", "1.0.0"))     # current=1.0.0
        ag.upgrade(make_package(root / "b.tgz", "1.1.0"))     # current=1.1.0, prev=1.0.0

        # 模拟：正在装 2.0.0，已切换，但断电了（previous 仍指向 1.0.0）
        newdir = root / "releases" / "2.0.0"
        newdir.mkdir(parents=True, exist_ok=True)
        (newdir / "app.py").write_text("# v2")
        ag._write_state(stage="upgrading", from_version="1.1.0", to_version="2.0.0")
        ag._switch_to(newdir)          # 只切 current，不动 previous（模拟断电在切换后）

        ag2 = UpgradeAgent(root, health_check=lambda p: False)
        r = ag2.recover()
        check("回滚成功", r.ok and r.rolled_back, r.message)
        check("回到 previous（1.0.0）", ag2.current_version() == "1.0.0", str(ag2.current_version()))
    finally:
        shutil.rmtree(root, ignore_errors=True)


def t10_power_loss_switched_healthy():
    print("\n[10] 断电恢复：已切换且健康 → 补全完成")
    root = fresh_env("t10")
    try:
        ag = UpgradeAgent(root)
        ag.upgrade(make_package(root / "a.tgz", "1.0.0"))
        newdir = root / "releases" / "2.0.0"
        newdir.mkdir(parents=True, exist_ok=True)
        (newdir / "app.py").write_text("# v2")
        ag._write_state(stage="upgrading", from_version="1.0.0", to_version="2.0.0")
        ag._switch_to(newdir)

        ag2 = UpgradeAgent(root, health_check=lambda p: True)
        r = ag2.recover()
        check("补全完成", r.ok and not r.rolled_back, r.message)
        check("current = 2.0.0", ag2.current_version() == "2.0.0", str(ag2.current_version()))
    finally:
        shutil.rmtree(root, ignore_errors=True)


def t11_missing_package():
    print("\n[11] 包不存在")
    root = fresh_env("t11")
    try:
        ag = UpgradeAgent(root)
        r = ag.upgrade(root / "nope.tgz")
        check("报错不崩溃", not r.ok, r.message[:40])
    finally:
        shutil.rmtree(root, ignore_errors=True)


def t12_atomicity():
    print("\n[12] 原子性：切换瞬间 current 不能缺失")
    root = fresh_env("t12")
    try:
        ag = UpgradeAgent(root)
        ag.upgrade(make_package(root / "a.tgz", "1.0.0"))
        ag.upgrade(make_package(root / "b.tgz", "1.1.0"))
        # current 必须是软链，且指向存在的目录
        link = root / "current"
        check("current 是软链", link.is_symlink())
        check("目标存在", link.resolve().exists())
        check("无残留临时软链", len(list(root.glob(".current.tmp.*"))) == 0,
              str(list(root.glob(".current.tmp.*"))))
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main():
    print("=" * 56)
    print("升级代理测试")
    print("=" * 56)
    for fn in (t01_fresh_install, t02_second_upgrade, t03_rollback, t04_bad_platform,
               t05_corrupt_payload, t06_same_version_rejected, t07_health_fail_auto_rollback,
               t08_power_loss_not_switched, t09_power_loss_switched_unhealthy,
               t10_power_loss_switched_healthy, t11_missing_package, t12_atomicity):
        fn()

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
