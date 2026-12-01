import logging
from flask import Flask, request, make_response
from werkzeug.middleware.proxy_fix import ProxyFix

from config import (
    CORS_ORIGINS,
    CORS_REFLECT_ANY,
    PROXY_FIX_COUNT,
    EXIT_OUTPUT_DIR,
    TEMP_EXIT_OUTPUT_DIR,
    API_AUTH_TOKEN,
)
from services.common import format_display_path
from routes.permit_api import permit_bp
from logger_admin import admin_bp

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

app = Flask(__name__)
if PROXY_FIX_COUNT > 0:
    # 只在反向代理之后启用；可信层数由 EXIT_PROXY_FIX_COUNT 指定
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=PROXY_FIX_COUNT)

app.register_blueprint(permit_bp)
app.register_blueprint(admin_bp)

if not API_AUTH_TOKEN:
    logger.warning("EXIT_PERMIT_API_TOKEN 未设置：接口鉴权已关闭（仅适用于内网/非保密场景）")


def _allowed_origin(origin: str):
    if CORS_REFLECT_ANY:
        return origin
    if origin in CORS_ORIGINS:
        return origin
    return None


@app.before_request
def handle_preflight():
    if request.method != "OPTIONS":
        return None
    origin = request.headers.get("Origin") or ""
    allow = _allowed_origin(origin)
    if not allow:
        return make_response("", 403)
    resp = make_response("", 204)
    resp.headers["Access-Control-Allow-Origin"] = allow
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Api-Token"
    resp.headers["Access-Control-Max-Age"] = "86400"
    resp.headers["Vary"] = "Origin"
    return resp


@app.after_request
def add_cors_headers(resp):
    origin = request.headers.get("Origin") or ""
    allow = _allowed_origin(origin)
    if allow:
        resp.headers["Access-Control-Allow-Origin"] = allow
        resp.headers["Vary"] = "Origin"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


if __name__ == "__main__":
    # 开发启动用；生产请用 waitress-serve --port=5000 app:app
    print("EXIT_OUTPUT_DIR      =", format_display_path(EXIT_OUTPUT_DIR))
    print("TEMP_EXIT_OUTPUT_DIR =", format_display_path(TEMP_EXIT_OUTPUT_DIR))
    app.run(host="127.0.0.1", port=5000)
