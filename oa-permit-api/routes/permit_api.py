import hmac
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
from services.common import generate_or_read_page, verify_page_url
from services.exit_719 import query_doc_bundle_719, build_h5_html_719
from services.temp_exit_720 import query_doc_bundle_720, build_h5_html_720

logger = logging.getLogger(__name__)
permit_bp = Blueprint("permit_api", __name__)

_SPA_FILE_RE = re.compile(r"^H5/(exit|temp-exit)/(\d{1,18})\.html$")


def is_valid_request_id(req_id: str) -> bool:
    return bool(req_id) and req_id.isdigit() and len(req_id) <= 18


def check_api_auth() -> bool:
    if not API_AUTH_TOKEN:
        return True
    token = (request.headers.get("X-Api-Token") or "").strip()
    return hmac.compare_digest(token, API_AUTH_TOKEN)


def _write_log(**fields):
    """统一日志落盘，避免各分支重复样板。"""
    base = {
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
        "client_ip": get_client_ip(),
        "method": request.method,
        "path": request.path,
    }
    base.update(fields)
    record_api_log(base)


@permit_bp.route("/spa/<path:filename>")
def serve_spa_file(filename):
    norm = filename.replace("\\", "/").lstrip("/")
    m = _SPA_FILE_RE.match(norm)
    if not m:
        return jsonify({"code": 403, "msg": "禁止访问该资源"}), 403

    # 可选签名校验：HMAC_SECRET 为空时 verify_page_url 直接放行
    if not verify_page_url(m.group(2), request.args.get("e", ""), request.args.get("s", "")):
        return jsonify({"code": 403, "msg": "链接无效或已过期"}), 403

    resp = make_response(send_from_directory(SPA_ROOT_DIR, norm))
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


def handle_build_route(output_dir: str, url_prefix: str, query_fn, render_fn):
    t0 = time.perf_counter()

    if not check_api_auth():
        _write_log(requestid="", status_code=401, action="error",
                   duration_ms=round((time.perf_counter() - t0) * 1000, 1),
                   msg="未授权访问")
        return jsonify({"code": 401, "msg": "未授权访问"}), 401

    payload = request.get_json(silent=True) or {}
    req_id = str(payload.get("requestid") or request.values.get("requestid") or "").strip()
    if not is_valid_request_id(req_id):
        _write_log(requestid=req_id, status_code=400, action="error",
                   duration_ms=round((time.perf_counter() - t0) * 1000, 1),
                   msg="requestid 参数无效")
        return jsonify({"code": 400, "msg": "requestid 参数无效"}), 400

    try:
        res = generate_or_read_page(req_id, output_dir, url_prefix, query_fn, render_fn)
    except LookupError as e:
        # 单据不存在：不能生成一张"有效"的空页面
        _write_log(requestid=req_id, status_code=404, action="error",
                   duration_ms=round((time.perf_counter() - t0) * 1000, 1),
                   msg=str(e))
        return jsonify({"code": 404, "msg": "单据不存在或未归档", "requestid": req_id}), 404
    except Exception as e:
        dur = round((time.perf_counter() - t0) * 1000, 1)
        logger.exception("处理单据生成请求失败，requestid=%s", req_id)
        # 日志只记异常类型，完整栈走 logger.exception 的文件日志
        _write_log(requestid=req_id, status_code=500, action="error",
                   duration_ms=dur, msg="服务处理异常", error_detail=type(e).__name__)
        return jsonify({"code": 500, "msg": "服务处理异常，请稍后重试", "requestid": req_id}), 500

    _write_log(requestid=req_id, status_code=200, action=res.get("action"),
               duration_ms=round((time.perf_counter() - t0) * 1000, 1),
               hash=res.get("hash"), msg=res.get("msg"))
    return jsonify(res)


@permit_bp.route("/api/exit-permit/build-by-req", methods=["POST", "GET", "OPTIONS"])
def build_exit_permit():
    return handle_build_route(EXIT_OUTPUT_DIR, EXIT_PUBLIC_URL_PREFIX,
                              query_doc_bundle_719, build_h5_html_719)


@permit_bp.route("/api/temp-exit-permit/build-by-req", methods=["POST", "GET", "OPTIONS"])
def build_temp_exit_permit():
    return handle_build_route(TEMP_EXIT_OUTPUT_DIR, TEMP_EXIT_PUBLIC_URL_PREFIX,
                              query_doc_bundle_720, build_h5_html_720)
