#!/usr/bin/env bash
# 代码已在服务器上，本脚本只负责：重启服务 + 验证 CORS 是否生效
# 用法：在服务器项目目录下执行  bash reload.sh
#      或任意目录          bash /www/wwwroot/OA-Flask/reload.sh
set -uo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$APP_DIR"
echo "== 项目目录: $APP_DIR"

# 1. 找出到底是谁在监听 5000，别盲目 kill
echo "== 当前监听 5000 的进程:"
PID=$(ss -lptn 'sport = :5000' 2>/dev/null | grep -o 'pid=[0-9]*' | head -1 | cut -d= -f2)
if [ -n "${PID:-}" ]; then
    ps -o pid,ppid,user,etime,cmd -p "$PID" --no-headers 2>/dev/null | sed 's/^/   /'
    echo "   → 父进程:"
    PPID_=$(ps -o ppid= -p "$PID" 2>/dev/null | tr -d ' ')
    [ -n "${PPID_:-}" ] && ps -o pid,user,cmd -p "$PPID_" --no-headers 2>/dev/null | sed 's/^/   /'
else
    echo "   (未发现 5000 端口监听)"
fi

echo "== 检查磁盘上的代码是否为最新"
FRESH=1
grep -q "_allow_headers" app.py && echo "   app.py: 含 CORS ✔" || { echo "   app.py: 旧版 ✘"; FRESH=0; }
grep -q "192.168.70.66" config.py && echo "   config.py: 含 OA 来源默认值 ✔" || { echo "   config.py: 缺默认白名单 ✘"; FRESH=0; }
grep -q "received" routes/permit_api.py && echo "   routes/permit_api.py: 含 400 回显 ✔" || { echo "   routes/permit_api.py: 旧版 ✘"; FRESH=0; }
if [ "$FRESH" -eq 0 ]; then
    echo "   !! 磁盘文件是旧的，重启也没用。先把本地这几个文件传上来再跑本脚本。"
fi

# .env 补 PUBLIC_BASE_URL（幂等：本机 .env 里可能是调试地址，服务器必须是 .49）
if [ -f .env ] && ! grep -q "^EXIT_PUBLIC_BASE_URL=http://192.168.70.49" .env; then
    sed -i '/^EXIT_PUBLIC_BASE_URL=/d' .env
    echo "EXIT_PUBLIC_BASE_URL=http://192.168.70.49:5000" >> .env
    echo "   .env: 已把 EXIT_PUBLIC_BASE_URL 修正为服务器地址"
fi
# 生产必须是 127.0.0.1 或 0.0.0.0（gunicorn 自带 bind，这条只影响 python app.py）
grep -q "^EXIT_DEV_HOST=0.0.0.0" .env 2>/dev/null && echo "   注意：.env 里 EXIT_DEV_HOST=0.0.0.0 只是本地调试用，不影响 gunicorn"

# 2. 依次尝试各种托管方式，命中即停
echo "== 重启服务"
DONE=0

if systemctl list-units --type=service --all 2>/dev/null | grep -qE "oa-permit-api|OA-Flask"; then
    UNIT=$(systemctl list-units --type=service --all --no-legend 2>/dev/null \
           | grep -oE "^\s*(oa-permit-api|OA-Flask)[^ ]*" | head -1 | tr -d ' ')
    echo "   使用 systemd: $UNIT"
    systemctl restart "$UNIT" && DONE=1
fi

if [ "$DONE" -eq 0 ] && command -v supervisorctl >/dev/null 2>&1; then
    NAME=$(supervisorctl status 2>/dev/null | grep -oiE "^[a-z0-9_-]*(oa|permit)[a-z0-9_-]*" | head -1)
    if [ -n "${NAME:-}" ]; then
        echo "   使用 supervisor: $NAME"
        supervisorctl restart "$NAME" && DONE=1
    fi
fi

if [ "$DONE" -eq 0 ]; then
    echo "   兜底重启（沿用线上现状 0.0.0.0:5000 / 4 workers）"
    # 注意：不要用 start.sh，它绑 127.0.0.1，改完 OA 从 .66 就访问不到了
    pkill -f "gunicorn.*app:app" 2>/dev/null
    sleep 2
    mkdir -p logs
    source venv/bin/activate 2>/dev/null || true
    nohup venv/bin/gunicorn --bind 0.0.0.0:5000 --workers 4 --timeout 30 \
        --access-logfile "$APP_DIR/logs/gunicorn_access.log" \
        --error-logfile "$APP_DIR/logs/gunicorn_error.log" \
        --capture-output app:app >logs/boot.out 2>&1 </dev/null &
    DONE=1
fi

# 3. 等端口起来
for i in $(seq 1 15); do
    sleep 1
    if curl -s -o /dev/null --max-time 2 "http://127.0.0.1:5000/api/exit-permit/build-by-req"; then
        echo "== 端口已就绪（${i}s）"; break
    fi
    [ "$i" -eq 15 ] && echo "!! 15s 内未就绪，看日志：tail -50 logs/gunicorn_error.log"
done

# 4. 自证：预检必须带 ACAO，400 必须带 received
echo "== 验证 CORS 预检"
ACAO=$(curl -s -D - -o /dev/null --max-time 5 -X OPTIONS "http://127.0.0.1:5000/api/exit-permit/build-by-req" \
     -H "Origin: http://192.168.70.66" \
     -H "Access-Control-Request-Method: POST" \
     -H "Access-Control-Request-Headers: content-type,x-requested-with" \
     | grep -i "^access-control-allow-origin" | tr -d '\r')
echo "   ${ACAO:-（无 ACAO 头）}"

echo "== 验证 400 回显"
BODY=$(curl -s --max-time 5 -X POST "http://127.0.0.1:5000/api/exit-permit/build-by-req" \
     -H "Content-Type: application/json" -H "Origin: http://192.168.70.66" -d '{}')
echo "   $BODY" | head -c 400
echo

if [ -n "${ACAO:-}" ] && echo "$BODY" | grep -q "received"; then
    echo "== ✔ 成功：CORS 已放行 + 新代码已生效。刷新 OA 页面即可。"
    # R-09：重启成功后追加一条发布记录（时间/版本/提交号/操作人），失败不影响退出码
    (python3 config.py record-deploy "${SUDO_USER:-${USER:-$(whoami)}}" 2>/dev/null || python config.py record-deploy "${USER:-$(whoami)}" 2>/dev/null || true)
else
    echo "== ✘ 仍是旧行为。把下面信息回传："
    echo "--- 当前 5000 进程 ---"
    if [ -n "${PID:-}" ]; then ps -o pid,ppid,user,etime,args -p "$PID" --no-headers; fi
    echo "--- gunicorn_error.log 末 20 行 ---"
    tail -20 logs/gunicorn_error.log 2>/dev/null || echo "(无日志文件)"
fi
