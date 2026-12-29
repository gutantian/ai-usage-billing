# syntax=docker/dockerfile:1
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 版本号由构建方注入（pydantic-settings 自动识别 BILLING_ 前缀 → /healthz 可观测）
ARG APP_VERSION=0.0.0-dev
ENV BILLING_APP_VERSION=${APP_VERSION}

# 依赖单独一层，利用 Docker 缓存
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 应用代码与迁移脚本
COPY alembic.ini ./
COPY alembic ./alembic
COPY app ./app
COPY scripts ./scripts
COPY integrations ./integrations

RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin billing \
    && mkdir -p /app/data \
    && chown -R billing:billing /app
USER billing

EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status == 200 else 1)" || exit 1

# 启动前执行迁移（幂等）；PostgreSQL 场景同样适用
CMD ["sh", "-c", "python -m app.cli init-db && exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers"]
