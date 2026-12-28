"""应用入口：只负责装配，不写业务逻辑。

分层（毕设论文第 3 章可直接对应）：
    config.py            配置唯一来源（环境变量 + .env）
    db.py / db_check.py  数据层：连接、只读查询、字段名解析、错误翻译
    services/*.py        业务层：按流程查库组装单据 JSON、渲染 H5 数据岛
    routes/permit_api.py 接口层：鉴权、参数校验（唯一进 SQL 前的闸）、错误分级
    logger_admin.py      运维层：访问日志落盘与聚合；后台页面与探针面板在 console_admin
    probe.py             可观测层：跑真实查询函数的健康探针
    app.py（本文件）     装配层：工厂 create_app() + 请求追踪 + 健康端点 + 全局错误

请求生命周期（论文时序图可直接对应）：
    before_request: 定 trace_id（调用方传 X-Request-Id 且合规就用，否则生成 uuid4 hex）
    路由处理:       permit_api.handle_build_route（401/400/404/503/500 分级）
    after_request:  回写 X-Request-Id + 安全响应头（CORS/nosniff/Referrer-Policy/帧拒绝）
    record_api_log: 由 logger_admin 在写日志时从 flask.g 取 trace_id 统一注入，
                    6 个调用点不用各自抄字段。
"""
import logging
import os
import re
import sys
import time
import uuid

from urllib.parse import urlsplit

from flask import Flask, g, request, make_response, jsonify
from config import (
    EXIT_OUTPUT_DIR,
    TEMP_EXIT_OUTPUT_DIR,
    check_db_config,
    CORS_ORIGINS,
    CORS_REFLECT_ANY,
    PROXY_FIX_COUNT,
    SECRET_KEY,
    API_AUTH_TOKEN,
    LOG_LEVEL,
    MAX_CONTENT_LENGTH,
    H5_HMAC_SECRET,
    APP_VERSION,
)
from services.common import format_display_path
from routes.permit_api import permit_bp
from logger_admin import recent_health
from auth_admin import auth_bp
from console_admin import console_bp
import metrics as _metrics

# 响应头白名单：调用方传的 X-Request-Id 太长/含怪字符就丢掉，不把任意字符串透传给日志/响应头
_TRACE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# 进程启动时刻：/healthz 的 uptime 基准（time.time 而非 monotonic，方便跨重启对账）
_PROCESS_START_TS = time.time()


def _new_trace_id() -> str:
    """请求追踪 ID：优先用调用方给的（且合规），否则生成 32 位 hex。

    合规判据 = _TRACE_ID_RE（字母数字 _ -，1~64 位）。OA 侧不传头属于常态，
    服务端生成即可；传了怪字符只当没传，避免日志注入与巨长字段。
    """
    given = (request.headers.get("X-Request-Id") or "").strip()
    if given and _TRACE_ID_RE.match(given):
        return given
    return uuid.uuid4().hex


class _TraceIdFilter(logging.Filter):
    """给日志记录补 trace_id 字段，没请求上下文时填 '-'。

    basicConfig 的 format 里引用了 %(trace_id)s，每个 handler 都要挂上这个
    过滤器，否则非请求路径（启动期、cron 探针）打日志会 KeyError。
    """

    def filter(self, record):  # noqa: A003 - logging.Filter 固定签名
        try:
            record.trace_id = getattr(g, "trace_id", None) or "-"
        except Exception:
            record.trace_id = "-"
        return True


def _setup_logging():
    """统一日志格式，让异常堆栈也能落到 stderr（systemd/gunicorn 会收走）。

    不配 handler 时 Python 用 lastResort 输出，只有裸消息、没有时间和模块名，
    线上排查"哪个文件哪一行报的"会很费劲。这里给根 logger 配一个:
        时间 级别 模块名 [trace_id] - 消息
    """
    level = getattr(logging, LOG_LEVEL, logging.INFO)
    # gunicorn 已经给根 logger 配了 handler 时 basicConfig 是 no-op，
    # force=True 让本格式生效，同时不重复挂 handler。
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(name)s [%(trace_id)s] - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stderr,
        force=True,
    )
    for handler in logging.getLogger().handlers:
        if not any(isinstance(f, _TraceIdFilter) for f in handler.filters):
            handler.addFilter(_TraceIdFilter())
    # pymssql 内部日志很吵，只留 warning
    logging.getLogger("pymssql").setLevel(logging.WARNING)


