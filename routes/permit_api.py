import logging
import os
import re
import threading
import time
from datetime import datetime
from flask import Blueprint, request, jsonify, make_response, send_from_directory
from werkzeug.exceptions import NotFound
from config import (
    SPA_ROOT_DIR,
    API_AUTH_TOKEN,
    RATE_LIMIT_PER_MINUTE,
    RATE_LIMIT_WINDOW_SECONDS,
    SPA_FAIL_MAX_PER_WINDOW,
    SPA_FAIL_WINDOW_SECONDS,
)
from flows import FLOWS, flow_by_dir
from logger_admin import get_client_ip, record_api_log
from db import DbError, describe_db_error, describe_connect_error
from services.common import generate_or_read_page, verify_page_token, safe_compare, read_html_file
import metrics as _metrics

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


# ---- 进程内固定窗口限流（默认关，RATE_LIMIT_PER_MINUTE=0）----
# 为什么不用现成限流库：OA 是内网单机 4 worker，IP 维度计数够用；
# 多装一个依赖只为几十行计数不划算。窗口在进程内、worker 间不共享，
# 这是已知取舍：真要全局限流上 Redis 时把 _hits 换成存储层即可。
_rate_lock = threading.Lock()
_rate_hits = {}  # (client_ip, window_start) -> count


