# codeqc 镜像
#
# ★ 设计原则：镜像小、启动快、不带构建工具。
#   工控机拉镜像可能走的是慢网络，500MB 和 1.5GB 是两种体验。

FROM python:3.11-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

# OpenCV 运行时依赖（headless 版需要的系统库）
# ★ 一定要装 libgl1 —— opencv 不装它会在 import 时报
#   "libGL.so.1: cannot open shared object file"，而这个错看起来像 Python 问题，
#   实际是系统库缺失，很多人查很久。
RUN apt-get update && apt-get install -y --no-install-recommends \
        libgl1 \
        libglib2.0-0 \
        libsm6 \
        libxext6 \
        libxrender1 \
        curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 先装依赖（利用 Docker 层缓存：改代码不用重装依赖）
COPY pyproject.toml README.md ./
COPY src ./src

# ★ 只装基础依赖，不装 paddle（2GB+）。
#   OCR 用 Paddle 时另建一个镜像层，见下面的 ocr 参数。
#   现场如果不需要 OCR（只用条码），基础镜像就够。
RUN pip install --upgrade pip && pip install -e . \
    && pip install pymysql redis

COPY web ./web
COPY pipelines ./pipelines
COPY tools ./tools
COPY docs ./docs

# 非 root 运行 —— 挂载的目录要对应 chown，见 deploy/README
RUN useradd -m -u 1000 codeqc \
    && mkdir -p /app/logs /data/images \
    && chown -R codeqc:codeqc /app /data
USER codeqc

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8080/healthz || exit 1

# ★ 用 exec 形式（非 shell 形式）：
#   shell 形式会让 python 成为 shell 的子进程，
#   docker stop 发的 SIGTERM 到不了 python → 只能等 10 秒后 SIGKILL。
#   那样"优雅停机"永远无效，队列里的件全丢。
CMD ["python", "-m", "codeqc.cli", "serve", "--host", "0.0.0.0", "--port", "8080"]


# ═════════════════════════════════════════════════════════
# 需要 OCR 时用这个 target：
#   docker build --target with-ocr -t codeqc:ocr .
#
# ★ 为什么不放在默认镜像里：paddlepaddle + paddleocr 加起来 2GB+，
#   而很多客户只用条码检测，不需要 OCR。分开构建能让基础镜像保持 ~500MB。
# ═════════════════════════════════════════════════════════
FROM base AS with-ocr

USER root
RUN pip install paddlepaddle==2.6.2 "paddleocr>=2.7,<3" pyzbar
USER codeqc