# 白名单只比主机名：OA 同一台机器可能有 http/https、加不加端口多个 Origin，
# 逐个写 "https://oa.x:8443" 这种组合永远漏。协议和端口不参与比对。
# 模块级常量：selftest.py 直接 import _CORS_HOSTS 断言三入口，改名会断自测。
_CORS_HOSTS = {urlsplit(o).hostname for o in CORS_ORIGINS if urlsplit(o).hostname}
_warned_origins = set()

# 允许的请求头：优先回显浏览器声明的，兼容 jQuery 的 X-Requested-With 等自定义头
_ALLOW_HEADERS = "Content-Type, Authorization, X-Api-Token, X-Requested-With"


def _same_origin(origin: str) -> bool:
    """Origin 与本次请求自身的 scheme://host:port 完全一致 = 同源。

    同源请求浏览器根本不走 CORS 校验，放行与否都不影响结果；不算出来的话，
    直接打开 http://192.168.70.49:5000 这种自身地址调试，每条请求都会刷一条
    "未放行" 的假警告。
    """
    return origin.rstrip("/").lower() == ("%s://%s" % (request.scheme, request.host)).lower()


def _allowed_origin() -> str:
    """只回显白名单里主机名命中的 Origin；EXIT_CORS_REFLECT_ANY=1 时才反射任意来源。"""
    origin = (request.headers.get("Origin") or "").strip()
    if origin.lower() == "null":
        # opaque origin / webview 套壳场景浏览器把 Origin 序列化成字面量 "null"，
        # 没有主机名可比。拦截交给 Cookie SameSite + 后台写守卫，CORS 静默不反射。
        return ""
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
        logging.getLogger(__name__).warning("CORS 未放行 Origin=%s，把它加进 EXIT_CORS_ORIGINS", origin)
    return ""


def _allow_headers() -> str:
    """回显浏览器声明要用的头；没声明时给一份固定白名单。"""
    asked = (request.headers.get("Access-Control-Request-Headers") or "").strip()
    return asked or _ALLOW_HEADERS


def _json_error(code: int, msg: str):
    """统一 JSON 错误体：{'code': 状态码, 'msg': ..., 'trace_id': ...}。

    trace_id 在这里回带，调用方/OA 报错时拿着它来后台一搜就能定位那次请求。
    """
    return jsonify({"code": code, "msg": msg, "trace_id": getattr(g, "trace_id", None) or "-"}), code