def is_rate_limited(client_ip: str) -> bool:
    """固定时间窗口计数：超阈值返回 True。limit<=0 表示不限流（默认关）。"""
    limit = RATE_LIMIT_PER_MINUTE
    if limit <= 0:
        return False
    window = max(1, RATE_LIMIT_WINDOW_SECONDS)
    now = time.time()
    win_start = int(now // window) * window
    key = (client_ip or "-", win_start)
    with _rate_lock:
        n = _rate_hits.get(key, 0) + 1
        _rate_hits[key] = n
        # 顺手清掉过期窗口的键，防止字典无限涨
        if len(_rate_hits) > 4096:
            for k in [k for k in _rate_hits if k[1] < win_start]:
                _rate_hits.pop(k, None)
    return n > limit


# ---- 负缓存：对“单据不存在”的请求短时间内不再重复查库，防止枚举刷库 ----
# 扫码页是公开可访问的（密钥留空模式下无签名），攻击者可遍历 /spa/H5/exit/1.html ... 来探测单号；
# 对查库确认不存在的单，300 秒内直接 404，不再进数据库。最多留 4096 条，过期条目按需清理。
_NEG_CACHE_TTL_SECONDS = 300
_neg_cache = {}  # "dir/req_id" -> fail_ts
_neg_cache_lock = threading.Lock()


def _neg_cache_check(key: str) -> bool:
    """命中负缓存返回 True：该单 N 秒内已确认不存在，直接 404，不进数据库。"""
    now = time.time()
    with _neg_cache_lock:
        ts = _neg_cache.get(key)
        if ts is not None and now - ts < _NEG_CACHE_TTL_SECONDS:
            return True
        if len(_neg_cache) > 4096:
            cutoff = now - _NEG_CACHE_TTL_SECONDS
            for k in [k for k, v in _neg_cache.items() if v < cutoff]:
                _neg_cache.pop(k, None)
        return False


def _neg_cache_record(key: str) -> None:
    with _neg_cache_lock:
        _neg_cache[key] = time.time()


# 单 IP 错误熔断：同一 IP 在窗口内 403/404 超阈值（默认 30 次/60 秒），封一个窗口。
# 正常扫码触达不了这个阈值；命中后大概率是遍历单号 / 暴力签名，配合负缓存一起挡刷。
_fail_lock = threading.Lock()
_fail_hits = {}  # (client_ip, win_start) -> [count, blocked_until]


def _fail_blocked(client_ip: str) -> bool:
    """记录一次错误并判断该 IP 是否进入熔封期。命中返回 True，调用方应直接 429。"""
    now = time.time()
    win = int(now // SPA_FAIL_WINDOW_SECONDS)
    key = (client_ip or "-", win)
    with _fail_lock:
        slot = _fail_hits.get(key)
        if slot is None:
            slot = [0, 0.0]
            _fail_hits[key] = slot
        count, blocked_until = slot
        if now < blocked_until:
            return True
        slot[0] = count + 1
        if slot[0] > SPA_FAIL_MAX_PER_WINDOW:
            slot[1] = now + SPA_FAIL_WINDOW_SECONDS
            return True
        return False


def _spa_circuit_break(client_ip: str, t0: float, now_ts: str):
    """单 IP 错误熔断命中时返回 429 响应（并已写访问日志），未命中返回 None。"""
    if not _fail_blocked(client_ip):
        return None
    dur = round((time.perf_counter() - t0) * 1000, 1)
    record_api_log({
        "timestamp": now_ts,
        "client_ip": client_ip,
        "method": request.method,
        "path": request.path,
        "requestid": "",
        "status_code": 429,
        "action": "error",
        "duration_ms": dur,
        "msg": "扫码页单 IP 错误过于频繁，已临时拦截",
    })
    return jsonify({"code": 429, "msg": "请求过于频繁，已临时拦截，请稍后重试"}), 429


# SPA 白名单正则：从 flows 注册表生成，新增流程自动多一个目录名。
# 必须在模块级编译一次（不是每次请求），且 alternation 按长度降序排，
# 防止 "exit" 抢先匹配掉 "temp-exit" 的前缀（正则左到右短路匹配）。
_SPA_DIR_ALT = "|".join(sorted((f.dir_name for f in FLOWS), key=len, reverse=True))
_SPA_RE = re.compile(r"^H5/(" + _SPA_DIR_ALT + r")/(\d+)\.html$")


@permit_bp.route("/spa/<path:filename>")
def serve_spa_file(filename):
    """扫码静态页：白名单路径 + 签名校验，命中缓存页则直接送文件；
    文件缺失时按目录反查流程，现场查库渲染并落盘（缺页自愈）后再返回——
    正好覆盖「OA 二维码在归档 build 前就已打印、扫码时页面尚未落盘」的场景。
    所有分支都写访问日志（page_view / 403 / 404 / 503 / 500），运维后台
    「日志审计」可按动作与单号过滤，排障不用凭经验猜。
    不存在的单号还走 5 分钟负缓存，防止遍历 requestid 刷库枚举。
    """
    t0 = time.perf_counter()
    now_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    client_ip = get_client_ip()
    req_path = request.path

    # 扫码页按来源 IP 频控（EXIT_RATE_LIMIT_PER_MINUTE>0 时启动）；配合下方熔断，挡刷单/扫枚举
    if is_rate_limited(client_ip):
        dur = round((time.perf_counter() - t0) * 1000, 1)
        record_api_log({
            "timestamp": now_ts,
            "client_ip": client_ip,
            "method": request.method,
            "path": req_path,
            "requestid": "",
            "status_code": 429,
            "action": "error",
            "duration_ms": dur,
            "msg": f"请求过于频繁（限流 {RATE_LIMIT_PER_MINUTE} 次/{RATE_LIMIT_WINDOW_SECONDS} 秒）",
        })
        return jsonify({"code": 429, "msg": "Too Many Requests，请稍后重试"}), 429

    norm = filename.replace("\\", "/").lstrip("/")
    m = _SPA_RE.match(norm)
    if not m:
        cb = _spa_circuit_break(client_ip, t0, now_ts)
        if cb is not None:
            return cb
        dur = round((time.perf_counter() - t0) * 1000, 1)
        record_api_log({
            "timestamp": now_ts,
            "client_ip": client_ip,
            "method": request.method,
            "path": req_path,
            "requestid": "",
            "status_code": 403,
            "action": "error",
            "duration_ms": dur,
            "msg": "路径不在白名单内",
        })
        return jsonify({"code": 403, "msg": "禁止访问该资源"}), 403

    dir_name = m.group(1)
    req_id = m.group(2)

    # 配了密钥就必须带有效签名；未配则沿用旧行为（永不过期）
    ok, reason = verify_page_token(
        req_id,
        (request.args.get("e") or "").strip(),
        (request.args.get("s") or "").strip(),
    )
    if not ok:
        cb = _spa_circuit_break(client_ip, t0, now_ts)
        if cb is not None:
            return cb
        dur = round((time.perf_counter() - t0) * 1000, 1)
        record_api_log({
            "timestamp": now_ts,
            "client_ip": client_ip,
            "method": request.method,
            "path": req_path,
            "requestid": req_id,
            "status_code": 403,
            "action": "error",
            "duration_ms": dur,
            "msg": f"签名校验失败: {reason or '未知原因'}",
        })
        return jsonify({"code": 403, "msg": reason or "签名校验失败"}), 403

    file_path = os.path.join(SPA_ROOT_DIR, norm)

    # 缓存命中：直接送文件，记 page_view
    if os.path.isfile(file_path):
        try:
            resp = make_response(send_from_directory(SPA_ROOT_DIR, norm))
        except NotFound:
            pass  # 竞态：检查后文件被删，落入下面的缺页自愈分支
        else:
            dur = round((time.perf_counter() - t0) * 1000, 1)
            record_api_log({
                "timestamp": now_ts,
                "client_ip": client_ip,
                "method": request.method,
                "path": req_path,
                "requestid": req_id,
                "status_code": 200,
                "action": "page_view",
                "duration_ms": dur,
                "msg": "缓存页命中",
            })
            resp.headers["Cache-Control"] = "private, no-store, must-revalidate"
            return resp

    # 缺页自愈：按目录反查流程，现场查库渲染并落盘，再把落盘版本送给浏览器
    flow = flow_by_dir(dir_name)
    if flow is None:
        cb = _spa_circuit_break(client_ip, t0, now_ts)
        if cb is not None:
            return cb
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
            "msg": f"未注册的 SPA 目录: {dir_name}",
        })
        return jsonify({"code": 404, "msg": f"单据不存在或尚未归档: {req_id}", "requestid": req_id}), 404

    # 负缓存：该单近期已确认不存在，直接 404，不进库防刷
    neg_key = f"{dir_name}/{req_id}"
    if _neg_cache_check(neg_key):
        cb = _spa_circuit_break(client_ip, t0, now_ts)
        if cb is not None:
            return cb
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
            "msg": "单据不存在（负缓存命中，未查库）",
        })
        return jsonify({"code": 404, "msg": f"单据不存在或尚未归档: {req_id}", "requestid": req_id}), 404

    try:
        res = generate_or_read_page(req_id, flow.output_dir, flow.url_prefix, flow.query_fn, flow.render_fn)
        dur = round((time.perf_counter() - t0) * 1000, 1)
        record_api_log({
            "timestamp": now_ts,
            "client_ip": client_ip,
            "method": request.method,
            "path": req_path,
            "requestid": req_id,
            "status_code": 200,
            "action": "page_view",
            "duration_ms": dur,
            "msg": f"缺页自愈：{res.get('msg')}",
            "hash": res.get("hash"),
        })
        html_str = read_html_file(file_path)
        resp = make_response(html_str)
        resp.headers["Content-Type"] = "text/html; charset=utf-8"
        resp.headers["Cache-Control"] = "private, no-store, must-revalidate"
        return resp
    except LookupError as e:
        _neg_cache_record(neg_key)
        cb = _spa_circuit_break(client_ip, t0, now_ts)
        if cb is not None:
            return cb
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
        cb = _spa_circuit_break(client_ip, t0, now_ts)
        if cb is not None:
            return cb
        dur = round((time.perf_counter() - t0) * 1000, 1)
        err_code, _err_hint = describe_db_error(e.cause)
        logger.error("扫码页面数据库异常 stage=%s requestid=%s code=%s err=%s",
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
        })
        return jsonify({
            "code": 503,
            "msg": f"数据库访问失败（{e.stage}），请稍后重试",
            "requestid": req_id,
            "stage": e.stage,
            "error_code": err_code,
        }), 503
    except Exception as e:
        cb = _spa_circuit_break(client_ip, t0, now_ts)
        if cb is not None:
            return cb
        dur = round((time.perf_counter() - t0) * 1000, 1)
        logger.exception("扫码页面生成失败，requestid=%s", req_id)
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


