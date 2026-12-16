import logging
import os
import sys

from urllib.parse import urlsplit

from flask import Flask, request, make_response, jsonify
from config import (
    EXIT_OUTPUT_DIR,
    TEMP_EXIT_OUTPUT_DIR,
    check_db_config,
    CORS_ORIGINS,
    CORS_REFLECT_ANY,
    PROXY_FIX_COUNT,
    SECRET_KEY,
    API_AUTH_TOKEN,
    LOG_DIR,
    LOG_LEVEL,
    MAX_CONTENT_LENGTH,
    H5_HMAC_SECRET,
)
from services.common import format_display_path
from routes.permit_api import permit_bp
from logger_admin import admin_bp


def _setup_logging():
    """统一日志格式，让异常堆栈也能落到 stderr（systemd/gunicorn 会收走）。

    不配 handler 时 Python 用 lastResort 输出，只有裸消息、没有时间和模块名，
    线上排查"哪个文件哪一行报的"会很费劲。这里给根 logger 配一个:
        时间 级别 模块名 - 消息
    """
    level = getattr(logging, LOG_LEVEL, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(name)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stderr,
    )
    # pymssql 内部日志很吵，只留 warning
    logging.getLogger("pymssql").setLevel(logging.WARNING)


_setup_logging()

app = Flask(__name__)
# 只用于日志后台登录态；未配置则每次启动随机（重启需重新登录，可接受）
app.secret_key = SECRET_KEY or os.urandom(32)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

# 请求体上限 32MB：不加这行，一个 1GB 的 POST 会在 get_data() 里直接吃掉 worker 内存。
# AI 识别接口自己限 20MB 图片，这里的 32MB 是所有路由的总闸。
app.config["MAX_CONTENT_LENGTH"] = MAX_CONTENT_LENGTH


_warned_origins = set()

# 白名单只比主机名：OA 同一台机器可能有 http/https、加不加端口多个 Origin，
# 逐个写 "https://oa.x:8443" 这种组合永远漏。协议和端口不参与比对。
_CORS_HOSTS = {urlsplit(o).hostname for o in CORS_ORIGINS if urlsplit(o).hostname}


def _same_origin(origin: str) -> bool:
    """Origin 与本次请求自身的 scheme://host:port 完全一致 = 同源。

    同源请求浏览器根本不走 CORS 校验，放行与否都不影响结果；不算出来的话，
    直接打开 http://192.168.70.49:5000 这种自身地址调试，每条请求都会刷一条
    "未放行" 的假警告。
    """
    return origin.rstrip("/").lower() == ("%s://%s" % (request.scheme, request.host)).lower()


def _allowed_origin() -> str:
    """只回显白名单里主机名命中的 Origin；EXIT_CORS_REFLECT_ANY=1 时才反射任意来源。"""
    origin = request.headers.get("Origin") or ""
    if CORS_REFLECT_ANY:
        return origin or "*"
    if origin and _same_origin(origin):
        return origin
    if origin and urlsplit(origin).hostname in _CORS_HOSTS:
        return origin
    # 带了 Origin 但不在白名单：浏览器会拦掉响应，这里把真实 Origin 打出来，
    # 用户照抄进 .env 的 EXIT_CORS_ORIGINS 即可，不用抓包猜
    if origin and origin not in _warned_origins and len(_warned_origins) < 50:
        _warned_origins.add(origin)
        app.logger.warning("CORS 未放行 Origin=%s，把它加进 EXIT_CORS_ORIGINS", origin)
    return ""


# 允许的请求头：优先回显浏览器声明的，兼容 jQuery 的 X-Requested-With 等自定义头
_ALLOW_HEADERS = "Content-Type, Authorization, X-Api-Token, X-Requested-With"


def _allow_headers() -> str:
    """回显浏览器声明要用的头；没声明时给一份固定白名单。"""
    asked = (request.headers.get("Access-Control-Request-Headers") or "").strip()
    return asked or _ALLOW_HEADERS


