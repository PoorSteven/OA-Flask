"""运维后台：统一入口 /admin/login 的页面渲染与只读聚合（不新建存储、不动生成主链路）。

页面（全部渲染在同一个地址 /admin/login，用 ?tab= 切换页内标签）：
- /admin/login           未登录=登录中心；已登录=大盘（默认 tab=dash）
- /admin/login?tab=services  服务目录（flows 注册表全字段）
- /admin/login?tab=logs      日志审计（筛选 + 探针复测）
- /admin/login?tab=settings  系统设置（修改后台口令）
- /admin/console/data    大盘 JSON（前端 30 秒静默刷新比对用）

旧地址兼容：/admin/console、/admin/services、/admin/logs、/admin/change-token
一律 302 到 /admin/login 对应 tab，浏览器最终地址只有 /admin/login 一个。

数据来源全部复用现成件，不新增业务存储：
- 状态：probe.load_cached() 只读缓存（不触发同步查库，库挂时大盘不跟着堵）
- 流量：logger_admin.aggregate_logs_since() 现场聚合 api_access.jsonl（24h 窗口）
- 进程指标：metrics 模块进程内计数反向读
- 缓存页数：各流程 output_dir 下 *.html 计数

守卫复用 auth_admin.is_admin_allowed：未登录且不放行时 GET /admin/login 直接渲染登录卡，
数据接口 /admin/console/data 仍由 require_admin 302 回入口。
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import threading
import time
import zipfile
from collections import Counter, deque
from datetime import datetime, timedelta
from html import escape
from urllib.parse import urlsplit as _urlsplit

from flask import Blueprint, Response, jsonify, redirect, request

import config as _config
import metrics as _metrics
from auth_admin import is_admin_allowed, is_authenticated, require_admin
from config import APP_AUTHOR, APP_GIT_COMMIT, APP_VERSION
from flows import FLOWS, flow_by_route, flow_by_dir
from logger_admin import aggregate_logs_since, read_recent_logs, trim_jsonl_if_needed
from db import query_flow_meta
from probe import INTERVAL as PROBE_INTERVAL, get_health, load_cached, read_history

console_bp = Blueprint("admin_console", __name__)


def _allowed_write_hosts() -> set:
    """后台 POST 允许的来源主机名集合：本次 Host + X-Forwarded-Host + EXIT_PUBLIC_BASE_URL。

    只看主机名不看 scheme/端口：同一台机器可能以 IP、域名、http/https 多种写法访问；
    反代把 Host 改写成 127.0.0.1:5000 时（Origin=对外地址），也能按对外地址放行。
    """
    hosts = {(_urlsplit(request.host_url).hostname or "").lower()}
    pub = _urlsplit(getattr(_config, "PUBLIC_BASE_URL", "") or "")
    if pub.hostname:
        hosts.add(pub.hostname.lower())
    xfh = (request.headers.get("X-Forwarded-Host") or "").split(",")[0].strip()
    if xfh:
        h = _urlsplit("//" + xfh).hostname
        if h:
            hosts.add(h.lower())
    hosts.discard("")
    return hosts


@console_bp.before_request
def _reject_cross_site_write():
    """R-02.5：所有后台写操作（POST）做同源校验，跨站 Origin/Referer 直接 403。

    判定顺序：
      1. 浏览器发了 Sec-Fetch-Site（Fetch Metadata，页面 JS 不可伪造）：
         cross-site 直接拒，其余（same-origin / same-site / none）放行。
         反代改写 Host 导致 Origin 与 Host 不一致时，这一条能救回来。
      2. 没发 Sec-Fetch-Site（旧浏览器 / curl）：退回比对 Origin/Referer 主机名，
         受信集合 = 本次 Host + X-Forwarded-Host + EXIT_PUBLIC_BASE_URL。
         两者都没有（脚本客户端）按原约定放行。
    """
    if request.method != "POST":
        return None
    sfs = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
    src = (request.headers.get("Origin") or "").strip()
    if not src or src.lower() == "null":
        # 浏览器在 Referrer-Policy: no-referrer / 部分反代改写场景会把 Origin 序列化成字面量 "null"
        src = (request.headers.get("Referer") or "").strip()
    if sfs:
        if sfs != "cross-site":
            return None
        # cross-site 但来源是 null/空：浏览器已明确跨站，仍拒
        return _reject_write(src, sfs)
    # 无 Sec-Fetch-Site（旧浏览器 / 某些代理剥离了 Fetch Metadata）
    if src and src.lower() != "null":
        if (_urlsplit(src).hostname or "").lower() not in _allowed_write_hosts():
            return _reject_write(src, "")
    # src 为空或 "null"：没有主机信息可比，放行 —— 跨站 POST 的 Cookie 已被 SameSite=Lax 拦下，
    # 写路由自身还有登录守卫，拿不到后台会话照样 302。
    return None


def _reject_write(src: str, sfs: str):
    import logging
    logging.getLogger(__name__).warning(
        "后台 POST 跨站拒绝 src=%s host=%s xfh=%s sfs=%s allowed=%s",
        src, request.host_url, request.headers.get("X-Forwarded-Host") or "",
        sfs or "-", sorted(_allowed_write_hosts()),
    )
    return Response(
        "跨站请求被拒绝\n来源(Origin/Referer)=" + (src or "-")
        + "\n本次Host=" + request.host_url
        + "\n允许的主机=" + ", ".join(sorted(_allowed_write_hosts())),
        status=403, mimetype="text/plain",
    )

_MODULE_START_TS = time.time()
_WINDOW_HOURS = 24
TABS = ("dash", "services", "logs", "alerts", "settings", "security")

# 错误码 → 人话（只用于大盘错误分布图例；未收录的显示"异常"）
_ERROR_LABEL = {
    400: "参数不合法", 401: "鉴权失败", 404: "单据不存在",
    413: "请求过大", 429: "触发限流", 500: "渲染异常", 503: "数据库不可用",
}

# ── 异常请求（gunicorn Invalid request 解析） ──────────────────────────────
# gunicorn error log 位置：线上 gunicorn_conf.py 的 errorlog 指向 /www/wwwlogs/python/OA-Flask/gunicorn_error.log；
# start.sh / reload.sh 自起时写 $APP_DIR/logs/gunicorn_error.log。按「环境变量 → 线上路径 → 仓库 logs/」解析。
_GUNICORN_ERROR_LOG_BAOTA = "/www/wwwlogs/python/OA-Flask/gunicorn_error.log"


def _security_log_file() -> str:
    env = (os.getenv("EXIT_GUNICORN_ERROR_LOG") or "").strip()
    if env:
        return env
    for p in (_GUNICORN_ERROR_LOG_BAOTA, os.path.join(_config.LOG_DIR, "gunicorn_error.log")):
        if os.path.isfile(p):
            return p
    return _GUNICORN_ERROR_LOG_BAOTA


_SECURITY_LOG_FILE = _security_log_file()

# 类型标签（按请求内容特征判断，用于聚合展示）
_SEC_TYPE_RULES: list[tuple[str, str, str]] = [
    # (label, 匹配正则片段, 描述)
    ("RDP 探测",  r"mstshash|\\x03\\x00",           "远程桌面暴力破解器把 5000 当 RDP 端口打"),
    ("SSH 探测",  r"SSH-2\.0",                     "扫描器把 5000 当 22 端口探测"),
    ("HTTP/2 探测", r"PRI \* HTTP/2",               "探测服务器是否支持 HTTP/2（gunicorn 是 h1，必失败）"),
    ("畸形 LF",   r"bare LF",                      "Nmap/目录爆破器发送单字节 LF 探测"),
    ("空请求",    r"Invalid HTTP request line: ''",  "半开连接或扫描器空包"),
]

# IP 段前缀 → 归属注释（离线判断，不引新依赖；无法命中时标"未知/海外 VPS"）
_IP_HINTS: list[tuple[str, str]] = [
    # 常见云 VPS 段（海外）
    ("80.66.",   "AWS 欧洲 VPS"),
    ("80.248.",  "AWS 欧洲 VPS"),
    ("68.183.",  "OVH 欧洲"),
    ("159.89.",  "OVH 欧洲"),
    ("152.32.",  "Obyte VPS"),
    ("160.119.", "OVH 欧洲"),
    ("164.52.",  "OVH 欧洲"),
    ("66.132.",  "OVH 欧洲"),
    ("45.156.",  "Hetzner 德国"),
    ("101.36.",  "腾讯云 中国"),
    ("47.95.",   "阿里云 中国"),
    ("47.96.",   "阿里云 中国"),
    ("147.185.", "OVH 美国"),
    ("193.32.",  "OVH 美国"),
    ("178.159.", "DigitalOcean"),
    ("34.229.",  "AWS 美国 VPS"),
    ("5.189.",   "Hetzner 德国"),
    ("5.79.",    "Hetzner 德国"),
]

def _ip_hint(ip: str) -> str:
    for prefix, hint in _IP_HINTS:
        if ip.startswith(prefix):
            return hint
    return "未知来源（疑似海外 VPS/僵尸网络）"


def _classify_sec_request(raw: str) -> str:
    """把 gunicorn Invalid request 的 raw 内容分类为类型标签。"""
    for label, pat, _ in _SEC_TYPE_RULES:
        if re.search(pat, raw):
            return label
    return "其它"


_SEC_RE = re.compile(
    r"^\[?(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+\+?(\d{4})\]?\s*"
    r"\[(\d+)\]\s+\[WARNING\]\s+Invalid request from ip=(\d+\.\d+\.\d+\.\d+):\s*"
    r"Invalid HTTP request line:\s+'(.*)'\s*$",
    re.MULTILINE,
)


def parse_security_events(limit: int = 200, days: int = 7) -> dict:
    """解析 gunicorn_error.log 里的 Invalid request 行。

    返回：
      events:  新→旧排列的明细（最多 limit 条）
      by_ip:   {ip: {count, first, last, hint}}
      by_type: {label: count}
      total:   时间窗口内总条数
      window:  解析的日期窗口说明
    文件不存在/无权限/格式不符 → 各字段为空，不抛异常。
    """
    import datetime as _dt
    cutoff = (_dt.datetime.now() - _dt.timedelta(days=days))

    events: list[dict] = []
    total_in_window = 0
    log_path = _SECURITY_LOG_FILE

    if not os.path.isfile(log_path):
        return {"events": [], "by_ip": {}, "by_type": {}, "total": 0,
                "window": f"近{days}天", "log_missing": True}

    try:
        # 文件通常不大（几 MB 以内），直接读全部；过大时只取末尾 5MB
        size = os.path.getsize(log_path)
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            if size > 5 * 1024 * 1024:
                f.seek(size - 5 * 1024 * 1024)
                f.readline()  # 丢弃不完整首行
            raw = f.read()
    except Exception:
        return {"events": [], "by_ip": {}, "by_type": {}, "total": 0,
                "window": f"近{days}天", "log_missing": True}

    by_ip: dict[str, dict] = {}
    by_type: dict[str, int] = {}

    for m in _SEC_RE.finditer(raw):
        ts_str, _, pid, ip, content = m.group(1), m.group(2), m.group(3), m.group(4), m.group(5)
        try:
            ts = _dt.datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if ts < cutoff:
            continue
        total_in_window += 1
        label = _classify_sec_request(content)
        by_type[label] = by_type.get(label, 0) + 1
        e = by_ip.setdefault(ip, {"count": 0, "first": ts_str, "last": ts_str, "hint": _ip_hint(ip)})
        e["count"] += 1
        e["first"] = min(e["first"], ts_str)
        e["last"]  = max(e["last"],  ts_str)
        events.append({
            "ts": ts_str,
            "ip": ip,
            "hint": e["hint"],
            "type": label,
            "content": content[:120],  # 截断超长内容
        })

    events.reverse()  # 新→旧
    top_events = events[:limit]
    top_ips = sorted(by_ip.items(), key=lambda x: x[1]["count"], reverse=True)[:10]

    return {
        "events": top_events,
        "by_ip": {k: v for k, v in top_ips},
        "by_type": by_type,
        "total": total_in_window,
        "window": f"近{days}天",
        "log_missing": False,
    }



OPS_LOG_FILE = os.path.join(_config.LOG_DIR, "admin_ops.jsonl")
_cache_clean_lock = threading.Lock()

def _record_ops_event(event: str, ok: bool, detail: str = "", tag: str = "", deleted: int | None = None, operator: str = ""):
    """追加一行运维操作审计到 logs/admin_ops.jsonl（与登录审计分开）。写失败只记进程日志，不抛。"""
    try:
        os.makedirs(os.path.dirname(OPS_LOG_FILE) or ".", exist_ok=True)
        entry = {
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "event": event,
            "ok": bool(ok),
            "tag": tag,
            "operator": operator or request.headers.get("X-Operator") or "后台操作员",
            "ip": (request.remote_addr or "").strip(),
            "detail": detail,
        }
        if deleted is not None:
            entry["deleted"] = int(deleted)
        with open(OPS_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        trim_jsonl_if_needed(OPS_LOG_FILE)
    except Exception:
        import logging
        logging.getLogger(__name__).exception("写入运维审计失败")

def read_deploy_log(limit: int = 10) -> list:
    """读 logs/deploy.jsonl 末尾 limit 条（新→旧）；文件缺失/坏行跳过，绝不抛出。R-09。"""
    path = getattr(_config, "DEPLOY_LOG_FILE", os.path.join(_config.LOG_DIR, "deploy.jsonl"))
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(item, dict):
            out.append(item)
        if len(out) >= limit:
            break
    return out

def _foot_deploy_text() -> str:
    """页脚补一句最近发布：无记录显示「暂无发布记录」。"""
    rows = read_deploy_log(1)
    if not rows:
        return "暂无发布记录"
    r = rows[0]
    return f'最近发布 {r.get("ts") or "—"} · {r.get("operator") or "—"}'

def _count_nonempty_lines(path: str) -> int:
    """数非空行（只按换行切，不解析 JSON）。坏行也计入，与页面「共 N 条」口径一致。"""
    try:
        with open(path, "rb") as f:
            return sum(1 for raw in f if raw.strip())
    except OSError:
        return 0

def _read_jsonl_rev(path: str, offset: int = 0, limit: int = 20):
    """读 jsonl 尾部倒序的 [offset, offset+limit) 区间，返回 (rows, total)；缺失/坏行跳过、不抛异常。

    一趟顺序扫描，只在内存里留末尾 offset+limit 行的原始字节：偏移以「非空行」为单位，
    与 total 同口径，所以翻到第 1 页和第 1000 页都只解析那一页，不再全量 json.loads
    （原实现每页都解析整个文件，5 万行约 160ms，现恒定约 25ms）。
    total 计入坏行，故有坏行时「共 N 条」可能略大于可展示条数。
    """
    offset = max(0, int(offset))
    limit = max(0, int(limit))
    want = offset + limit
    if want <= 0:
        return [], _count_nonempty_lines(path)
    keep = deque(maxlen=want)
    total = 0
    try:
        with open(path, "rb") as f:
            for raw in f:
                if not raw.strip():
                    continue
                total += 1
                keep.append(raw)
    except OSError:
        return [], 0
    # keep 里是文件末尾最旧的在前；翻成新→旧后按行号切片，再只解析切片内的行
    window = list(reversed(keep))[offset:offset + limit]
    rows = []
    for raw in window:
        try:
            item = json.loads(raw.decode("utf-8", "replace"))
        except (ValueError, TypeError):
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows, total

def read_ops_audit(limit: int = 20) -> list:
    """读 logs/admin_ops.jsonl 末尾 limit 条（新→旧）；缺失/坏行跳过。"""
    return _read_jsonl_rev(OPS_LOG_FILE, 0, limit)[0]

def _realpath(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))

def _strictly_inside(child: str, parent: str) -> bool:
    """child 是否严格位于 parent 之内（排除等于 parent、前缀相同兄弟目录、符号链接逃逸）。"""
    try:
        return os.path.commonpath([child, parent]) == parent and child != parent
    except ValueError:
        return False

def _clear_flow_cache(output_dir: str) -> int:
    """只删 output_dir 下本服务生成的 *.html（顶格，不递归、不碰子目录；符号链接不跟随）。

    目录不存在当作 0 个文件直接返回（幂等）。
    """
    if not os.path.isdir(output_dir):
        return 0
    deleted = 0
    with _cache_clean_lock:
        for entry in os.scandir(output_dir):
            try:
                if not entry.name.lower().endswith(".html"):
                    continue
                if entry.is_symlink() or not entry.is_file():
                    continue
                os.unlink(entry.path)
                deleted += 1
            except OSError:
                continue
    return deleted

def _clear_expired_flow_cache(output_dir: str, keep_days: int | None = None, now: float | None = None) -> int:
    """P1-3 只删 output_dir 顶格 *.html 中 mtime 超过 keep_days 天的（不递归、不跟符号链接）。

    keep_days 默认取 config.SPA_CACHE_KEEP_DAYS；<=0 视为不清理（防误删全部）。幂等。
    """
    days = _config.SPA_CACHE_KEEP_DAYS if keep_days is None else int(keep_days)
    if days <= 0 or not os.path.isdir(output_dir):
        return 0
    cutoff = (time.time() if now is None else float(now)) - days * 86400.0
    deleted = 0
    with _cache_clean_lock:
        for entry in os.scandir(output_dir):
            try:
                if not entry.name.lower().endswith(".html"):
                    continue
                if entry.is_symlink() or not entry.is_file():
                    continue
                if entry.stat().st_mtime >= cutoff:
                    continue
                os.unlink(entry.path)
                deleted += 1
            except OSError:
                continue
    return deleted

def _cache_dir_usage(output_dir: str) -> dict:
    """P1-3 单个落盘目录占用：html 页数、过期页数、总字节（仅顶层文件，不递归）。异常回落 0。"""
    out = {"pages": 0, "expired": 0, "bytes": 0, "keep_days": _config.SPA_CACHE_KEEP_DAYS}
    try:
        if not os.path.isdir(output_dir):
            return out
        days = _config.SPA_CACHE_KEEP_DAYS
        cutoff = time.time() - days * 86400.0 if days > 0 else None
        with os.scandir(output_dir) as it:
            for entry in it:
                try:
                    if not entry.is_file() or entry.is_symlink():
                        continue
                    st = entry.stat()
                except OSError:
                    continue
                out["bytes"] += st.st_size
                if entry.name.lower().endswith(".html"):
                    out["pages"] += 1
                    if cutoff is not None and st.st_mtime < cutoff:
                        out["expired"] += 1
    except OSError:
        pass
    return out

def _spa_usage_txt() -> str:
    """P1-3 全部注册流程落盘产物汇总（字节/页数/过期页）；只给汇总数值不暴露绝对路径。"""
    total_bytes = pages = expired = 0
    for f in FLOWS:
        u = _cache_dir_usage(f.output_dir)
        total_bytes += int(u.get("bytes") or 0)
        pages += int(u.get("pages") or 0)
        expired += int(u.get("expired") or 0)
    days = _config.SPA_CACHE_KEEP_DAYS
    return (f'{_fmt_bytes(total_bytes)} / {pages} 页'
            f'（超过 {days} 天未访问的过期页 {expired} 个）')

def _resolve_flow_for_clean(tag: str, token: str = ""):
    """按 tag 解析流程并校验 output_dir 安全：必须是 FLOWS 注册的目录、不能是 SPA 根、不能越出 SPA 根。

    返回 (flow, real_output_dir, error_msg)。
    """
    tag = (tag or "").strip()
    flow = next((f for f in FLOWS if f.tag == tag), None)
    if flow is None:
        return None, None, "未知流程"
    if token and flow.dir_name != token:
        return None, None, "流程与缓存目录不匹配"
    real = _realpath(flow.output_dir)
    spa_root = _realpath(_config.SPA_ROOT_DIR)
    if real == spa_root or not _strictly_inside(real, spa_root):
        return None, None, "缓存目录越界"
    return flow, real, ""

def _api_try_run(tag: str, request_id: str = "") -> dict:
    """R-10 试跑一次：对流程做一次真实只读查询 + 内存渲染，绝不写缓存页（不落盘）。

    不传 request_id 时取该流程主表最新一张单做样例（TOP 1 ORDER BY requestId DESC）。
    返回结构固定（含失败）：ok/tag/name/requestid/ms/query_ms/render_ms/html_len/items/
    stage/error_code/hint/detail；stage ∈ {"", tag, requestid, sample, probe, query, render}。
    """
    from db import DbError, get_db_connection
    from db_check import ERROR_HINTS, extract_error_code
    from routes.permit_api import is_valid_request_id
    from services.common import calc_doc_fingerprint

    def _ms(t0: float) -> int:
        return int(round((time.perf_counter() - t0) * 1000))

    res = {
        "ok": False, "tag": (tag or "").strip(), "name": "", "requestid": "",
        "ms": 0, "query_ms": 0, "render_ms": 0, "html_len": 0, "items": None,
        "stage": "", "error_code": None, "hint": "", "detail": "",
    }
    t_all = time.perf_counter()
    flow = next((f for f in FLOWS if f.tag == res["tag"]), None)
    if flow is None:
        res.update(stage="tag", detail=f"未知流程: {res['tag'] or '(空)'}")
        res["ms"] = _ms(t_all)
        return res
    res["name"] = flow.name

    rid = (request_id or "").strip()
    if rid:
        if not is_valid_request_id(rid):
            res.update(stage="requestid", detail="requestid 参数无效（需 1~18 位纯数字）")
            res["ms"] = _ms(t_all)
            return res
    else:
        conn = None
        try:
            conn = get_db_connection()
            cur = conn.cursor(as_dict=True)
            # flow.table 来自 FLOWS 常量，非外部输入
            cur.execute(f"SELECT TOP 1 requestId FROM {flow.table} ORDER BY requestId DESC")
            row = cur.fetchone()
        except Exception as e:
            code = extract_error_code(e)
            res.update(stage="probe", error_code=code, hint=ERROR_HINTS.get(code, ""),
                       detail=f"读不到主表 {flow.table}: {type(e).__name__}: {e}"[:300])
            res["ms"] = _ms(t_all)
            return res
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        if not row or row.get("requestId") is None:
            res.update(stage="sample", detail=f"表 {flow.table} 可读但暂无单据，无法试跑")
            res["ms"] = _ms(t_all)
            return res
        rid = str(row["requestId"])
    res["requestid"] = rid

    t_q = time.perf_counter()
    try:
        doc = flow.query_fn(int(rid))
    except LookupError:
        res.update(stage="query", detail=f"单据不存在: {rid}")
        res["ms"] = _ms(t_all)
        return res
    except Exception as e:
        cause = e.cause if isinstance(e, DbError) else e
        code = extract_error_code(cause)
        res.update(stage=(e.stage if isinstance(e, DbError) else "query"),
                   error_code=code, hint=ERROR_HINTS.get(code, ""),
                   detail=f"{type(cause).__name__}: {cause}"[:300])
        res["ms"] = _ms(t_all)
        return res
    res["query_ms"] = _ms(t_q)

    t_r = time.perf_counter()
    try:
        html_str = flow.render_fn(doc, data_hash=calc_doc_fingerprint(doc))
    except Exception as e:
        res.update(stage="render", detail=f"{type(e).__name__}: {e}"[:300])
        res["ms"] = _ms(t_all)
        return res
    res["render_ms"] = _ms(t_r)
    res["html_len"] = len(html_str)
    res["items"] = len(doc.get("items") or []) if isinstance(doc, dict) else None
    res["ok"] = True
    res["detail"] = f"查询成功 · 样例单 {rid} · 渲染 {len(html_str)} 字节"
    res["ms"] = _ms(t_all)
    return res


def _fmt_local(ts) -> str:
    """时间戳 → 与 datetime.now() 同源的时间串（日志里 timestamp 也是这个口径）。

    config 会把 os.environ["TZ"] 钉成 Asia/Shanghai；Windows 下没有 tzset，
    fromtimestamp/now 可能各走各的时区，所以用 now() + 差值换算，保证与页面
    其它时间（checked_at、日志 timestamp）一致。
    """
    try:
        return (datetime.now() + timedelta(seconds=float(ts) - time.time())).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError, OverflowError):
        return "—"


def _pwd_features(pwd: str) -> str:
    """口令只输出结构特征（长度/空白/#/引号/占位符），绝不输出任何字符内容。"""
    if not pwd:
        return "未设置（空）"
    bits = [f"长度 {len(pwd)} 位"]
    bits.append("首尾有空白：是" if pwd != pwd.strip() else "首尾有空白：否")
    bits.append("含 #：是" if "#" in pwd else "含 #：否")
    bits.append("含引号：是" if ("'" in pwd or '"' in pwd) else "含引号：否")
    if _config._is_placeholder(pwd):
        bits.append("疑似模板占位符")
    return " · ".join(bits)