def handle_build_route(flow):
    """build 接口的公共流程。flow 是 flows.FlowDefinition，路由只是传它。

    顺序：限流 → 鉴权 → 取单号 → 校验单号 → 生成或读缓存。
    每一步失败都写一条 api_access.jsonl，记录耗时、来源 IP、原始请求体，
    这样 OA 说"调不通"时，看日志就能判断是参数问题、鉴权问题还是库的问题。
    400/401 不计入生成指标（没走到生成），404/503/500 计入失败。
    """
    t0 = time.perf_counter()
    now_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    client_ip = get_client_ip()
    req_path = request.path

    if is_rate_limited(client_ip):
        dur = round((time.perf_counter() - t0) * 1000, 1)
        record_api_log({
            "timestamp": now_ts,
            "client_ip": client_ip,
            "method": request.method,
            "path": req_path,
            "requestid": "",
            "status_code": 429,
            "action": "error",
            "duration_ms": dur,
            "msg": f"请求过于频繁（限流 {RATE_LIMIT_PER_MINUTE} 次/{RATE_LIMIT_WINDOW_SECONDS} 秒）",
        })
        return jsonify({"code": 429, "msg": "Too Many Requests，请稍后重试"}), 429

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
        res = generate_or_read_page(req_id, flow.output_dir, flow.url_prefix, flow.query_fn, flow.render_fn)
        _metrics.record_generation(flow.tag, ok=True)
        _metrics.record_db(ok=True)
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
        _metrics.record_generation(flow.tag, ok=False)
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
        _metrics.record_generation(flow.tag, ok=False)
        _metrics.record_db(ok=False, stage=e.stage)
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
        _metrics.record_generation(flow.tag, ok=False)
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


# 路由从 flows 注册表生成：新增流程只要在 flows.py 加一行，这里自动多一条路由，
# 不用再手写第三次同样的三行。endpoint 名用 flow_<tag>，避免和 view 函数名撞。
for _flow in FLOWS:
    def _make_view(flow=_flow):
        def _view():
            if request.method == "OPTIONS":
                return "", 204
            return handle_build_route(flow)
        _view.__name__ = f"build_flow_{flow.tag}"
        return _view

    permit_bp.add_url_rule(
        _flow.route,
        endpoint=f"build_flow_{_flow.tag}",
        view_func=_make_view(),
        methods=["POST", "GET", "OPTIONS"],
    )
del _flow