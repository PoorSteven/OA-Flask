#!/usr/bin/env bash
# 生产启动脚本（Ubuntu + gunicorn）
# 用法：chmod +x start.sh && ./start.sh
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
VENV="$APP_DIR/venv"
cd "$APP_DIR"

# 进程数/线程数/超时/端口默认值统一从 deploy_common.py 取（与 gunicorn_conf.py、
# Dockerfile 同一份口径），环境变量仍可覆盖。python 还没就绪时用兜底值。
_dc() {
    "${1}" -c 'import deploy_common as d; print(d.'"${2}"')' 2>/dev/null || echo "${3}"
}
_PY=""
for _cand in "$VENV/bin/python" python3 python; do
    if [ -x "$_cand" ] || command -v "$_cand" >/dev/null 2>&1; then _PY="$_cand"; break; fi
done
if [ -n "$_PY" ]; then
    PORT_DEF="$(_dc "$_PY" PORT 5000)"
    WORKERS_DEF="$(_dc "$_PY" WORKERS 4)"
    THREADS_DEF="$(_dc "$_PY" THREADS 2)"
    TIMEOUT_DEF="$(_dc "$_PY" TIMEOUT 120)"
else
    PORT_DEF=5000; WORKERS_DEF=4; THREADS_DEF=2; TIMEOUT_DEF=120
fi

PORT="${PORT:-$PORT_DEF}"
WORKERS="${WORKERS:-$WORKERS_DEF}"
THREADS="${THREADS:-$THREADS_DEF}"
TIMEOUT="${TIMEOUT:-$TIMEOUT_DEF}"
# 无 Nginx、由 OA 直连 5000 时必须设 BIND=0.0.0.0
BIND="${BIND:-127.0.0.1}"

if [ ! -x "$VENV/bin/python" ]; then
    echo "[错误] 找不到虚拟环境 $VENV" >&2
    echo "  先执行：python3.11 -m venv venv && venv/bin/pip install -r requirements.txt" >&2
    exit 1
fi

if [ ! -f "$APP_DIR/.env" ]; then
    echo "[错误] 缺少 .env，先 cp .env.example .env 并填 OA_DB_PASSWORD" >&2
    exit 1
fi

# BIND 也可以写在 .env 里（127.0.0.1 = 走 Nginx 反代；0.0.0.0 = OA 直连）
# 注意：`. .env` 那种 source 会在密码含 $ 或空格时炸，这里只取 BIND 一行
_ENV_BIND="$(grep -E '^BIND=' "$APP_DIR/.env" 2>/dev/null | tail -1 | cut -d= -f2 | tr -d ' \r')"
BIND="${_ENV_BIND:-$BIND}"

mkdir -p "$APP_DIR/logs" \
         "$APP_DIR/data/www/spa/H5/exit" \
         "$APP_DIR/data/www/spa/H5/temp-exit" \
         "$APP_DIR/data/www/spa/H5/internal-exit" \
         "$APP_DIR/data/www/spa/H5/test-exit"

# 默认只监听本机，由 Nginx 反代对外；OA 直连则改 .env 的 BIND=0.0.0.0
echo "[启动] $BIND:$PORT  workers=$WORKERS threads=$THREADS timeout=${TIMEOUT}s"
exec "$VENV/bin/gunicorn" \
    --bind "$BIND:$PORT" \
    --workers "$WORKERS" \
    --threads "$THREADS" \
    --timeout "$TIMEOUT" \
    --access-logfile "$APP_DIR/logs/gunicorn_access.log" \
    --error-logfile "$APP_DIR/logs/gunicorn_error.log" \
    --capture-output \
    app:app
