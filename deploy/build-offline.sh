#!/usr/bin/env bash
# codeqc 离线包生成（L4 全内网私有化部署用）
#
# ═══════════════════════════════════════════════════════
# 什么时候用
#
# 客户内网禁外网，现场不能 docker pull、不能 pip install。
# 这个脚本在**能联网的机器**上跑，产出一个 tar.gz，
# 拷到 U 盘带去现场，用它安装。
#
# ═══════════════════════════════════════════════════════
# 产物结构
#
#   codeqc-offline-<版本>-<日期>/
#     ├── install.sh          现场一键安装
#     ├── images/             docker save 出来的镜像
#     ├── wheels/             pip 依赖（纯 Python 部分）
#     ├── source/             源码（pip install -e 用）
#     ├── mysql-init/         数据库初始化
#     ├── deploy/             compose / env 模板
#     ├── SHA256SUMS          全文件校验
#     └── README.txt          现场照着念的说明
#
# ═══════════════════════════════════════════════════════
# ★ 三个必须做对的点
#
# 1. **校验和必须覆盖所有文件**
#    离线包经常靠 U 盘、光盘、企业网盘转手，损坏是常事。
#    现场装到一半报错，人已经在那里了，非常难处理。
#    有 SHA256SUMS 就能在装之前先验一遍。
#
# 2. **镜像要带 tag，不要用 latest**
#    离线包放半年后现场再装，latest 早就不是同一个东西了。
#    用内容摘要或版本号，装出来的东西才可复现。
#
# 3. **OCR 分两包**
#    paddlepaddle + paddleocr 加起来 2GB+。
#    只用条码的客户不该被迫拷 2GB 的 U 盘。
#    默认不含 OCR，需要时加 --with-ocr。
# ═══════════════════════════════════════════════════════

set -euo pipefail

WITH_OCR=0
OUT_DIR="."
VERSION=""

usage() {
  cat <<'EOF'
用法: build-offline.sh [选项]

  --with-ocr        包含 OCR 依赖（paddlepaddle + paddleocr，+2GB）
                    不用 OCR 的客户可以不加，包小很多
  --out DIR         产物输出目录（默认当前目录）
  --version VER     版本号（默认从 pyproject.toml 读）
  -h, --help        看这个

示例：
  ./deploy/build-offline.sh                    # 精简包（无 OCR）
  ./deploy/build-offline.sh --with-ocr         # 含 OCR
  ./deploy/build-offline.sh --out /mnt/usb     # 直接打到 U 盘
EOF
  exit 0
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --with-ocr) WITH_OCR=1; shift ;;
    --out) OUT_DIR="$2"; shift 2 ;;
    --version) VERSION="$2"; shift 2 ;;
    -h|--help) usage ;;
    *) echo "未知参数：$1"; usage ;;
  esac
done

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

# ── 版本号 ────────────────────────────────────────────────
if [[ -z "$VERSION" ]]; then
  VERSION="$(grep -m1 '^version' pyproject.toml | sed 's/.*"\(.*\)".*/\1/')"
fi
DATE="$(date +%Y%m%d)"
NAME="codeqc-offline-${VERSION}-${DATE}"
STAGE="${OUT_DIR%/}/$NAME"

echo "════════════════════════════════════════════════════════"
echo "  codeqc 离线包生成"
echo "  版本：$VERSION   日期：$DATE"
echo "  OCR ：$( [[ $WITH_OCR -eq 1 ]] && echo '包含（+2GB）' || echo '不包含（精简）' )"
echo "  输出：$STAGE"
echo "════════════════════════════════════════════════════════"
echo

rm -rf "$STAGE"
mkdir -p "$STAGE"/{images,wheels,source,mysql-init,deploy}

# ── 1. Docker 镜像 ────────────────────────────────────────
# ★ 用带版本的 tag，不用 latest。
#   理由：离线包可能放半年才用，latest 早已不是同一个东西。
echo "[1/6] 导出 Docker 镜像…"
IMG_TAG="codeqc:${VERSION}"
if docker image inspect "$IMG_TAG" >/dev/null 2>&1; then
  docker save "$IMG_TAG" | gzip > "$STAGE/images/codeqc-${VERSION}.tar.gz"
  echo "      codeqc → $(du -h "$STAGE/images/codeqc-${VERSION}.tar.gz" | cut -f1)"
