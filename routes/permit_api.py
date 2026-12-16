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
    INTERNAL_EXIT_OUTPUT_DIR,
    INTERNAL_EXIT_PUBLIC_URL_PREFIX,
    API_AUTH_TOKEN,
)
from logger_admin import get_client_ip, record_api_log
from db import DbError, describe_db_error, describe_connect_error
from services.common import generate_or_read_page, verify_page_token, safe_compare
from services.exit_719 import query_doc_bundle_719, build_h5_html_719
from services.temp_exit_720 import query_doc_bundle_720, build_h5_html_720
from services.internal_exit_724 import query_doc_bundle_724, build_h5_html_724

logger = logging.getLogger(__name__)
permit_bp = Blueprint("permit_api", __name__)


def is_valid_request_id(req_id: str) -> bool:
    """单号白名单：纯数字、1~18 位、不超过 int 上限。

    这里是唯一挡在 SQL 之前的一道闸。requestId 是 int 列，
    传字母会直接抛类型转换异常；传超长数字会溢出；
    传空/None 会变成整表扫描。全部在这一步拦掉，不进数据库。
    """
    if not isinstance(req_id, str):
        return False
    s = req_id.strip()
    if not s or len(s) > 18 or not s.isdigit():
        return False
    # 去前导零后再判一次范围，'000' 这种也应视为无效
    if s.lstrip("0") == "":
        return False
    return int(s) <= 2 ** 31 - 1


# 泛微各版本传参大小写不统一：requestid / requestId / REQUESTID / request_id 都认
_REQ_ID_KEYS = {"requestid", "request_id", "requestno", "request_no"}


def extract_req_id() -> str:
    """宽容取单号：JSON/表单/查询串不分大小写，另兼容 XML 与纯文本 body。"""
    payload = request.get_json(silent=True)
    if isinstance(payload, dict):
        for k, v in payload.items():
            if str(k).lower() in _REQ_ID_KEYS and v not in (None, ""):
                return str(v).strip()
    for k, v in list(request.args.items()) + list(request.form.items()):
        if str(k).lower() in _REQ_ID_KEYS and v:
            return v.strip()
    raw = request.get_data(as_text=True, cache=True) or ""
    m = re.search(r"<[^>]*?request_?id[^>]*>\s*(\d+)\s*<", raw, re.I)
    if m:
        return m.group(1)
    return raw.strip() if raw.strip().isdigit() else ""


def check_api_auth() -> bool:
    """校验 X-Api-Token。未配置 Token 时视为关闭鉴权（内网默认）。"""
    if not API_AUTH_TOKEN:
        return True
    token = (request.headers.get("X-Api-Token") or "").strip()
    return safe_compare(token, API_AUTH_TOKEN)


@permit_bp.route("/spa/<path:filename>")
def serve_spa_file(filename):
    """只放行 H5/{exit,temp-exit,internal-exit}/<数字>.html 三种形状。

    正则白名单挡住 `../` 穿越（send_from_directory 本身也会拦，但先挡一层
    就不会出现路径探测的 404 噪音）；配了签名密钥时还要求 e/s 有效。
    """
    norm = filename.replace("\\", "/").lstrip("/")
    m = re.match(r"^H5/(exit|temp-exit|internal-exit)/(\d+)\.html$", norm)
    if not m:
        return jsonify({"code": 403, "msg": "禁止访问该资源"}), 403

    # 配了密钥就必须带有效签名；未配则沿用旧行为（永不过期）
    ok, reason = verify_page_token(
        m.group(2),
        (request.args.get("e") or "").strip(),
        (request.args.get("s") or "").strip(),
    )
    if not ok:
        return jsonify({"code": 403, "msg": reason}), 403

    resp = make_response(send_from_directory(SPA_ROOT_DIR, norm))
    resp.headers["Cache-Control"] = "private, no-store, must-revalidate"
    return resp