def create_app() -> Flask:
    """应用工厂：装配 CORS、追踪、健康端点、统一错误、蓝图。

    ponytail: 全局 `app = create_app()` 只为兼容 gunicorn 的 "app:app" 与自测导入，
    工厂本身不带任何全局状态，后续要按环境（dev/prod）造不同实例时直接调这里。
    启动自检（缺 DB 密码 sys.exit）只在模块级执行一次，不放进工厂——
    否则 selftest 每次 reload 都要.exit，测试就跑不下去了。
    """
    _setup_logging()
    flask_app = Flask(__name__)
    # 只用于日志后台登录态；未配置则每次启动随机（重启需重新登录，可接受）
    flask_app.secret_key = SECRET_KEY or os.urandom(32)
    flask_app.config["SESSION_COOKIE_HTTPONLY"] = True
    flask_app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

    # 请求体上限 32MB：不加这行，一个 1GB 的 POST 会在 get_data() 里直接吃掉 worker 内存。
    # 这是所有路由的总闸；各接口内部再按需收紧。
    flask_app.config["MAX_CONTENT_LENGTH"] = MAX_CONTENT_LENGTH

    @flask_app.before_request
    def _assign_trace_id():
        g.trace_id = _new_trace_id()
        g.start_perf = time.perf_counter()

    @flask_app.before_request
    def handle_preflight():
        """OPTIONS 预检直接返回：只对白名单 Origin 输出 CORS 头，其余留空由浏览器拦。"""
        # 路由已注册 OPTIONS 的各 build 接口也会走到这里，但本项目统一在这里
        # 短路返回带 CORS 的 204，避免接口内再各写一份预检逻辑（旧行为兼容）。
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

    @flask_app.after_request
    def record_metrics(resp):
        """记 HTTP 指标（2xx/4xx/5xx 分组）。在 CORS 之前跑，给 /metrics 供数。"""
        _metrics.record_http(
            request.method,
            request.path,
            resp.status_code,
            getattr(g, "start_perf", None) and round((time.perf_counter() - g.start_perf) * 1000, 1),
        )
        return resp

    @flask_app.after_request
    def add_cors_headers(resp):
        """所有响应补 CORS 头（仅白名单 Origin）+ 安全响应头 + 回写 trace_id。"""
        allow = _allowed_origin()
        if allow:
            resp.headers["Access-Control-Allow-Origin"] = allow
            resp.headers["Vary"] = "Origin"
            resp.headers["Access-Control-Allow-Methods"] = "POST, GET, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = _allow_headers()
        # 安全响应头：防 MIME 嗅探、限制 Referer 外泄、拒绝被 iframe 嵌套（扫码页被套壳钓鱼）
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["X-Frame-Options"] = "DENY"
        tid = getattr(g, "trace_id", None)
        if tid:
            resp.headers["X-Request-Id"] = tid
        return resp

    # ---- 统一 JSON 错误：调用方是 OA 的 JS/流程引擎，解析不了 Flask 默认的 HTML 错误页 ----
    @flask_app.errorhandler(400)
    def handle_bad_request(err):
        return _json_error(400, "请求不合法（Bad Request）")

    @flask_app.errorhandler(404)
    def handle_not_found(err):
        return _json_error(404, "请求的资源不存在")

    @flask_app.errorhandler(405)
    def handle_method_not_allowed(err):
        return _json_error(405, "该接口不支持此请求方法")

    @flask_app.errorhandler(413)
    def handle_too_large(err):
        return jsonify({
            "code": 413,
            "msg": f"请求体超过上限 {MAX_CONTENT_LENGTH} 字节",
            "max_bytes": MAX_CONTENT_LENGTH,
            "trace_id": getattr(g, "trace_id", None) or "-",
        }), 413

    @flask_app.errorhandler(500)
    def handle_internal_error(err):
        # 堆栈已经由 logger_admin 落盘（record_api_log 的 error 分支），
        # 响应里只给 trace_id 让 OA/运维按图索骥，不泄露内部细节。
        logging.getLogger(__name__).exception("未捕获异常 path=%s", request.path)
        return _json_error(500, "服务处理异常，请稍后重试")

    @flask_app.errorhandler(Exception)
    def handle_unexpected(err):
        # HTTPException（403/404 等具体码）按码返回 JSON；真·未预期异常收敛成 500。
        from werkzeug.exceptions import HTTPException
        if isinstance(err, HTTPException):
            return _json_error(err.code or 500, err.name or "请求处理失败")
        logging.getLogger(__name__).exception("未预期异常 path=%s", request.path)
        return _json_error(500, "服务处理异常，请稍后重试")

    # ---- 健康探活（给 systemd/宝塔/负载均衡用，机器读，不给人看的页面）----
    @flask_app.route("/healthz")
    def healthz():
        """存活探针：进程活着就 200。不碰 DB、不碰探针缓存。

        响应含 version/uptime/timestamp，方便核对线上到底跑哪一版；
        check_db_config 有问题时标 degraded（仍 200，是否算不健康由部署侧决定，
        因为 DB 配置错应该让服务起不来——见模块级 _preflight_or_exit，
        走到这里说明配置自检已通过或被显式跳过）。
        """
        err = check_db_config()
        return jsonify({
            "status": "ok" if not err else "degraded",
            "version": APP_VERSION,
            "uptime_seconds": int(time.time() - _PROCESS_START_TS),
            "timestamp": int(time.time()),
        }), 200

    @flask_app.route("/readyz")
    def readyz():
        """就绪探针：最近一轮探针（probe.run_checks 落盘的缓存）全绿才算 ready。

        只读缓存不触发查库——库真挂时探活请求不该跟着堵在登录超时上。
        还没测过（首次部署、cron 没挂）时返回 503 not_ready，
        部署侧挂 cron 跑 `probe.py`（见 DEPLOY_UBUNTU.md）后自动转绿。
        """
        health = recent_health()
        if health is None:
            return jsonify({"status": "not_ready",
                            "reason": "尚无新鲜探针结果，请先运行 probe.py（或等后台页触发）",
                            "trace_id": getattr(g, "trace_id", "-")}), 503
        if health.get("all_ok"):
            return jsonify({"status": "ready", "checked_at": health.get("checked_at"),
                            "version": APP_VERSION,
                            "trace_id": getattr(g, "trace_id", "-")}), 200
        return jsonify({"status": "not_ready", "checked_at": health.get("checked_at"),
                        "db_ok": bool((health.get("db") or {}).get("ok")),
                        "apis": {k: bool(v.get("ok")) for k, v in (health.get("apis") or {}).items()},
                        "version": APP_VERSION,
                        "trace_id": getattr(g, "trace_id", "-")}), 503

    @flask_app.route("/metrics")
    def metrics_text():
        """Prometheus 文本指标：进程内计数，给外部抓取/告警用。不查库。"""
        return _metrics.render(), 200, {"Content-Type": "text/plain; version=0.0.4; charset=utf-8"}

    # 注册业务蓝图与运维后台蓝图（登录中心 + 大盘/服务目录 + 日志审计）
    # /api/ai-detect 已下架（OA 侧无调用方）：routes/ai_probe_api.py、services/ai_probe.py 已删除。
    flask_app.register_blueprint(permit_bp)
    flask_app.register_blueprint(auth_bp)
    flask_app.register_blueprint(console_bp)
    return flask_app