else
  echo "      [跳过] 本地没有 $IMG_TAG"
  echo "             先 build：docker build -t $IMG_TAG ."
fi

# MySQL / Redis 也要带上 —— 客户的机器上不可能已经有
for img in mysql:8.0 redis:7-alpine; do
  safe="$(echo "$img" | tr ':/' '__')"
  if docker image inspect "$img" >/dev/null 2>&1; then
    docker save "$img" | gzip > "$STAGE/images/${safe}.tar.gz"
    echo "      $img → $(du -h "$STAGE/images/${safe}.tar.gz" | cut -f1)"
  else
    echo "      [跳过] 本地没有 $img（先 docker pull $img）"
  fi
done

# ── 2. Python 依赖 ────────────────────────────────────────
# ★ 只装"运行必需"，不装开发依赖。
#   现场没有编译器，所以必须用 --only-binary=:all:
#   （有 C 扩展的包如果只有源码包，现场根本编译不了）
echo "[2/6] 下载 Python 依赖…"

# ★ 必须在 Linux/macOS 上打包。
#   在 Windows 上打出来的 wheel 是 win_amd64，
#   装到 Linux 客户机会报 "not a supported wheel on this platform"，
#   而那时候人已经在现场了。
if [[ "$(uname -s)" == MINGW* || "$(uname -s)" == MSYS* || "$(uname -s)" == CYGWIN* ]]; then
  echo "      ✗ 不能在 Windows(Git Bash) 上打包"
  echo "        打出来的 wheel 是 win_amd64，Linux 客户机装不上。"
  echo "        请在 Linux 机器（或 WSL2 / Docker 容器）里运行本脚本。"
  echo ""
  echo "        最省事的做法："
  echo "          docker run --rm -v \"\$PWD\":/w -w /w python:3.11 \\"
  echo "            bash deploy/build-offline.sh"
  exit 1
fi

PIP_ARGS=(
  download
  --dest "$STAGE/wheels"
  --only-binary=:all:
  --python-version 311
  --platform manylinux2014_x86_64
  --implementation cp
  --abi cp311
)
if [[ $WITH_OCR -eq 1 ]]; then
  if pip "${PIP_ARGS[@]}" -e ".[full]" 2>/dev/null; then
    echo "      [full] 下载完成"
  else
    echo "      [WARN] [full] 全量下载失败，退回到逐个装"
    pip download --dest "$STAGE/wheels" --only-binary=:all: \
      paddlepaddle==2.6.2 "paddleocr>=2.7,<3" pyzbar || true
  fi
else
  pip download --dest "$STAGE/wheels" --only-binary=:all: \
    --python-version 311 --platform manylinux2014_x86_64 \
    --implementation cp --abi cp311 \
    -e "." 2>/dev/null \
    || pip download --dest "$STAGE/wheels" --only-binary=:all: \
         numpy opencv-python-headless pyyaml pymysql redis || true
fi
echo "      wheels → $(du -sh "$STAGE/wheels" | cut -f1)  $(ls "$STAGE/wheels" 2>/dev/null | wc -l) 个包"

# ── 3. 源码 ───────────────────────────────────────────────
echo "[3/6] 打包源码…"
tar czf "$STAGE/source/src.tar.gz" \
  --exclude='__pycache__' --exclude='*.pyc' --exclude='.venv*' \
  --exclude='data' --exclude='logs' --exclude='.git' \
  src web pipelines tools examples pyproject.toml README.md LICENSE 2>/dev/null \
  || tar czf "$STAGE/source/src.tar.gz" \
       --exclude='__pycache__' --exclude='*.pyc' --exclude='.venv*' \
       src pyproject.toml README.md

