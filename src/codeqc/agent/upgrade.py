"""升级代理：分块传输、校验、原子切换、回滚。

设计约束（来自 docs/REMOTE-OPS.md §4）：
1. 原子切换 —— 用软链 + rename 实现，绝不能出现"半新半旧"
2. 保留上一版 —— 升级失败必须能一键回去
3. 健康检查 —— 升级"成功"但跑不起来，比升级失败更糟
4. 断电安全 —— 现场断电是常态，任何阶段断电都不能把设备变砖
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

# ── 目录布局 ──────────────────────────────────────────────
#  <root>/
#    releases/1.0.0/        各版本完整内容
#    releases/1.1.0/
#    current  -> releases/1.1.0     （软链，原子切换点）
#    previous -> releases/1.0.0     （软链，回滚用）
#    staging/                       （上传/解压临时区）
#    state.json                     （升级状态，断电恢复用）


@dataclass
class UpgradeResult:
    ok: bool
    message: str
    from_version: str = ""
    to_version: str = ""
    rolled_back: bool = False
    elapsed_ms: int = 0
    steps: list[str] = field(default_factory=list)


class UpgradeError(Exception):
    pass


class UpgradeAgent:
    """升级代理。所有路径操作都相对 root，便于测试。"""

    def __init__(self, root: str | Path, health_check: Optional[Callable[[Path], bool]] = None):
        self.root = Path(root)
        self.releases = self.root / "releases"
        self.staging = self.root / "staging"
        self.current_link = self.root / "current"
        self.previous_link = self.root / "previous"
        self.state_file = self.root / "state.json"
        self.health_check = health_check
        self._ensure_layout()

    # ── 基础设施 ──────────────────────────────────────────
    def _ensure_layout(self) -> None:
        for d in (self.releases, self.staging):
            d.mkdir(parents=True, exist_ok=True)

    def _log(self, steps: list[str], msg: str) -> None:
        steps.append(f"[{time.strftime('%H:%M:%S')}] {msg}")

    def _read_state(self) -> dict:
        if self.state_file.exists():
            try:
                return json.loads(self.state_file.read_text())
            except Exception:
                return {}
        return {}

    def _write_state(self, **kw) -> None:
        st = self._read_state()
        st.update(kw)
        # 原子写：先写临时文件再 rename
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1))
        tmp.replace(self.state_file)

    def current_version(self) -> Optional[str]:
        """当前生效版本（读软链指向的目录名）"""
        if not self.current_link.is_symlink():
            return None
        return self.current_link.resolve().name

    def previous_version(self) -> Optional[str]:
        if not self.previous_link.is_symlink():
            return None
        return self.previous_link.resolve().name

    # ── 包校验 ────────────────────────────────────────────
    @staticmethod
    def file_sha256(path: str | Path, chunk: int = 1 << 20) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while True:
                b = f.read(chunk)
                if not b:
                    break
                h.update(b)
        return h.hexdigest()

    def _verify_package(self, pkg: str | Path, steps: list[str]) -> dict:
        """校验包：sha256 + manifest 必填项 + 平台匹配"""
        pkg = Path(pkg)
        if not pkg.exists():
            raise UpgradeError(f"包不存在: {pkg}")

        # 解压 manifest 检查（假设是 tar.gz，含 manifest.json）
        try:
            with tarfile.open(pkg, "r:*") as tf:
                names = tf.getnames()
                if "manifest.json" not in names:
                    raise UpgradeError("包内缺 manifest.json")
                f = tf.extractfile("manifest.json")
                manifest = json.loads(f.read().decode("utf-8"))
        except tarfile.TarError as e:
            raise UpgradeError(f"包格式错误: {e}")

        for key in ("product", "version", "platform"):
            if key not in manifest:
                raise UpgradeError(f"manifest 缺字段: {key}")

        # 平台检查
        import platform as pl
        want = manifest["platform"]      # 如 linux-x86_64
        have = f"{pl.system().lower()}-{pl.machine()}"
        if want != have:
            raise UpgradeError(f"平台不匹配：包={want} 本机={have}")

        # 版本约束
        cur = self.current_version()
        minf = manifest.get("min_from_version")
        if cur and minf and self._ver_tuple(cur) < self._ver_tuple(minf):
            raise UpgradeError(f"版本过老不能直接升级：当前 {cur} < 最低 {minf}")

        # 已同版本
        if cur == manifest["version"]:
            raise UpgradeError(f"已是该版本: {cur}")

        # payload 校验
        if "payload_sha256" in manifest:
            steps.append("校验 payload_sha256 ...")
            with tempfile.TemporaryDirectory() as td:
                with tarfile.open(pkg, "r:*") as tf:
                    members = [m for m in tf.getmembers() if m.name.startswith("payload/")]
                    tf.extractall(td, members=members)
                h = hashlib.sha256()
                base = Path(td) / "payload"
                for p in sorted(base.rglob("*")):
                    if p.is_file():
                        h.update(p.read_bytes())
                if h.hexdigest() != manifest["payload_sha256"]:
                    raise UpgradeError("payload 校验失败，包可能损坏")

        steps.append(f"包校验通过: {manifest['product']} {manifest['version']}")
        return manifest

    @staticmethod
    def _ver_tuple(v: str) -> tuple:
        parts = []
        for x in v.split("."):
            try:
                parts.append(int(x))
            except ValueError:
                parts.append(0)
        return tuple(parts)

    # ── 主流程 ────────────────────────────────────────────
    def upgrade(self, pkg: str | Path, on_progress: Optional[Callable[[int, str], None]] = None) -> UpgradeResult:
        t0 = time.time()
        steps: list[str] = []
        old_ver = self.current_version() or ""

        def prog(pct: int, msg: str) -> None:
            self._log(steps, f"{pct}% {msg}")
            if on_progress:
                on_progress(pct, msg)

        try:
            # 1. 校验
            prog(5, "校验升级包")
            manifest = self._verify_package(pkg, steps)
            new_ver = manifest["version"]

            # 2. 断电恢复标记：进入 upgrading 状态
            self._write_state(stage="upgrading", from_version=old_ver,
                              to_version=new_ver, started_at=time.time())

            # 3. 解压到 staging（不碰运行目录）
            prog(25, "解压到 staging")
            stage_dir = self.staging / f"{new_ver}.{int(time.time())}"
            if stage_dir.exists():
                shutil.rmtree(stage_dir)
            stage_dir.mkdir(parents=True)
            with tarfile.open(pkg, "r:*") as tf:
                members = [m for m in tf.getmembers() if m.name.startswith("payload/")]
                tf.extractall(stage_dir, members=members)

            # 4. 就位到 releases/<version>
            prog(50, f"安装到 releases/{new_ver}")
            target = self.releases / new_ver
            if target.exists():
                shutil.rmtree(target)
            (stage_dir / "payload").rename(target)
            shutil.rmtree(stage_dir, ignore_errors=True)

            # 5. 原子切换（关键！）
            prog(70, "原子切换软链")
            self._atomic_switch(target)

            # 6. 健康检查
            prog(85, "健康检查")
            ok = False
            # 给程序 30 秒起来
            for _ in range(30):
                if self._check(self.current_link):
                    ok = True
                    break
                time.sleep(1)
            if not ok:
                raise UpgradeError("健康检查失败（30 秒内未通过）")

            self._write_state(stage="done", from_version=old_ver,
                              to_version=new_ver, finished_at=time.time())
            prog(100, "升级完成")
            return UpgradeResult(True, "升级成功", old_ver, new_ver, False,
                                 int((time.time() - t0) * 1000), steps)

        except Exception as e:
            self._log(steps, f"失败: {e}")
            # 回滚
            rb = False
            if old_ver and self.previous_version():
                self._log(steps, f"回滚到 {old_ver}")
                try:
                    self._switch_to(self.previous_link.resolve())
                    rb = True
                except Exception as e2:
                    self._log(steps, f"回滚失败: {e2}")
            self._write_state(stage="failed", error=str(e), rolled_back=rb,
                              finished_at=time.time())
            return UpgradeResult(False, f"升级失败: {e}", old_ver,
                                 self._read_state().get("to_version", ""), rb,
                                 int((time.time() - t0) * 1000), steps)

    # ── 原子操作 ──────────────────────────────────────────
    def _atomic_switch(self, new_target: Path) -> None:
        """原子切换 current -> new_target，并把旧的 current 记为 previous。

        关键：用 os.symlink 到临时名 + os.replace 保证原子性。
        os.replace 在同一文件系统内是原子的，断电不会出现半新半旧。
        """
        old_target = None
        if self.current_link.is_symlink():
            old_target = self.current_link.resolve()

        tmp_link = self.root / f".current.tmp.{os.getpid()}"
        if tmp_link.exists() or tmp_link.is_symlink():
            tmp_link.unlink()
        os.symlink(new_target, tmp_link, target_is_directory=True)
        os.replace(tmp_link, self.current_link)      # ← 原子

        if old_target is not None and old_target.exists():
            tmp_prev = self.root / f".previous.tmp.{os.getpid()}"
            if tmp_prev.exists() or tmp_prev.is_symlink():
                tmp_prev.unlink()
            os.symlink(old_target, tmp_prev, target_is_directory=True)
            os.replace(tmp_prev, self.previous_link)

    def _switch_to(self, target: Path) -> None:
        tmp_link = self.root / f".current.tmp.{os.getpid()}"
        if tmp_link.exists() or tmp_link.is_symlink():
            tmp_link.unlink()
        os.symlink(target, tmp_link, target_is_directory=True)
        os.replace(tmp_link, self.current_link)

    # ── 手动回滚 ──────────────────────────────────────────
    def rollback(self) -> UpgradeResult:
        """手动回滚到上一版"""
        t0 = time.time()
        steps: list[str] = []
        cur = self.current_version()
        prev = self.previous_version()
        if not prev:
            return UpgradeResult(False, "没有可回滚的版本", cur or "", "", False, 0, steps)
        prev_path = self.previous_link.resolve()
        if not prev_path.exists():
            return UpgradeResult(False, f"上一版目录不存在: {prev_path}", cur or "", prev,
                                 False, 0, steps)
        self._log(steps, f"从 {cur} 回滚到 {prev}")
        # 交换 current 和 previous
        cur_path = self.current_link.resolve()
        self._switch_to(prev_path)
        tmp = self.root / f".previous.tmp.{os.getpid()}"
        if tmp.exists() or tmp.is_symlink():
            tmp.unlink()
        os.symlink(cur_path, tmp, target_is_directory=True)
        os.replace(tmp, self.previous_link)
        self._write_state(stage="rolled_back", to_version=prev, finished_at=time.time())
        return UpgradeResult(True, f"已回滚到 {prev}", cur or "", prev, True,
                             int((time.time() - t0) * 1000), steps)

    def _basic_health(self, link: Path) -> bool:
        """默认健康检查：目标必须真实存在且非空。

        这是一个必须有的底线检查。之前的实现里，health_check 为 None 时
        recover() 会无条件认为"健康"，导致 current 指向不存在的目录也不回滚。
        这是真 bug，由 tests/pl3.sh 场景F 抓到。
        """
        try:
            if not link.exists():
                return False
            # 软链指向的目录里至少要有一个文件
            for p in link.rglob("*"):
                if p.is_file():
                    return True
            return False
        except Exception:
            return False

    def _check(self, link: Path) -> bool:
        """统一健康检查入口：先跑底线检查，再跑调用方提供的检查。"""
        if not self._basic_health(link):
            return False
        if self.health_check is not None:
            try:
                return bool(self.health_check(link))
            except Exception:
                return False
        return True

    # ── 断电恢复 ──────────────────────────────────────────
    def recover(self) -> UpgradeResult:
        """启动时调用：检查上次是否中断在升级中途，需要清理或回滚。"""
        steps: list[str] = []
        st = self._read_state()
        stage = st.get("stage")

        # 清理残留 staging
        cleaned = 0
        for d in self.staging.glob("*"):
            try:
                shutil.rmtree(d)
                cleaned += 1
            except Exception:
                pass
        if cleaned:
            self._log(steps, f"清理 {cleaned} 个残留 staging 目录")

        if stage == "upgrading":
            # 上次升级中途断电。判断当前软链指向哪个版本
            cur = self.current_version()
            to_ver = st.get("to_version")
            from_ver = st.get("from_version")
            self._log(steps, f"检测到中断的升级: {from_ver} -> {to_ver}，当前={cur}")

            if cur == to_ver:
                # 已经切过去了，可能 post-install 没完成
                self._log(steps, "已切到新版本，补做健康检查")
                ok = False
                for _ in range(10):
                    if self._check(self.current_link):
                        ok = True
                        break
                    time.sleep(1)
                if ok:
                    self._write_state(stage="done")
                    return UpgradeResult(True, "补全升级完成", from_ver or "", to_ver or "",
                                         False, 0, steps)
                # 新版本不健康 -> 回滚
                if self.previous_version():
                    self._switch_to(self.previous_link.resolve())
                    self._write_state(stage="rolled_back")
                    return UpgradeResult(True, "新版本不健康，已回滚", from_ver or "",
                                         to_ver or "", True, 0, steps)
                return UpgradeResult(False, "新版本不健康且无上一版可回滚", from_ver or "",
                                     to_ver or "", False, 0, steps)
            else:
                # 还没切过去，安全
                self._log(steps, "尚未切换，无需回滚")
                self._write_state(stage="aborted")
                return UpgradeResult(True, "升级未完成已安全中止", from_ver or "",
                                     to_ver or "", False, 0, steps)

        # 即使没有中断记录，也要检查 current 是否真的可用
        # （防止软链被外部损坏的情况）
        if self.current_link.is_symlink() and not self._basic_health(self.current_link):
            self._log(steps, "current 指向无效目标")
            if self.previous_version():
                prev_ok = self._check(self.previous_link)
                if prev_ok:
                    self._switch_to(self.previous_link.resolve())
                    self._write_state(stage="rolled_back", reason="current_invalid")
                    return UpgradeResult(True, "current 无效，已回滚到上一版",
                                         self.current_version() or "", "", True, 0, steps)
            return UpgradeResult(False, "current 无效且无可用上一版", "", "", False, 0, steps)

        return UpgradeResult(True, "无中断记录", self.current_version() or "", "", False, 0, steps)
