#!/usr/bin/env bash
# 在服务器上执行：诊断 → 重启 → 自证
# 用法：bash fix_online.sh        或    sh fix_online.sh
# 不依赖任何上传通道，纯命令。

set -u

# grep -c 未匹配时返回退出码1，用 || echo 0 会输出两行"0"，赋值后变成"0 0"。
# 统一用这个函数取计数，永远只返回一个数字。
cnt() {
    local n
    n=$(grep -c "$1" "$2" 2>/dev/null | head -1)
    echo "${n:-0}"
}

echo "================ 1. 找出真正在跑的进程 ================"
FOUND=0
for p in $(pgrep -f "gunicorn" ; pgrep -f "python.*app\.py") ; do
    [ -d "/proc/$p" ] || continue
    CWD=$(readlink "/proc/$p/cwd" 2>/dev/null)
    CMD=$(tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null | cut -c1-120)
    echo "  PID=$p"
    echo "    cwd = $CWD"
    echo "    cmd = $CMD"
    FOUND=1
done
[ "$FOUND" -eq 0 ] && echo "  没有找到 gunicorn/python 进程"

echo
echo "================ 2. 所有磁盘上的 app.py ================"
for f in $(find /www/wwwroot /root /opt /home /data -maxdepth 4 -name "app.py" -not -path "*/venv/*" -not -path "*/site-packages/*" 2>/dev/null); do
    D=$(dirname "$f")
    NEW_APP=$(cnt "_allow_headers" "$f")
    NEW_CFG=$(cnt "192.168.70.66" "$D/config.py")
    NEW_API=$(cnt "received" "$D/routes/permit_api.py")
    echo "  $D"
    echo "    app.py 新版标记=$NEW_APP   config.py 白名单=$NEW_CFG   permit_api.py received=$NEW_API"
done

echo
echo "================ 3. 确定工作目录 ================"
TARGET=""
for p in $(pgrep -f "gunicorn" ; pgrep -f "python.*app\.py") ; do
    [ -d "/proc/$p" ] || continue
    C=$(readlink "/proc/$p/cwd" 2>/dev/null)
    if [ -n "$C" ] && [ -f "$C/app.py" ]; then TARGET="$C"; break; fi
done
if [ -z "$TARGET" ]; then
    TARGET="/www/wwwroot/OA-Flask"
    echo "  进程未运行，回落到 $TARGET"
else
    echo "  使用进程真实工作目录：$TARGET"
fi
cd "$TARGET" || { echo "!! 目录不存在：$TARGET"; exit 1; }

echo
echo "================ 4. 该目录下文件版本 ================"
V1=$(cnt "_allow_headers" app.py)
V2=$(cnt "192.168.70.66" config.py)
V3=$(cnt "received" routes/permit_api.py)
echo "  app.py=$V1  config.py=$V2  permit_api.py=$V3  (全非0才是新版)"
if [ "$V1" = "0" ] || [ "$V3" = "0" ]; then
    echo
    echo "  !! 磁盘上就是旧代码，重启没用。"
    echo "  !! 请用宝塔「文件」把这些文件传到 $TARGET ："
    echo "       app.py"
    echo "       config.py"
    echo "       routes/permit_api.py"
    echo "  传完再执行一次本脚本。"
    exit 2
fi

echo
echo "================ 5. 补 .env 的绝对地址 ================"
if [ -f .env ]; then
    if grep -q "^EXIT_PUBLIC_BASE_URL=http" .env; then
        CUR=$(grep "^EXIT_PUBLIC_BASE_URL=" .env | head -1 | cut -d= -f2-)
        echo "  当前 = $CUR"
        case "$CUR" in
            *192.168.70.49*) echo "  OK（指向服务器自身）" ;;
            *) sed -i "s|^EXIT_PUBLIC_BASE_URL=.*|EXIT_PUBLIC_BASE_URL=http://192.168.70.49:5000|" .env
               echo "  已修正为 http://192.168.70.49:5000" ;;
        esac
    else
        sed -i "/^EXIT_PUBLIC_BASE_URL=/d" .env 2>/dev/null
        echo "EXIT_PUBLIC_BASE_URL=http://192.168.70.49:5000" >> .env
        echo "  已追加 EXIT_PUBLIC_BASE_URL=http://192.168.70.49:5000"
    fi
    if ! grep -q "^EXIT_CORS_ORIGINS=..*" .env; then
        echo "  .env 里 EXIT_CORS_ORIGINS 为空 → 将使用代码默认值 http://192.168.70.66"
    else
        echo "  EXIT_CORS_ORIGINS = $(grep '^EXIT_CORS_ORIGINS=' .env | head -1 | cut -d= -f2-)"
    fi
