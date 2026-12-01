import logging
import re
import time
from datetime import datetime
from flask import Blueprint, request, jsonify, make_response, send_from_directory
from config import (
    SPA_ROOT_DIR,
    EXIT_OUTPUT_DIR,
    EXIT_PUBLIC_URL_PREFIX,
    TEMP_EXIT_OUTPUT_DIR,
    TEMP_EXIT_PUBLIC_URL_PREFIX,
    API_AUTH_TOKEN,
)
from logger_admin import get_client_ip, record_api_log
from services.common import generate_or_read_page
from services.exit_719 import query_doc_bundle_719, build_h5_html_719
from services.temp_exit_720 import query_doc_bundle_720, build_h5_html_720

logger = logging.getLogger(__name__)
permit_bp = Blueprint("permit_api", __name__)


def is_valid_request_id(req_id: str) -> bool:
    return bool(req_id) and req_id.isdigit() and len(req_id) <= 18


def check_api_auth() -> bool:
    if not API_AUTH_TOKEN:
        return True
    token = (request.headers.get("X-Api-Token") or "").strip()
    return token == API_AUTH_TOKEN


@permit_bp.route("/spa/<path:filename>")
def serve_spa_file(filename):
    norm = filename.replace("\\", "/").lstrip("/")
    if not re.match(r"^H5/(exit|temp-exit)/\d+\.html$", norm):
        return jsonify({"code": 403, "msg": "禁止访问该资源"}), 403
    resp = make_response(send_from_directory(SPA_ROOT_DIR, norm))
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


def handle_build_route(output_dir: str, url_prefix: str, query_fn, render_fn):
    t0 = time.perf_counter()
    now_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    client_ip = get_client_ip()
    req_path = request.path

    if not check_api_auth():
        dur = round((time.perf_counter() - t0) * 1000, 1)
        record_api_log({
            "timestamp": now_ts,
            "client_ip": client_ip,
            "method": request.method,
            "path": req_path,
            "requestid": "",
            "status_code": 401,
            "action": "error",
            "duration_ms": dur,
            "msg": "未授权访问",
        })
        return jsonify({"code": 401, "msg": "未授权访问"}), 401

    payload = request.get_json(silent=True) or {}
    req_id = str(payload.get("requestid") or request.values.get("requestid") or "").strip()
    if not is_valid_request_id(req_id):
        dur = round((time.perf_counter() - t0) * 1000, 1)
        record_api_log({
            "timestamp": now_ts,
            "client_ip": client_ip,
            "method": request.method,
            "path": req_path,
            "requestid": req_id,
            "status_code": 400,
            "action": "error",
            "duration_ms": dur,
            "msg": "requestid 参数无效",
        })
        return jsonify({"code": 400, "msg": "requestid 参数无效"}), 400

    try:
        res = generate_or_read_page(req_id, output_dir, url_prefix, query_fn, render_fn)
        dur = round((time.perf_counter() - t0) * 1000, 1)
        record_api_log({
            "timestamp": now_ts,
            "client_ip": client_ip,
            "method": request.method,
            "path": req_path,
            "requestid": req_id,
            "status_code": 200,
            "action": res.get("action"),
            "duration_ms": dur,
            "hash": res.get("hash"),
            "msg": res.get("msg"),
        })
        return jsonify(res)
    except Exception as e:
        dur = round((time.perf_counter() - t0) * 1000, 1)
        logger.exception("处理单据生成请求失败，requestid=%s", req_id)
        record_api_log({
            "timestamp": now_ts,
            "client_ip": client_ip,
            "method": request.method,
            "path": req_path,
            "requestid": req_id,
            "status_code": 500,
            "action": "error",
            "duration_ms": dur,
            "msg": "服务处理异常",
            "error_detail": f"{type(e).__name__}: {e}",
        })
        return jsonify({"code": 500, "msg": "服务处理异常，请稍后重试", "requestid": req_id}), 500


@permit_bp.route("/api/exit-permit/build-by-req", methods=["POST", "GET", "OPTIONS"])
def build_exit_permit():
    if request.method == "OPTIONS":
        return "", 204
    return handle_build_route(
        EXIT_OUTPUT_DIR,
        EXIT_PUBLIC_URL_PREFIX,
        query_doc_bundle_719,
        build_h5_html_719,
    )


@permit_bp.route("/api/temp-exit-permit/build-by-req", methods=["POST", "GET", "OPTIONS"])
def build_temp_exit_permit():
    if request.method == "OPTIONS":
        return "", 204
    return handle_build_route(
        TEMP_EXIT_OUTPUT_DIR,
        TEMP_EXIT_PUBLIC_URL_PREFIX,
        query_doc_bundle_720,
        build_h5_html_720,
    )