# ── 4. 数据库与部署配置 ───────────────────────────────────
echo "[4/6] 复制部署配置…"
cp -r deploy/mysql-init/* "$STAGE/mysql-init/" 2>/dev/null || true
cp docker-compose.yml "$STAGE/deploy/" 2>/dev/null || true
cp Dockerfile "$STAGE/deploy/" 2>/dev/null || true
cp .env.example "$STAGE/deploy/" 2>/dev/null || true
cp deploy/README.md "$STAGE/deploy/部署说明.md" 2>/dev/null || true

# ── 5. 安装脚本 ───────────────────────────────────────────
echo "[5/6] 生成安装脚本…"
cat > "$STAGE/install.sh" <<'INSTALL_EOF'
#!/usr/bin/env bash
# codeqc 离线安装（现场跑这个）
#
# 前提：这台机器已经装了 Docker 与 Docker Compose V2。
# 本脚本不装 Docker —— 客户内网装 Docker 的路径千差万别，
# 由客户的 IT 按他们的规范装好，我们只管装 codeqc 自己。

set -euo pipefail
cd "$(dirname "$0")"

echo "════════════════════════════════════════════════════════"
echo "  codeqc 离线安装"
echo "════════════════════════════════════════════════════════"
echo

# ── 0. 先验校验和 ─────────────────────────────────────────
# ★ 离线包常靠 U 盘/光盘/网盘转手，损坏是常事。
#   先验一遍，比装到一半报错好得多 —— 那时候人已经在现场了。
if [[ -f SHA256SUMS ]]; then
  echo "[0/5] 校验文件完整性…"
  if command -v sha256sum >/dev/null 2>&1; then
    if sha256sum -c --quiet SHA256SUMS; then
      echo "      全部文件校验通过"
    else
      echo "      ✗ 校验失败！离线包可能已损坏，请重新拷贝"
      exit 1
    fi
  else
    echo "      [WARN] 没有 sha256sum，跳过校验"
  fi
else
  echo "[0/5] [WARN] 没有 SHA256SUMS，无法校验"
fi

# ── 1. 检查 Docker ────────────────────────────────────────
echo "[1/5] 检查 Docker…"
if ! docker info >/dev/null 2>&1; then
  echo "      ✗ Docker 不可用。请先让 IT 装好 Docker 并启动。"
  echo "        （codeqc 不负责装 Docker，避免和客户既有规范冲突）"
  exit 1
fi
if ! docker compose version >/dev/null 2>&1; then
  echo "      ✗ 缺少 Docker Compose V2（docker compose 命令）"
  exit 1
fi
echo "      Docker $(docker version --format '{{.Server.Version}}')"

# ── 2. 导入镜像 ───────────────────────────────────────────
echo "[2/5] 导入镜像（较慢，请耐心）…"
for f in images/*.tar.gz; do
  [[ -e "$f" ]] || continue
  echo "      $(basename "$f") …"
  gunzip -c "$f" | docker load
done

# ── 3. 装 Python 依赖（可选，用于 L0 模式或诊断脚本）──────
echo "[3/5] 安装 Python 依赖…"
# ★ 这一步失败不终止安装：Docker 模式下容器里已有依赖，
#   宿主机不装 Python 包也能跑。只有想在宿主机直接跑才需要。
if command -v pip3 >/dev/null 2>&1 && ls wheels/*.whl >/dev/null 2>&1; then
  pip3 install --no-index --find-links wheels --no-build-isolation \
      -e . 2>/dev/null \
    || pip3 install --no-index --find-links wheels \
         numpy opencv-python-headless pyyaml pymysql redis \
    || echo "      [WARN] 宿主机依赖装不上（不影响 Docker 模式）"
else
  echo "      [跳过] 没 pip3 或没 wheels（Docker 模式不需要）"
fi

# ── 4. 准备目录与配置 ─────────────────────────────────────
echo "[4/5] 准备目录与配置…"
mkdir -p data/{mysql,redis,logs,images,baseline,pipelines}
if [[ ! -f .env ]]; then
  if [[ -f deploy/.env.example ]]; then
    cp deploy/.env.example .env
    echo "      已生成 .env —— **必须改里面的两个密码再启动**"
  fi
fi
# 容器以 uid 1000 运行，目录权限要对上
chown -R 1000:1000 data/logs data/images data/baseline 2>/dev/null \
  || echo "      [WARN] chown 失败，请手动执行：sudo chown -R 1000:1000 data/*"

# ── 5. 提示下一步 ────────────────────────────────────────
echo "[5/5] 安装完成"
echo
echo "════════════════════════════════════════════════════════"
echo "  接下来（两步）"
echo "════════════════════════════════════════════════════════"
echo
echo "  ① 改密码"
echo "       vi .env        # 改 MYSQL_ROOT_PASSWORD / MYSQL_PASSWORD"
echo
echo "  ② 启动"
echo "       docker compose up -d"
echo "       docker compose ps        # 等 mysql 变成 healthy（首次约 60 秒）"
echo
echo "  验证："
echo "       curl localhost:8080/healthz"
echo "       curl localhost:8080/api/readiness"
echo
echo "  ★ 装完请做一次断电测试：直接拔电，插回来看能否自动恢复。"
echo "    这一条只有实测能验证。"
echo
INSTALL_EOF
chmod +x "$STAGE/install.sh"

# ── 6. 校验和与说明 ───────────────────────────────────────
echo "[6/6] 生成校验和…"
cat > "$STAGE/README.txt" <<READEOF
codeqc 离线安装包
版本：${VERSION}    打包日期：${DATE}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
这是什么
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

给**内网禁外网**的环境用。所有依赖都打在包里，现场不需要联网。

包含：
  images/       Docker 镜像（codeqc / mysql / redis）
  wheels/       Python 依赖
  source/       源码
  mysql-init/   数据库初始化脚本
  deploy/       部署配置模板

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
怎么装（三条命令）
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

  tar xzf $(basename "$STAGE").tar.gz
  cd $(basename "$STAGE")
  sudo ./install.sh

然后按屏幕提示：改 .env 里的密码 → docker compose up -d

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
前提条件
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

这台机器必须已经装好：
  · Docker（任意近期版本）
  · Docker Compose V2（docker compose 命令，不是 docker-compose）

本包**不装 Docker** —— 客户内网装 Docker 的方式千差万别，
我们只管装 codeqc 自己，不碰客户的系统规范。

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
出错怎么办
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

1. "校验失败" → 包在传输中损坏，重新拷一份
2. "Docker 不可用" → 让 IT 装 Docker 并确认 docker info 能跑
3. "缺少 Compose V2" → 装 docker-compose-plugin（不是旧的 docker-compose）
4. 容器起不来 → docker compose logs <服务名>

保真度检查（装之前就该做）：
  sha256sum -c SHA256SUMS

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
★ 装完必须做一次断电测试
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

不是停服务，是**直接拔电**。插回去后检查：
  □ 容器自动起来（不需要人工干预）
  □ 数据库没坏（能查出来）
  □ 最后的数据还在
  □ 图片文件能正常打开

这一条只有实测能验证。restart 策略 + healthcheck 在纸上都对，
但真实断电时序（先掉网、再掉电、恢复顺序不同）只有拔一次才知道。

READEOF

# SHA256SUMS 放最后：它要覆盖前面所有文件（包括 install.sh）
#
# ★ 不用 `find | xargs sha256sum`：
#   Git Bash / MSYS 上环境变量一大就报 "environment is too large for exec"，
#   而离线包经常有几千个文件。改成 shell 循环，逐个算，稳且可移植。
(
  cd "$STAGE"
  : > SHA256SUMS
  find . -type f ! -name SHA256SUMS | sort | while IFS= read -r f; do
    sha256sum "$f" >> SHA256SUMS
  done
)

echo
echo "════════════════════════════════════════════════════════"
echo "  完成"
echo "════════════════════════════════════════════════════════"
echo "  目录：$STAGE"
echo "  大小：$(du -sh "$STAGE" | cut -f1)"
echo "  文件：$(find "$STAGE" -type f | wc -l) 个（含校验和）"
echo
echo "  打成单个文件（方便拷 U 盘）："
echo "    tar czf $(basename "$STAGE").tar.gz -C \"$(dirname "$STAGE")\" \"$(basename "$STAGE")\""
echo
