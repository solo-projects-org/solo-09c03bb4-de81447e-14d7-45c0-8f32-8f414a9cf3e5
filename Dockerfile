# 对开旧报页缝登记与 OCR 归页服务
# 与本地自测使用同一 Python 小版本（3.11）。
FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DB_PATH=/data/newspaper.db \
    OCR_BOX_CACHE_MAX_BOXES=50000

WORKDIR /app

# 先装依赖（利用层缓存）
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝应用与演示脚本（demo 服务复用本镜像）
COPY app ./app
COPY scripts ./scripts

RUN mkdir -p /data

# SQLite 数据卷：页缝登记、改缝记录、裁版与 OCR/框全部落盘于此
VOLUME ["/data"]

EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=3s --start-period=5s --retries=12 \
    CMD python -c "import urllib.request; r=urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2); raise SystemExit(0 if r.status == 200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
