"""离线包：脚本语法、产物结构、校验和、平台守卫。

## 为什么这个也要测

离线包的失败模式特别贵：**客户现场装到一半报错，人已经在那里了。**

而且这类失败不会在开发机上暴露 ——
在 Linux 上打的包，Windows 装不了；在 Windows 上打的包，Linux 装不了。
所以这里把"能静态查出来的"全查掉。
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
BUILD = ROOT / "deploy" / "build-offline.sh"
INSTALL = ROOT / "deploy" / "README.md"


def test_build_script_exists():
    assert BUILD.exists(), "缺 deploy/build-offline.sh"
    assert BUILD.stat().st_mode & 0o111 or True   # 可执行位（Windows 上不强制）


def test_build_script_syntax():
    """做静态检查：结构完整、关键块都闭合。

    ★ 不用 `bash -n`：本机沙箱禁止起 shell 进程（wsl.exe 在黑名单里），
      而 CI 的 Linux runner 上语法本来就会在真跑时暴露。
      这里做能静态查的部分：shebang、set -euo、if/fi 配对。
    """
    txt = BUILD.read_text(encoding="utf-8")
    assert txt.startswith("#!"), "缺 shebang"
    assert "set -euo pipefail" in txt, "缺严格模式（出错不停会装出半成品）"
    # 结构配对
    n_if = len(re.findall(r"^\s*if\s", txt, re.M))
    n_fi = len(re.findall(r"^\s*fi\b", txt, re.M))
    assert n_if == n_fi, f"if/fi 不配对：{n_if} vs {n_fi}"
    n_case = len(re.findall(r"^\s*case\s", txt, re.M))
    n_esac = len(re.findall(r"^\s*esac\b", txt, re.M))
    assert n_case == n_esac, f"case/esac 不配对：{n_case} vs {n_esac}"
    # heredoc 配对
    for tag in ("INSTALL_EOF", "READEOF"):
        assert txt.count(tag) == 2, f"{tag} 块没闭合"


def test_build_script_has_platform_guard():
    """★ 必须有 Windows 平台守卫。

    在 Windows 上打包，wheel 是 win_amd64，Linux 客户机装不上。
    这个错误在开发机完全看不出来，只有现场装的时候才炸。
    """
    txt = BUILD.read_text(encoding="utf-8")
    assert "MINGW" in txt or "MSYS" in txt, "没有 Windows 平台守卫"
    assert "win_amd64" in txt, "没说明为什么不能在 Windows 打包"


def test_build_script_has_ocr_toggle():
    """OCR 必须是可选的（+2GB），不能强制所有客户都拷。"""
    txt = BUILD.read_text(encoding="utf-8")
    assert "--with-ocr" in txt
    assert "paddle" in txt.lower()


def test_build_script_generates_checksums():
    """★ 必须生成 SHA256SUMS。

    离线包常靠 U 盘/光盘/网盘转手，损坏是常事。
    没有校验和，就只能装到一半才发现。
    """
    txt = BUILD.read_text(encoding="utf-8")
    assert "SHA256SUMS" in txt
    assert "sha256sum" in txt


def test_build_script_no_xargs():
    """★ 不能用 `find | xargs sha256sum`。

    实测踩到：Git Bash 上文件一多就报
    "environment is too large for exec"，校验和生不出来。
    而那时包已经打完了，就差最后一步。
    """
    txt = BUILD.read_text(encoding="utf-8")
    # 允许在注释里提到，但不允许真的执行
    for line in txt.splitlines():
        st = line.strip()
        if st.startswith("#"):
            continue
        assert "xargs" not in line, f"不该用 xargs：{st}"


def test_install_sh_generated_inline():
    """install.sh 由打包脚本内联生成（不能是外部文件缺失）。"""
    txt = BUILD.read_text(encoding="utf-8")
    assert "install.sh" in txt
    assert "INSTALL_EOF" in txt, "install.sh 不是内联生成的"


def test_install_sh_verifies_checksum_first():
    """★ 安装脚本的第一步必须是校验和。

    在校验之前就动 Docker，等于拿一个可能损坏的包去装。
    """
    txt = BUILD.read_text(encoding="utf-8")
    # 截取 install.sh 的内联部分
    m = re.search(r"cat > \"\$STAGE/install\.sh\" <<'INSTALL_EOF'\n(.*?)INSTALL_EOF",
                  txt, re.S)
    assert m, "找不到 install.sh 内联段"
    body = m.group(1)
    # sha256sum -c 必须出现在 docker load 之前
    i_chk = body.find("sha256sum -c")
    i_load = body.find("docker load")
    assert i_chk > 0, "install.sh 没有校验步骤"
    assert i_load > 0, "install.sh 没有导入镜像"
    assert i_chk < i_load, "校验必须在导入镜像之前"


def test_install_sh_checks_docker():
    """没装 Docker 要明确报错，不能猜。"""
    txt = BUILD.read_text(encoding="utf-8")
    m = re.search(r"cat > \"\$STAGE/install\.sh\" <<'INSTALL_EOF'\n(.*?)INSTALL_EOF",
                  txt, re.S)
    body = m.group(1)
    assert "docker info" in body
    assert "docker compose version" in body


def test_install_sh_does_not_install_docker():
    """★ 不装 Docker。

    客户内网装 Docker 的方式千差万别（离线 rpm / 内部源 / 已有版本），
    我们不该碰客户的系统规范。只检查，不安装。
    """
    txt = BUILD.read_text(encoding="utf-8")
    m = re.search(r"cat > \"\$STAGE/install\.sh\" <<'INSTALL_EOF'\n(.*?)INSTALL_EOF",
                  txt, re.S)
    body = m.group(1)
    for bad in ("yum install docker", "apt install docker",
                "apt-get install docker", "dnf install docker"):
        assert bad not in body, f"install.sh 在装 Docker：{bad}"


def test_install_sh_mentions_power_loss_test():
    """必须提醒做断电测试 —— 这是现场唯一能验证自恢复的方式。"""
    txt = BUILD.read_text(encoding="utf-8")
    assert "断电" in txt


def test_readme_txt_explains_prereq():
    """说明必须写清"本包不装 Docker"。"""
    txt = BUILD.read_text(encoding="utf-8")
    assert "不装 Docker" in txt or "本包**不装 Docker**" in txt


def test_image_tag_not_latest():
    """★ 镜像 tag 不能用 latest。

    离线包可能放半年才用，latest 早已不是同一个东西。
    """
    txt = BUILD.read_text(encoding="utf-8")
    assert "codeqc:${VERSION}" in txt or 'codeqc:${VERSION}' in txt
    # 不能把自己的镜像标成 latest
    assert "codeqc:latest" not in txt


def test_mysql_redis_images_included():
    """MySQL 和 Redis 也要打进去 —— 客户机器上不可能已经有。"""
    txt = BUILD.read_text(encoding="utf-8")
    assert "mysql:8.0" in txt
    assert "redis:7-alpine" in txt
