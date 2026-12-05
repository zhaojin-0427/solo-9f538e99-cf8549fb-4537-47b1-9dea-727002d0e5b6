FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    FIT_DB=/data/fit.db \
    SECRET_KEY=compose-local-secret-change-me

WORKDIR /app

# 先装依赖（利用层缓存）
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝应用代码（含 templates / static）
COPY app ./app

RUN mkdir -p /data

EXPOSE 8000

# 容器内健康检查：直接打 /healthz（slim 镜像不带 curl）
HEALTHCHECK --interval=15s --timeout=5s --start-period=8s --retries=5 \
  CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3); sys.exit(0 if r.status==200 else 1)"

# --preload：应用（含 SQLite 建表与样车播种）在 master 导入一次，
# 再 fork worker，避免多 worker 同时首次播种。
CMD ["gunicorn", "--preload", "--bind", "0.0.0.0:8000", "--workers", "2", "--timeout", "60", "app.main:app"]
