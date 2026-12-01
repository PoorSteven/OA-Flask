from flask import Flask, request, make_response
from config import EXIT_OUTPUT_DIR, TEMP_EXIT_OUTPUT_DIR
from services.common import format_display_path
from routes.permit_api import permit_bp
from routes.ai_probe_api import ai_bp
from logger_admin import admin_bp

app = Flask(__name__)


@app.before_request
def handle_preflight():
    if request.method == "OPTIONS":
        resp = make_response("", 204)
        origin = request.headers.get("Origin") or "*"
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Access-Control-Allow-Methods"] = "POST, GET, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Api-Token"
        resp.headers["Access-Control-Max-Age"] = "86400"
        return resp


@app.after_request
def add_cors_headers(resp):
    origin = request.headers.get("Origin") or "*"
    resp.headers["Access-Control-Allow-Origin"] = origin
    resp.headers["Access-Control-Allow-Methods"] = "POST, GET, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Api-Token"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


# 注册业务蓝图与日志后台蓝图
app.register_blueprint(permit_bp)
app.register_blueprint(ai_bp)
app.register_blueprint(admin_bp)

if __name__ == "__main__":
    print("EXIT_OUTPUT_DIR      =", format_display_path(EXIT_OUTPUT_DIR))
    print("TEMP_EXIT_OUTPUT_DIR =", format_display_path(TEMP_EXIT_OUTPUT_DIR))
    app.run(host="0.0.0.0", port=5000)