app = create_app()


def _check_flow_registry():
    """启动自检 flows 注册表：重复 tag/route、函数引用断裂、目录不可写都打出来。

    故意只警告不 exit（与 DB 配置缺失的 sys.exit 不同）：注册表坏了顶多是
    某个新流程多不出来，旧流程还能跑；但这行警告必须让人看见，方便定位。
    """
    problems = []
    try:
        from flows import validate_registry
        problems = validate_registry()
    except Exception as e:  # noqa: BLE001 - 自检不能自己崩崩掉启动
        problems = [f"注册表自检本身失败: {e}"]
    for p in problems:
        print(f"[警告] flows 注册表: {p}", file=sys.stderr)
    return problems


_check_flow_registry()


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
    print("[警告] EXIT_PERMIT_API_TOKEN 为空，build 接口与后台 /admin/login 均不校验鉴权", file=sys.stderr)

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

# 启动每日巡检调度线程：后台设置的固定时间自动推送 OA 摘要（多 worker 下靠文件锁去重）
try:
    import probe as _probe_mod
    _probe_mod.start_patrol_scheduler()
except Exception as _e:  # noqa: BLE001 - 调度启动失败不能阻断服务启动
    logging.getLogger(__name__).warning("启动巡检调度失败: %s", _e)

if __name__ == "__main__":
    print("EXIT_OUTPUT_DIR      =", format_display_path(EXIT_OUTPUT_DIR))
    print("TEMP_EXIT_OUTPUT_DIR =", format_display_path(TEMP_EXIT_OUTPUT_DIR))
    # 默认只绑本机。要给同网段手机调试，显式设 EXIT_DEV_HOST=0.0.0.0（此时务必配了 Token）
    app.run(
        host=os.getenv("EXIT_DEV_HOST", "0.0.0.0").strip() or "127.0.0.1",
        port=int(os.getenv("EXIT_DEV_PORT") or 5000),
    )