def handle_build_route(output_dir: str, url_prefix: str, query_fn, render_fn):
    """三个 build 接口的公共流程（三个路由只是传不同的目录/前缀/函数）。

    顺序：鉴权 → 取单号 → 校验单号 → 生成或读缓存。
    每一步失败都写一条 api_access.jsonl，记录耗时、来源 IP、原始请求体，
    这样 OA 说"调不通"时，看日志就能判断是参数问题、鉴权问题还是库的问题。
    """
    t0 = time.perf_counter()
    now_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    client_ip = get_client_ip()
    req_path = request.path

    if not check_api_auth():
        dur = round((time.perf_counter() - t0) * 1000, 1)
        # 只记头有没有、长度多少，不记明文：能区分"没带"和"带错"就够定位了
        sent = (request.headers.get("X-Api-Token") or "").strip()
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
            "token_present": bool(sent),
            "token_len": len(sent),
            "origin": request.headers.get("Origin") or "",
        })
        return jsonify({"code": 401, "msg": "未授权访问",
                        "hint": "缺少 X-Api-Token 头" if not sent else "X-Api-Token 与服务端配置不一致"}), 401

    req_id = extract_req_id()
    if not is_valid_request_id(req_id):
        dur = round((time.perf_counter() - t0) * 1000, 1)
        # 排障用：把收到的原始内容一起记下来，OA 侧不用抓包就能定位到底传了什么
        body_preview = (request.get_data(as_text=True, cache=True) or "")[:300]
        content_type = (request.headers.get("Content-Type") or "").split(";")[0].strip()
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
            "content_type": content_type,
            "query": request.query_string.decode("utf-8", "replace")[:300],
            "body_preview": body_preview,
        })
        return jsonify({
            "code": 400,
            "msg": "requestid 参数无效",
            "hint": f"收到 Content-Type={content_type or '(空)'}，请确认请求体里带有 requestid 字段",
            "received": {
                "query": request.query_string.decode("utf-8", "replace")[:300],
                "form": {k: v[:100] for k, v in request.form.items()},
                "json": request.get_json(silent=True),
                "body": body_preview,
            },
        }), 400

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
    except LookupError as e:
        dur = round((time.perf_counter() - t0) * 1000, 1)
        record_api_log({
            "timestamp": now_ts,
            "client_ip": client_ip,
            "method": request.method,
            "path": req_path,
            "requestid": req_id,
            "status_code": 404,
            "action": "error",
            "duration_ms": dur,
            "msg": f"单据不存在: {req_id}",
        })
        return jsonify({"code": 404, "msg": f"单据不存在或尚未归档: {req_id}", "requestid": req_id}), 404
    except DbError as e:
        # 数据库不可用是"临时故障"，与"单据不存在"性质不同：返回 503 让 OA 可以重试，
        # 并在响应里带上出错的查询阶段 + 错误码 + 处置建议，排障不用翻日志猜
        dur = round((time.perf_counter() - t0) * 1000, 1)
        err_code, err_hint = describe_db_error(e.cause)
        logger.error("数据库异常 stage=%s requestid=%s code=%s err=%s",
                     e.stage, req_id, err_code, e.cause, exc_info=True)
        record_api_log({
            "timestamp": now_ts,
            "client_ip": client_ip,
            "method": request.method,
            "path": req_path,
            "requestid": req_id,
            "status_code": 503,
            "action": "error",
            "duration_ms": dur,
            "msg": f"数据库异常（{e.stage}）" + (f" 错误码 {err_code}" if err_code else ""),
            "error_stage": e.stage,
            "error_code": err_code,
            "error_detail": f"{type(e.cause).__name__}: {e.cause}",
        })
        resp = {
            "code": 503,
            "msg": f"数据库访问失败（{e.stage}），请稍后重试",
            "requestid": req_id,
            "stage": e.stage,
            "error_code": err_code,
        }
        if err_hint:
            resp["hint"] = err_hint
        # 连接层失败时额外给出目标库与账号，运维不用去翻 .env
        if e.stage == "connect":
            resp["db"] = describe_connect_error(e.cause)
        return jsonify(resp), 503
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
    """719 出门证。OPTIONS 预检直接由本函数返回 204。"""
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
    """720 物资临时出厂凭单。"""
    if request.method == "OPTIONS":
        return "", 204
    return handle_build_route(
        TEMP_EXIT_OUTPUT_DIR,
        TEMP_EXIT_PUBLIC_URL_PREFIX,
        query_doc_bundle_720,
        build_h5_html_720,
    )


@permit_bp.route("/api/internal-exit-permit/build-by-req", methods=["POST", "GET", "OPTIONS"])
def build_internal_exit_permit():
    """724 内部物资出门证。"""
    if request.method == "OPTIONS":
        return "", 204
    return handle_build_route(
        INTERNAL_EXIT_OUTPUT_DIR,
        INTERNAL_EXIT_PUBLIC_URL_PREFIX,
        query_doc_bundle_724,
        build_h5_html_724,
    )