@app.before_request
def handle_preflight():
    """OPTIONS 预检直接返回：只对白名单 Origin 输出 CORS 头，其余留空由浏览器拦。"""
    if request.method == "OPTIONS":
        resp = make_response("", 204)
        allow = _allowed_origin()
        if allow:
            resp.headers["Access-Control-Allow-Origin"] = allow
            resp.headers["Vary"] = "Origin"
            resp.headers["Access-Control-Allow-Methods"] = "POST, GET, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = _allow_headers()
            resp.headers["Access-Control-Max-Age"] = "86400"
        return resp


@app.after_request
def add_cors_headers(resp):
    """所有响应补 CORS 头（仅白名单 Origin）+ nosniff。"""
    allow = _allowed_origin()
    if allow:
        resp.headers["Access-Control-Allow-Origin"] = allow
        resp.headers["Vary"] = "Origin"
        resp.headers["Access-Control-Allow-Methods"] = "POST, GET, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = _allow_headers()
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@app.errorhandler(413)
def handle_too_large(err):
    """超上限返回 JSON 而不是 Flask 默认的 HTML —— 调用方是 OA，解析不了 HTML。"""
    return jsonify({
        "code": 413,
        "msg": f"请求体超过上限 {MAX_CONTENT_LENGTH} 字节",
        "max_bytes": MAX_CONTENT_LENGTH,
    }), 413


# 注册业务蓝图与日志后台蓝图
# /api/ai-detect 已下架（OA 侧无调用方）：routes/ai_probe_api.py、services/ai_probe.py 已删除。
app.register_blueprint(permit_bp)
app.register_blueprint(admin_bp)

def _preflight_or_exit():
    """启动前把配置问题暴露出来，避免每个请求都返回 500 才发现。"""
    err = check_db_config()
    if err:
        print("[配置错误] " + err, file=sys.stderr)
        # 允许跳过，便于临时排障；正常部署应补齐配置
        if os.getenv("EXIT_ALLOW_NO_DB_PASSWORD", "").strip() != "1":
            sys.exit(1)


# 放在模块级：waitress/gunicorn 用 "app:app" 导入时也会执行，配置错直接起不来
_preflight_or_exit()

# 鉴权留空 = 任何能访问到端口的人都能生成单据页。内网可接受，但必须让人看见这行
if not API_AUTH_TOKEN:
    print("[警告] EXIT_PERMIT_API_TOKEN 为空，build 接口与 /admin/logs 均不校验鉴权", file=sys.stderr)

# AI 识图接口已下架（见上方蓝图注册处注释），这行警告随之作废。
# 之前每个 worker import 一次 app.py 就打一行，4 workers = 启动刷 4 行噪声。

# 配了密钥就强制要 ?s=，而 OA 是自己在表单里拼路径的（不带 s），会全站 403
if H5_HMAC_SECRET:
    print(
        "[警告] EXIT_H5_HMAC_SECRET 非空：H5 页面将强制校验 ?s= 签名。"
        "若 OA 侧是自行拼接 /spa/H5/{目录}/{单号}.html 生成二维码，扫码会全部 403。",
        file=sys.stderr,
    )

# 仅在明确位于反向代理后时信任 X-Forwarded-For，否则客户端可伪造来源 IP
if PROXY_FIX_COUNT > 0:
    from werkzeug.middleware.proxy_fix import ProxyFix

    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=PROXY_FIX_COUNT, x_proto=PROXY_FIX_COUNT)

if __name__ == "__main__":
    print("EXIT_OUTPUT_DIR      =", format_display_path(EXIT_OUTPUT_DIR))
    print("TEMP_EXIT_OUTPUT_DIR =", format_display_path(TEMP_EXIT_OUTPUT_DIR))
    # 默认只绑本机。要给同网段手机调试，显式设 EXIT_DEV_HOST=0.0.0.0（此时务必配了 Token）
    app.run(
        host=os.getenv("EXIT_DEV_HOST", "0.0.0.0").strip() or "127.0.0.1",
        port=int(os.getenv("EXIT_DEV_PORT") or 5000),
    )