_AUDIT_EVENT_LABEL = {"login": "登录", "logout": "退出", "change_token": "修改口令",
                      "alert_test": "测试消息", "alert_ack": "确认告警",
                      "cache_clean": "清空缓存", "cache_clean_denied": "清空缓存（被拒）",
                      "cache_expired_clean": "清理过期缓存", "cache_expired_denied": "清理过期缓存（被拒）",
                      "try_run": "试跑一次", "try_run_failed": "试跑一次（失败）", "try_run_denied": "试跑一次（被拒）",
                      "alert_config": "修改告警配置", "alert_mute": "告警静默窗口",
                      "config_save": "保存后台配置", "config_reset": "恢复默认配置",
                      "config_import": "导入后台配置"}
_AUDIT_DETAIL_LABEL = {
    "ok": "成功",
    "bad_token": "口令错误",
    "locked": "失败次数过多，已锁定",
    "old_token_mismatch": "当前口令不正确",
    "env_write_failed": "写入配置失败",
}


def _ops_detail_text(a: dict) -> str:
    bits = []
    if a.get("deleted") is not None:
        bits.append(f'删除 {a.get("deleted")} 个缓存页')
    if a.get("detail"):
        bits.append(str(a.get("detail")))
    return " · ".join(bits) or "—"

def _read_admin_audit(limit: int = 20) -> list:
    """读 logs/admin_auth.jsonl 末尾 limit 条（新→旧）；文件缺失/坏行跳过，不抛异常。"""
    import auth_admin as _auth
    return _read_jsonl_rev(_auth.AUTH_LOG_FILE, 0, limit)[0]


