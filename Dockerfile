# OA-Flask 容器化部署（单机内网微服务，泛微 OA 协同接口）
# 构建: docker build -t oa-flask:1.0.0 .
# 运行: docker run -d --name oa-flask --env-file .env -v oa-data:/app/data -v oa-logs:/app/logs -p 5000:5000 oa-flask:1.0.0
# 说明: .env 不进镜像（靠 --env-file 注入）；data/ 和 logs/ 用命名卷持久化。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    APP_TZ=Asia/Shanghai

WORKDIR /app

# 先装依赖（利用层缓存：requirements 不变时不重装）
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 代码入镜像（.dockerignore 排除 .env / logs / data / 缓存，保证镜像干净可复现）
COPY . .

# 非 root 运行：syslog/页面目录先建好并授权，避免首次启动因权限崩
RUN useradd -m -u 10001 appuser \
    && mkdir -p /app/data/www/spa /app/logs \
    && chown -R appuser:appuser /app
USER appuser

# 就绪探针：只读探针缓存判定（无新鲜探针时返回 503，属预期，部署侧挂 cron 跑 probe.py 后转绿）
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:5000/healthz', timeout=4).status==200 else 1)"

EXPOSE 5000

# gunicorn 多 worker（与 gunicorn_conf.py 同参：4 workers / 2 threads 量级，内网单机够用）
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "4", "--threads", "2", \
     "--timeout", "120", "--access-logfile", "-", "--error-logfile", "-", "app:app"]