else
    echo "  没有 .env（将使用代码默认值）"
fi

echo
echo "================ 6. 定位启动方式并重启 ================"
GUNI=""
[ -x "venv/bin/gunicorn" ] && GUNI="venv/bin/gunicorn"
[ -z "$GUNI" ] && [ -x ".venv/bin/gunicorn" ] && GUNI=".venv/bin/gunicorn"
[ -z "$GUNI" ] && GUNI=$(command -v gunicorn 2>/dev/null)
echo "  gunicorn = ${GUNI:-未找到}"

RESTARTED=0
for svc in oa-permit-api OA-Flask oa-flask flask-oa; do
    if systemctl list-unit-files --no-legend 2>/dev/null | grep -q "^${svc}\.service"; then
        echo "  发现 systemd 服务 $svc，重启它"
        systemctl restart "$svc" && RESTARTED=1 && break
    fi
done
if [ "$RESTARTED" -eq 0 ] && command -v supervisorctl >/dev/null 2>&1; then
    if supervisorctl status 2>/dev/null | grep -qE "oa|flask"; then
        echo "  发现 supervisor 进程，重启"
        supervisorctl restart all >/dev/null 2>&1 && RESTARTED=1
    fi
fi
if [ "$RESTARTED" -eq 0 ]; then
    echo "  手动重启：kill 旧进程 + nohup 拉起"
    pkill -f "gunicorn.*app:app" 2>/dev/null
    pkill -f "python.*app\.py" 2>/dev/null
    sleep 2
    if [ -z "$GUNI" ]; then echo "!! 找不到 gunicorn，无法启动"; exit 3; fi
    mkdir -p logs
    nohup "$GUNI" -b 0.0.0.0:5000 -w 4 --timeout 30 \
        --access-logfile "$PWD/logs/gunicorn_access.log" \
        --error-logfile "$PWD/logs/gunicorn_error.log" \
        --capture-output app:app >logs/boot.out 2>&1 </dev/null &
    echo "  已拉起，PID=$!"
fi

echo "  等待 7 秒..."
sleep 7

echo
echo "================ 7. 自证 ================"
echo "--- 预检（必须出现 access-control-allow-origin）---"
curl -s -D - -o /dev/null --max-time 6 -X OPTIONS "http://127.0.0.1:5000/api/exit-permit/build-by-req" \
    -H "Origin: http://192.168.70.66" \
    -H "Access-Control-Request-Method: POST" \
    -H "Access-Control-Request-Headers: content-type,x-requested-with" \
    | grep -iE "^HTTP|^access-control|^vary" | sed 's/^/    /'

echo "--- 400 响应（新代码含 received / hint）---"
curl -s --max-time 6 -X POST "http://127.0.0.1:5000/api/exit-permit/build-by-req" \
    -H "Content-Type: application/json" -H "Origin: http://192.168.70.66" \
    -d '{}' | head -c 300 | sed 's/^/    /'
echo

echo
echo "================ 结论 ================"
HAS=$(curl -s -D - -o /dev/null --max-time 6 -X OPTIONS "http://127.0.0.1:5000/api/exit-permit/build-by-req" \
    -H "Origin: http://192.168.70.66" -H "Access-Control-Request-Method: POST" 2>/dev/null \
    | grep -ic "access-control-allow-origin")
if [ "$HAS" -gt 0 ]; then
    echo "  成功：ACAO 已返回，刷新 OA 页面即可。目录=$TARGET"
else
    echo "  仍失败。请看日志：tail -30 $TARGET/logs/gunicorn_error.log"
    echo "  以及确认 .env 里 EXIT_CORS_ORIGINS 是否被写成了空字符串或别的值。"
fi