def _fmt_uptime(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 3600:
        return f"{seconds // 60} 分钟"
    if seconds < 86400:
        return f"{seconds // 3600} 小时 {(seconds % 3600) // 60} 分"
    return f"{seconds // 86400} 天 {(seconds % 86400) // 3600} 小时"


def _process_start_ts() -> float:
    """优先用 app 的进程启动时间，让大盘 uptime 与 /healthz 同口径。"""
    try:
        import app as _appmod
        return float(_appmod._PROCESS_START_TS)
    except Exception:
        return _MODULE_START_TS


def _cache_page_count(output_dir: str) -> int:
    try:
        if not os.path.isdir(output_dir):
            return 0
        return sum(1 for name in os.listdir(output_dir) if name.lower().endswith(".html"))
    except OSError:
        return 0


def _is_fail(row: dict) -> bool:
    return int(row.get("status_code") or 0) >= 400 or row.get("action") == "error"


def _parse_ts(raw):
    try:
        return datetime.strptime(str(raw or "")[:19], "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return None


_TREND_DAYS = 7
_DAILY_TTL = 120
# 24h 流量聚合的进程内缓存：(窗口小时数, 生成时刻, 结果)。大盘每 30s 刷新一次
_FLOW_TTL = 30
_flow_cache = None
_flow_cache_lock = threading.Lock()


def _daily_buckets(rows: list, days: int = _TREND_DAYS) -> list:
    """近 N 天按自然日分桶（最旧在左）：{label, date, ok, fail}。"""
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    ds = [(today - timedelta(days=i)) for i in range(days - 1, -1, -1)]
    keys = [d.strftime("%Y-%m-%d") for d in ds]
    ok = dict.fromkeys(keys, 0)
    fail = dict.fromkeys(keys, 0)
    for r in rows:
        dt = _parse_ts(r.get("timestamp"))
        if not dt:
            continue
        k = dt.strftime("%Y-%m-%d")
        if k not in ok:
            continue
        if _is_fail(r):
            fail[k] += 1
        else:
            ok[k] += 1
    return [{"label": d.strftime("%m-%d"), "date": k, "ok": ok[k], "fail": fail[k]}
            for d, k in zip(ds, keys)]


def _daily_stats(refresh: bool = False) -> list:
    """近 7 天每日汇总（读归档日志），带 120s 文件缓存 logs/daily_stats.json。

    30s 轮询一次大盘，不缓存就要每轮扫 7 天日志；缓存按生成时刻 TTL 失效。
    """
    cache_file = os.path.join(_config.LOG_DIR, "daily_stats.json")
    now = time.time()
    today = datetime.now().strftime("%Y-%m-%d")
    if not refresh:
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                c = json.load(f)
            days = c.get("days") if isinstance(c, dict) else None
            if (isinstance(days, list) and len(days) == _TREND_DAYS
                    and now - float(c.get("generated_at") or 0) < _DAILY_TTL
                    and days[-1].get("date") == today):
                return days
        except Exception:
            pass
    rows = aggregate_logs_since(now - _TREND_DAYS * 86400, include_archives=True)
    days = _daily_buckets(rows)
    try:
        os.makedirs(_config.LOG_DIR, exist_ok=True)
        tmp = f"{cache_file}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"generated_at": now, "days": days}, f, ensure_ascii=False)
        os.replace(tmp, cache_file)
    except Exception:
        pass
    return days


def _hourly_buckets(rows: list) -> list:
    """近 24 小时按小时分桶：成功/失败各一条，标签 HH:00，最旧在左。"""
    now = datetime.now().replace(minute=0, second=0, microsecond=0)
    hours = [(now - timedelta(hours=i)) for i in range(_WINDOW_HOURS - 1, -1, -1)]
    ok = {h.strftime("%Y-%m-%d %H"): 0 for h in hours}
    fail = dict.fromkeys(ok, 0)
    for r in rows:
        dt = _parse_ts(r.get("timestamp"))
        if not dt:
            continue
        key = dt.strftime("%Y-%m-%d %H")
        if key not in ok:
            continue
        if _is_fail(r):
            fail[key] += 1
        else:
            ok[key] += 1
    return [{"label": h.strftime("%H:00"), "ok": ok[k], "fail": fail[k]}
            for h, k in zip(hours, (h.strftime("%Y-%m-%d %H") for h in hours))]


def _error_distribution(rows: list) -> list:
    cnt = Counter()
    for r in rows:
        if _is_fail(r):
            cnt[int(r.get("status_code") or 0) or 500] += 1
    return [{"code": c, "label": _ERROR_LABEL.get(c, "异常"), "count": n}
            for c, n in cnt.most_common(6)]


def _recent_events(rows: list, limit: int = 5) -> list:
    """最近失败事件（rows 已是新→旧），供大盘底部事件列表。"""
    out = []
    name_by_route = {f.route: (f.tag, f.name) for f in FLOWS}
    for r in rows:
        if not _is_fail(r):
            continue
        tag, name = name_by_route.get(r.get("path") or "", ("", r.get("path") or ""))
        out.append({
            "timestamp": r.get("timestamp") or "",
            "path": r.get("path") or "",
            "tag": tag,
            "name": name,
            "status_code": int(r.get("status_code") or 0),
            "error_stage": r.get("error_stage") or "",
            "error_code": r.get("error_code") or "",
            "requestid": r.get("requestid") or "",
            "msg": r.get("msg") or "",
        })
        if len(out) >= limit:
            break
    return out


def _flow_stats_24h(refresh: bool = False) -> dict:
    """按 flow tag 聚合近 24h 访问日志：总量/失败/平均耗时/最近错误 + 趋势/分布/事件。

    进程内 30s 缓存：大盘自动刷新一轮就要全量扫 24h 日志，不缓存等于每 30s
    白读一遍几十 MB。多 worker 各自一份缓存，口径差异最多 30s，可接受。
    """
    global _flow_cache
    now = time.time()
    if not refresh:
        with _flow_cache_lock:
            c = _flow_cache
        if c and c[0] == _WINDOW_HOURS and now - c[1] < _FLOW_TTL:
            return c[2]
    since = now - _WINDOW_HOURS * 3600
    rows = aggregate_logs_since(since)
    by_path = {}
    for r in rows:
        by_path.setdefault(r.get("path") or "", []).append(r)
    out = {}
    for f in FLOWS:
        items = by_path.get(f.route, [])
        total = len(items)
        failed = sum(1 for x in items if _is_fail(x))
        avg_ms = round(sum(float(x.get("duration_ms") or 0) for x in items) / total, 1) if total else 0
        last_err = next((x for x in items if _is_fail(x)), None)
        out[f.tag] = {
            "total": total,
            "failed": failed,
            "avg_ms": avg_ms,
            "success_rate": (round((total - failed) * 100.0 / total, 1) if total else None),
            "last_error": last_err,
        }
    total_all = sum(v["total"] for v in out.values())
    failed_all = sum(v["failed"] for v in out.values())
    data = {
        "by_tag": out,
        "total": total_all,
        "failed": failed_all,
        "hourly": _hourly_buckets(rows),
        "errors": _error_distribution(rows),
        "events": _recent_events(rows),
    }
    with _flow_cache_lock:
        _flow_cache = (_WINDOW_HOURS, now, data)
    return data


def _history_summary(limit: int = 10) -> dict:
    """R-03：近 N 轮可用率（默认 10）、当前连续失败、最近恢复时间；无历史时不抛。"""
    rows = read_history(max(1, int(limit)))
    rounds = len(rows)
    rate = round(sum(1 for r in rows if r.get("all_ok")) * 100.0 / rounds, 1) if rounds else None
    fail_streak, last_recover = 0, ""
    try:
        from notify import load_state, read_alerts

        for st in ((load_state().get("services") or {}).values()):
            if isinstance(st, dict):
                fail_streak = max(fail_streak, int(st.get("fail_streak") or 0))
        rec = read_alerts(limit=1, event="recover")
        last_recover = (rec[0].get("ts") or "") if rec else ""
    except Exception:
        pass
    return {"rounds": rounds, "rate": rate, "fail_streak": fail_streak,
            "last_recover": last_recover}


def _build_dashboard_data() -> dict:
    health = load_cached() or {}
    apis_health = health.get("apis") or {}
    stats = _flow_stats_24h()
    checked_ts = health.get("checked_ts")
    try:
        checked_ts_int = int(checked_ts) if checked_ts is not None else None
    except (TypeError, ValueError):
        checked_ts_int = None
    probe_fresh = bool(checked_ts_int) and (time.time() - checked_ts_int) < PROBE_INTERVAL

    try:
        import console_config as _ccd
        _disp = {k: (v or {}).get("display_name") for k, v in (_ccd.load_config().get("services") or {}).items()}
    except Exception:
        _disp = {}
    services = []
    for f in FLOWS:
        h = apis_health.get(f.tag) or {}
        st = stats["by_tag"].get(f.tag, {})
        if not h:
            state = "none"
        elif h.get("ok") and h.get("slow"):
            state = "slow"
        elif h.get("ok"):
            state = "ok"
        else:
            state = "bad"
        err = st.get("last_error") or {}
        services.append({
            "tag": f.tag, "name": str(_disp.get(f.tag) or f.name), "table": f.table, "route": f.route,
            "output_dir": f.output_dir, "url_prefix": f.url_prefix, "dir_name": f.dir_name,
            "state": state,
            "probe": {
                "ok": bool(h.get("ok")) if h else None,
                "ms": h.get("ms"), "msg": h.get("msg") or "", "slow": bool(h.get("slow")),
                "code": h.get("code"), "hint": h.get("hint") or "",
                "stage": h.get("stage") or "", "detail": h.get("detail") or "",
                "requestid": h.get("requestid"),
            } if h else None,
            "stats24h": {k: st.get(k) for k in ("total", "failed", "avg_ms", "success_rate")},
            "last_error": ({
                "timestamp": err.get("timestamp") or "", "status_code": err.get("status_code"),
                "error_stage": err.get("error_stage") or "", "error_code": err.get("error_code"),
                "msg": err.get("msg") or "", "error_detail": err.get("error_detail") or "",
                "requestid": err.get("requestid") or "",
            } if err else None),
            "cache_pages": _cache_page_count(f.output_dir),
            "cache_usage": _cache_dir_usage(f.output_dir),
        })

    try:
        gen_total = dict(_metrics._gen_total)
        gen_failed = dict(_metrics._gen_failed)
    except Exception:
        gen_total, gen_failed = {}, {}

    try:
        import notify as _n2
        _unacked = _n2.unacked_count()
    except Exception:
        _unacked = 0

    return {
        "version": APP_VERSION,
        "git_commit": APP_GIT_COMMIT,
        "unacked": _unacked,
        "uptime_seconds": int(time.time() - _process_start_ts()),
        "uptime_text": _fmt_uptime(time.time() - _process_start_ts()),
        "checked_at": health.get("checked_at") or "尚未检测",
        "probe_fresh": probe_fresh,
        "probe_age_minutes": (int((time.time() - checked_ts_int) // 60) if checked_ts_int else None),
        "db_ok": bool((health.get("db") or {}).get("ok")) if health.get("db") else None,
        "services": services,
        "totals24h": {"total": stats["total"], "failed": stats["failed"]},
        "hourly": stats["hourly"],
        "daily": _daily_stats(),
        "errors": stats["errors"],
        "events": stats["events"],
        "metrics": {"generation": gen_total, "generation_failed": gen_failed},
        "history": _history_summary(),
        "system": _system_data(),
        "window_hours": _WINDOW_HOURS,
    }


def _system_data() -> dict:
    """R-15：宿主机运行状态（异常回落空结构；不含任何口令/环境变量/命令行）。"""
    try:
        import sysmon

        d = sysmon.collect()
        rows = sysmon.read_metrics(24)
        if len(rows) > 240:                      # 2000 点全量塞进 30s 轮询 JSON 太重，等距降采样
            step = len(rows) / 240.0
            rows = [rows[int(i * step)] for i in range(240)]
        d["trend"] = rows
    except Exception:
        d = {"ok": False, "cpu": {"percent": None, "cores": None, "level": "na"},
             "load": None, "mem": {"total_gb": None, "used_gb": None, "percent": None, "level": "na"},
             "disks": [], "proc": {}, "logs": {}, "levels": {}, "trend": [],
             "host_alert_enabled": False}
    d.pop("ts", None)
    return d


def _pct_txt(v) -> str:
    return f"{v}%" if v is not None else "—"

def _fmt_bytes(n) -> str:
    """字节数转人话：B / KB / MB / GB（保留 1 位小数）。None 或非法返回 —。"""
    try:
        v = float(n)
    except (TypeError, ValueError):
        return "—"
    if v < 0:
        return "—"
    if v < 1024:
        return f"{int(v)} B"
    for unit in ("KB", "MB", "GB"):
        v /= 1024.0
        if v < 1024 or unit == "GB":
            return f"{v:.1f} {unit}"
    return f"{v:.1f} GB"


def _system_trend_svg(rows: list) -> str:
    """近 24h CPU/内存/磁盘使用率折线（纯 SVG）。无数据返回空串。"""
    if not rows:
        return ""
    W, H, pl, pb, pt = 640, 150, 34, 18, 8
    ph = H - pb - pt
    n = len(rows)
    def _x(i):
        return pl + (W - pl - 6) * (i / max(n - 1, 1))
    def _y(v):
        return pt + ph * (1 - min(100.0, max(0.0, float(v))) / 100.0)
    grid = []
    for g in (0, 50, 100):
        y = _y(g)
        grid.append(f'<line x1="{pl}" y1="{y:.1f}" x2="{W - 4}" y2="{y:.1f}" class="grid-line" stroke-width="1"/>'
                    f'<text x="{pl - 4}" y="{y + 3:.1f}" class="axis-tx" text-anchor="end">{g}</text>')
    lines = []
    for key, cls in (("cpu", "ln-cpu"), ("mem", "ln-mem"), ("disk", "ln-disk")):
        pts = [(i, r.get(key)) for i, r in enumerate(rows) if r.get(key) is not None]
        if len(pts) < 1:
            continue
        if len(pts) == 1:
            x, v = _x(pts[0][0]), pts[0][1]
            lines.append(f'<circle cx="{x:.1f}" cy="{_y(v):.1f}" r="2.5" class="{cls}"/>')
        else:
            dstr = " ".join(f'{"M" if k == 0 else "L"}{_x(i):.1f},{_y(v):.1f}' for k, (i, v) in enumerate(pts))
            lines.append(f'<path d="{dstr}" class="spark {cls}" fill="none" stroke-width="1.8"/>')
    return (f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="近24小时宿主机使用率趋势">'
            f'{"".join(grid)}{"".join(lines)}</svg>')


def _system_card_html(data: dict) -> str:
    """大盘「服务器状态」卡片：4 个指标卡 + 进程/日志摘要 + 近 24h 趋势。"""
    sysd = data.get("system") or {}
    cpu = sysd.get("cpu") or {}
    mem = sysd.get("mem") or {}
    proc = sysd.get("proc") or {}
    logs = sysd.get("logs") or {}
    lv = sysd.get("levels") or {}
    def _cls(k):
        return {"ok": "ok", "warn": "warn", "bad": "bad"}.get(lv.get(k) or "", "muted")
    def _lab(k):
        return {"ok": "正常", "warn": "偏高", "bad": "告警"}.get(lv.get(k) or "", "—")
    disks = sysd.get("disks") or []
    if disks:
        d_lines = []
        for d in disks:
            mark = "bad" if d.get("low") else (d.get("level") if d.get("level") in ("ok", "warn", "bad") else "muted")
            extra = f' · 剩余 {escape(str(d.get("free_percent")))}%' if d.get("free_percent") is not None else ""
            d_lines.append(
                f'<div class="sysd"><span>{escape(str(d.get("name") or "磁盘"))} '
                f'<b class="{mark}">{_pct_txt(d.get("percent"))}</b>{escape(extra)}'
                f' <span class="muted">{escape(str(d.get("used_gb") if d.get("used_gb") is not None else "—"))}'
                f'/{escape(str(d.get("total_gb") if d.get("total_gb") is not None else "—"))} GB</span></span></div>')
        disks_html = "".join(d_lines)
    else:
        disks_html = '<div class="sysd"><span class="muted">暂无数据</span></div>'
    load = sysd.get("load")
    if isinstance(load, dict):
        load_txt = f'{load.get("avg1")} / {load.get("avg5")} / {load.get("avg15")}'
    else:
        load_txt = "不支持"
    cores = cpu.get("cores")
    cpu_d = f'{"%d 核" % cores if cores else "—"} · 1/5/15 负载 {escape(load_txt)}'
    mem_d = (f'{mem.get("used_gb")} / {mem.get("total_gb")} GB' if mem.get("total_gb") is not None else "暂无数据")
    disk_worst = max((d.get("percent") for d in disks if d.get("percent") is not None), default=None)
    proc_txt = (f'PID {escape(str(proc.get("pid") or "—"))} · Python {escape(str(proc.get("python") or "—"))}'
                f' · 线程 {escape(str(proc.get("threads") if proc.get("threads") is not None else "—"))}'
                f' · RSS {escape(str(proc.get("rss_mb") if proc.get("rss_mb") is not None else "N/A"))} MB'
                f' · 运行 {escape(str(proc.get("uptime_text") or "—"))}')
    host_txt = f'{proc.get("hostname") or "—"} · {proc.get("platform") or "—"}'
    log_txt = (f'日志目录 {escape(str(logs.get("total_mb") if logs.get("total_mb") is not None else "—"))} MB'
               f' · {escape(str(logs.get("files") if logs.get("files") is not None else "—"))} 个文件'
               f' · 最大 {escape(str(logs.get("largest") or "—"))}')
    trend = _system_trend_svg(sysd.get("trend") or [])
    trend_html = (
        f'<div class="card chart" style="margin-top:14px"><h3>近 24 小时宿主机使用率趋势 '
        f'<span class="legend"><span class="dot blue"></span>CPU　<span class="dot green"></span>内存　<span class="dot amber"></span>磁盘</span></h3>{trend}'
        f'<p class="hint" style="margin:6px 0 0">每轮探针追加一个采样点（logs/sys_metrics.jsonl，滚动保留 2000 行）。</p></div>'
    ) if trend else ""
    alert_note = ('宿主机阈值告警：<b class="ok">已开启</b>（CPU/内存/磁盘 ≥60% 或磁盘剩余 <10% 连续达阈值即告警，服务名 server）'
                  if sysd.get("host_alert_enabled") else '宿主机阈值告警：未开启（可在「告警 → 巡检配置」中打开）')
    return f"""
<div class="card" style="margin-top:16px"><h3>服务器状态（宿主机）</h3>
  <div class="sysgrid">
    <div class="kpi"><div class="k">CPU 使用率 <span class="muted">· {_lab("cpu")}</span></div>
      <div class="v {_cls("cpu")}">{_pct_txt(cpu.get("percent"))}</div><div class="d">{cpu_d}</div></div>
    <div class="kpi"><div class="k">内存使用率 <span class="muted">· {_lab("mem")}</span></div>
      <div class="v {_cls("mem")}">{_pct_txt(mem.get("percent"))}</div><div class="d">{escape(mem_d)}</div></div>
    <div class="kpi"><div class="k">磁盘使用率 <span class="muted">· {_lab("disk")}</span></div>
      <div class="v {_cls("disk")}">{_pct_txt(disk_worst)}</div><div class="d">{disks_html}</div></div>
    <div class="kpi"><div class="k">进程</div>
      <div class="v" style="font-size:19px">{escape(str(proc.get("uptime_text") or "—"))}</div><div class="d">{proc_txt}</div></div>
  </div>
  <p class="hint" style="margin:10px 0 0">主机 {escape(host_txt)} · {escape(log_txt)}</p>
  <p class="hint" style="margin:4px 0 0">{alert_note}</p>
</div>{trend_html}"""


# ============================ 页面渲染（统一外壳） ============================

_TAB_LABEL = {"dash": "大盘", "services": "服务目录", "logs": "日志审计", "alerts": "告警", "settings": "系统设置", "security": "异常请求"}

# 大盘服务卡排序权重：出问题的排前面，让运维第一眼看到异常。同级按 flows 注册顺序。
_SVC_STATE_RANK = {"bad": 0, "slow": 1, "none": 2, "ok": 3}

_CSS = """
:root{
  --primary:#2563eb;--primary-hover:#1d4ed8;--primary-pressed:#1e40af;--primary-soft:#eff6ff;--primary-border:#bfdbfe;--primary-ring:rgba(37,99,235,.16);
  --acc:#2563eb;--acc2:#38bdf8;
  --bg:#f5f5f7;--surface:#ffffff;--surface-2:#fbfbfd;--tx:#1d1d1f;--tx2:#3a3a3d;--muted:#6e6e73;--dim:#86868b;
  --line:#d2d2d7;--line-soft:#e8e8ed;--card-border:#eceff4;--card-hover-shadow:0 8px 24px rgba(15,23,42,.06);
  --ok:#16a34a;--ok-soft:#dcfce7;--ok-border:#86efac;
  --warn:#b45309;--warn-soft:#fef3c7;--warn-border:#fcd34d;
  --bad:#dc2626;--bad-soft:#fee2e2;--bad-border:#fca5a5;
  --gray:#64748b;--gray-soft:#f1f5f9;--gray-border:#cbd5e1;
  --banner-tx:#78350f;--banner-btn-bg:#f59e0b;
  --radius-sm:8px;--radius:12px;--radius-md:16px;--radius-lg:18px;
  --shadow-sm:0 1px 2px rgba(15,23,42,.05);--shadow-md:0 4px 12px rgba(15,23,42,.07);--shadow-lg:0 8px 24px rgba(15,23,42,.08);
  --grad-bar:linear-gradient(180deg,#2563eb,#38bdf8);
  --mono:ui-monospace,"SFMono-Regular",Consolas,"JetBrains Mono",Menlo,monospace;
  --sidebar-w:220px;--sidebar-cw:64px
}
[data-theme="dark"]{
  --bg:#1c1c1e;--surface:#2c2c2e;--surface-2:#262628;--tx:#f5f5f7;--tx2:#e3e3e5;--muted:#a1a1a6;--dim:#8e8e93;
  --line:#3a3a3c;--line-soft:#38383a;--card-border:#3a3a3c;--card-hover-shadow:0 8px 24px rgba(0,0,0,.5);
  --primary-soft:rgba(37,99,235,.2);--primary-border:rgba(96,165,250,.42);
  --ok:#4ade80;--ok-soft:rgba(34,197,94,.16);--ok-border:rgba(74,222,128,.4);
  --warn:#fbbf24;--warn-soft:rgba(245,158,11,.16);--warn-border:rgba(251,191,36,.4);
  --bad:#f87171;--bad-soft:rgba(239,68,68,.16);--bad-border:rgba(248,113,113,.42);
  --gray:#94a3b8;--gray-soft:rgba(148,163,184,.14);--gray-border:rgba(148,163,184,.32);
  --banner-tx:#fde68a;
  --shadow-sm:0 1px 2px rgba(0,0,0,.4);--shadow-md:0 4px 14px rgba(0,0,0,.45);--shadow-lg:0 10px 28px rgba(0,0,0,.5)
}
*{box-sizing:border-box}
html{color-scheme:light}
html[data-theme="dark"]{color-scheme:dark}
body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang SC","Microsoft YaHei","Segoe UI",sans-serif;color:var(--tx);background:var(--bg);min-height:100vh;line-height:1.55;font-size:14px}
a{color:var(--primary);text-decoration:none}
a:hover{color:var(--primary-hover)}
::-webkit-scrollbar{width:5px;height:5px}
::-webkit-scrollbar-thumb{background:var(--line);border-radius:3px}
::-webkit-scrollbar-thumb:hover{background:var(--muted)}
.app{display:flex;min-height:100vh}
.sidebar{width:var(--sidebar-w);flex:0 0 auto;background:var(--surface);border-right:1px solid var(--line-soft);display:flex;flex-direction:column;position:sticky;top:0;height:100vh;transition:width .18s ease;z-index:20}
.logo-area{display:flex;align-items:center;gap:10px;height:56px;padding:0 16px;border-bottom:1px solid var(--line-soft);overflow:hidden;white-space:nowrap}
.logo-badge{display:inline-flex;align-items:center;justify-content:center;width:32px;height:32px;flex:0 0 32px;border-radius:9px;font:800 12px/1 var(--mono);letter-spacing:.5px;color:#fff;background:linear-gradient(135deg,#2563eb,#38bdf8)}
.logo-text{font-weight:700;font-size:15px;color:var(--tx)}
.menu-list{display:flex;flex-direction:column;gap:4px;padding:12px 10px;flex:1}
.menu-item{position:relative;display:flex;align-items:center;gap:11px;padding:9px 12px;border-radius:7px;color:var(--tx2);font-size:14px;font-weight:500;transition:background .15s,color .15s;white-space:nowrap;overflow:hidden}
.mi-badge{margin-left:auto;min-width:18px;height:18px;padding:0 5px;border-radius:9px;background:var(--bad);color:#fff;font-size:11px;font-weight:700;line-height:1;display:inline-flex;align-items:center;justify-content:center;flex:0 0 auto}
.mi-badge[hidden]{display:none}
.collapsed .mi-badge{display:none}
.menu-item svg{flex:0 0 16px}
.menu-item:hover{background:var(--surface-2);color:var(--tx)}
.menu-item.on{background:var(--primary-soft);color:var(--primary);font-weight:600}
.side-foot{padding:12px 16px;border-top:1px solid var(--line-soft);font-size:12px;color:var(--dim);font-family:var(--mono);white-space:nowrap;overflow:hidden}
.collapsed .sidebar{width:var(--sidebar-cw)}
.collapsed .logo-text,.collapsed .mi-label,.collapsed .side-foot{display:none}
.collapsed .menu-item{justify-content:center;padding:9px 8px}
.collapsed .logo-area{justify-content:center;padding:0}
.main{flex:1;min-width:0;display:flex;flex-direction:column}
.topbar{position:sticky;top:0;z-index:15;height:56px;background:var(--surface);border-bottom:1px solid var(--line-soft);display:flex;align-items:center;gap:12px;padding:0 20px}
.icon-btn{display:inline-flex;align-items:center;justify-content:center;width:34px;height:34px;min-height:0;padding:0;border:1px solid var(--line-soft);border-radius:var(--radius-sm);background:var(--surface);color:var(--muted);cursor:pointer}
.icon-btn:hover{color:var(--primary);border-color:var(--primary-border);background:var(--primary-soft);box-shadow:none}
.crumb{font-size:15px;font-weight:600;color:var(--tx)}
.topbar .refresh{font-size:12px;color:var(--dim);font-family:var(--mono)}
.user{margin-left:auto;display:flex;gap:10px;align-items:center;font-size:13px;color:var(--muted)}
.user a{color:var(--primary);padding:5px 12px;border:1px solid var(--primary-border);border-radius:var(--radius-sm);background:var(--primary-soft);font-weight:500}
.user a:hover{background:var(--primary);color:#fff;border-color:var(--primary)}
.theme-btn{padding:5px 12px;min-height:0;font-size:12px;font-weight:600;background:var(--surface);color:var(--tx2);border:1px solid var(--line);border-radius:var(--radius-sm)}
.theme-btn:hover{color:var(--primary);border-color:var(--primary-border);background:var(--primary-soft);box-shadow:none}
.wrap{width:100%;max-width:1360px;margin:0 auto;padding:22px 24px 44px}
.card{background:var(--surface);border:1px solid var(--card-border);border-radius:var(--radius-md);padding:18px 20px;box-shadow:var(--shadow-sm);transition:box-shadow .18s ease}
.card:hover{box-shadow:var(--card-hover-shadow)}
.card h3{margin:0 0 12px;padding-left:10px;font-size:14px;font-weight:600;color:var(--tx);background:var(--grad-bar) left center/3px 14px no-repeat;display:flex;justify-content:space-between;align-items:center;gap:10px}
.kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin-bottom:16px}
.kpi{background:var(--surface);border:1px solid var(--card-border);border-radius:var(--radius-md);padding:15px 17px;box-shadow:var(--shadow-sm)}
.kpi .k{font-size:12px;color:var(--muted);letter-spacing:.3px}
.kpi .v{font-size:28px;font-weight:700;margin-top:6px;line-height:1.15;color:var(--tx);font-family:var(--mono);letter-spacing:-.5px}
.kpi .v small{font-size:12px;font-weight:500;color:var(--muted);font-family:inherit;letter-spacing:0}
.kpi .d{font-size:12px;color:var(--dim);margin-top:5px}
.ok{color:var(--ok)}.warn{color:var(--warn)}.bad{color:var(--bad)}.muted{color:var(--muted)}
.row2{display:grid;grid-template-columns:minmax(0,1.7fr) minmax(0,1fr);gap:14px;margin-bottom:16px}
.legend{font-size:12px;color:var(--muted);font-weight:500}
.dot{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:5px}
.dot.blue{background:var(--primary)}.dot.red{background:var(--bad)}
.chart svg{width:100%;height:auto;display:block}
.chart svg .grid-line{stroke:var(--line-soft)}
.chart svg .axis-tx{fill:var(--dim);font-size:11px}
.chart svg .bar-fail{fill:var(--bad)}
.chart svg .stop-a{stop-color:var(--primary)}
.chart svg .stop-b{stop-color:#60a5fa}
.dot.green{background:var(--ok)}.dot.amber{background:var(--warn)}
.sysgrid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px}
.sysd{font-size:12px;color:var(--tx2);line-height:1.7}
.kpi .v.ok{color:var(--ok)}.kpi .v.warn{color:var(--warn)}.kpi .v.bad{color:var(--bad)}.kpi .v.muted{color:var(--muted)}
.spark.ln-cpu{stroke:var(--primary)}.spark.ln-mem{stroke:var(--ok)}.spark.ln-disk{stroke:var(--warn)}
circle.ln-cpu{fill:var(--primary)}circle.ln-mem{fill:var(--ok)}circle.ln-disk{fill:var(--warn)}
@media (max-width:900px){.sysgrid{grid-template-columns:repeat(2,minmax(0,1fr))}}
.errrow{display:grid;grid-template-columns:118px 1fr 34px;gap:10px;align-items:center;font-size:12px;margin-bottom:10px;color:var(--tx2)}
.errrow b:last-child{font-family:var(--mono);color:var(--bad);text-align:right}
.bar{height:9px;background:var(--gray-soft);border-radius:5px;overflow:hidden}
.bar i{display:block;height:9px;border-radius:5px;background:linear-gradient(90deg,#ef4444,#f87171)}
.svcs{display:flex;flex-wrap:wrap;gap:14px;margin-bottom:16px}
.svcs>*{flex:1 1 260px;min-width:0;max-width:420px}
.svc{display:flex;flex-direction:column;color:inherit;background:var(--surface);border:1px solid var(--card-border);border-radius:var(--radius-md);padding:17px;transition:border-color .18s,box-shadow .18s,transform .18s;box-shadow:var(--shadow-sm)}
.svc .pill{align-self:flex-start}
.svc .acts{margin-top:auto;padding-top:13px;display:flex;flex-direction:column;gap:6px}
.svc .acts form{margin:0}
.svc .acts button{width:100%}
.sechd{display:flex;align-items:center;gap:10px;margin:0 0 12px;font-size:13px;font-weight:600;color:var(--tx);flex-wrap:wrap}
.sechd .line{flex:1;height:1px;min-width:16px;background:var(--line-soft)}
.mstats{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin:2px 0 0}
.mstats>div{font-size:12px;color:var(--muted)}
.mstats b{display:block;font-size:19px;font-weight:700;line-height:1.25;letter-spacing:-.5px;margin-bottom:3px;color:var(--tx);font-family:var(--mono);overflow-wrap:anywhere}
.mstats b.ok{color:var(--ok)}.mstats b.bad{color:var(--bad)}.mstats b.warn{color:var(--warn)}
.svc:hover{border-color:var(--primary-border);transform:translateY(-1px);box-shadow:var(--card-hover-shadow);color:inherit}
.svc .t{font-size:15px;font-weight:600;margin:0 0 10px;color:var(--tx)}
.svc .t a{color:var(--tx)}.svc .t a:hover{color:var(--primary)}
.pill{display:inline-flex;align-items:center;gap:5px;font-size:12px;font-weight:600;border-radius:999px;padding:3px 11px;margin-bottom:11px;border:1px solid transparent}
.pill.ok{background:var(--ok-soft);color:var(--ok);border-color:var(--ok-border)}
.pill.slow{background:var(--warn-soft);color:var(--warn);border-color:var(--warn-border)}
.pill.bad{background:var(--bad-soft);color:var(--bad);border-color:var(--bad-border)}
.pill.none{background:var(--gray-soft);color:var(--gray);border-color:var(--gray-border)}
.svc .m{font-size:12px;color:var(--muted);margin:0 0 5px}
.svc .m + .m{color:var(--tx2)}
.svc .route{font-size:12px;color:var(--dim);margin:10px 0 0;word-break:break-all;font-family:var(--mono)}
.errbox{background:var(--bad-soft);border:1px solid var(--bad-border);border-radius:var(--radius-sm);padding:10px 12px;margin-top:11px;font-size:12px;color:var(--bad);line-height:1.7;word-break:break-word}
.event{font-size:12px;margin:0 0 8px;padding-bottom:8px;border-bottom:1px dashed var(--line-soft);line-height:1.65;color:var(--tx2)}
.event:last-of-type{border-bottom:0}
.tbl-wrap{background:var(--surface);border:1px solid var(--card-border);border-radius:var(--radius-md);overflow-x:auto;margin-top:12px;box-shadow:var(--shadow-sm)}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:10px 12px;border-bottom:1px solid var(--line-soft);text-align:left;vertical-align:top}
th{background:var(--surface-2);color:var(--muted);font-weight:600;font-size:12px;letter-spacing:.3px;white-space:nowrap}
tbody tr:nth-child(even){background:var(--surface-2)}
tbody tr:hover{background:var(--primary-soft)}
tbody tr:last-child td{border-bottom:0}
td.empty{text-align:center;color:var(--dim);padding:24px}
.tag{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:600;border:1px solid transparent}
.tag.ok{background:var(--ok-soft);color:var(--ok);border-color:var(--ok-border)}
.tag.warn{background:var(--warn-soft);color:var(--warn);border-color:var(--warn-border)}
.tag.err{background:var(--bad-soft);color:var(--bad);border-color:var(--bad-border)}
.stats{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:12px;margin:14px 0}
.stats .kpi .v{font-size:22px}
.flt{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-top:14px}
input,select,button{padding:9px 12px;border:1px solid var(--line);border-radius:var(--radius-sm);font-size:13px;background:var(--surface);color:var(--tx);outline:none;min-height:36px;font-family:inherit;transition:border-color .15s,box-shadow .15s}
input:focus,select:focus{border-color:var(--primary);box-shadow:0 0 0 3px var(--primary-ring)}
input::placeholder{color:var(--dim)}
select option{background:var(--surface);color:var(--tx)}
button{background:var(--primary);color:#fff;border-color:transparent;font-weight:600;cursor:pointer}
button:hover{background:var(--primary-hover);box-shadow:var(--shadow-sm)}
button.mini,a.mini{padding:5px 12px;font-size:12px;min-height:0;border-radius:var(--radius-sm)}
a.mini{display:inline-block;background:var(--primary-soft);color:var(--primary);border:1px solid var(--primary-border);font-weight:600;line-height:1.6}
a.mini.on{background:var(--primary);color:#fff;border-color:var(--primary)}
a.mini:hover{background:var(--primary);color:#fff;border-color:var(--primary)}
label.f{display:block;font-size:13px;font-weight:600;margin:16px 0 7px;color:var(--tx2);letter-spacing:.2px}
.alcfg{display:block;max-width:640px}
.alcfg .f{display:block;margin:12px 0 6px}
.alcfg label.f input{margin-right:8px}
.alcfg input[type=text]{width:100%}
.alcfg button{margin-top:16px;padding:10px 18px}
form.stack input{width:100%}
form.stack button{width:100%;margin-top:18px;padding:11px}
textarea{padding:9px 12px;border:1px solid var(--line);border-radius:var(--radius-sm);font-size:13px;background:var(--surface);color:var(--tx);outline:none;font-family:inherit;line-height:1.6;width:100%}
textarea:focus{border-color:var(--primary);box-shadow:0 0 0 3px var(--primary-ring)}
textarea.mono{font-family:var(--mono);font-size:12px}
.cfggrid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px;margin-bottom:16px}
.cfggrid .card{margin:0}
.cfgrow{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px 14px}
.cfgrow .full{grid-column:1/-1}
.cfgrow label{font-size:12px;color:var(--muted);display:block;margin-bottom:4px}
.cfgrow input[type=text],.cfgrow input[type=number],.cfgrow input[type=time]{width:100%}
.cfgrow .chk{display:flex;align-items:center;gap:7px;font-size:13px;color:var(--tx2);margin:0;min-height:36px}
.cfgrow .chk input{width:15px;height:15px;min-height:0;padding:0;accent-color:var(--primary)}
.readonly{font-size:12px;color:var(--muted);line-height:1.8;margin:0 0 10px}
.readonly code{font-size:11.5px}
.preview{background:var(--surface-2);border:1px dashed var(--line);border-radius:var(--radius-sm);padding:10px 12px;font-size:12.5px;color:var(--tx2);white-space:pre-wrap;word-break:break-word;margin:10px 0 0;font-family:inherit}
.pre{font-family:var(--mono);font-size:12px;white-space:pre-wrap;word-break:break-all;background:var(--surface-2);border:1px solid var(--line-soft);border-radius:var(--radius-sm);padding:12px;max-height:260px;overflow:auto;margin:0}
.tplvars{font-size:12px;color:var(--dim);margin:6px 0 0;line-height:1.7}
.tplvars code{margin-right:4px}
.tpl-act{display:flex;gap:10px;align-items:center;margin-top:12px;flex-wrap:wrap}
.tpl-act button,.cfgrow button{padding:8px 16px;min-height:0}
a.mini.danger{background:var(--bad-soft);color:var(--bad);border-color:var(--bad-border)}
a.mini.danger:hover{background:var(--bad);color:#fff;border-color:var(--bad)}
.hint{font-size:12px;color:var(--dim);margin-top:14px;line-height:1.75}
.banner{background:var(--warn-soft);border:1px solid var(--warn-border);color:var(--banner-tx);border-radius:var(--radius);padding:11px 16px;margin-bottom:14px;font-size:13px;font-weight:600;display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
.banner a{background:var(--banner-btn-bg);color:#1f1300;border-radius:var(--radius-sm);padding:6px 14px;font-weight:700;white-space:nowrap}
.cfgtbl code{word-break:break-all}
[id^="set-"]{scroll-margin-top:72px}
.setnav{margin-bottom:14px}
.setnav a{padding:4px 11px;font-size:12px}
.card h3 span{display:inline-flex;gap:6px;align-items:center;font-weight:500}
.audit-ev{font-weight:600;color:var(--tx)}
.audit-ok{color:var(--ok)}.audit-bad{color:var(--bad)}
.msg{padding:10px 13px;border-radius:var(--radius-sm);font-size:13px;margin-top:14px;font-weight:600}
.msg.err{background:var(--bad-soft);color:var(--bad);border:1px solid var(--bad-border)}
.msg.ok{background:var(--ok-soft);color:var(--ok);border:1px solid var(--ok-border)}
code{background:var(--primary-soft);border:1px solid var(--primary-border);color:var(--primary);border-radius:5px;padding:1px 6px;font-size:12px;font-family:var(--mono)}
.foot{margin-top:26px;padding:12px 4px 0;border-top:1px solid var(--line-soft);font-size:12px;color:var(--dim);display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap;font-family:var(--mono)}
.foot code{font-size:12px}
.subtabs{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:16px;border-bottom:1px solid var(--line-soft);padding-bottom:10px}
.subtabs a{padding:6px 14px;border-radius:7px;font-size:13px;font-weight:500;color:var(--muted);border:1px solid transparent}
.subtabs a:hover{background:var(--surface);color:var(--tx);border-color:var(--line-soft)}
.subtabs a.on{background:var(--primary-soft);color:var(--primary);border-color:var(--primary-border);font-weight:600}
.nav-mask{display:none}
.login-split{display:flex;width:100%;min-height:100vh}
.login-hero{flex:1;display:flex;flex-direction:column;justify-content:center;padding:52px 56px;background:linear-gradient(135deg,#1e40af,#2563eb 55%,#0ea5e9);color:#fff;position:relative;overflow:hidden}
.login-hero::after{content:"";position:absolute;right:-120px;bottom:-120px;width:360px;height:360px;border-radius:50%;background:radial-gradient(circle,rgba(255,255,255,.18),transparent 70%)}
.brand-lg{display:flex;align-items:center;gap:12px;font-size:22px;font-weight:700;letter-spacing:.3px}
.brand-lg .logo-badge{background:rgba(255,255,255,.18);border:1px solid rgba(255,255,255,.4);color:#fff}
.hero-sub{margin:14px 0 26px;font-size:14px;opacity:.9;line-height:1.8}
.hero-points{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:12px;font-size:13px;opacity:.95;position:relative;z-index:1}
.hero-points li{padding-left:20px;position:relative;line-height:1.7}
.hero-points li::before{content:"";position:absolute;left:0;top:8px;width:7px;height:7px;border-radius:50%;background:#fff;opacity:.85}
.hero-points code{background:rgba(255,255,255,.16);border-color:rgba(255,255,255,.3);color:#fff}
.hero-foot{margin-top:34px;font-size:12px;opacity:.75;font-family:var(--mono)}
.login-panel{flex:0 0 480px;display:flex;align-items:center;justify-content:center;padding:32px 24px;background:var(--bg)}
.login-card{width:100%;max-width:400px;background:var(--surface);border:1px solid var(--card-border);border-radius:var(--radius-lg);padding:30px 28px;box-shadow:var(--shadow-lg)}
.login-card h2{margin:0 0 6px;font-size:20px;letter-spacing:.3px;color:var(--tx);display:flex;align-items:center;gap:10px}
.login-card h2::before{content:"";width:4px;height:20px;border-radius:2px;background:var(--grad-bar)}
.login-card .sub{font-size:13px;color:var(--muted);margin:0 0 20px;line-height:1.7}
.login-card button[type=submit]{width:100%;margin-top:18px;padding:11px}
.chk{display:flex;align-items:center;gap:9px;font-size:13px;color:var(--muted);margin-top:16px}
.chk input{accent-color:var(--primary);width:15px;height:15px;padding:0;min-height:0}
@media (max-width:860px){
  .kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.row2{grid-template-columns:1fr}.stats{grid-template-columns:repeat(2,minmax(0,1fr))}
  .svcs>*{flex-basis:100%;max-width:none}
  .sidebar{position:fixed;left:0;top:0;transform:translateX(-100%);transition:transform .2s ease;box-shadow:var(--shadow-lg)}
  .nav-open .sidebar{transform:none}
  .nav-open .nav-mask{display:block;position:fixed;inset:0;background:rgba(0,0,0,.32);z-index:18}
  .topbar{padding:0 12px}.wrap{padding:16px 12px 32px}
  .login-split{flex-direction:column}.login-hero{flex:none;padding:28px 24px}.login-panel{flex:none;padding:24px 16px}
}
"""

_THEME_BOOT_JS = """<script>
(function(){
  try{
    if(localStorage.getItem('oa_theme')==='dark')document.documentElement.setAttribute('data-theme','dark');
    if(localStorage.getItem('oa_sidebar')==='1')document.addEventListener('DOMContentLoaded',function(){document.body.classList.add('collapsed');});
  }catch(e){}
  window._toggleTheme=function(){
    var d=document.documentElement.getAttribute('data-theme')==='dark';
    if(d){document.documentElement.removeAttribute('data-theme');}else{document.documentElement.setAttribute('data-theme','dark');}
    try{localStorage.setItem('oa_theme',d?'light':'dark');}catch(e){}
    var b=document.getElementById('themeBtn');if(b){b.textContent=d?'深色':'浅色';}
  };
  window._toggleSide=function(){
    if(window.innerWidth<=860){document.body.classList.toggle('nav-open');return;}
    var c=document.body.classList.toggle('collapsed');
    try{localStorage.setItem('oa_sidebar',c?'1':'0');}catch(e){}
  };
  window._closeNav=function(){document.body.classList.remove('nav-open');};
  document.addEventListener('DOMContentLoaded',function(){
    var d=document.documentElement.getAttribute('data-theme')==='dark';
    var b=document.getElementById('themeBtn');if(b){b.textContent=d?'浅色':'深色';}
  });
})();
</script>"""

_NAV_ICONS = {
    "dash": '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="2" width="5" height="5" rx="1"/><rect x="9" y="2" width="5" height="5" rx="1"/><rect x="2" y="9" width="5" height="5" rx="1"/><rect x="9" y="9" width="5" height="5" rx="1"/></svg>',
    "services": '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 4h10M3 8h10M3 12h10"/></svg>',
    "logs": '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 2h5l3 3v9H4z"/><path d="M7 7h4M7 10h4"/></svg>',
    "alerts": '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 2l6 11H2z"/><path d="M8 6v3M8 11.3v.4"/></svg>',
    "settings": '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="8" r="2.2"/><path d="M8 1.5v2M8 12.5v2M1.5 8h2M12.5 8h2M3.4 3.4l1.4 1.4M11.2 11.2l1.4 1.4M3.4 12.6l1.4-1.4M11.2 4.8l1.4-1.4"/></svg>',
    "security": '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 1.5L2.5 4v4c0 3.5 2.5 6 5.5 7 3-1 5.5-3.5 5.5-7V4z"/></svg>',
}


def _shell_html(active: str, body: str, script: str = "") -> str:
    """统一后台外壳（R-12）：顶栏 + 左侧可折叠导航（全部指向 /admin/login?tab=*），浅/深双主题。"""
    logged = is_authenticated()
    try:
        import notify as _n
        _unacked = _n.unacked_count()
    except Exception:
        _unacked = 0
    _badge = (f'<span class="mi-badge" id="navAlertsBadge" title="{_unacked} 条未确认告警"'
              + (' hidden' if _unacked <= 0 else '') + f'>{_unacked if _unacked < 100 else "99+"}</span>')
    nav_items = "".join(
        f'<a class="menu-item{" on" if t == active else ""}" href="/admin/login?tab={t}" title="{_TAB_LABEL[t]}"'
        + (' aria-current="page"' if t == active else "")
        + f'>{_NAV_ICONS[t]}<span class="mi-label">{_TAB_LABEL[t]}</span>'
        + (_badge if t == "alerts" else "") + '</a>'
        for t in TABS
    )
    user_html = (
        '<span>已登录</span><a href="/admin/logout">退出</a>'
        if logged else '<span>内网直通（免登录）</span>'
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<meta name="robots" content="noindex,nofollow" />
<title>{_TAB_LABEL.get(active, '运维后台')} · OA 协同服务运维后台</title>
{_THEME_BOOT_JS}<style>{_CSS}</style></head>
<body>
<div class="app">
  <aside class="sidebar" aria-label="侧边导航">
    <div class="logo-area"><span class="logo-badge">OA</span><span class="logo-text">运维后台</span></div>
    <nav class="menu-list" aria-label="主导航">{nav_items}</nav>
    <div class="side-foot">v{escape(APP_VERSION)}</div>
  </aside>
  <div class="nav-mask" onclick="_closeNav()"></div>
  <div class="main">
    <header class="topbar">
      <button class="icon-btn" type="button" aria-label="折叠侧栏" title="折叠侧栏" onclick="_toggleSide()">
        <svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true"><path d="M2 4h12M2 8h12M2 12h12"/></svg>
      </button>
      <span class="crumb">{_TAB_LABEL.get(active, '运维后台')}</span>
      <span class="refresh" id="refreshedAt"></span>
      <div class="user">{user_html}
        <button class="theme-btn" id="themeBtn" type="button" aria-label="切换主题" onclick="_toggleTheme()">深色</button>
      </div>
    </header>
    <main class="wrap">
      {body}
      <div class="foot"><span>v{escape(APP_VERSION)} · commit <code>{escape(APP_GIT_COMMIT)}</code></span><span>By：{escape(APP_AUTHOR)} 制作 · {escape(_foot_deploy_text())}</span></div>
    </main>
  </div>
</div>
{script}
</body></html>"""


def render_login_page(next_path: str, msg: str = "", msg_kind: str = "err") -> str:
    """未登录时的登录页（R-12 左右分屏，与主界面共用双主题 token）。"""
    msg_html = f'<div class="msg {escape(msg_kind)}">{escape(msg)}</div>' if msg else ""
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<meta name="robots" content="noindex,nofollow" />
<title>运维后台登录 · OA 协同服务</title>
{_THEME_BOOT_JS}<style>{_CSS}</style></head>
<body>
<div class="login-split">
  <section class="login-hero">
    <div class="brand-lg"><span class="logo-badge">OA</span> OA 协同服务运维后台</div>
    <p class="hero-sub">泛微 E9 接口监控 · 探针健康 · 告警值守 · 审计留痕</p>
    <ul class="hero-points">
      <li>统一入口 <code>/admin/login</code>，一处看全量 API 状态</li>
      <li>探针每轮自动巡检，异常经 OA 消息通道通知</li>
      <li>所有写操作留审计，口令不落页面</li>
    </ul>
    <div class="hero-foot">v{escape(APP_VERSION)} · By：{escape(APP_AUTHOR)} 制作 · 内网运维专用</div>
  </section>
  <section class="login-panel">
    <div class="login-card">
      <h2>后台登录中心</h2>
      <p class="sub">登录后可查看 API 大盘、服务目录、探针健康与访问日志。凭证为 .env 中 EXIT_PERMIT_API_TOKEN。</p>
      <form method="post" action="/admin/login">
        <input type="hidden" name="next" value="{escape(next_path)}" />
        <label class="f" for="token">后台登录口令</label>
        <input type="password" name="token" id="token" placeholder="EXIT_PERMIT_API_TOKEN" autocomplete="current-password" autofocus style="width:100%" />
        <label class="chk"><input type="checkbox" name="remember" value="1" /> 7 天内记住我（本机浏览器）</label>
        <button type="submit" style="width:100%;margin-top:16px">登录</button>
        {msg_html}
      </form>
      <p class="hint">仅限本公司运维与系统管理员使用。连续输错将被限流，登录与改密行为会写入审计日志（logs/admin_auth.jsonl）。</p>
    </div>
  </section>
</div>
</body></html>"""


def _trend_svg(hourly: list, aria: str = "近24小时调用趋势") -> str:
    """调用趋势柱状图：成功蓝柱，失败红段叠顶部（纯 SVG，不引图表库）。24h 与 7d 共用。"""
    peak = max([h["ok"] + h["fail"] for h in hourly] + [1])
    W, H, pad_l, pad_b, pad_t = 560, 152, 26, 18, 8
    plot_h = H - pad_b - pad_t
    slot = (W - pad_l - 4) / max(len(hourly), 1)
    bw = max(4, min(16, slot * 0.55))
    bars, grid = [], []
    for gy in (0, 1 / 3, 2 / 3, 1):
        y = pad_t + plot_h * gy
        grid.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{W - 4}" y2="{y:.1f}" class="grid-line" stroke-width="1"/>')
    for i, h in enumerate(hourly):
        x = pad_l + slot * i + (slot - bw) / 2
        total = h["ok"] + h["fail"]
        bar_h = plot_h * total / peak
        ok_h = plot_h * h["ok"] / peak
        fail_h = bar_h - ok_h
        base_y = pad_t + plot_h
        if ok_h > 0:
            bars.append(f'<rect x="{x:.1f}" y="{base_y - ok_h:.1f}" width="{bw:.1f}" height="{ok_h:.1f}" rx="2" fill="url(#okGrad)"/>')
        if fail_h > 0:
            bars.append(f'<rect x="{x:.1f}" y="{base_y - bar_h:.1f}" width="{bw:.1f}" height="{max(fail_h, 2):.1f}" rx="2" class="bar-fail"/>')
    labels = []
    step = 1 if len(hourly) <= 8 else max(len(hourly) // 5, 1)
    for i in range(0, len(hourly), step):
        x = pad_l + slot * i + slot / 2
        labels.append(f'<text x="{x:.1f}" y="{H - 4}" class="axis-tx" text-anchor="middle">{escape(hourly[i]["label"])}</text>')
    defs = '<defs><linearGradient id="okGrad" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" class="stop-b"/><stop offset="100%" class="stop-a"/></linearGradient></defs>'
    return f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{escape(aria)}">{defs}{"".join(grid)}{"".join(bars)}{"".join(labels)}</svg>'


def _stale_banner(data: dict) -> str:
    """探针缓存过期（超过 PROBE_INTERVAL 或从未检测）时的黄色警示条；新鲜时返回空串。"""
    if data.get("probe_fresh"):
        return ""
    age = data.get("probe_age_minutes")
    age_txt = f"已过期 {age} 分钟" if isinstance(age, int) and age > 0 else "尚未检测"
    return (
        f'<div class="banner"><span>⚠ 探针数据{escape(age_txt)}'
        f'（上次检测 {escape(str(data.get("checked_at") or "尚未检测"))}）· 服务卡状态可能是旧的</span>'
        f'<a href="/admin/login?tab=dash&probe=1">立即检测</a></div>'
    )


def _dash_controls_html(checked_at: str) -> str:
    """大盘顶栏：立即检测（P0-2 手动跑一轮探针）+ 告警静默窗口（P0-1 一键静默/取消）。"""
    import notify

    m = notify.get_mute()
    if m["active"]:
        reason = f' · 原因：{escape(m["reason"])}' if m["reason"] else ""
        mute_part = (
            f'<span class="tag warn">告警静默中</span>'
            f'<span class="hint" style="margin:0">至 {escape(m["until_text"])}（剩余 {escape(m["left_text"])}'
            f'，操作人 {escape(m["operator"] or "—")}{reason}）· 期间告警照常记录但不发 OA 消息</span>'
            f'<form method="post" action="/admin/alerts/mute" style="display:inline;margin:0">'
            f'<input type="hidden" name="action" value="cancel" />'
            f'<input type="hidden" name="next" value="dash" />'
            f'<button type="submit" class="mini">取消静默</button></form>'
        )
    else:
        opts = "".join(
            f'<option value="{mins}">{label}</option>'
            for mins, label in ((30, "静默 30 分钟"), (60, "静默 1 小时"), (120, "静默 2 小时"))
        )
        mute_part = (
            f'<form method="post" action="/admin/alerts/mute" style="display:inline-flex;gap:8px;align-items:center;margin:0">'
            f'<input type="hidden" name="action" value="mute" />'
            f'<input type="hidden" name="next" value="dash" />'
            f'<span class="hint" style="margin:0">告警静默：</span>'
            f'<select name="minutes" aria-label="静默时长">{opts}</select>'
            f'<input type="text" name="reason" maxlength="100" placeholder="原因（选填）" aria-label="静默原因" style="width:150px" />'
            f'<button type="submit" class="mini">开启静默</button></form>'
        )
    return (
        f'<div class="card" style="margin-bottom:12px;padding:12px 18px;display:flex;gap:12px;align-items:center;flex-wrap:wrap">'
        f'<a class="mini" href="/admin/login?tab=dash&probe=1" style="padding:7px 14px">立即检测</a>'
        f'<span class="hint" style="margin:0">手动跑一轮探针并刷新大盘（上次检测 {escape(str(checked_at or "尚未检测"))}'
        f' · 每 {max(PROBE_INTERVAL // 60, 1)} 分钟自动一轮）</span>'
        f'<span style="flex:1"></span>{mute_part}</div>'
    )


def _render_dash(data: dict, frag: bool = False) -> str:
    """大盘页签。frag=True 只返还 #dashRoot 的内容（30s 异步局部刷新用，不带外壳）。"""
    stale_html = _stale_banner(data)
    clean_msg = ""
    if not frag:
        _msgs = []
        if request.args.get("clean_done"):
            _msgs.append(("ok", f'已清空流程 {request.args.get("clean_done")} 的 {request.args.get("clean_n", "0")} 个缓存页'))
        if request.args.get("clean_err"):
            _msgs.append(("err", f'清空缓存失败：{request.args.get("clean_err")}'))
        if request.args.get("exp_done"):
            _msgs.append(("ok", f'已清理流程 {request.args.get("exp_done")} 的 {request.args.get("exp_n", "0")} 个过期缓存页'))
        if request.args.get("exp_err"):
            _msgs.append(("err", f'清理过期缓存失败：{request.args.get("exp_err")}'))
        clean_msg = "".join(f'<div class="msg {k}">{escape(v)}</div>' for k, v in _msgs)
    total24 = data["totals24h"]["total"]
    failed24 = data["totals24h"]["failed"]
    rate24 = round((total24 - failed24) * 100.0 / total24, 1) if total24 else None
    db_ok = data["db_ok"]
    db_txt = "正常" if db_ok else ("异常" if db_ok is False else "无数据")
    db_cls = "ok" if db_ok else ("bad" if db_ok is False else "muted")
    probe_db = (load_cached() or {}).get("db") or {}
    db_ms = probe_db.get("ms")
    fail_cls = "bad" if failed24 else "ok"
    trend_7d = request.args.get("trend") == "7d"
    trend_24_lnk = '<a class="mini%s" href="/admin/login?tab=dash">24 小时</a>' % ("" if trend_7d else " on")
    trend_7d_lnk = '<a class="mini%s" href="/admin/login?tab=dash&trend=7d">7 天</a>' % (" on" if trend_7d else "")
    trend_html = (_trend_svg(data.get("daily") or [], "近7天调用趋势") if trend_7d
                  else _trend_svg(data["hourly"]))

    errors = data["errors"] or []
    err_max = max([e["count"] for e in errors] + [1])
    if errors:
        err_rows = "".join(
            f'<div class="errrow"><span><b>{e["code"]}</b> {escape(e["label"])}</span>'
            f'<div class="bar"><i style="width:{round(e["count"] * 100 / err_max)}%"></i></div>'
            f'<b>{e["count"]}</b></div>'
            for e in errors
        )
    else:
        err_rows = '<p class="hint" style="margin:0">近 24 小时没有失败请求。点下方服务卡可下钻到该接口日志。</p>'

    svc_cards = []
    # 运维视角：挂了的先看。bad > slow > 未探针 > 正常，同级保持注册表顺序。
    for s in sorted(data["services"], key=lambda x: _SVC_STATE_RANK.get(x["state"], 9)):
        st = s["stats24h"]
        rate_txt = f'{st["success_rate"]}%' if st["success_rate"] is not None else "—"
        state = s["state"]
        label = {"ok": "正常", "slow": "需关注", "bad": "异常", "none": "未探针"}[state]
        note = ""
        if state == "bad":
            p = s["probe"] or {}
            bits = []
            if p.get("code"):
                bits.append(f'错误码 {escape(str(p["code"]))}' + (f'：{escape(str(p.get("hint") or ""))}' if p.get("hint") else ""))
            if p.get("stage"):
                bits.append(f'阶段 {escape(str(p["stage"]))}')
            if p.get("detail"):
                bits.append(escape(str(p["detail"])))
            note = f'<div class="errbox">探针异常：{" · ".join(bits) if bits else escape(str(p.get("msg") or "见日志审计"))}</div>'
        elif s.get("last_error"):
            le = s["last_error"]
            note = f'<div class="errbox">最近错误 {escape(str(le.get("timestamp") or ""))}：{escape(str(le.get("msg") or le.get("error_detail") or ""))}</div>'
        _confirm = f"确认清空「{s['name']}」的 {s['cache_pages']} 个缓存页？清空后下次访问会重新查库生成。"
        _usage = s.get("cache_usage") or {}
        _keep_days = int(_usage.get("keep_days") or _config.SPA_CACHE_KEEP_DAYS)
        _expired = int(_usage.get("expired") or 0)
        _exp_confirm = (f"确认清理「{s['name']}」超 {_keep_days} 天的 {_expired} 个历史页？"
                        f"清空后下次访问会重新查库生成。")
        svc_cards.append(
            f'<div class="svc">'
            f'<p class="t"><a href="/admin/login?tab=logs&path={escape(s["route"])}">{escape(s["tag"])} · {escape(s["name"])}</a></p>'
            f'<span class="pill {state}">● {label}</span>'
            f'<p class="m">成功率 {rate_txt} · 平均 {st["avg_ms"]} ms</p>'
            f'<p class="m">近 24h {st["total"]} 次 · 缓存页 {s["cache_pages"]}（{_fmt_bytes(_usage.get("bytes"))}）'
            f' · 过期 {_expired}</p>'
            f'<p class="route">{escape(s["route"])}</p>{note}'
            f'<div class="acts">'
            f'<form method="post" action="/admin/cache/clean" '
            f'onsubmit="return confirm(\'{escape(_confirm, quote=True)}\')">'
            f'<input type="hidden" name="tag" value="{escape(s["tag"])}" />'
            f'<input type="hidden" name="dir" value="{escape(s["dir_name"])}" />'
            f'<button class="mini" type="submit">清空缓存</button></form>'
            f'<form method="post" action="/admin/cache/clean_expired" '
            f'onsubmit="return confirm(\'{escape(_exp_confirm, quote=True)}\')">'
            f'<input type="hidden" name="tag" value="{escape(s["tag"])}" />'
            f'<input type="hidden" name="dir" value="{escape(s["dir_name"])}" />'
            f'<button class="mini" type="submit">清理过期（&gt;{_keep_days} 天）</button></form>'
            f'</div></div>'
        )
    svc_html = "".join(svc_cards) if svc_cards else '<div class="card">注册表里还没有任何流程。新增流程请在 flows.py 加一行定义。</div>'

    events = data["events"] or []
    if events:
        ev_html = "".join(
            f'<p class="event"><span class="bad">{e["status_code"]}</span> · '
            f'{escape(e["tag"] + " " + e["name"]) if e["tag"] else escape(e["name"])} · '
            f'<span class="muted">{escape(e["timestamp"])}</span>'
            + (f'<br><span class="muted">{escape(e["msg"] or e["error_stage"] or "")}</span>' if (e["msg"] or e["error_stage"]) else "")
            + '</p>'
            for e in events
        )
    else:
        ev_html = '<p class="hint" style="margin:0">近 24 小时没有异常事件，探针与生成链路正常。</p>'

    hs = data.get("history") or {}
    if hs.get("rounds"):
        rate_txt = f'{hs["rate"]}%' if hs.get("rate") is not None else "—"
        _rate_cls = ("ok" if (hs.get("rate") or 0) >= 99 else "warn"
                     if (hs.get("rate") or 0) >= 90 else "bad")
        _streak = int(hs.get("fail_streak") or 0)
        hist_html = (
            f'<div class="card"><h3>探针历史（近 10 轮）'
            f'<span class="legend"><a href="/admin/login?tab=alerts&sub=history">全部历史</a></span></h3>'
            f'<div class="mstats">'
            f'<div><b class="{_rate_cls}">{escape(rate_txt)}</b>可用率</div>'
            f'<div><b class="{"bad" if _streak else "ok"}">{_streak}</b>连续失败</div>'
            f'<div><b style="font-size:13px;font-weight:600;font-family:inherit">'
            f'{escape(str(hs.get("last_recover") or "—"))}</b>最近恢复</div>'
            f'</div></div>'
        )
    else:
        hist_html = ('<div class="card"><h3>探针历史（近 10 轮）</h3>'
                     '<p class="hint" style="margin:0">暂无历史（探针尚未跑过）</p></div>')

    n_bad = sum(1 for s in data["services"] if s["state"] == "bad")
    n_slow = sum(1 for s in data["services"] if s["state"] == "slow")
    if n_bad:
        svc_badge = f'<span class="pill bad" style="margin:0">{n_bad} 个异常</span>'
    elif n_slow:
        svc_badge = f'<span class="pill slow" style="margin:0">{n_slow} 个需关注</span>'
    elif data["services"]:
        svc_badge = '<span class="pill ok" style="margin:0">全部正常</span>'
    else:
        svc_badge = ""
    ev_badge = (f'<span class="legend">{len(events)} 条 · 近 24 小时</span>' if events
                else '<span class="legend">近 24 小时无异常</span>')

    body = f"""
{stale_html}{clean_msg}{_dash_controls_html(data.get("checked_at") or "")}
<div class="kpis">
  <div class="kpi"><div class="k">注册 API 服务</div><div class="v">{len(data['services'])} <small>个流程</small></div><div class="d">flows 注册表</div></div>
  <div class="kpi"><div class="k">数据库探针</div><div class="v {db_cls}">{db_txt}</div><div class="d">{escape(str(db_ms) + ' ms' if db_ms is not None else '上次检测 ' + str(data['checked_at']))}</div></div>
  <div class="kpi"><div class="k">近 24 小时调用</div><div class="v">{total24}</div><div class="d">成功率 {str(rate24) + '%' if rate24 is not None else '—'}</div></div>
  <div class="kpi"><div class="k">近 24 小时失败</div><div class="v {fail_cls}">{failed24}</div><div class="d">进程运行 {escape(data['uptime_text'])}</div></div>
</div>
<div class="sechd">服务健康卡 {svc_badge}<span class="line"></span>
  <span class="legend">异常排前 · 点标题下钻日志 · 探针最近检测 {escape(str(data['checked_at']))}</span></div>
<div class="svcs">{svc_html}</div>
<div class="row2">
  <div class="card"><h3>最近异常事件 {ev_badge}</h3>{ev_html}</div>
  {hist_html}
</div>
<div class="row2">
  <div class="card chart"><h3>{'近 7 天调用趋势' if trend_7d else '近 24 小时调用趋势'} <span class="legend">{trend_24_lnk}{trend_7d_lnk} <span class="dot blue"></span>成功　<span class="dot red"></span>失败</span></h3>
    {trend_html}</div>
  <div class="card"><h3>错误分布（近 24 小时）</h3>{err_rows}
    <p class="hint" style="margin:10px 0 0">点服务卡 → 页内切到「日志审计」并按该接口过滤。</p></div>
</div>
{_system_card_html(data)}
"""
    if frag:
        return body
    script = """<script>
var _sig='',_busy=false,_tp=location.search.indexOf('trend=7d')>=0?'&trend=7d':'';
function _stamp(){var e=document.getElementById('refreshedAt');if(e){var d=new Date();e.textContent='异步刷新 30 秒 · 数据时间 '+d.toTimeString().slice(0,8);}}
function _swap(sig){
  var root=document.getElementById('dashRoot'),ae=document.activeElement;
  if(root&&ae&&root.contains(ae)&&/^(INPUT|SELECT|TEXTAREA)$/.test(ae.tagName))return;
  _busy=true;
  fetch('/admin/login?tab=dash&frag=1'+_tp,{headers:{'Accept':'text/html'}}).then(function(r){
    if(!r.ok)throw new Error('auth');return r.text();
  }).then(function(t){
    var root=document.getElementById('dashRoot');
    if(!root||!t||t.indexOf('<div class="kpis">')<0||t.indexOf('</html>')>=0)throw new Error('bad frag');
    root.innerHTML=t;_sig=sig;_stamp();
  }).catch(function(){location.reload();}).then(function(){_busy=false;});
}
_stamp();
setInterval(function(){
  if(_busy)return;
  fetch('/admin/console/data',{headers:{'Accept':'application/json'}}).then(function(r){return r.ok?r.json():null;}).then(function(d){
    if(!d)return;
    var b=document.getElementById('navAlertsBadge');
    if(b){var n=d.unacked||0;b.textContent=n<100?String(n):'99+';b.title=n+' 条未确认告警';b.hidden=n<=0;}
    var s=JSON.stringify({t:d.totals24h,g:(d.daily||[]).map(function(x){return x.ok+x.fail}),u:d.uptime_text,c:d.checked_at,y:(d.system||{}).levels});
    if(_sig&&s!==_sig){_swap(s);}
    else{_sig=s;_stamp();}
  }).catch(function(){});
},30000);
</script>"""
    return _shell_html("dash", f'<div id="dashRoot">{body}</div>', script)


def _try_run_html(res: dict | None) -> str:
    if not res:
        return ""
    if res.get("ok"):
        kind = "ok"
        txt = (f'试跑成功：#{res.get("tag")} {res.get("name")} · 单据 {res.get("requestid")} · '
               f'总耗时 {res.get("ms")} ms（查询 {res.get("query_ms")} ms / 渲染 {res.get("render_ms")} ms）'
               f' · 输出 {res.get("html_len")} 字节' + (f' · 明细 {res.get("items")} 行' if res.get("items") is not None else ''))
    else:
        kind = "err"
        bits = [f'试跑失败：#{res.get("tag")} {res.get("name")} · 阶段 {res.get("stage") or "—"} · 耗时 {res.get("ms")} ms']
        if res.get("error_code"):
            bits.append(f'错误码 {res.get("error_code")}' + (f'（{res.get("hint")}）' if res.get("hint") else ""))
        if res.get("detail"):
            bits.append(str(res.get("detail")))
        txt = " · ".join(bits)
    return f'<div class="msg {kind}">{escape(txt)}</div>'


_SVC_STATE_LABEL = {"ok": '<span class="ok">正常</span>', "slow": '<span class="warn">慢响应</span>',
                    "bad": '<span class="bad">失败</span>', "none": '<span class="muted">未检测</span>'}


def _render_services(data: dict, try_res: dict | None = None, msg: str = "", msg_kind: str = "ok") -> str:
    """P1-1 服务目录：每个注册流程一块「配置 + 运行状态」，保存复用 /admin/alerts/patrol/services。"""
    import console_config as _cc
    from db import get_db_connection, query_flow_node_options

    cfg_svcs = (_cc.load_config().get("services") or {})
    # 一次性拉取各流程可选节点（id → 名称），渲染时给操作员看对照；查不到/无权限给空列表降级
    node_opts = {}
    try:
        _conn = get_db_connection()
        _cur = _conn.cursor(as_dict=True)
        for _f in FLOWS:
            node_opts[_f.tag] = query_flow_node_options(_cur, _f.table)
        _conn.close()
    except Exception:
        node_opts = {}
    msg_html = f'<div class="msg {escape(msg_kind)}">{escape(msg)}</div>' if msg else ""
    cards = []
    for s in data["services"]:
        key = s["tag"]
        c = cfg_svcs.get(key) or _cc.DEFAULT_SERVICES.get(key) or {}
        name = str(c.get("display_name") or s["name"])
        slow = int(c.get("slow_ms") if c.get("slow_ms") is not None else 3000)
        st = s.get("stats24h") or {}
        rate = st.get("success_rate")
        rate_txt = f"{rate}%" if rate is not None else "—"
        _us = s.get("cache_usage") or {}
        cn_val = str(c.get("complete_node") or "")
        cn_names = ""
        opts = node_opts.get(key) or []
        if cn_val:
            _known = {str(i): nm for i, nm in opts}
            _parts = []
            for _tok in re.split(r"[,，;；\s]+", cn_val.strip()):
                if not _tok:
                    continue
                _parts.append(f"{_tok}（{_known.get(_tok, '未知节点')}）" if _tok in _known
                              else f"{_tok}（⚠ 未在可选节点中找到）")
            cn_names = "；".join(_parts)
        opts_html = "、".join(f"<b>{i}</b>＝{escape(nm)}" for i, nm in opts) if opts else "（未查到该流程节点，请核对 workflow_base/workflow_nodebase 权限）"
        cards.append(f"""
<div class="card">
  <h3>{escape(name)} <span class="legend">#{escape(key)} · {escape(s['name'])}</span>
    <span class="legend" style="float:right">{_SVC_STATE_LABEL.get(s.get('state'), '')} · 近24h 成功率 {escape(rate_txt)} · 缓存页 {int(s.get('cache_pages') or 0)}</span></h3>
  {_svc_readonly_info(key)}
  <div class="readonly"><b>缓存目录名 / URL 前缀：</b><code>{escape(s['dir_name'])}</code> · {escape(s['url_prefix'])}
    · <b>落盘目录：</b><code>{escape(s['output_dir'])}</code>
    · <a href="/admin/login?tab=logs&path={escape(s['route'])}">查看该接口日志</a></div>
  <div class="readonly"><b>产物占用：</b>{_fmt_bytes(_us.get("bytes"))} · {int(_us.get("pages") or 0)} 个缓存页
    · 超过 {int(_us.get("keep_days") or _config.SPA_CACHE_KEEP_DAYS)} 天未访问的过期页 {int(_us.get("expired") or 0)} 个</div>
  <form method="post" action="/admin/alerts/patrol/services" class="cfgrow">
    <input type="hidden" name="service" value="{escape(key)}" />
    <input type="hidden" name="next" value="services" />
    <div><label for="dn_{escape(key)}">显示名称（≤30 字）</label>
      <input type="text" id="dn_{escape(key)}" name="display_name" value="{escape(name)}" maxlength="30" /></div>
    <div><label for="sm_{escape(key)}">慢响应阈值 slow_ms（0~60000）</label>
      <input type="number" id="sm_{escape(key)}" name="slow_ms" value="{slow}" min="0" max="60000" step="100" /></div>
    <div class="full"><label for="nt_{escape(key)}">说明备注（≤200 字）</label>
      <input type="text" id="nt_{escape(key)}" name="note" value="{escape(str(c.get('note') or ''))}" maxlength="200" /></div>
    <label class="chk" for="ec_{escape(key)}"><input type="checkbox" id="ec_{escape(key)}" name="enabled_check" value="1"{' checked' if c.get('enabled_check', True) else ''} /> 参与巡检（enabled_check）</label>
    <label class="chk" for="ea_{escape(key)}"><input type="checkbox" id="ea_{escape(key)}" name="enabled_alert" value="1"{' checked' if c.get('enabled_alert', True) else ''} /> 参与告警（enabled_alert）</label>
    <label class="chk" for="ds_{escape(key)}"><input type="checkbox" id="ds_{escape(key)}" name="in_daily_summary" value="1"{' checked' if c.get('in_daily_summary', True) else ''} /> 计入每日摘要（in_daily_summary）</label>
    <div class="full"><label for="cn_{escape(key)}">完成节点（complete_node，该节点审批通过即显示「已审批」，留空=按归档口径）
      <span class="hint" style="display:block">只填节点 ID（workflow_nodebase.id），逗号分隔可填多个。本流程可选节点：{opts_html}
      {f'｜当前配置：{cn_names}' if cn_names else ''}</span></label>
      <input type="text" id="cn_{escape(key)}" name="complete_node" value="{escape(cn_val)}" placeholder="示例：45,46" maxlength="128" /></div>
    <div class="full"><button type="submit">保存 {escape(name)} 配置</button></div>
  </form>
</div>""")
    cards_html = "".join(cards) if cards else '<div class="card"><p class="empty">注册表为空</p></div>'
    body = f"""
<p class="hint" style="margin:0 0 12px">当前进程已注册的全部 API 服务，数据源为 flows 注册表（路由、探针、日志下拉、SPA 白名单都由它生成）。下方可改巡检/告警明细，与「告警 → 巡检配置」共用同一份配置，保存后下一轮探针生效。新增流程只需在 flows.py 加一行定义并新建对应 service 与模板。</p>
{msg_html}
{_try_run_html(try_res)}
<div class="cfggrid">{cards_html}</div>"""
    return _shell_html("services", body)


_LOG_LIMIT_DEFAULT = 200
_LOG_LIMIT_MAX = 500
_LOG_EXPORT_MAX = 5000
_LOG_CSV_COLS = ("timestamp", "client_ip", "path", "requestid", "action", "status_code",
                 "duration_ms", "msg", "error_stage", "error_detail", "trace_id")


def _log_page_url(row: dict) -> str:
    """日志行 → 单页 H5 路径（/spa/H5/xxx/单号.html，配了密钥会自动带 e=/s=）。

    仅成功的 build 日志才有对应单页；失败行（单号非法/单据不存在/库异常）返回空串。
    单号只放纯数字，避免把异常的 requestid 拼进 URL 变成链接注入。
    """
    rid = str(row.get("requestid") or "").strip()
    flow = flow_by_route(str(row.get("path") or ""))
    if not flow or not rid.isdigit() or not (0 < len(rid) <= 18):
        return ""
    if str(row.get("action") or "") not in ("read_existing", "overwrite_and_read"):
        return ""
    from services.common import make_page_url

    return make_page_url(flow.url_prefix, rid)


def _log_query(req_q: str, path_q: str, action_q: str, ip_q: str, limit: int, page: int, export: bool = False) -> str:
    from urllib.parse import urlencode

    q = {"tab": "logs"}
    if req_q:
        q["requestid"] = req_q
    if path_q:
        q["path"] = path_q
    if action_q:
        q["action"] = action_q
    if ip_q:
        q["client_ip"] = ip_q
    if limit != _LOG_LIMIT_DEFAULT:
        q["limit"] = limit
    if page > 1:
        q["page"] = page
    if export:
        q["export"] = "csv"
    return "/admin/login?" + urlencode(q)


def _csv_safe(v) -> str:
    """导出防公式注入：首字符 = + - @ 前加单引号（Excel/WPS 不再当公式执行）。"""
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@") else s


def _logs_csv(rows: list) -> Response:
    """当前筛选结果导出 CSV（带 BOM，Excel 直开中文不乱码）。"""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(("时间", "来源IP", "接口", "请求ID", "OA 流程号 / 单号", "单页地址", "动作", "状态码", "耗时(ms)", "说明", "错误阶段", "错误详情", "trace_id"))
    _meta_cache: dict = {}
    for r in rows:
        tag, meta_rid = _meta_of(str(r.get("path") or ""), str(r.get("requestid") or "").strip())
        if tag:
            key = (tag, meta_rid)
            mrow = _meta_cache.get(key)
            if mrow is None:
                mrow = query_flow_meta(tag, meta_rid)
                _meta_cache[key] = mrow
            wf = mrow.get("workflowid")
            bill = mrow.get("bill_no")
            flow_txt = f"{wf or '—'} / {bill or '—'}" if (wf is not None or bill is not None) else "—"
        else:
            flow_txt = "—"
        vals = [_csv_safe(r.get(c)) for c in _LOG_CSV_COLS]
        vals.insert(4, _csv_safe(flow_txt))
        vals.insert(5, _csv_safe(_log_page_url(r)))
        w.writerow(vals)
    fn = f"logs_{time.strftime('%Y%m%d_%H%M%S')}.csv"
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{fn}"'})


def _meta_of(path: str, rid_raw: str) -> tuple:
    """把日志行的路径/单据ID 反查回 (tag, req_id)；找不到返回 (None, None)。

    与 _render_logs 批量预查、表格行渲染、CSV 导出共用这一套反查规则：
    /spa/H5/<dir>/<id>.html 走 flow_by_dir，其余（/api/*/build-by-req 等）
    走 flow_by_route。单号必须是 1~18 位纯数字，避免把脏数据拼进查库。
    """
    m = re.match(r"^/spa/H5/([^/]+)/(\d+)\.html$", str(path or ""))
    if m:
        f = flow_by_dir(m.group(1))
        if f:
            return f.tag, int(m.group(2))
    f = flow_by_route(str(path or ""))
    if f and str(rid_raw).isdigit() and 0 < len(rid_raw) <= 18:
        return f.tag, int(rid_raw)
    return None, None


def _render_logs(data: dict, args) -> str:
    req_q = (args.get("requestid") or "").strip()
    path_q = (args.get("path") or "").strip()
    action_q = (args.get("action") or "").strip()
    ip_q = (args.get("client_ip") or "").strip()
    try:
        limit = int(args.get("limit") or _LOG_LIMIT_DEFAULT)
    except (TypeError, ValueError):
        limit = _LOG_LIMIT_DEFAULT
    limit = min(max(limit, 1), _LOG_LIMIT_MAX)
    try:
        page = int(args.get("page") or 1)
    except (TypeError, ValueError):
        page = 1
    page = max(page, 1)
    if args.get("export") == "csv":
        # 导出=当前筛选条件的全部结果（上限 5000 条，避免几十 MB 日志整份吐给浏览器）
        rows = read_recent_logs(limit=_LOG_EXPORT_MAX, req_filter=req_q, path_filter=path_q,
                                action_filter=action_q, offset=0)
        return _logs_csv(rows)
    # 多取 1 条判断是否有下一页
    logs = read_recent_logs(limit=limit + 1, req_filter=req_q, path_filter=path_q,
                            action_filter=action_q, offset=(page - 1) * limit)
    if ip_q:
        logs = [r for r in logs if str(r.get("client_ip") or "") == ip_q]
    has_next = len(logs) > limit
    logs = logs[:limit]
    health = get_health(force=args.get("probe") == "1")
    checked_at = escape(str(health.get("checked_at") or "未检测"))
    all_ok = bool(health.get("all_ok"))
    db = health.get("db") or {"ok": False, "ms": 0, "msg": "尚无检测结果"}
    apis = health.get("apis") or {}

    cards = []
    for label, r in [("数据库连接", db)] + [(f"API {t}（{a.get('name') or t}）", a) for t, a in apis.items()]:
        ok = bool(r.get("ok"))
        cls = "ok" if ok else "bad"
        if ok and r.get("slow"):
            cls = "slow"
        icon = {"ok": "✓", "slow": "!", "bad": "✗"}[cls]
        extra = ""
        if not ok:
            bits = []
            if r.get("code"):
                bits.append(f"错误码 {escape(str(r['code']))}：{escape(str(r.get('hint') or '未收录'))}")
            if r.get("stage"):
                bits.append(f"出错阶段 {escape(str(r['stage']))}")
            if r.get("detail"):
                bits.append(escape(str(r["detail"])))
            if bits:
                extra = '<div class="errbox" style="margin-top:6px">' + "<br>".join(bits) + "</div>"
        cards.append(
            f'<div class="svc" style="cursor:default"><p class="t">{icon} {escape(label)}</p>'
            f'<span class="pill {cls}">{"正常" if ok else "异常"}{" · 偏慢" if cls == "slow" else ""}</span>'
            f'<p class="m">{escape(str(r.get("msg") or ""))} · {escape(str(r.get("ms") or 0))} ms</p>{extra}</div>'
        )
    probe_html = (
        f'<div class="card" style="margin-bottom:12px"><h3>服务健康探针 '
        f'<span class="pill {"ok" if all_ok else "bad"}" style="margin:0">{"全部正常" if all_ok else "存在异常"}</span>'
        f'<span class="legend">上次检测 {checked_at} · 每 {max(PROBE_INTERVAL // 60, 1)} 分钟自动重测'
        f' · <a href="/admin/login?tab=logs&probe=1">立即检测</a></span></h3>'
        f'<div class="svcs" style="margin:0">{ "".join(cards) }</div></div>'
    )

    total_cnt = len(logs)
    read_cnt = sum(1 for x in logs if x.get("action") == "read_existing")
    write_cnt = sum(1 for x in logs if x.get("action") == "overwrite_and_read")
    err_cnt = sum(1 for x in logs if _is_fail(x))
    avg_ms = round(sum(float(x.get("duration_ms") or 0) for x in logs) / total_cnt, 1) if total_cnt else 0

    # ---- 批量把当前页日志的单据关联到 OA 流程编号 / 单号（仅查当前页，不拖慢翻页）----
    # 路径两种形态都能反查：/spa/H5/<dir>/<id>.html（扫码页）和 /api/*/build-by-req（构建接口）。
    # 查不到（不存在/异常访问）两字段皆为 None，前台用「—」标记，本身就是刷单/错单线索。
    _meta_need = set()
    for r in logs:
        tag, meta_rid = _meta_of(str(r.get("path") or ""), str(r.get("requestid") or "").strip())
        if tag:
            _meta_need.add((tag, meta_rid))
    meta = {(tag, rid): query_flow_meta(tag, rid) for tag, rid in _meta_need}

    rows_html = []
    for r in logs:
        sc = int(r.get("status_code") or 0)
        badge_cls = "err" if _is_fail(r) else ("ok" if r.get("action") in ("read_existing", "page_view") else "warn")
        err_html = f"<br><small class='bad'>{escape(str(r.get('error_detail') or ''))}</small>" if r.get("error_detail") else ""
        stage_html = f" <small class='bad'>[{escape(str(r.get('error_stage')))}]</small>" if r.get("error_stage") else ""
        tid = str(r.get("trace_id") or "").strip()
        tid_html = f"<br><code>{escape(tid)}</code>" if tid else ""
        page_url = _log_page_url(r)
        url_html = ""
        if page_url:
            # 链接用站内相对路径（同源 /spa 直接能开），文字只显示 path，签名参数放 title
            _pu = _urlsplit(page_url)
            _rel = _pu.path + (("?" + _pu.query) if _pu.query else "")
            _short = _pu.path
            url_html = (f"<br><a href='{escape(_rel)}' target='_blank' rel='noopener' "
                        f"title='{escape(page_url)}'><small>{escape(_short)}</small></a>")
        # OA 流程号 / 单号：当前页已批量查好 meta；未查到（单号不存在/非注册路径/异常访问）
        # 显示 "— / —" 并染成 bad（红色），供运维快速把刷单/错单线索挑出来。
        tag, meta_rid = _meta_of(str(r.get("path") or ""), str(r.get("requestid") or "").strip())
        mrow = meta.get((tag, meta_rid), {"workflowid": None, "bill_no": None}) if tag else {"workflowid": None, "bill_no": None}
        wf = mrow.get("workflowid")
        bill = mrow.get("bill_no")
        if wf is None and bill is None:
            meta_cell = "<td class='bad' title='未查到 OA 流程元数据（单号不存在或非注册路径，疑似异常访问）'>— / —</td>"
        else:
            meta_cell = f"<td>{escape(str(wf) or '—')} / {escape(bill or '—')}</td>"
        rows_html.append(
            f"<tr><td>{escape(str(r.get('timestamp') or ''))}{tid_html}</td>"
            f"<td>{escape(str(r.get('client_ip') or ''))}</td>"
            f"<td>{escape(str(r.get('path') or ''))}</td>"
            f"<td><b>{escape(str(r.get('requestid') or '—'))}</b>{url_html}</td>"
            f"{meta_cell}"
            f"<td><span class='tag {badge_cls}'>{escape(str(r.get('action') or sc))} ({sc})</span></td>"
            f"<td>{escape(str(r.get('duration_ms') or 0))} ms</td>"
            f"<td>{escape(str(r.get('msg') or ''))}{stage_html}{err_html}</td></tr>"
        )
    body_rows = "\n".join(rows_html) if rows_html else "<tr><td colspan='8' class='empty'>暂无匹配日志</td></tr>"
    flow_options_html = "\n".join(
        f'<option value="{escape(f.route)}" {"selected" if path_q == f.route else ""}>{escape(f.name)} ({escape(f.tag)})</option>'
        for f in FLOWS
    )
    body = f"""
{probe_html}
<div class="stats">
  <div class="kpi"><div class="k">当前筛选记录数</div><div class="v">{total_cnt}</div></div>
  <div class="kpi"><div class="k">指纹一致（直接读取）</div><div class="v">{read_cnt}</div></div>
  <div class="kpi"><div class="k">首次生成/变更覆盖</div><div class="v">{write_cnt}</div></div>
  <div class="kpi"><div class="k">异常/拦截次数</div><div class="v">{err_cnt}</div></div>
  <div class="kpi"><div class="k">平均响应耗时</div><div class="v">{avg_ms} ms</div></div>
</div>
<form class="flt" method="get" action="/admin/login">
  <input type="hidden" name="tab" value="logs" />
  <input type="text" name="requestid" placeholder="按 requestid 筛选" value="{escape(req_q)}" />
  <input type="text" name="client_ip" placeholder="按来源IP筛选" value="{escape(ip_q)}" />
  <select name="path"><option value="">全部接口</option>{flow_options_html}</select>
  <select name="action">
    <option value="">全部动作</option>
    <option value="read_existing" {"selected" if action_q == "read_existing" else ""}>read_existing</option>
    <option value="overwrite_and_read" {"selected" if action_q == "overwrite_and_read" else ""}>overwrite_and_read</option>
    <option value="page_view" {"selected" if action_q == "page_view" else ""}>page_view</option>
    <option value="error" {"selected" if action_q == "error" else ""}>error</option>
  </select>
  <button type="submit">查询</button>
  <a href="/admin/login?tab=logs" style="font-size:13px">重置</a>
  <a href="{escape(_log_query(req_q, path_q, action_q, ip_q, limit, page, export=True))}" style="font-size:13px">导出筛选结果 CSV</a>
</form>
<div class="tbl-wrap"><table>
<thead><tr><th>时间</th><th>来源IP</th><th>接口</th><th>单据ID</th><th>OA 流程号 / 单号</th><th>结果/状态</th><th>耗时</th><th>说明与异常</th></tr></thead>
<tbody>{body_rows}</tbody></table></div>
<p class="hint" style="margin:10px 0 0">第 {page} 页 · 每页 {limit} 条 · 本页 {total_cnt} 条
{f'<a href="{escape(_log_query(req_q, path_q, action_q, ip_q, limit, page - 1))}">上一页</a>' if page > 1 else ""}
{f'<a href="{escape(_log_query(req_q, path_q, action_q, ip_q, limit, page + 1))}">下一页</a>' if has_next else ""}
</p>"""
    return _shell_html("logs", body)


def _settings_rows() -> list:
    """生效配置（只读快照）：全部取进程内已加载的值，口令仅特征。值为已转义的 HTML。"""
    cfg = _config.SQLSERVER_CONFIG
    busy = f"每 {_config.RATE_LIMIT_PER_MINUTE} 次 / {_config.RATE_LIMIT_WINDOW_SECONDS} 秒" if _config.RATE_LIMIT_PER_MINUTE > 0 else "关（0）"
    start_ts = _process_start_ts()
    env_path = os.path.join(_config.BASE_DIR, ".env")
    try:
        env_mtime = os.path.getmtime(env_path)
    except OSError:
        env_mtime = None
    env_newer = bool(env_mtime and env_mtime > start_ts + 1)
    if env_mtime:
        env_txt = escape(_fmt_local(env_mtime)) + (
            ' <b class="warn">晚于进程启动，改动需重启 worker 才生效</b>' if env_newer else "（早于进程启动，已加载）")
    else:
        env_txt = "未找到 .env"
    raw = [
        ("数据库地址", f'{cfg.get("server")}:{cfg.get("port")} / {cfg.get("database")}（字符集 {cfg.get("charset")}）'),
        ("数据库账号", str(cfg.get("user") or "—")),
        ("数据库口令特征", _pwd_features(str(cfg.get("password") or ""))),
        ("连接/查询超时", f'登录 {cfg.get("login_timeout")} 秒 · 查询 {cfg.get("timeout")} 秒'),
        ("接口限流", busy),
        ("探针间隔", f'{PROBE_INTERVAL} 秒（约 {max(PROBE_INTERVAL // 60, 1)} 分钟）'),
        ("页面缓存 TTL", f'{_config.CACHE_TTL_SECONDS} 秒'),
        ("H5 链接签名", f'HMAC 密钥 {"已设置" if _config.H5_HMAC_SECRET else "未设置"} · 过期 {_config.H5_PAGE_TTL_SECONDS} 秒（0=不过期）'),
        ("后台强制登录", "已开启（EXIT_ADMIN_REQUIRE_LOGIN=1）" if _config.ADMIN_REQUIRE_LOGIN else "未开启（内网直通，默认）"),
        ("后台会话有效期", f'默认 {_config.ADMIN_SESSION_TTL_SECONDS // 3600} 小时 · 记住我 {_config.ADMIN_REMEMBER_DAYS} 天'),
        ("登录失败限流", f'{_config.LOGIN_MAX_FAILS} 次 / {_config.LOGIN_WINDOW_SECONDS} 秒，锁定 {_config.LOGIN_LOCK_SECONDS} 秒'),
        ("请求体上限 / 日志级别", f'{_config.MAX_CONTENT_LENGTH // (1024 * 1024)} MB · {_config.LOG_LEVEL}'),
        ("版本 / 提交号", f'v{APP_VERSION} · commit {APP_GIT_COMMIT}'),
        ("worker 启动", f'{_fmt_local(start_ts)}（已运行 {_fmt_uptime(time.time() - start_ts)}）'),
    ]
    rows = [(k, escape(v)) for k, v in raw]
    rows.append((".env 文件时间", env_txt))
    return rows


def _env_rows() -> list:
    """R-15：运行环境（只读）明细；只展示汇总数值，不暴露口令/环境变量/命令行。"""
    try:
        d = _system_data()
    except Exception:
        d = {}
    cpu = d.get("cpu") or {}
    mem = d.get("mem") or {}
    proc = d.get("proc") or {}
    logs = d.get("logs") or {}
    load = d.get("load")
    load_txt = (f'{load.get("avg1")} / {load.get("avg5")} / {load.get("avg15")}'
                if isinstance(load, dict) else "不支持（Windows）")
    disks = "；".join(
        f'{x.get("name")} {_pct_txt(x.get("percent"))}（剩余 {x.get("free_percent")}% · '
        f'{x.get("used_gb")}/{x.get("total_gb")} GB）'
        for x in (d.get("disks") or [])
    ) or "—"
    raw = [
        ("主机名", str(proc.get("hostname") or "—")),
        ("平台", str(proc.get("platform") or "—")),
        ("CPU 使用率 / 核数", f'{_pct_txt(cpu.get("percent"))} / {cpu.get("cores") or "—"} 核'),
        ("1/5/15 分钟负载", load_txt),
        ("内存 已用/总量", (f'{mem.get("used_gb")}/{mem.get("total_gb")} GB（{_pct_txt(mem.get("percent"))}）'
                            if mem.get("total_gb") is not None else "—")),
        ("磁盘使用率", disks),
        ("进程 PID / Python", f'{proc.get("pid") or "—"} / {proc.get("python") or "—"}'),
        ("worker 启动 / 已运行", f'{proc.get("started_at") or "—"}（{proc.get("uptime_text") or "—"}）'),
        ("进程内存 RSS / 线程数",
         f'{str(proc.get("rss_mb")) + " MB" if proc.get("rss_mb") is not None else "N/A"} / {proc.get("threads") if proc.get("threads") is not None else "—"}'),
        ("日志目录大小 / 文件数",
         f'{logs.get("total_mb") if logs.get("total_mb") is not None else "—"} MB / '
         f'{logs.get("files") if logs.get("files") is not None else "—"} 个（最大 {logs.get("largest") or "—"}）'),
        ("SPA 产物目录大小 / 页数", _spa_usage_txt()),
    ]
    return [(k, escape(str(v))) for k, v in raw]


_AUDIT_LIMITS = (20, 50, 200)
_AUDIT_EXPORT_MAX = 5000

def _audit_limit_links(limit: int) -> str:
    return "".join(
        f'<a class="mini{" on" if n == limit else ""}" href="/admin/login?tab=settings&amp;ops_limit={n}">每页 {n} 条</a>'
        for n in _AUDIT_LIMITS
    )

def _read_jsonl_page(path: str, page: int, limit: int):
    """读 jsonl 尾部倒序的第 page 页（从 1 起），返回 (rows, total, page, pages)；越界夹取。

    先直接读目标页，total 由同一次扫描带出来；仅当页码越界时才退回最后一页再读一次。
    """
    limit = max(1, int(limit))
    page = max(1, int(page))
    rows, total = _read_jsonl_rev(path, (page - 1) * limit, limit)
    pages = max(1, (total + limit - 1) // limit)
    if page > pages:
        page = pages
        rows, total = _read_jsonl_rev(path, (page - 1) * limit, limit)
    return rows, total, page, pages

def _ops_audit_page(page: int, limit: int):
    return _read_jsonl_page(OPS_LOG_FILE, page, limit)

def _auth_audit_page(page: int, limit: int):
    import auth_admin as _auth
    return _read_jsonl_page(_auth.AUTH_LOG_FILE, page, limit)

def _audit_pager(anchor: str, param: str, page: int, pages: int, total: int, limit: int) -> str:
    """审计表分页条：共 N 条 · 第 x/y 页 + 上一页/下一页（同页内跳转，带锚点）。"""
    if total <= 0:
        return ""
    base = f'/admin/login?tab=settings&amp;ops_limit={limit}&amp;{param}='
    bits = [f'<span class="hint" style="margin:0">共 {total} 条 · 第 {page} / {pages} 页</span>']
    if page > 1:
        bits.append(f'<a class="mini" href="{base}{page - 1}{anchor}">上一页</a>')
    if page < pages:
        bits.append(f'<a class="mini" href="{base}{page + 1}{anchor}">下一页</a>')
    return '<div class="audit-pager" style="display:flex;gap:8px;align-items:center;margin:0 0 10px;flex-wrap:wrap">' + "".join(bits) + "</div>"

def _audit_export_csv(kind: str, limit: int) -> Response:
    """运维/登录审计导出 CSV（BOM + 防公式注入，只读，不落盘）。"""
    buf = io.StringIO()
    w = csv.writer(buf)
    if kind == "auth":
        w.writerow(("时间", "事件", "来源IP", "结果", "说明"))
        for a in _read_admin_audit(limit):
            w.writerow([
                _csv_safe(a.get("ts")),
                _csv_safe(_AUDIT_EVENT_LABEL.get(str(a.get("event") or ""), str(a.get("event") or ""))),
                _csv_safe(a.get("ip") or "—"),
                "成功" if a.get("ok") else "失败",
                _csv_safe(_AUDIT_DETAIL_LABEL.get(str(a.get("detail") or ""), str(a.get("detail") or ""))),
            ])
    else:
        w.writerow(("时间", "操作", "流程", "操作人", "来源IP", "结果", "说明"))
        for a in read_ops_audit(limit):
            w.writerow([
                _csv_safe(a.get("ts")),
                _csv_safe(_AUDIT_EVENT_LABEL.get(str(a.get("event") or ""), str(a.get("event") or ""))),
                _csv_safe(a.get("tag") or "—"),
                _csv_safe(a.get("operator") or "—"),
                _csv_safe(a.get("ip") or "—"),
                "成功" if a.get("ok") else "失败",
                _csv_safe(_ops_detail_text(a)),
            ])
    fn = f"audit_{kind}_{time.strftime('%Y%m%d_%H%M%S')}.csv"
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{fn}"'})

def _render_settings(msg: str = "", msg_kind: str = "err", ops_limit: int = 20,
                     ops_page: int = 1, auth_page: int = 1) -> str:
    from auth_admin import current_token
    tok = current_token()
    if ops_limit not in _AUDIT_LIMITS:
        ops_limit = 20
    state = "已设置口令" if tok else "尚未设置口令（当前后台不校验登录，内网可直接进）"
    msg_html = f'<div class="msg {escape(msg_kind)}">{escape(msg)}</div>' if msg else ""
    limit_links = _audit_limit_links(ops_limit)
    setnav = (
        '<nav class="subtabs setnav" aria-label="设置页目录">'
        '<a href="#set-token">修改口令</a><a href="#set-cfg">生效配置</a><a href="#set-env">运行环境</a>'
        '<a href="#set-deploy">发布记录</a><a href="#set-ops">运维操作</a><a href="#set-auth">近期操作</a>'
        '</nav>'
    )

    cfg_rows = "\n".join(
        f'<tr><th scope="row" style="width:180px">{escape(k)}</th><td>{v}</td></tr>'
        for k, v in _settings_rows()
    )
    env_rows = "\n".join(
        f'<tr><th scope="row" style="width:180px">{escape(k)}</th><td>{v}</td></tr>'
        for k, v in _env_rows()
    )

    deploys = read_deploy_log(10)
    if deploys:
        deploy_rows = "\n".join(
            f'<tr><td>{escape(str(d.get("ts") or ""))}</td>'
            f'<td>v{escape(str(d.get("version") or ""))}</td>'
            f'<td><code>{escape(str(d.get("commit") or "unknown"))}</code></td>'
            f'<td>{escape(str(d.get("operator") or "—"))}</td></tr>'
            for d in deploys
        )
    else:
        deploy_rows = '<tr><td colspan="4" class="empty">暂无发布记录</td></tr>'

    ops, ops_total, ops_page, ops_pages = _ops_audit_page(ops_page, ops_limit)
    if ops:
        ops_rows = "\n".join(
            f'<tr><td>{escape(str(a.get("ts") or ""))}</td>'
            f'<td class="audit-ev">{escape(_AUDIT_EVENT_LABEL.get(str(a.get("event") or ""), str(a.get("event") or "")))}</td>'
            f'<td>{escape(str(a.get("tag") or "—"))}</td>'
            f'<td>{escape(str(a.get("operator") or "—"))}</td>'
            f'<td>{escape(str(a.get("ip") or "—"))}</td>'
            f'<td class="{"audit-ok" if a.get("ok") else "audit-bad"}">{"成功" if a.get("ok") else "失败"}</td>'
            f'<td>{escape(_ops_detail_text(a))}</td></tr>'
            for a in ops
        )
    else:
        ops_rows = '<tr><td colspan="7" class="empty">暂无记录</td></tr>'
    ops_pager = _audit_pager("#set-ops", "ops_page", ops_page, ops_pages, ops_total, ops_limit)

    audit, auth_total, auth_page, auth_pages = _auth_audit_page(auth_page, ops_limit)
    if audit:
        audit_rows = "\n".join(
            f'<tr><td>{escape(str(a.get("ts") or ""))}</td>'
            f'<td class="audit-ev">{escape(_AUDIT_EVENT_LABEL.get(str(a.get("event") or ""), str(a.get("event") or "")))}</td>'
            f'<td>{escape(str(a.get("ip") or "—"))}</td>'
            f'<td class="{"audit-ok" if a.get("ok") else "audit-bad"}">{"成功" if a.get("ok") else "失败"}</td>'
            f'<td>{escape(_AUDIT_DETAIL_LABEL.get(str(a.get("detail") or ""), str(a.get("detail") or "")))}</td></tr>'
            for a in audit
        )
    else:
        audit_rows = '<tr><td colspan="5" class="empty">暂无记录</td></tr>'
    auth_pager = _audit_pager("#set-auth", "auth_page", auth_page, auth_pages, auth_total, ops_limit)

    body = f"""
{setnav}
<div class="card" id="set-token" style="max-width:520px">
  <h3>修改后台口令</h3>
  <p class="hint" style="margin:0 0 6px">当前状态：{escape(state)}。改口令会同步更新 .env 的 EXIT_PERMIT_API_TOKEN 并让已登录的旧会话全部失效（需要重新登录），OA 调用方也要换用新 Token。</p>
  <form class="stack" method="post" action="/admin/change-token">
    <label class="f" for="old">当前口令</label>
    <input type="password" name="old_token" id="old" autocomplete="current-password" />
    <label class="f" for="new1">新口令（至少 8 位）</label>
    <input type="password" name="new_token" id="new1" autocomplete="new-password" />
    <label class="f" for="new2">再输一次新口令</label>
    <input type="password" name="new_token2" id="new2" autocomplete="new-password" />
    <button type="submit">确认修改</button>
    {msg_html}
  </form>
  <p class="hint">修改成功后全部旧会话失效，需用新口令重新登录。</p>
</div>

<div class="card" id="set-cfg" style="margin-top:16px">
  <h3>当前生效配置（只读）</h3>
  <p class="hint" style="margin:0 0 10px">配置在进程启动时从 .env 读取；修改 .env 后需重启 worker 才生效。口令只展示长度/空白/#/引号特征，不显示明文。</p>
  <div class="tbl-wrap cfgtbl" style="margin-top:0"><table><tbody>{cfg_rows}</tbody></table></div>
</div>

<div class="card" id="set-env" style="margin-top:16px">
  <h3>运行环境（只读）</h3>
  <p class="hint" style="margin:0 0 10px">宿主机 CPU/内存/磁盘/负载/进程与日志目录汇总（R-15，采样缓存 5 秒）。只展示汇总数值，不包含环境变量、命令行与口令。</p>
  <div class="tbl-wrap cfgtbl" style="margin-top:0"><table><tbody>{env_rows}</tbody></table></div>
</div>

<div class="card" id="set-deploy" style="margin-top:16px">
  <h3>发布记录（最近 10 条）</h3>
  <p class="hint" style="margin:0 0 10px">来源 logs/deploy.jsonl；deploy.ps1 / reload.sh 重启成功后自动追加（时间/版本/提交号/操作人），只读。</p>
  <div class="tbl-wrap" style="margin-top:0"><table>
    <thead><tr><th>时间</th><th>版本</th><th>提交号</th><th>操作人</th></tr></thead>
    <tbody>{deploy_rows}</tbody></table></div>
</div>

<div class="card" id="set-ops" style="margin-top:16px">
  <h3>近期运维操作（每页 {ops_limit} 条 · 共 {ops_total} 条）<span>{limit_links}<a class="mini" href="/admin/audit/export.csv?kind=ops&amp;n={_AUDIT_EXPORT_MAX}">导出 CSV</a></span></h3>
  <p class="hint" style="margin:0 0 10px">来源 logs/admin_ops.jsonl（清空缓存等带审计的写操作），只读。新→旧排列，导出最多 {_AUDIT_EXPORT_MAX} 条。</p>
  {ops_pager}
  <div class="tbl-wrap" style="margin-top:0"><table>
    <thead><tr><th>时间</th><th>操作</th><th>流程</th><th>操作人</th><th>来源 IP</th><th>结果</th><th>说明</th></tr></thead>
    <tbody>{ops_rows}</tbody></table></div>
</div>

<div class="card" id="set-auth" style="margin-top:16px">
  <h3>近期操作（每页 {ops_limit} 条 · 共 {auth_total} 条）<span>{limit_links}<a class="mini" href="/admin/audit/export.csv?kind=auth&amp;n={_AUDIT_EXPORT_MAX}">导出 CSV</a></span></h3>
  <p class="hint" style="margin:0 0 10px">来源 logs/admin_auth.jsonl，仅登录/退出/改口令记录，只读。新→旧排列，导出最多 {_AUDIT_EXPORT_MAX} 条。</p>
  {auth_pager}
  <div class="tbl-wrap" style="margin-top:0"><table>
    <thead><tr><th>时间</th><th>事件</th><th>来源 IP</th><th>结果</th><th>说明</th></tr></thead>
    <tbody>{audit_rows}</tbody></table></div>
</div>"""
    return _shell_html("settings", body)


_ALERT_EVENT_LABEL = {"trigger": "触发告警", "recover": "恢复通知", "silence": "冷却中", "ack": "人工确认"}
_ALERT_EVENT_CLS = {"trigger": "err", "recover": "ok", "silence": "warn", "ack": "warn"}


def _alert_env_values() -> dict:
    """R-11：读 .env 里白名单键的当前值（.env 为准，回填表单用；缺键回空串）。"""
    vals = {k: "" for k in _config.ALERT_ENV_KEYS}
    try:
        with open(os.path.join(_config.BASE_DIR, ".env"), "r", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                k = k.strip()
                if k in vals:
                    vals[k] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return vals

def _validate_alert_form(form) -> tuple:
    """R-11：校验告警配置表单，返回 (updates, err)。只产出 ALERT_ENV_KEYS 白名单键。"""
    up = {}
    en = (form.get("EXIT_OA_MSG_ENABLED") or "").strip()
    up["EXIT_OA_MSG_ENABLED"] = "1" if en in ("1", "true", "on", "yes") else "0"

    recv_raw = (form.get("EXIT_OA_MSG_RECEIVERS") or "").strip()
    recv = [x.strip() for x in recv_raw.replace("，", ",").split(",") if x.strip()]
    for r in recv:
        if not (r.isdigit() and 0 < len(r) <= 20):
            return None, f"接收人必须是 OA 人员 ID（纯数字，逗号分隔）：「{r}」不合法"
    up["EXIT_OA_MSG_RECEIVERS"] = ",".join(recv)

    for key, label, lo, hi in (
        ("EXIT_ALERT_FAIL_THRESHOLD", "触发阈值", 1, 1000),
        ("EXIT_ALERT_RECOVER_THRESHOLD", "恢复阈值", 1, 1000),
        ("EXIT_ALERT_COOLDOWN_SECONDS", "冷却秒数", 0, 604800),
    ):
        raw = (form.get(key) or "").strip()
        if not raw.isdigit():
            return None, f"{label} 必须是非负整数"
        n = int(raw)
        if not (lo <= n <= hi):
            return None, f"{label} 需在 {lo}~{hi} 之间"
        up[key] = str(n)

    url = (form.get("EXIT_ALERT_WEBHOOK_URL") or "").strip()
    if url:
        parts = _urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            return None, "Webhook 地址必须是 http(s):// 开头的完整 URL"
        if len(url) > 500:
            return None, "Webhook 地址过长（>500 字符）"
    up["EXIT_ALERT_WEBHOOK_URL"] = url
    return up, ""

def _xlsx_response(sheet: str, rows: list, filename: str) -> Response:
    """零依赖 .xlsx 导出（单表，内联字符串，Excel/WPS 直开）。"""
    from xml.sax.saxutils import escape as _xesc

    def _col(i: int) -> str:
        s = ""
        i += 1
        while i:
            i, r = divmod(i - 1, 26)
            s = chr(65 + r) + s
        return s

    body = []
    for r in rows:
        cells = []
        for c, v in enumerate(r):
            s = "" if v is None else str(v)
            if s[:1] in ("=", "+", "-", "@"):
                s = "'" + s  # 防公式注入
            x = _xesc(s)
            cells.append(f'<c r="{_col(c)}{len(body) + 1}" t="inlineStr"><is><t xml:space="preserve">{x}</t></is></c>')
        body.append(f'<row r="{len(body) + 1}">{"".join(cells)}</row>')
    ws = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
          '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
          f'<sheetData>{"".join(body)}</sheetData></worksheet>')
    wb = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
          '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
          'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
          f'<sheets><sheet name="{_xesc(sheet[:31])}" sheetId="1" r:id="rId1"/></sheets></workbook>')
    rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet1.xml"/></Relationships>')
    ct = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
          '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
          '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
          '<Default Extension="xml" ContentType="application/xml"/>'
          '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
          '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
          '</Types>')
    root = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", ct)
        z.writestr("_rels/.rels", root)
        z.writestr("xl/workbook.xml", wb)
        z.writestr("xl/_rels/workbook.xml.rels", rels)
        z.writestr("xl/worksheets/sheet1.xml", ws)
    return Response(buf.getvalue(), mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def _alert_config_xlsx() -> Response:
    """R-11：按 .env 当前值导出告警配置 .xlsx（Webhook 的 key 参数脱敏）。"""
    cur = _alert_env_values()
    label = {
        "EXIT_OA_MSG_ENABLED": "启用泛微 OA 消息发送",
        "EXIT_OA_MSG_RECEIVERS": "接收人（OA 人员 ID）",
        "EXIT_ALERT_FAIL_THRESHOLD": "连续失败触发阈值",
        "EXIT_ALERT_RECOVER_THRESHOLD": "连续成功恢复阈值",
        "EXIT_ALERT_COOLDOWN_SECONDS": "冷却秒数",
        "EXIT_ALERT_WEBHOOK_URL": "备用 Webhook 地址",
    }
    rows = [["键", "说明", "当前值"]]
    for k in _config.ALERT_ENV_KEYS:
        v = cur.get(k, "")
        if k == "EXIT_OA_MSG_ENABLED":
            v = "1" if v in ("1", "true", "on", "yes") else "0"
        if k == "EXIT_ALERT_WEBHOOK_URL" and v:
            # 只露主机名与前缀，不带 key 参数
            v = re.sub(r"([?&](?:key|token)=)[^&]+", r"\1***", v)
        rows.append([k, label.get(k, ""), v])
    fn = f"alert_config_{time.strftime('%Y%m%d_%H%M%S')}.xlsx"
    return _xlsx_response("告警配置", rows, fn)


@console_bp.route("/admin/alerts/config/export", methods=["GET"])
def admin_alerts_config_export():
    """R-11：导出告警配置 .xlsx（只读 .env 白名单值，不写文件不落库）。"""
    if not is_admin_allowed():
        return redirect("/admin/login")
    return _alert_config_xlsx()


_ALERT_SUBTABS = (("alerts", "告警记录"), ("patrol", "巡检配置"), ("history", "巡检历史"),
                  ("templates", "消息模板"), ("config", "告警配置"))


def _alerts_subtabs(sub: str) -> str:
    """告警页二级标签：告警记录 / 巡检配置（R-13）/ 消息模板（R-14）/ 告警配置（R-11）。"""
    links = []
    for k, label in _ALERT_SUBTABS:
        on = (k == sub)
        href = "/admin/login?tab=alerts" if k == "alerts" else f"/admin/login?tab=alerts&sub={k}"
        links.append(f'<a class="{"on" if on else ""}" href="{href}"'
                     + (' aria-current="page"' if on else "")
                     + f'>{escape(label)}</a>')
    return '<div class="subtabs" role="tablist" aria-label="告警子页">' + "".join(links) + "</div>"


def _cfg_operator() -> str:
    return (request.form.get("operator") or request.headers.get("X-Operator") or "").strip() or "后台操作员"


def _svc_readonly_info(key: str) -> str:
    """巡检项只读信息：类型 / 主表 / 路由 / 超时来源 / 当前探针结果（不提供改表名与 SQL 入口）。"""
    health = load_cached() or {}
    apis = health.get("apis") or {}
    if key == "db":
        c = _config.SQLSERVER_CONFIG
        r = health.get("db") or {}
        rows = [
            ("类型", "数据库连通性（SELECT DB_NAME() / SUSER_SNAME()）"),
            ("连接", f'{escape(str(c.get("server")))}:{escape(str(c.get("port")))} / {escape(str(c.get("database")))} · 账号 {escape(str(c.get("user")))}'),
            ("口令特征", escape(_pwd_features(str(c.get("password") or "")))),
            ("超时来源", f'.env 登录 {escape(str(c.get("login_timeout")))} 秒 / 查询 {escape(str(c.get("timeout")))} 秒'),
        ]
    else:
        flow = next((f for f in FLOWS if f.tag == key), None)
        r = apis.get(key) or {}
        if flow is None:
            return "<p class='readonly'>未注册的流程标识</p>"
        rows = [
            ("类型", "流程只读查询（flows 注册表固定，后台不可改表名 / SQL）"),
            ("主表", f'<code>{escape(flow.table)}</code>'),
            ("接口 / 缓存", f'<code>{escape(flow.route)}</code> · <code>{escape(flow.dir_name)}</code>'),
            ("超时来源", "查询超时取自 .env（SQLSERVER_CONFIG.timeout）"),
        ]
    if r:
        mark = '<span class="ok">正常</span>' if r.get("ok") else '<span class="bad">失败</span>'
        if r.get("disabled"):
            mark = '<span class="muted">已停用巡检</span>'
        res = (f'最近检测 {escape(str(health.get("checked_at") or "—"))} · {mark} · {escape(str(r.get("ms") or 0))} ms · '
               f'{escape(str(r.get("msg") or ""))}')
    else:
        res = "当前探针结果：暂无（尚未检测）"
    rows.append(("当前结果", res))
    return "".join(f'<div class="readonly"><b>{escape(k)}：</b>{v}</div>' for k, v in rows)


_HIST_LIMITS = (10, 20, 50)
_HIST_LIMIT_DEFAULT = 20

def _history_rows(limit: int) -> list:
    """读最近 limit 轮探针历史（旧→新），原样返回；异常时返回 []。"""
    try:
        return read_history(limit)
    except Exception:
        return []

def _history_tags(rows: list) -> list:
    """从历史行里收集服务 tag（保持出现顺序，db 单独成列不在此列）。"""
    seen = []
    for r in rows:
        for a in (r.get("apis") or []):
            t = str((a or {}).get("tag") or "")
            if t and t not in seen:
                seen.append(t)
    return seen

def _history_cell(a: dict | None) -> str:
    """单个服务的历史单元格：正常/失败/已停用 + 耗时/错误码。"""
    if not isinstance(a, dict):
        return '<span class="muted">—</span>'
    if a.get("disabled"):
        return '<span class="muted">已停用</span>'
    ms = a.get("ms")
    ms_txt = f"{escape(str(ms))} ms" if ms is not None else ""
    if a.get("ok"):
        return f'<span class="ok">正常</span>' + (f' <span class="muted">{ms_txt}</span>' if ms_txt else "")
    code = a.get("code")
    code_txt = f' <span class="bad">{escape(str(code))}</span>' if code not in (None, "") else ""
    return f'<span class="bad">失败</span>{code_txt}' + (f' <span class="muted">{ms_txt}</span>' if ms_txt else "")

def _history_csv(rows: list) -> Response:
    """巡检历史导出 CSV（带 BOM；列为 时间/结果/数据库/各服务 正常与耗时错误码）。"""
    tags = _history_tags(rows)
    buf = io.StringIO()
    w = csv.writer(buf)
    head = ["时间", "整体结果", "数据库"] + [f"服务 {t}" for t in tags]
    w.writerow(head)
    for r in rows:
        by_tag = {str((a or {}).get("tag") or ""): (a or {}) for a in (r.get("apis") or [])}
        db_ok = "正常" if r.get("db_ok") else "失败"
        line = [_csv_safe(r.get("ts")), "正常" if r.get("all_ok") else "失败", db_ok]
        for t in tags:
            a = by_tag.get(t) or {}
            if not a:
                line.append("—")
            elif a.get("disabled"):
                line.append("已停用")
            elif a.get("ok"):
                line.append(f'正常 {a.get("ms") if a.get("ms") is not None else "-"}ms')
            else:
                code = a.get("code")
                line.append(f'失败 码{code if code not in (None, "") else "-"} {a.get("ms") if a.get("ms") is not None else "-"}ms')
        w.writerow(line)
    fn = f"probe_history_{time.strftime('%Y%m%d_%H%M%S')}.csv"
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{fn}"'})

def _render_history(args=None) -> str:
    """P1-2 巡检历史表：近 N 轮探针历史（时间、每服务 ok/ms/错误码、DB、整体结果）+ 导出 CSV。"""
    args = args or {}
    try:
        limit = int(args.get("limit") or _HIST_LIMIT_DEFAULT)
    except (TypeError, ValueError):
        limit = _HIST_LIMIT_DEFAULT
    limit = min(max(limit, 1), 2000)
    if limit not in _HIST_LIMITS:
        limit = _HIST_LIMIT_DEFAULT
    rows = _history_rows(limit)
    tags = _history_tags(rows)
    try:
        import console_config as _cc
        _disp = {k: (v or {}).get("display_name") for k, v in (_cc.load_config().get("services") or {}).items()}
    except Exception:
        _disp = {}

    hs = _history_summary(limit)
    rate_txt = f'{hs["rate"]}%' if hs.get("rate") is not None else "—"
    summary = (
        f'<p class="hint" style="margin:0 0 12px">近 {hs.get("rounds", 0)} 轮可用率 <b>{escape(rate_txt)}</b> · '
        f'当前最大连续失败 <b>{hs.get("fail_streak", 0)}</b> 次 · 最近恢复 '
        f'{escape(str(hs.get("last_recover") or "—"))} · 数据源 <code>logs/probe_history.jsonl</code>（每轮探针追加，滚动保留最近 2000 行）</p>'
    )
    lim_links = " ".join(
        f'<a class="mini{" on" if n == limit else ""}" href="/admin/login?tab=alerts&sub=history&limit={n}">近 {n} 轮</a>'
        for n in _HIST_LIMITS
    )
    head_cells = "".join(f'<th>服务 {escape(str(_disp.get(t) or t))}<br><span class="muted">#{escape(t)}</span></th>' for t in tags)
    if rows:
        body_rows = []
        for r in rows:
            by_tag = {str((a or {}).get("tag") or ""): (a or {}) for a in (r.get("apis") or [])}
            cells = "".join(f'<td>{_history_cell(by_tag.get(t))}</td>' for t in tags)
            all_ok = r.get("all_ok")
            db_ok = r.get("db_ok")
            body_rows.append(
                f'<tr><td><code>{escape(str(r.get("ts") or "—"))}</code></td>'
                f'<td>{"<span class=ok>正常</span>" if all_ok else "<span class=bad>异常</span>"}</td>'
                f'<td>{"<span class=ok>正常</span>" if db_ok else "<span class=bad>失败</span>"}</td>'
                f'{cells}</tr>'
            )
        body_rows = "\n".join(body_rows)
    else:
        body_rows = f'<tr><td colspan="{3 + max(len(tags), 1)}" class="empty">暂无历史（探针尚未跑过或历史文件不存在）</td></tr>'
    table = f"""
<div class="tbl-wrap" style="margin-top:0"><table>
<thead><tr><th>时间</th><th>整体结果</th><th>数据库</th>{head_cells}</tr></thead>
<tbody>{body_rows}</tbody></table></div>"""
    body = f"""
{_alerts_subtabs("history")}
<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:12px">
  {lim_links}
  <span style="flex:1"></span>
  <a class="mini" href="/admin/alerts/history/export?limit={limit}">导出 CSV（近 {limit} 轮）</a>
</div>
{summary}
{table}"""
    return _shell_html("alerts", body)


def _render_patrol(msg: str = "", msg_kind: str = "err") -> str:
    """R-13 巡检配置中心：每日巡检次数/时间点 + db 与各流程巡检项明细可编辑（顺序取自 flows 注册表） + 导入导出/恢复默认。"""
    import console_config as _cc
    import probe as _probe

    cfg = _cc.load_config()
    patrol = cfg.get("patrol") or {}
    services = cfg.get("services") or {}
    msg_html = f'<div class="msg {escape(msg_kind)}">{escape(msg)}</div>' if msg else ""
    degraded = ""
    if cfg.get("_degraded"):
        degraded = ('<div class="msg err">配置文件存在非法内容，已逐项回落默认：'
                    + escape("；".join(cfg.get("_errors") or [])[:300]) + "（请检查后重新保存）</div>")
    times_txt = ", ".join(patrol.get("times") or [])
    host_on = bool(patrol.get("host_alert_enabled"))

    svc_cards = []
    order = [("db", "数据库")] + [(f.tag, f.name) for f in FLOWS]
    for key, default_name in order:
        c = services.get(key) or _cc.DEFAULT_SERVICES.get(key) or {}
        name = str(c.get("display_name") or default_name)
        slow = int(c.get("slow_ms") if c.get("slow_ms") is not None else _probe.SLOW_MS)
        svc_cards.append(f"""
<div class="card">
  <h3>{escape(name)} <span class="legend">#{escape(key)}</span></h3>
  {_svc_readonly_info(key)}
  <form method="post" action="/admin/alerts/patrol/services" class="cfgrow">
    <input type="hidden" name="service" value="{escape(key)}" />
    <div><label for="dn_{escape(key)}">显示名称（≤30 字）</label>
      <input type="text" id="dn_{escape(key)}" name="display_name" value="{escape(name)}" maxlength="30" /></div>
    <div><label for="sm_{escape(key)}">慢响应阈值 slow_ms（0~60000）</label>
      <input type="number" id="sm_{escape(key)}" name="slow_ms" value="{slow}" min="0" max="60000" step="100" /></div>
    <div class="full"><label for="nt_{escape(key)}">说明备注（≤200 字）</label>
      <input type="text" id="nt_{escape(key)}" name="note" value="{escape(str(c.get('note') or ''))}" maxlength="200" /></div>
    <label class="chk" for="ec_{escape(key)}"><input type="checkbox" id="ec_{escape(key)}" name="enabled_check" value="1"{' checked' if c.get('enabled_check', True) else ''} /> 参与巡检（enabled_check）</label>
    <label class="chk" for="ea_{escape(key)}"><input type="checkbox" id="ea_{escape(key)}" name="enabled_alert" value="1"{' checked' if c.get('enabled_alert', True) else ''} /> 参与告警（enabled_alert）</label>
    <label class="chk" for="ds_{escape(key)}"><input type="checkbox" id="ds_{escape(key)}" name="in_daily_summary" value="1"{' checked' if c.get('in_daily_summary', True) else ''} /> 计入每日摘要（in_daily_summary）</label>
    <div class="full"><button type="submit">保存 {escape(name)} 配置</button></div>
  </form>
</div>""")

    body = f"""
{_alerts_subtabs("patrol")}
{msg_html}{degraded}
<div class="card" style="margin-bottom:16px">
  <h3>每日巡检计划 <span class="legend">保存后下一轮探针即时生效，无需重启</span></h3>
  <p class="hint" style="margin:0 0 12px">每到一个时间点后当天首轮探针发一条日报（去重键为 日期@时间点）。探针采集间隔 {max(PROBE_INTERVAL // 60, 1)} 分钟（来源 .env EXIT_PROBE_INTERVAL_SECONDS，只读，后台不改）。单时间点默认 08:30，与现网行为一致。</p>
  <form method="post" action="/admin/alerts/patrol/config" class="alcfg">
    <label class="f" for="pcount">每日巡检次数（1~24）</label>
    <input type="number" id="pcount" name="count" value="{int(patrol.get('count') or 1)}" min="1" max="24" step="1" onchange="_suggestTimes()" />
    <label class="f" for="ptimes">时间点（HH:MM，英文逗号分隔，数量必须等于次数）</label>
    <input type="text" id="ptimes" name="times" value="{escape(times_txt)}" placeholder="08:30" />
    <label class="f" for="phost"><input type="checkbox" id="phost" name="host_alert_enabled" value="1"{' checked' if host_on else ''} /> 开启宿主机阈值告警（CPU/内存/磁盘 ≥60% 或磁盘剩余 <10% 即告警，默认关）</label>
    <button type="submit">保存巡检计划</button>
    <button type="submit" name="action" value="reset"
      onclick="return confirm('恢复默认巡检计划（1 次 / 08:30，宿主机告警关）？');"
      style="background:var(--surface);color:var(--tx2);border:1px solid var(--line);margin-left:10px">恢复默认巡检计划</button>
  </form>
</div>
<div class="cfggrid">{''.join(svc_cards)}</div>
<div class="card">
  <h3>配置导入 / 导出 <span class="legend">导入前请先导出留底</span></h3>
  <p class="hint" style="margin:0 0 10px">导出为 JSON（含巡检计划、巡检项明细、消息模板三分区，不含下划线元字段）。导入时整份校验，任一字段非法整体拒绝且不改原文件。</p>
  <div class="tpl-act" style="margin-top:0">
    <a class="mini" href="/admin/alerts/patrol/export">导出配置 JSON</a>
    <form method="post" action="/admin/alerts/patrol/reset" style="display:inline;margin:0">
      <input type="hidden" name="section" value="services" />
      <button type="submit" style="background:var(--surface);color:var(--tx2);border:1px solid var(--line)"
        onclick="return confirm('恢复全部巡检项明细为默认（全部启用、阈值 3000）？');">恢复巡检项默认</button>
    </form>
  </div>
  <form method="post" action="/admin/alerts/patrol/import" style="margin-top:12px">
    <label class="f" for="impjson">导入配置 JSON（覆盖三分区）</label>
    <textarea id="impjson" name="payload" rows="6" class="mono" placeholder='{{"schema_version":1,"patrol":{{...}},"services":{{...}},"templates":{{...}}}}'></textarea>
    <div class="tpl-act">
      <button type="submit">导入配置</button>
      <span class="hint" style="margin:0">导入会覆盖当前全部巡检计划、巡检项明细与消息模板。</span>
    </div>
  </form>
</div>
{_CFG_JS}"""
    return _shell_html("alerts", body)


_CFG_JS = """<script>
function _suggestTimes(){
  try{
    var n=parseInt(document.getElementById('pcount').value,10);
    if(!(n>=1&&n<=24))return;
    var out=[],base=8*60+30;
    for(var i=0;i<n;i++){
      var m=(base+Math.round(i*1440/n))%1440;
      out.push(('0'+Math.floor(m/60)).slice(-2)+':'+('0'+(m%60)).slice(-2));
    }
    out.sort();
    document.getElementById('ptimes').value=out.join(', ');
  }catch(e){}
}
</script>"""


_TPL_META = (
    ("test", "后台测试消息", ("stamp",), {"stamp": "2026-12-18 10:00:00"}),
    ("daily_summary", "每日巡检摘要", ("date", "ok_count", "total", "calls", "fails", "err_top"),
     {"date": "2026-12-18", "ok_count": "4", "total": "4", "calls": "128", "fails": "2", "err_top": "503×2"}),
    ("alert_trigger", "异常告警", ("name", "code", "stage", "ts", "detail"),
     {"name": "出门证", "code": "503", "stage": "719.probe", "ts": "12-18 10:00",
      "detail": "读不到主表 formtable_main_719 · 连续失败 2 次"}),
    ("alert_recover", "恢复通知", ("name", "ts"), {"name": "出门证", "ts": "12-18 10:10"}),
    ("alert_ack", "人工确认通知", ("name", "operator", "ts"),
     {"name": "出门证", "operator": "huyn", "ts": "12-18 10:05"}),
)


def _tpl_preview(tpl_id: str, body: str) -> str:
    """示例数据渲染预览（不发送）；渲染异常返回占位文案。"""
    import notify
    meta = next((m for m in _TPL_META if m[0] == tpl_id), None)
    sample = meta[3] if meta else {}
    try:
        return notify._render_body(body if isinstance(body, str) else "", sample)
    except Exception:
        return "（预览失败）"


def _render_templates(msg: str = "", msg_kind: str = "err", preview_id: str = "", preview_body: str = "") -> str:
    """R-14 消息模板中心：5 个模板卡片（编辑区 + 变量说明 + 示例预览 + 保存/恢复默认）。"""
    import console_config as _cc

    cfg = _cc.load_config()
    tpls = cfg.get("templates") or {}
    msg_html = f'<div class="msg {escape(msg_kind)}">{escape(msg)}</div>' if msg else ""
    degraded = ""
    if cfg.get("_degraded"):
        degraded = ('<div class="msg err">配置存在非法内容，已逐项回落默认模板：'
                    + escape("；".join(cfg.get("_errors") or [])[:300]) + "</div>")

    cards = []
    for tpl_id, label, vars_, _sample in _TPL_META:
        cur = str(tpls.get(tpl_id) or _cc.DEFAULT_TEMPLATES.get(tpl_id) or "")
        default_body = str(_cc.DEFAULT_TEMPLATES.get(tpl_id) or "")
        is_default = (cur == default_body)
        shown = preview_body if (preview_id == tpl_id and preview_body) else cur
        prev = _tpl_preview(tpl_id, shown)
        vhtml = "".join(f"<code>{{{escape(v)}}}</code>" for v in vars_)
        big = tpl_id in ("daily_summary", "alert_trigger")
        rows_attr = "4" if big else "2"
        cards.append(f"""
<div class="card" style="margin-bottom:16px">
  <h3>{escape(label)} <span class="legend"><code>{escape(tpl_id)}</code> · {'内置默认' if is_default else '已自定义'}</span></h3>
  <form method="post" action="/admin/alerts/templates/save">
    <input type="hidden" name="tpl_id" value="{escape(tpl_id)}" />
    <label class="f" for="tpl_{escape(tpl_id)}" style="margin-top:0">模板正文（≤500 字，变量占位符格式 <code>{{key}}</code>）</label>
    <textarea id="tpl_{escape(tpl_id)}" name="body" rows="{rows_attr}" maxlength="500">{escape(shown)}</textarea>
    <p class="tplvars">可用变量：{vhtml}（未知变量原样保留；空值替空串；<code>{{detail}}</code> 截断 300 字并去控制字符/换行）</p>
    <p class="hint" style="margin:8px 0 0">示例数据渲染预览：</p>
    <div class="preview">{escape(prev)}</div>
    <div class="tpl-act">
      <button type="submit" name="action" value="save">保存模板</button>
      <button type="submit" name="action" value="preview" style="background:var(--surface);color:var(--tx2);border:1px solid var(--line)">预览</button>
      <button type="submit" name="action" value="reset" style="background:var(--bad-soft);color:var(--bad);border:1px solid var(--bad-border)"
        onclick="return confirm('恢复该模板为内置默认？');">恢复默认</button>
    </div>
  </form>
</div>""")

    body = f"""
{_alerts_subtabs("templates")}
{msg_html}{degraded}
<p class="hint" style="margin:0 0 14px">模板写 logs/console_config.json（R-16），保存后即时生效、无需重启；配置缺失/损坏/正文非法时自动回落内置默认，不影响消息发送。默认模板与现网文案一致。默认正文可随时「恢复默认」找回。</p>
{''.join(cards)}"""
    return _shell_html("alerts", body)


def _render_alerts(msg: str = "", msg_kind: str = "err") -> str:
    """R-02 告警页：通道状态 + 测试按钮 + R-11 在线配置 + 告警记录（按服务/事件筛选）+ 每条确认。"""
    import notify

    st = notify.channel_status()
    env_vals = _alert_env_values()
    args = request.args
    svc = (args.get("service") or "").strip()
    ev = (args.get("event") or "").strip()
    if ev and ev not in notify.EVENTS:
        ev = ""
    rows = notify.read_alerts(50, service=svc, event=ev)
    msg_html = f'<div class="msg {escape(msg_kind)}">{escape(msg)}</div>' if msg else ""

    # 通道状态
    if st["enabled"] and st["configured"]:
        chan = (f'<span class="tag ok">已启用</span> 泛微 OA 消息 · 接收人 {st["receivers"]} 人'
                + (" · 已配备用 Webhook" if st["webhook"] else ""))
    elif st["enabled"]:
        chan = '<span class="tag warn">未配置完整</span> 已置 EXIT_OA_MSG_ENABLED=1，但缺 EXIT_OA_MSG_URL / EXIT_OA_MSG_RECEIVERS / EXIT_OA_MSG_CODE / EXIT_OA_MSG_APPID 之一'
    else:
        chan = ('<span class="tag warn">未启用</span> 当前 EXIT_OA_MSG_ENABLED=0，告警只写 logs/alerts.jsonl 不发消息'
                + (" · 备用 Webhook 已配置" if st["webhook"] else ""))
    last = st.get("last") or {}
    if last:
        mark = '<span class="ok">成功</span>' if last.get("ok") else '<span class="bad">未发出</span>'
        last_txt = f'上次发送：{escape(str(last.get("ts") or ""))} {mark} · {escape(str(last.get("detail") or ""))}'
    else:
        last_txt = "上次发送：暂无记录"
    rule_txt = (f'规则：连续失败 ≥ {st["fail_threshold"]} 次触发 · 连续成功 ≥ {st["recover_threshold"]} 次发恢复 · '
                f'冷却 {st["cooldown"]} 秒内不重复提醒')

    guide = ""
    if not (st["enabled"] and st["configured"]):
        guide = """
<div class="card" style="margin-bottom:16px;border-color:var(--warn-border)">
  <h3>告警通道尚未就绪（可用上方「告警配置」直接改，或在 .env 改后重启 worker）</h3>
  <p class="hint" style="margin:0;color:var(--tx2)">泛微 E9 口径（.env）：<code>EXIT_OA_MSG_ENABLED=1</code>、<code>EXIT_OA_MSG_URL</code>（OA 根地址 http://host:port，自动补 /api/ec/dev/...）、
  <code>EXIT_OA_MSG_APPID</code>（OA 库 ECOLOGY_BIZ_EC.APPID）、<code>EXIT_OA_MSG_CODE</code>（消息来源对外 code，即 ECOLOGY_MESSAGE_TYPE.typecode）、
  <code>EXIT_OA_MSG_SENDER</code>（创建人 creater：系统 id/登录名/工号/姓名）、<code>EXIT_OA_MSG_RECEIVERS</code>（接收人 userIdList，逗号分隔）。
  <code>EXIT_OA_MSG_TOKEN_URL</code> 留空即可（默认取 URL 的 scheme://host:port）；<code>EXIT_OA_MSG_CPK</code> 留空按 123。
  token 由 regist + applytoken 自动换取并缓存。备用 Webhook 填 <code>EXIT_ALERT_WEBHOOK_URL</code>。启用开关/接收人/阈值/冷却/Webhook 都可在上方表单直接保存（写 .env 并本进程热生效）。</p>
  <p class="hint" style="margin:8px 0 0;color:var(--muted)">OA 侧配置位置：<b>后台 → 应用中心 → 消息中心 → 消息类型设置</b>（相关菜单：消息中心配置 / 提醒设置维护 / 消息推送日志）。
  注意：该入口在「应用中心」(relatedModuleId=28)，不在「集成中心 → 功能集成」里，后者十二项都不用于普通 OA 消息推送。
  两项前置缺一不可：<b>APPID 必须已在 ECOLOGY_BIZ_EC 存在</b>（否则 regist 报「注册失败没有在找到正确的APPID」）；
  <b>消息来源 code 必须已在 ECOLOGY_MESSAGE_TYPE 建好</b>（否则发消息报「无法找到自定义消息来源,请检查配置」）。
  这两项都需 OA 管理员/DBA 写库，本服务账号为只读。消息来源的内部 id 与对外 code 未必相同，传接口的是 <code>typecode</code>。</p>
</div>"""

    if rows:
        body_rows = "\n".join(
            f'<tr><td>{escape(str(r.get("ts") or ""))}</td>'
            f'<td class="audit-ev">{escape(str(r.get("tag") or r.get("service") or ""))}</td>'
            f'<td><span class="tag {_ALERT_EVENT_CLS.get(str(r.get("event") or ""), "warn")}">'
            f'{escape(_ALERT_EVENT_LABEL.get(str(r.get("event") or ""), str(r.get("event") or "")))}</span></td>'
            f'<td>{escape(str(r.get("code") or "—"))}</td>'
            f'<td>{escape(str(r.get("stage") or "—"))}</td>'
            f'<td>{"已通知" if r.get("notified") else ("静默未发" if r.get("muted") else "未通知")}</td>'
            f'<td>{escape(str(r.get("detail") or "")[:120])}</td>'
            f'<td>{escape(str(r.get("operator") or "—"))}</td>'
            f'<td>{"已确认" if r.get("acked") or r.get("acked_at") else "—"}</td>'
            f'<td>' + (f'<form method="post" action="/admin/alerts/ack" style="margin:0">'
                       f'<input type="hidden" name="service" value="{escape(str(r.get("service") or ""))}" />'
                       f'<button type="submit" style="padding:5px 12px;font-size:12px">确认</button></form>'
                       if (r.get("event") == "trigger" and not r.get("acked")) else "—") + '</td></tr>'
            for r in rows
        )
    else:
        body_rows = '<tr><td colspan="10" class="empty">暂无告警记录（探针每轮检测后由状态机自动写入）</td></tr>'

    opts_svc = "".join(
        f'<option value="{escape(s)}"{" selected" if s == svc else ""}>{escape(label)}</option>'
        for s, label in (("", "全部服务"), ("db", "数据库")) + tuple((f.tag, f.name) for f in FLOWS)
        + (("server", "宿主机"),))
    opts_ev = "".join(
        f'<option value="{escape(k)}"{" selected" if k == ev else ""}>{escape(v)}</option>'
        for k, v in (("", "全部事件"),) + tuple((k, _ALERT_EVENT_LABEL[k]) for k in notify.EVENTS))

    _mu = st.get("mute") or notify.get_mute()
    if _mu.get("active"):
        _mu_reason = f'，原因：{escape(str(_mu.get("reason") or ""))}' if _mu.get("reason") else ""
        mute_html = (
            f'<p class="hint" style="margin:0 0 10px;color:var(--tx2)"><span class="tag warn">告警静默中</span> '
            f'至 {escape(str(_mu.get("until_text") or ""))}（剩余 {escape(str(_mu.get("left_text") or ""))}'
            f'，操作人 {escape(str(_mu.get("operator") or "—"))}{_mu_reason}）· 期间告警照常记录但不发通知</p>'
            f'<form method="post" action="/admin/alerts/mute" style="display:inline-flex;gap:8px;margin:0 0 12px">'
            f'<input type="hidden" name="action" value="cancel" />'
            f'<input type="hidden" name="next" value="alerts" />'
            f'<button type="submit">取消静默</button></form>'
        )
    else:
        _mute_opts = "".join(
            f'<option value="{mins}">{label}</option>'
            for mins, label in ((30, "静默 30 分钟"), (60, "静默 1 小时"), (120, "静默 2 小时"))
        )
        mute_html = (
            f'<form method="post" action="/admin/alerts/mute" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:0 0 12px">'
            f'<input type="hidden" name="action" value="mute" />'
            f'<input type="hidden" name="next" value="alerts" />'
            f'<span class="hint" style="margin:0">告警静默（维护或发布时临时免打扰，到期自动恢复通知）：</span>'
            f'<select name="minutes" aria-label="静默时长">{_mute_opts}</select>'
            f'<input type="text" name="reason" maxlength="100" placeholder="原因（选填，≤100 字）" aria-label="静默原因" style="width:200px" />'
            f'<button type="submit" style="padding:6px 12px;font-size:12px">开启静默</button></form>'
        )

    _en = env_vals.get("EXIT_OA_MSG_ENABLED", "") in ("1", "true", "on", "yes")
    cfg_card = f"""
<div class="card" style="margin-bottom:16px">
  <h3>告警配置 <span class="legend">写入 .env，立即对本进程生效</span></h3>
  <p class="hint" style="margin:0 0 12px">只允许改以下白名单键（EXIT_OA_MSG_ENABLED / EXIT_OA_MSG_RECEIVERS / EXIT_ALERT_*）；口令、数据库口令、HMAC 密钥等键不在白名单，页面既不可读也不可写。写入后 .env 立即更新，本进程配置热生效（其它 worker 需 reload 才同步）。</p>
  <form method="post" action="/admin/alerts/config" class="alcfg">
    <label class="f" for="cfgreg"><input type="checkbox" name="EXIT_OA_MSG_ENABLED" id="cfgreg" value="1"{' checked' if _en else ''} /> 启用泛微 OA 消息发送（EXIT_OA_MSG_ENABLED）</label>
    <label class="f" for="cfgrecv">接收人（EXIT_OA_MSG_RECEIVERS，OA 人员 ID，逗号分隔）</label>
    <input type="text" name="EXIT_OA_MSG_RECEIVERS" id="cfgrecv" value="{escape(env_vals.get('EXIT_OA_MSG_RECEIVERS', ''))}" placeholder="38" />
    <label class="f" for="cfgfail">连续失败触发阈值（EXIT_ALERT_FAIL_THRESHOLD）</label>
    <input type="text" name="EXIT_ALERT_FAIL_THRESHOLD" id="cfgfail" value="{escape(env_vals.get('EXIT_ALERT_FAIL_THRESHOLD', '') or str(st['fail_threshold']))}" placeholder="2" />
    <label class="f" for="cfgrec">连续成功恢复阈值（EXIT_ALERT_RECOVER_THRESHOLD）</label>
    <input type="text" name="EXIT_ALERT_RECOVER_THRESHOLD" id="cfgrec" value="{escape(env_vals.get('EXIT_ALERT_RECOVER_THRESHOLD', '') or str(st['recover_threshold']))}" placeholder="2" />
    <label class="f" for="cfgcool">同服务冷却秒数（EXIT_ALERT_COOLDOWN_SECONDS）</label>
    <input type="text" name="EXIT_ALERT_COOLDOWN_SECONDS" id="cfgcool" value="{escape(env_vals.get('EXIT_ALERT_COOLDOWN_SECONDS', '') or str(st['cooldown']))}" placeholder="1800" />
    <label class="f" for="cfghook">备用 Webhook 地址（EXIT_ALERT_WEBHOOK_URL，企业微信/钉钉群机器人，留空=不用）</label>
    <input type="text" name="EXIT_ALERT_WEBHOOK_URL" id="cfghook" value="{escape(env_vals.get('EXIT_ALERT_WEBHOOK_URL', ''))}" placeholder="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=..." />
    <button type="submit">保存告警配置</button>
    <a class="mini" href="/admin/alerts/config/export" style="margin-left:12px;padding:10px 16px">导出 Excel</a>
  </form>
</div>"""

    body = f"""
{_alerts_subtabs("alerts")}
<div class="card" style="margin-bottom:16px">
  <h3>告警通道 {'' if st['enabled'] else '<span class="tag warn">干跑模式</span>'}</h3>
  <p style="margin:0 0 8px;font-size:13px;color:var(--tx)">{chan}</p>
  <p class="hint" style="margin:0 0 6px">{escape(rule_txt)}</p>
  <p class="hint" style="margin:0 0 12px">{escape(last_txt)}</p>
  {mute_html}
  <form method="post" action="/admin/alerts/test" style="display:inline-flex;gap:10px;align-items:center;margin:0">
    <button type="submit">发送测试消息</button>
    <span class="hint" style="margin:0">未启用时空跑只记日志，不发外网请求。</span>
  </form>
  {msg_html}
</div>
{cfg_card}
{guide}
<div class="card" style="margin-bottom:12px;padding:14px 18px">
  <form method="get" action="/admin/login" class="flt" style="margin-top:0">
    <input type="hidden" name="tab" value="alerts" />
    <label class="hint" for="fsvc" style="margin:0">服务</label>
    <select name="service" id="fsvc">{opts_svc}</select>
    <label class="hint" for="fev" style="margin:0">事件</label>
    <select name="event" id="fev">{opts_ev}</select>
    <button type="submit">筛选</button>
    <span class="hint" style="margin:0">最近 50 条</span>
  </form>
</div>
<div class="tbl-wrap" style="margin-top:0"><table>
  <thead><tr><th>时间</th><th>服务</th><th>事件</th><th>错误码</th><th>阶段</th><th>通知</th><th>说明</th><th>确认人</th><th>状态</th><th>操作</th></tr></thead>
  <tbody>{body_rows}</tbody>
</table></div>"""
    return _shell_html("alerts", body)


def _render_security() -> str:
    """异常请求面板：解析 gunicorn Invalid request，按 IP 聚合 + 类型分类 + 明细列表。"""
    try:
        days = int(request.args.get("days") or 7)
    except (TypeError, ValueError):
        days = 7
    days = max(1, min(days, 30))

    data = parse_security_events(limit=50, days=days)
    evts = data["events"]
    by_ip = data["by_ip"]
    by_type = data["by_type"]
    total = data["total"]
    log_missing = data.get("log_missing", False)

    # ── 类型统计卡片 ──
    type_cards = []
    for label in ["RDP 探测", "SSH 探测", "HTTP/2 探测", "畸形 LF", "空请求", "其它"]:
        n = by_type.get(label, 0)
        desc = next((d for _, _, d in _SEC_TYPE_RULES if _ == label), "未识别类型")
        cls = "bad" if n > 0 else "gray"
        type_cards.append(
            f'<div class="card"><div class="hd"><h3>{label}</h3>'
            f'<span class="legend" style="color:var(--{cls})">{n} 次</span></div>'
            f'<div class="body"><p class="hint" style="margin:0">{escape(desc)}</p></div></div>'
        )
    type_row = '<div style="display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-bottom:16px">' + "".join(type_cards) + "</div>"

    # ── Top IP 排行 ──
    ip_rows = []
    for ip, info in by_ip.items():
        ip_rows.append(
            f"<tr>"
            f"<td><code>{escape(ip)}</code></td>"
            f"<td><span class=\"legend\">{escape(info.get('hint') or '未知')}</span></td>"
            f"<td><b>{info['count']}</b></td>"
            f"<td class=\"mono\" style=\"font-size:12px\">{escape(info['first'])}</td>"
            f"<td class=\"mono\" style=\"font-size:12px\">{escape(info['last'])}</td>"
            f"</tr>"
        )
    if ip_rows:
        ip_table = f"""
<div class="card"><div class="hd"><h3>近{days}天异常 IP 排行（Top {len(ip_rows)}）</h3>
  <span class="legend">共 {total} 条异常请求</span></div>
  <div class="tbl-wrap" style="margin-top:0"><table>
    <thead><tr><th>IP</th><th>归属判断</th><th>次数</th><th>首次出现</th><th>末次出现</th></tr></thead>
    <tbody>{''.join(ip_rows)}</tbody>
  </table></div></div>"""
    else:
        ip_table = f'<div class="card"><div class="body"><p class="hint">近{days}天内无异常请求记录' + ('（日志文件不存在）' if log_missing else '') + '</p></div></div>'

    # ── 明细列表 ──
    det_rows = []
    for e in evts:
        type_badge = {"RDP 探测": "bad", "SSH 探测": "bad", "HTTP/2 探测": "warn", "畸形 LF": "warn", "空请求": "gray"}.get(e["type"], "gray")
        det_rows.append(
            f"<tr>"
            f"<td class=\"mono\" style=\"font-size:12px;white-space:nowrap\">{escape(e['ts'])}</td>"
            f"<td><code>{escape(e['ip'])}</code><br/><span class=\"legend\" style=\"font-size:11px\">{escape(e.get('hint') or '')}</span></td>"
            f"<td><span class=\"badge\" style=\"background:var(--{type_badge}-soft);color:var(--{type_badge});border:1px solid var(--{type_badge}-border);padding:1px 6px;border-radius:4px;font-size:12px\">{escape(e['type'])}</span></td>"
            f"<td class=\"mono\" style=\"font-size:11px;max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap\" title=\"{escape(e['content'])}\">{escape(e['content'])}</td>"
            f"</tr>"
        )
    det_table = ""
    if det_rows:
        det_table = f"""
<div class="card"><div class="hd"><h3>最近异常请求明细（新→旧，最多 50 条）</h3></div>
  <div class="tbl-wrap" style="margin-top:0"><table>
    <thead><tr><th>时间</th><th>来源 IP</th><th>类型</th><th>请求内容片段</th></tr></thead>
    <tbody>{''.join(det_rows)}</tbody>
  </table></div></div>"""

    # ── 安全分析说明 ──
    analysis = """
<div class="card" style="border-left:3px solid var(--warn)"><div class="hd"><h3>安全分析与处置建议</h3></div>
<div class="body">
<p style="margin:0 0 8px"><b>这些是什么？</b> 来自公网的畸形 HTTP 请求，被 gunicorn 以 400 拒绝后写入 error log。全部是外部扫描器/僵尸网络的噪声，不是业务流量，不影响服务功能。</p>
<table style="width:100%;font-size:13px;border-collapse:collapse;margin:8px 0">
<tr style="border-bottom:1px solid var(--line-soft)"><td style="padding:4px 8px;width:110px"><b>RDP 探测</b></td><td style="padding:4px 8px">远程桌面暴力破解器把 5000 误认为 RDP（默认 3389）端口，探测不通后继续扫描其它 IP。</td></tr>
<tr style="border-bottom:1px solid var(--line-soft)"><td style="padding:4px 8px"><b>SSH 探测</b></td><td style="padding:4px 8px">扫描器把 5000 当作 SSH（默认 22）端口，发送 SSH 版本字符串。</td></tr>
<tr style="border-bottom:1px solid var(--line-soft)"><td style="padding:4px 8px"><b>HTTP/2 探测</b></td><td style="padding:4px 8px">探测是否支持 HTTP/2。gunicorn 是 h1，必报 Invalid。通常来自 CDN 或安全扫描器。</td></tr>
<tr style="border-bottom:1px solid var(--line-soft)"><td style="padding:4px 8px"><b>畸形 LF / 空包</b></td><td style="padding:4px 8px">Nmap 或目录爆破器发送单字节 LF / 空包，是典型僵尸网络扫描行为。</td></tr>
</table>
<p style="margin:8px 0 4px"><b>处置建议</b></p>
<ul style="margin:4px 0 0 18px;padding:0;font-size:13px;line-height:1.8">
<li><b>短期</b>：同一 IP &gt; 5 次/天 → 在云防火墙/安全组封禁。</li>
<li><b>中期</b>：nginx 反代层只放行内网 IP 直连 5000，公网走 80/443 → nginx 反代。</li>
<li><b>长期</b>：云控制台对 5000 端口设「拒绝公网」规则，仅允许 VPN 或内网网段访问。</li>
</ul>
</div></div>"""

    days_opts = "".join(
        f'<a class="mini{" on" if d == days else ""}" href="/admin/login?tab=security&days={d}">{d} 天</a>'
        for d in (1, 7, 14, 30)
    )

    body = f"""
<div class="page">
<h2>异常请求监控 <span class="legend">数据源：{escape(_SECURITY_LOG_FILE)} · 近{days}天 · 共 {total} 条</span></h2>
<div class="subtabs" style="margin-bottom:16px">{days_opts}</div>
{type_row}
{ip_table}
{det_table}
{analysis}
<p class="hint" style="margin-top:8px">日志路径：<code>{escape(_SECURITY_LOG_FILE)}</code>。若显示「日志文件不存在」，请确认 gunicorn <code>--error-logfile</code> 参数指向该路径。</p>
</div>"""
    return _shell_html("security", body)


def _render_login_or_shell(data: dict) -> str:
    tab = (request.args.get("tab") or "dash").strip().lower()
    if tab not in TABS:
        tab = "dash"
    if tab == "dash":
        return _render_dash(data, frag=(request.args.get("frag") == "1"))
    if tab == "services":
        msg = (request.args.get("msg") or "").strip()
        kind = "ok" if request.args.get("kind") == "ok" else "err"
        return _render_services(data, msg=msg, msg_kind=kind)
    if tab == "logs":
        return _render_logs(data, request.args)
    if tab == "alerts":
        sub = (request.args.get("sub") or "").strip().lower()
        msg = (request.args.get("msg") or "").strip()
        kind = "ok" if request.args.get("kind") == "ok" else "err"
        if sub == "patrol":
            return _render_patrol(msg, kind)
        if sub == "history":
            return _render_history(request.args)
        if sub == "templates":
            return _render_templates(msg, kind)
        return _render_alerts()
    if tab == "security":
        return _render_security()
    try:
        ops_limit = int(request.args.get("ops_limit") or 20)
    except (TypeError, ValueError):
        ops_limit = 20
    try:
        ops_page = int(request.args.get("ops_page") or 1)
    except (TypeError, ValueError):
        ops_page = 1
    try:
        auth_page = int(request.args.get("auth_page") or 1)
    except (TypeError, ValueError):
        auth_page = 1
    return _render_settings(ops_limit=ops_limit, ops_page=ops_page, auth_page=auth_page)


# ============================ 路由 ============================

@console_bp.route("/admin/login", methods=["GET"])
def admin_login_page():
    """统一入口：未登录渲染登录卡，已登录渲染对应页签（默认大盘）。

    未登录时不 302 到自身（那会形成 ?next=/admin/login 死循环），直接渲染登录卡。
    """
    if not is_admin_allowed():
        nxt = request.args.get("next") or "/admin/login"
        return render_login_page(nxt)
    _tab_req = (request.args.get("tab") or "dash").strip().lower()
    if request.args.get("probe") == "1" and _tab_req in ("", "dash") and request.args.get("frag") != "1":
        # P0-2：大盘「立即检测」入口，同步跑一轮探针（日志页仍走自己的 probe=1 逻辑）
        try:
            get_health(force=True)
        except Exception:
            pass
    data = _build_dashboard_data()
    return _render_login_or_shell(data)


@console_bp.route("/admin/console/data", methods=["GET"])
def admin_console_data():
    guard = require_admin("/admin/login?tab=dash")
    if guard is not None:
        return guard
    return jsonify(_build_dashboard_data())


def _redirect_to(tab: str, keep_query: bool = True):
    """旧地址统一落地到 /admin/login 页签（保留筛选参数，去掉旧 path）。"""
    qs = []
    if keep_query:
        for k in ("requestid", "path", "action", "probe"):
            v = request.args.get(k)
            if v:
                qs.append(f"{k}={v}")
    url = f"/admin/login?tab={tab}"
    if qs:
        url += "&" + "&".join(qs)
    return redirect(url)


@console_bp.route("/admin/console", methods=["GET"])
def legacy_console():
    return _redirect_to("dash", keep_query=False)


@console_bp.route("/admin/services", methods=["GET"])
def legacy_services():
    return _redirect_to("services", keep_query=False)


@console_bp.route("/admin/logs", methods=["GET"])
def legacy_logs():
    return _redirect_to("logs")


@console_bp.route("/admin/change-token", methods=["GET"])
def legacy_settings():
    return _redirect_to("settings", keep_query=False)


def _alerts_write_guard():
    """告警写操作守门：未登录 302 回登录；返回响应对象或 None。

    只用 require_admin（与 /admin/console/data 同口径），POST 表单走同源会话 cookie
    （SESSION_COOKIE_SAMESITE=Lax 已挡跨站 POST）。
    """
    if not is_admin_allowed():
        return redirect("/admin/login")
    return None


@console_bp.route("/admin/cache/clean", methods=["POST"])
def admin_cache_clean():
    """R-08 单流程缓存清理：POST tag(+dir 校验)，只删该流程 output_dir 顶层的 *.html，幂等，写审计。"""
    if not is_admin_allowed():
        _safe_record_denied("未登录")
        return redirect("/admin/login")
    tag = (request.form.get("tag") or "").strip()
    token = (request.form.get("dir") or "").strip()
    flow, real_dir, err = _resolve_flow_for_clean(tag, token)
    if flow is None:
        _record_ops_event("cache_clean_denied", False, err or "非法请求", tag=tag)
        if request.headers.get("Accept", "").find("application/json") >= 0:
            return jsonify({"ok": False, "error": err or "非法请求"}), 400
        return redirect("/admin/login?tab=dash&clean_err=" + _url_quote(err or "非法请求"))
    deleted = _clear_flow_cache(real_dir)
    _record_ops_event("cache_clean", True, f"dir={flow.dir_name}", tag=flow.tag, deleted=deleted)
    if request.headers.get("Accept", "").find("application/json") >= 0:
        return jsonify({"ok": True, "tag": flow.tag, "deleted": deleted, "dir": flow.dir_name})
    return redirect(f"/admin/login?tab=dash&clean_done={flow.tag}&clean_n={deleted}")

@console_bp.route("/admin/cache/clean_expired", methods=["POST"])
def admin_cache_clean_expired():
    """P1-3 按 mtime 清理单流程过期缓存页（>SPA_CACHE_KEEP_DAYS 天）：同 R-08 校验/锁/审计/JSON 口径。"""
    if not is_admin_allowed():
        _safe_record_denied("未登录")
        return redirect("/admin/login")
    tag = (request.form.get("tag") or "").strip()
    token = (request.form.get("dir") or "").strip()
    flow, real_dir, err = _resolve_flow_for_clean(tag, token)
    if flow is None:
        _record_ops_event("cache_expired_denied", False, err or "非法请求", tag=tag)
        if request.headers.get("Accept", "").find("application/json") >= 0:
            return jsonify({"ok": False, "error": err or "非法请求"}), 400
        return redirect("/admin/login?tab=dash&exp_err=" + _url_quote(err or "非法请求"))
    days = _config.SPA_CACHE_KEEP_DAYS
    deleted = _clear_expired_flow_cache(real_dir, keep_days=days)
    _record_ops_event("cache_expired_clean", True, f"dir={flow.dir_name} keep_days={days}",
                      tag=flow.tag, deleted=deleted)
    if request.headers.get("Accept", "").find("application/json") >= 0:
        return jsonify({"ok": True, "tag": flow.tag, "deleted": deleted, "dir": flow.dir_name, "keep_days": days})
    return redirect(f"/admin/login?tab=dash&exp_done={flow.tag}&exp_n={deleted}")

@console_bp.route("/admin/services/try_run", methods=["POST"])
def admin_services_try_run():
    """R-10 试跑一次：POST tag（可选 requestid），只读查询 + 内存渲染，不写缓存页。写审计。"""
    wants_json = request.headers.get("Accept", "").find("application/json") >= 0
    if not is_admin_allowed():
        _record_ops_event("try_run_denied", False, "未登录", tag=(request.form.get("tag") or "").strip())
        if wants_json:
            return jsonify({"ok": False, "error": "未登录"}), 401
        return redirect("/admin/login")
    _body = request.get_json(silent=True) if request.is_json else None
    if not isinstance(_body, dict):
        _body = {}
    tag = (request.form.get("tag") or _body.get("tag") or "").strip()
    rid = str(request.form.get("requestid") or _body.get("requestid") or "").strip()
    res = _api_try_run(tag, rid)
    _record_ops_event(
        "try_run" if res.get("ok") else "try_run_failed", bool(res.get("ok")),
        f"ms={res.get('ms')} stage={res.get('stage') or '-'} code={res.get('error_code') or '-'}",
        tag=res.get("tag") or tag,
    )
    if wants_json:
        return jsonify(res), (200 if res.get("ok") else 400)
    return _render_services(_build_dashboard_data(), try_res=res)


def _patrol_form_plan(form) -> tuple:
    """解析巡检计划表单 → (data, err)。times 支持中英文逗号/空格分隔。"""
    try:
        cnt = int(str(form.get("count") or "").strip())
    except (TypeError, ValueError):
        return None, "每日巡检次数需为 1~24 的整数"
    raw_times = str(form.get("times") or "").replace("，", ",").replace("；", ",").replace(";", ",")
    times = [t.strip() for t in raw_times.replace(" ", ",").split(",") if t.strip()]
    data = {"count": cnt, "times": times,
            "host_alert_enabled": form.get("host_alert_enabled") in ("1", "on", "true", "yes")}
    return data, ""


def _svc_form_data(form) -> dict:
    """巡检项表单 → 六字段 dict（布尔字段以勾选为准，数字字段交给 console_config 校验）。"""
    try:
        slow = int(str(form.get("slow_ms") or "").strip())
    except (TypeError, ValueError):
        slow = str(form.get("slow_ms") or "").strip()
    return {
        "display_name": str(form.get("display_name") or "").strip(),
        "enabled_check": form.get("enabled_check") in ("1", "on", "true", "yes"),
        "enabled_alert": form.get("enabled_alert") in ("1", "on", "true", "yes"),
        "slow_ms": slow,
        "note": str(form.get("note") or ""),
        "in_daily_summary": form.get("in_daily_summary") in ("1", "on", "true", "yes"),
        "complete_node": str(form.get("complete_node") or "").strip(),
    }


@console_bp.route("/admin/alerts/patrol/config", methods=["POST"])
def admin_patrol_config():
    """R-13 保存每日巡检计划（次数/时间点/宿主机告警开关）。"""
    guard = _alerts_write_guard()
    if guard is not None:
        return guard
    import console_config as _cc

    if (request.form.get("action") or "").strip() == "reset":
        ok, msg = _cc.reset_section("patrol", operator=_cfg_operator(), ip=request.remote_addr or "")
        return _render_patrol(("巡检计划" + msg) if ok else ("恢复默认失败：" + msg), "ok" if ok else "err"), (200 if ok else 400)
    data, err = _patrol_form_plan(request.form)
    if err:
        return _render_patrol(err, "err"), 400
    ok, msg = _cc.save_section("patrol", data, operator=_cfg_operator(), ip=request.remote_addr or "")
    if ok:
        return _render_patrol(f"巡检计划已保存（每天 {data['count']} 次：{', '.join(sorted(data['times']))}），下一轮探针生效。", "ok")
    return _render_patrol("保存失败：" + msg, "err"), 400


@console_bp.route("/admin/alerts/patrol/services", methods=["POST"])
def admin_patrol_services():
    """R-13 保存单个巡检项明细（display_name/enabled_check/enabled_alert/slow_ms/note/in_daily_summary）。"""
    guard = _alerts_write_guard()
    if guard is not None:
        return guard
    import console_config as _cc

    key = (request.form.get("service") or "").strip()
    next_tab = (request.form.get("next") or "").strip()
    wants_json = request.headers.get("Accept", "").find("application/json") >= 0
    if key not in _cc.SERVICE_KEYS:
        if next_tab == "services" and not wants_json:
            return _render_services(_build_dashboard_data(), msg="未知巡检项", msg_kind="err"), 400
        return _render_patrol("未知巡检项", "err"), 400
    ok, msg = _cc.save_section("services", {key: _svc_form_data(request.form)},
                               operator=_cfg_operator(), ip=request.remote_addr or "")
    if wants_json:
        return jsonify({"ok": ok, "msg": msg, "service": key}), (200 if ok else 400)
    text = (f"巡检项 #{key} 配置已保存，下一轮探针生效。" if ok else f"巡检项 #{key} 保存失败：{msg}")
    if next_tab == "services":
        return _render_services(_build_dashboard_data(), msg=text, msg_kind="ok" if ok else "err"), (200 if ok else 400)
    return _render_patrol(text, "ok" if ok else "err"), (200 if ok else 400)


@console_bp.route("/admin/alerts/patrol/reset", methods=["POST"])
def admin_patrol_reset():
    """R-13 恢复某分区默认（patrol / services / templates）。"""
    guard = _alerts_write_guard()
    if guard is not None:
        return guard
    import console_config as _cc

    section = (request.form.get("section") or "").strip()
    if section not in ("patrol", "services"):
        return _render_patrol("未知分区", "err"), 400
    ok, msg = _cc.reset_section(section, operator=_cfg_operator(), ip=request.remote_addr or "")
    label = "巡检计划" if section == "patrol" else "巡检项明细"
    if ok:
        return _render_patrol(label + "已恢复默认，下一轮探针生效。", "ok")
    return _render_patrol("恢复默认失败：" + msg, "err"), 400


@console_bp.route("/admin/alerts/patrol/import", methods=["POST"])
def admin_patrol_import():
    """R-13 导入整份配置 JSON（三分区全覆盖校验，非法整体拒绝）。"""
    guard = _alerts_write_guard()
    if guard is not None:
        return guard
    import console_config as _cc

    text = str(request.form.get("payload") or "")
    if len(text) > 20000:
        return _render_patrol("导入内容过大（上限 20000 字）", "err"), 400
    ok, msg = _cc.import_config(text, operator=_cfg_operator(), ip=request.remote_addr or "")
    if ok:
        return _render_patrol("配置已导入并生效。", "ok")
    return _render_patrol("导入失败：" + msg, "err"), 400


@console_bp.route("/admin/alerts/patrol/export", methods=["GET"])
def admin_patrol_export():
    """R-13 导出整份配置 JSON（只读，不落盘）。"""
    if not is_admin_allowed():
        return redirect("/admin/login")
    import console_config as _cc

    fn = f"console_config_{time.strftime('%Y%m%d_%H%M%S')}.json"
    return Response(_cc.export_config(), mimetype="application/json; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{fn}"'})


@console_bp.route("/admin/alerts/history/export", methods=["GET"])
def admin_history_export():
    """P1-2 巡检历史导出 CSV（只读 probe_history.jsonl，不落盘），登录守卫同页面。"""
    if not is_admin_allowed():
        return redirect("/admin/login")
    try:
        limit = int(request.args.get("limit") or _HIST_LIMIT_DEFAULT)
    except (TypeError, ValueError):
        limit = _HIST_LIMIT_DEFAULT
    if limit not in _HIST_LIMITS:
        limit = _HIST_LIMIT_DEFAULT
    return _history_csv(_history_rows(limit))


@console_bp.route("/admin/audit/export.csv", methods=["GET"])
def admin_audit_export():
    """运维/登录审计导出 CSV（只读 jsonl，不落盘），登录守卫同页面。"""
    if not is_admin_allowed():
        return redirect("/admin/login")
    kind = (request.args.get("kind") or "ops").strip().lower()
    if kind not in ("ops", "auth"):
        kind = "ops"
    try:
        n = int(request.args.get("n") or 200)
    except (TypeError, ValueError):
        n = 200
    n = max(1, min(n, _AUDIT_EXPORT_MAX))
    return _audit_export_csv(kind, n)

@console_bp.route("/admin/alerts/mute", methods=["POST"])
def admin_alerts_mute():
    """P0-1 告警静默窗口：action=mute(+minutes 1~1440) 开启，action=cancel 取消。写运维审计。"""
    guard = _alerts_write_guard()
    if guard is not None:
        return guard
    import notify

    action = (request.form.get("action") or "").strip()
    nxt = (request.form.get("next") or "").strip()
    tab = nxt if nxt in ("dash", "alerts") else "alerts"
    if action == "cancel":
        ok, msg = notify.clear_mute(operator=_cfg_operator())
    else:
        ok, msg = notify.set_mute(request.form.get("minutes"), operator=_cfg_operator(),
                                  reason=request.form.get("reason") or "")
    _record_ops_event("alert_mute", ok, f"action={action or 'mute'} · {msg}", operator=_cfg_operator())
    if request.headers.get("Accept", "").find("application/json") >= 0:
        return jsonify({"ok": ok, "msg": msg, "mute": notify.get_mute()}), (200 if ok else 400)
    return redirect(f"/admin/login?tab={tab}")


@console_bp.route("/admin/alerts/templates/save", methods=["POST"])
def admin_templates_save():
    """R-14 保存 / 预览 / 恢复单个消息模板。"""
    guard = _alerts_write_guard()
    if guard is not None:
        return guard
    import console_config as _cc

    tpl_id = (request.form.get("tpl_id") or "").strip()
    body = str(request.form.get("body") or "")
    action = (request.form.get("action") or "save").strip()
    if tpl_id not in _cc.TEMPLATE_IDS:
        return _render_templates("未知模板 id", "err"), 400
    if action == "preview":
        if len(body) > 500:
            return _render_templates("预览失败：模板不能超过 500 字", "err", tpl_id, body[:500]), 400
        return _render_templates("以下为示例数据渲染结果（未保存、未发送）。", "ok", tpl_id, body)
    if action == "reset":
        # 逐模板恢复：只把该模板写回内置默认正文，不连带重置其它已自定义模板
        ok, msg = _cc.save_section("templates", {tpl_id: _cc.DEFAULT_TEMPLATES[tpl_id]},
                                   operator=_cfg_operator(), ip=request.remote_addr or "")
        if not ok:
            return _render_templates("恢复默认失败：" + msg, "err"), 400
        return _render_templates(f"模板 {tpl_id} 已恢复为内置默认。", "ok")
    ok, msg = _cc.save_section("templates", {tpl_id: body}, operator=_cfg_operator(), ip=request.remote_addr or "")
    if ok:
        return _render_templates(f"模板 {tpl_id} 已保存，下一次发送即时生效。", "ok")
    return _render_templates(f"保存失败：{msg}", "err", tpl_id, body), 400


def _url_quote(v: str) -> str:
    from urllib.parse import quote
    return quote(str(v), safe="")

def _safe_record_denied(reason: str):
    """未登录/未授权尝试清理也记一笔审计（不抛异常）。"""
    try:
        _record_ops_event("cache_clean_denied", False, reason)
    except Exception:
        pass

@console_bp.route("/admin/alerts/config", methods=["POST"])
def admin_alerts_config():
    """R-11 告警配置界面化：只把白名单键写回 .env 并热更新内存，写审计。"""
    guard = _alerts_write_guard()
    if guard is not None:
        return guard
    updates, err = _validate_alert_form(request.form)
    if err:
        _record_ops_event("alert_config", False, err)
        return _render_alerts(err, "err"), 400
    ok, why = _config.write_env_keys(updates)
    if ok:
        _config.apply_alert_env(updates)
        keys = ",".join(sorted(updates))
        _record_ops_event("alert_config", True, f"keys={keys}")
        return _render_alerts(
            "告警配置已写入 .env 并对本进程立即生效（其它 worker 需 reload 同步）："
            + ", ".join(f"{k}={'***' if k.endswith('WEBHOOK_URL') and updates[k] else updates[k]}" for k in sorted(updates)),
            "ok",
        )
    _record_ops_event("alert_config", False, why)
    return _render_alerts(f"保存失败：{why}", "err"), 500

@console_bp.route("/admin/alerts/test", methods=["POST"])
def admin_alerts_test():
    guard = _alerts_write_guard()
    if guard is not None:
        return guard
    import auth_admin as _auth
    import notify

    try:
        ok, msg = notify.send_test_message()
    except Exception as e:
        ok, msg = False, f"发送测试消息异常：{type(e).__name__}"
    try:
        _auth.record_auth_event("alert_test", bool(ok), "ok" if ok else "failed")
    except Exception:
        pass
    return _render_alerts(msg, "ok" if ok else "err")


@console_bp.route("/admin/alerts/ack", methods=["POST"])
def admin_alerts_ack():
    guard = _alerts_write_guard()
    if guard is not None:
        return guard
    import auth_admin as _auth
    import notify

    service = (request.form.get("service") or "").strip()
    operator = (request.form.get("operator") or request.headers.get("X-Operator") or "").strip()
    if not operator:
        operator = "后台操作员"
    try:
        ok, msg = notify.ack_alert(service, operator)
    except Exception as e:
        ok, msg = False, f"确认告警异常：{type(e).__name__}"
    try:
        _auth.record_auth_event("alert_ack", bool(ok), service or "missing-service")
    except Exception:
        pass
    return _render_alerts(msg + ("" if not service else f"（服务 {service}）"), "ok" if ok else "err")
