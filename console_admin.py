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
from collections import Counter
from datetime import datetime, timedelta
from html import escape
from urllib.parse import urlsplit as _urlsplit

from flask import Blueprint, Response, jsonify, redirect, request

import config as _config
import metrics as _metrics
from auth_admin import is_admin_allowed, is_authenticated, require_admin
from config import APP_GIT_COMMIT, APP_VERSION
from flows import FLOWS
from logger_admin import aggregate_logs_since, read_recent_logs
from probe import INTERVAL as PROBE_INTERVAL, get_health, load_cached, read_history

console_bp = Blueprint("admin_console", __name__)


@console_bp.before_request
def _reject_cross_site_write():
    """R-02.5：所有后台写操作（POST）做同源校验，跨站 Origin/Referer 直接 403。

    Cookie 已设 SameSite=Lax，这里补一层显式校验：浏览器带 Origin/Referer 且主机名
    与本次请求自身不一致即拒；两者都没有（curl/老客户端）时按原有约定放行。
    """
    if request.method != "POST":
        return None
    src = request.headers.get("Origin") or request.headers.get("Referer") or ""
    if src and _urlsplit(src).hostname != _urlsplit(request.host_url).hostname:
        return Response("跨站请求被拒绝", status=403, mimetype="text/plain")
    return None

_MODULE_START_TS = time.time()
_WINDOW_HOURS = 24
TABS = ("dash", "services", "logs", "alerts", "settings")

# 错误码 → 人话（只用于大盘错误分布图例；未收录的显示"异常"）
_ERROR_LABEL = {
    400: "参数不合法", 401: "鉴权失败", 404: "单据不存在",
    413: "请求过大", 429: "触发限流", 500: "渲染异常", 503: "数据库不可用",
}


OPS_LOG_FILE = os.path.join(_config.LOG_DIR, "admin_ops.jsonl")
_CACHE_CLEAN_EVENTS = ("cache_clean", "cache_clean_denied")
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

def read_ops_audit(limit: int = 20) -> list:
    """读 logs/admin_ops.jsonl 末尾 limit 条（新→旧）；缺失/坏行跳过。"""
    try:
        with open(OPS_LOG_FILE, "r", encoding="utf-8") as f:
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
    from db import DbError, get_db_connection, describe_db_error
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
                      "try_run": "试跑一次", "try_run_failed": "试跑一次（失败）", "try_run_denied": "试跑一次（被拒）",
                      "alert_config": "修改告警配置"}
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
    path = _auth.AUTH_LOG_FILE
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


def _flow_stats_24h() -> dict:
    """按 flow tag 聚合近 24h 访问日志：总量/失败/平均耗时/最近错误 + 趋势/分布/事件。"""
    since = time.time() - _WINDOW_HOURS * 3600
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
    return {
        "by_tag": out,
        "total": total_all,
        "failed": failed_all,
        "hourly": _hourly_buckets(rows),
        "errors": _error_distribution(rows),
        "events": _recent_events(rows),
    }


def _history_summary() -> dict:
    """R-03：近 10 轮可用率、当前连续失败、最近恢复时间；无历史时不抛。"""
    rows = read_history(10)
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
            "tag": f.tag, "name": f.name, "table": f.table, "route": f.route,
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
        })

    try:
        gen_total = dict(_metrics._gen_total)
        gen_failed = dict(_metrics._gen_failed)
    except Exception:
        gen_total, gen_failed = {}, {}

    return {
        "version": APP_VERSION,
        "git_commit": APP_GIT_COMMIT,
        "uptime_seconds": int(time.time() - _process_start_ts()),
        "uptime_text": _fmt_uptime(time.time() - _process_start_ts()),
        "checked_at": health.get("checked_at") or "尚未检测",
        "probe_fresh": probe_fresh,
        "probe_age_minutes": (int((time.time() - checked_ts_int) // 60) if checked_ts_int else None),
        "db_ok": bool((health.get("db") or {}).get("ok")) if health.get("db") else None,
        "services": services,
        "totals24h": {"total": stats["total"], "failed": stats["failed"]},
        "hourly": stats["hourly"],
        "errors": stats["errors"],
        "events": stats["events"],
        "metrics": {"generation": gen_total, "generation_failed": gen_failed},
        "history": _history_summary(),
        "window_hours": _WINDOW_HOURS,
    }


# ============================ 页面渲染（统一外壳） ============================

_TAB_LABEL = {"dash": "大盘", "services": "服务目录", "logs": "日志审计", "alerts": "告警", "settings": "系统设置"}

_CSS = """
:root{--bg:#070c18;--bg2:#0c1426;--panel:rgba(15,24,44,.92);--line:rgba(120,160,220,.16);--line2:rgba(120,160,220,.28);--tx:#e6edf9;--muted:#8ba1c2;--dim:#5f7698;--acc:#38bdf8;--acc2:#22d3ee;--ok:#34d399;--warn:#fbbf24;--bad:#f87171;--mono:ui-monospace,"SFMono-Regular",Consolas,"JetBrains Mono",Menlo,monospace}
*{box-sizing:border-box}
html{color-scheme:dark}
body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;color:var(--tx);background:var(--bg);background-image:radial-gradient(1100px 520px at 12% -8%,rgba(56,189,248,.16),transparent 60%),radial-gradient(900px 460px at 92% 0%,rgba(129,140,248,.13),transparent 62%),linear-gradient(180deg,#070c18,#0a1224 55%,#070c18);background-attachment:fixed;min-height:100vh;line-height:1.55}
body::before{content:"";position:fixed;inset:0;pointer-events:none;background-image:linear-gradient(rgba(120,160,220,.045) 1px,transparent 1px),linear-gradient(90deg,rgba(120,160,220,.045) 1px,transparent 1px);background-size:44px 44px;mask-image:linear-gradient(180deg,rgba(0,0,0,.9),transparent 78%);z-index:0}
body>*{position:relative;z-index:1}
a{color:var(--acc);text-decoration:none}
a:hover{color:#7dd3fc}
.topbar{position:sticky;top:0;z-index:10;background:rgba(7,12,24,.82);backdrop-filter:blur(14px);border-bottom:1px solid var(--line);display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px;padding:14px 24px}
.brand{font-weight:700;font-size:16px;letter-spacing:.3px;display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.brand::before{content:"OA";display:inline-flex;align-items:center;justify-content:center;width:34px;height:34px;border-radius:9px;font:800 13px/1 var(--mono);letter-spacing:.5px;color:#04121f;background:linear-gradient(135deg,#38bdf8,#22d3ee 55%,#818cf8);box-shadow:0 0 0 1px rgba(125,211,252,.5),0 6px 18px -6px rgba(34,211,238,.65)}
.badge{font-size:12px;color:#7dd3fc;background:rgba(56,189,248,.1);border:1px solid rgba(56,189,248,.3);border-radius:7px;padding:3px 9px;font-family:var(--mono)}
.brand small{color:var(--dim);font-weight:500;font-size:12px;font-family:var(--mono)}
.user{display:flex;gap:14px;align-items:center;font-size:13px;color:var(--muted)}
.user a{color:#7dd3fc;padding:5px 12px;border:1px solid rgba(56,189,248,.32);border-radius:8px;background:rgba(56,189,248,.08)}
.user a:hover{border-color:var(--acc);background:rgba(56,189,248,.16)}
.wrap{max-width:1320px;margin:0 auto;padding:22px 24px 44px}
.tabs{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:18px;padding:10px;background:rgba(12,20,38,.78);border:1px solid var(--line);border-radius:14px;box-shadow:inset 0 1px 0 rgba(255,255,255,.04)}
.tabs a{display:inline-flex;align-items:center;gap:9px;font-size:14px;font-weight:600;letter-spacing:.3px;color:#c7d5ea;background:rgba(30,44,74,.72);border:1px solid var(--line2);border-radius:10px;padding:11px 22px;transition:all .18s ease;min-height:42px}
.tabs a::before{content:"";width:7px;height:7px;border-radius:50%;background:#64748b;box-shadow:0 0 0 3px rgba(100,116,139,.18);transition:all .18s ease}
.tabs a:hover{color:#fff;border-color:rgba(56,189,248,.65);background:rgba(56,189,248,.14);transform:translateY(-1px)}
.tabs a:hover::before{background:var(--acc)}
.tabs a.on{color:#04121f;font-weight:800;background:linear-gradient(135deg,#38bdf8,#22d3ee 60%,#67e8f9);border-color:transparent;box-shadow:0 0 0 1px rgba(125,211,252,.6),0 8px 24px -8px rgba(34,211,238,.85)}
.tabs a.on::before{background:#04121f;box-shadow:0 0 0 3px rgba(4,18,31,.18)}
.tabs .refresh{margin-left:auto;font-size:12px;color:var(--dim);font-family:var(--mono);padding-right:6px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:18px 20px;box-shadow:0 18px 40px -28px rgba(0,0,0,.9),inset 0 1px 0 rgba(255,255,255,.04)}
.card h3{margin:0 0 12px;font-size:13px;font-weight:700;letter-spacing:.5px;color:#cfe0f5;display:flex;justify-content:space-between;align-items:center;gap:10px}
.kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin-bottom:16px}
.kpi{position:relative;overflow:hidden;background:linear-gradient(160deg,rgba(24,38,66,.95),rgba(13,22,42,.95));border:1px solid var(--line);border-radius:14px;padding:15px 17px;box-shadow:inset 0 1px 0 rgba(255,255,255,.045)}
.kpi::after{content:"";position:absolute;left:0;top:0;width:100%;height:2px;background:linear-gradient(90deg,var(--acc),var(--acc2),transparent)}
.kpi .k{font-size:12px;color:var(--muted);letter-spacing:.4px}
.kpi .v{font-size:28px;font-weight:700;margin-top:6px;line-height:1.15;color:#f4f8ff;font-family:var(--mono);letter-spacing:-.5px}
.kpi .v small{font-size:12px;font-weight:500;color:var(--muted);font-family:inherit;letter-spacing:0}
.kpi .d{font-size:12px;color:var(--dim);margin-top:5px}
.ok{color:var(--ok)}.warn{color:var(--warn)}.bad{color:var(--bad)}.muted{color:var(--muted)}
.row2{display:grid;grid-template-columns:minmax(0,1.7fr) minmax(0,1fr);gap:14px;margin-bottom:16px}
.legend{font-size:12px;color:var(--muted);font-weight:500}
.dot{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:5px}
.dot.blue{background:var(--acc2)}.dot.red{background:var(--bad)}
.chart svg{width:100%;height:auto;display:block}
.errrow{display:grid;grid-template-columns:118px 1fr 34px;gap:10px;align-items:center;font-size:12px;margin-bottom:10px;color:#cbd9ee}
.errrow b:last-child{font-family:var(--mono);color:#fca5a5;text-align:right}
.bar{height:9px;background:rgba(120,160,220,.13);border-radius:5px;overflow:hidden}
.bar i{display:block;height:9px;border-radius:5px;background:linear-gradient(90deg,#f87171,#fb7185)}
.svcs{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px;margin-bottom:16px}
.svc{display:block;color:inherit;background:linear-gradient(165deg,rgba(22,36,64,.95),rgba(12,21,40,.95));border:1px solid var(--line);border-radius:14px;padding:17px;transition:border-color .18s,transform .18s,box-shadow .18s;box-shadow:inset 0 1px 0 rgba(255,255,255,.04)}
.svc:hover{border-color:rgba(56,189,248,.7);transform:translateY(-2px);box-shadow:0 16px 34px -20px rgba(34,211,238,.7)}
.svc .t{font-size:15px;font-weight:700;margin:0 0 10px;color:#f1f6ff}
.pill{display:inline-flex;align-items:center;gap:5px;font-size:12px;font-weight:700;border-radius:999px;padding:3px 11px;margin-bottom:11px;border:1px solid transparent}
.pill.ok{background:rgba(52,211,153,.13);color:#6ee7b7;border-color:rgba(52,211,153,.35)}
.pill.slow{background:rgba(251,191,36,.13);color:#fcd34d;border-color:rgba(251,191,36,.35)}
.pill.bad{background:rgba(248,113,113,.13);color:#fca5a5;border-color:rgba(248,113,113,.4)}
.pill.none{background:rgba(148,163,184,.12);color:#cbd5e1;border-color:rgba(148,163,184,.3)}
.svc .m{font-size:12px;color:var(--muted);margin:0 0 5px}
.svc .m + .m{color:#a9bcd8}
.svc .route{font-size:12px;color:var(--dim);margin:10px 0 0;word-break:break-all;font-family:var(--mono)}
.errbox{background:rgba(248,113,113,.09);border:1px solid rgba(248,113,113,.32);border-radius:9px;padding:10px 12px;margin-top:11px;font-size:12px;color:#fecaca;line-height:1.7;word-break:break-word}
.event{font-size:12px;margin:0 0 8px;padding-bottom:8px;border-bottom:1px dashed rgba(120,160,220,.14);line-height:1.65;color:#cbd9ee}
.event:last-of-type{border-bottom:0}
.tbl-wrap{background:var(--panel);border:1px solid var(--line);border-radius:14px;overflow-x:auto;margin-top:12px;box-shadow:0 18px 40px -30px rgba(0,0,0,.9)}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:10px 12px;border-bottom:1px solid rgba(120,160,220,.1);text-align:left;vertical-align:top}
th{background:rgba(56,189,248,.07);color:#9fc4e8;font-weight:700;font-size:12px;letter-spacing:.4px;white-space:nowrap}
tbody tr:hover{background:rgba(56,189,248,.05)}
tbody tr:last-child td{border-bottom:0}
.tag{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:700;border:1px solid transparent}
.tag.ok{background:rgba(52,211,153,.13);color:#6ee7b7;border-color:rgba(52,211,153,.32)}
.tag.warn{background:rgba(251,191,36,.13);color:#fcd34d;border-color:rgba(251,191,36,.32)}
.tag.err{background:rgba(248,113,113,.13);color:#fca5a5;border-color:rgba(248,113,113,.36)}
.stats{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:12px;margin:14px 0}
.stats .kpi .v{font-size:22px}
.flt{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-top:14px}
button.mini{padding:5px 12px;font-size:12px;font-weight:700}
input,select,button{padding:9px 12px;border:1px solid var(--line2);border-radius:9px;font-size:13px;background:rgba(10,18,34,.9);color:var(--tx);outline:none;transition:border-color .15s,box-shadow .15s}
input:focus,select:focus{border-color:var(--acc);box-shadow:0 0 0 3px rgba(56,189,248,.18)}
input::placeholder{color:var(--dim)}
select option{background:#0c1426;color:var(--tx)}
button{background:linear-gradient(135deg,#38bdf8,#22d3ee);color:#04121f;border-color:transparent;font-weight:800;letter-spacing:.3px;cursor:pointer}
button:hover{filter:brightness(1.08);box-shadow:0 8px 22px -10px rgba(34,211,238,.9)}
label.f{display:block;font-size:13px;font-weight:700;margin:16px 0 7px;color:#cfe0f5;letter-spacing:.3px}
.alcfg{display:block;max-width:640px}
.alcfg .f{display:block;margin:12px 0 6px}
.alcfg label.f input{margin-right:8px}
.alcfg input[type=text]{width:100%}
.alcfg button{margin-top:16px;padding:10px 18px}
form.stack input{width:100%}
form.stack button{width:100%;margin-top:18px;padding:11px}
.login-wrap{max-width:440px;margin:8vh auto;padding:0 18px}
.login-card{background:linear-gradient(170deg,rgba(22,36,64,.96),rgba(10,18,34,.97));border:1px solid var(--line2);border-radius:18px;padding:30px 28px;box-shadow:0 30px 80px -30px rgba(0,0,0,.95),0 0 0 1px rgba(56,189,248,.08),inset 0 1px 0 rgba(255,255,255,.06)}
.login-card h2{margin:0 0 6px;font-size:20px;letter-spacing:.4px;color:#f4f8ff;display:flex;align-items:center;gap:10px}
.login-card h2::before{content:"";width:4px;height:20px;border-radius:2px;background:linear-gradient(180deg,var(--acc),var(--acc2))}
.login-card .sub{font-size:13px;color:var(--muted);margin:0 0 20px;line-height:1.7}
.login-card button[type=submit]{width:100%;margin-top:18px;padding:11px}
.chk{display:flex;align-items:center;gap:9px;font-size:13px;color:var(--muted);margin-top:16px}
.chk input{accent-color:var(--acc);width:15px;height:15px;padding:0}
.hint{font-size:12px;color:var(--dim);margin-top:14px;line-height:1.75}
.banner{background:rgba(251,191,36,.1);border:1px solid rgba(251,191,36,.38);color:#fde68a;border-radius:12px;padding:11px 16px;margin-bottom:14px;font-size:13px;font-weight:600;display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
.banner a{color:#04121f;background:linear-gradient(135deg,#fbbf24,#f59e0b);border-radius:8px;padding:6px 14px;font-weight:800;white-space:nowrap}
.banner a:hover{color:#04121f;filter:brightness(1.08)}
.cfgtbl code{word-break:break-all}
.audit-ev{font-weight:700;color:#cfe0f5}
.audit-ok{color:#6ee7b7}.audit-bad{color:#fca5a5}
.msg{padding:10px 13px;border-radius:10px;font-size:13px;margin-top:14px;font-weight:600}
.msg.err{background:rgba(248,113,113,.12);color:#fecaca;border:1px solid rgba(248,113,113,.4)}
.msg.ok{background:rgba(52,211,153,.12);color:#a7f3d0;border:1px solid rgba(52,211,153,.38)}
.msg.ok{background:rgba(52,211,153,.12);color:#a7f3d0;border:1px solid rgba(52,211,153,.38)}
code{background:rgba(56,189,248,.1);border:1px solid rgba(56,189,248,.18);color:#a5e4ff;border-radius:5px;padding:1px 6px;font-size:12px;font-family:var(--mono)}
.foot{margin-top:26px;padding:12px 4px 0;border-top:1px solid rgba(120,160,220,.12);font-size:12px;color:var(--dim);display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap;font-family:var(--mono)}
.foot code{font-size:12px}
@media (max-width:860px){.kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.row2,.svcs{grid-template-columns:1fr}.stats{grid-template-columns:repeat(2,minmax(0,1fr))}.tabs a{flex:1 1 calc(50% - 10px);justify-content:center;padding:11px 12px}.tabs .refresh{flex-basis:100%;margin-left:0;text-align:right}}
"""


def _shell_html(active: str, body: str, script: str = "") -> str:
    """统一后台外壳：顶部栏 + 页签（全部指向 /admin/login?tab=*，页内切换）。"""
    logged = is_authenticated()
    tabs = "".join(
        f'<a class="{"on" if t == active else ""}" href="/admin/login?tab={t}">{_TAB_LABEL[t]}</a>'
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
<style>{_CSS}</style></head>
<body>
<div class="topbar">
  <div class="brand">OA 协同服务运维后台
    <span class="badge">/admin/login</span>
    <small>v{escape(APP_VERSION)}</small>
  </div>
  <div class="user">{user_html}</div>
</div>
<div class="wrap">
  <div class="tabs">{tabs}<span class="refresh" id="refreshedAt"></span></div>
  {body}
  <div class="foot"><span>v{escape(APP_VERSION)} · commit <code>{escape(APP_GIT_COMMIT)}</code></span><span>{escape(_foot_deploy_text())}</span></div>
</div>
{script}
</body></html>"""


def render_login_page(next_path: str, msg: str = "", msg_kind: str = "err") -> str:
    """未登录时的登录卡（同属 /admin/login，样式与外壳一致）。"""
    msg_html = f'<div class="msg {escape(msg_kind)}">{escape(msg)}</div>' if msg else ""
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<meta name="robots" content="noindex,nofollow" />
<title>运维后台登录 · OA 协同服务</title>
<style>{_CSS}</style></head>
<body>
<div class="topbar">
  <div class="brand">OA 协同服务运维后台 <span class="badge">/admin/login</span><small>v{escape(APP_VERSION)}</small></div>
</div>
<div class="login-wrap"><div class="login-card">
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
</div></div>
</body></html>"""


def _trend_svg(hourly: list) -> str:
    """近 24h 调用趋势：成功用蓝柱，失败用红段叠加在顶部（纯 SVG，不引图表库）。"""
    peak = max([h["ok"] + h["fail"] for h in hourly] + [1])
    W, H, pad_l, pad_b, pad_t = 560, 152, 26, 18, 8
    plot_h = H - pad_b - pad_t
    slot = (W - pad_l - 4) / max(len(hourly), 1)
    bw = max(4, min(16, slot * 0.55))
    bars, grid = [], []
    for gy in (0, 1 / 3, 2 / 3, 1):
        y = pad_t + plot_h * gy
        grid.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{W - 4}" y2="{y:.1f}" stroke="rgba(120,160,220,.14)" stroke-width="1"/>')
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
            bars.append(f'<rect x="{x:.1f}" y="{base_y - bar_h:.1f}" width="{bw:.1f}" height="{max(fail_h, 2):.1f}" rx="2" fill="#f87171"/>')
    labels = []
    for i in range(0, len(hourly), max(len(hourly) // 5, 1)):
        x = pad_l + slot * i + slot / 2
        labels.append(f'<text x="{x:.1f}" y="{H - 4}" font-size="11" fill="#5f7698" text-anchor="middle">{escape(hourly[i]["label"])}</text>')
    defs = '<defs><linearGradient id="okGrad" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#38bdf8"/><stop offset="100%" stop-color="#1d4ed8"/></linearGradient></defs>'
    return f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="近24小时调用趋势">{defs}{"".join(grid)}{"".join(bars)}{"".join(labels)}</svg>'


def _stale_banner(data: dict) -> str:
    """探针缓存过期（超过 PROBE_INTERVAL 或从未检测）时的黄色警示条；新鲜时返回空串。"""
    if data.get("probe_fresh"):
        return ""
    age = data.get("probe_age_minutes")
    age_txt = f"已过期 {age} 分钟" if isinstance(age, int) and age > 0 else "尚未检测"
    return (
        f'<div class="banner"><span>⚠ 探针数据{escape(age_txt)}'
        f'（上次检测 {escape(str(data.get("checked_at") or "尚未检测"))}）· 服务卡状态可能是旧的</span>'
        f'<a href="/admin/login?tab=logs&probe=1">立即检测</a></div>'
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
    for s in data["services"]:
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
        svc_cards.append(
            f'<div class="svc">'
            f'<p class="t"><a href="/admin/login?tab=logs&path={escape(s["route"])}">{escape(s["tag"])} · {escape(s["name"])}</a></p>'
            f'<span class="pill {state}">● {label}</span>'
            f'<p class="m">成功率 {rate_txt} · 平均 {st["avg_ms"]} ms</p>'
            f'<p class="m">近 24h {st["total"]} 次 · 缓存页 {s["cache_pages"]}</p>'
            f'<p class="route">{escape(s["route"])}</p>{note}'
            f'<form method="post" action="/admin/cache/clean" style="margin:11px 0 0" '
            f'onsubmit="return confirm(\'{escape(_confirm, quote=True)}\')">'
            f'<input type="hidden" name="tag" value="{escape(s["tag"])}" />'
            f'<input type="hidden" name="dir" value="{escape(s["dir_name"])}" />'
            f'<button class="mini" type="submit">清空缓存</button></form></div>'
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
        hist_html = (
            f'<div class="card"><h3>探针历史（近 10 轮）</h3>'
            f'<p class="m">近 10 轮可用率 <b>{escape(rate_txt)}</b> · 当前最大连续失败 <b>{hs.get("fail_streak", 0)}</b> 次'
            f' · 最近恢复 {escape(str(hs.get("last_recover") or "—"))}</p></div>'
        )
    else:
        hist_html = '<div class="card"><h3>探针历史（近 10 轮）</h3><p class="hint" style="margin:0">暂无历史</p></div>'

    body = f"""
{stale_html}{clean_msg}
<div class="kpis">
  <div class="kpi"><div class="k">注册 API 服务</div><div class="v">{len(data['services'])} <small>个流程</small></div><div class="d">flows 注册表</div></div>
  <div class="kpi"><div class="k">数据库探针</div><div class="v {db_cls}">{db_txt}</div><div class="d">{escape(str(db_ms) + ' ms' if db_ms is not None else '上次检测 ' + str(data['checked_at']))}</div></div>
  <div class="kpi"><div class="k">近 24 小时调用</div><div class="v">{total24}</div><div class="d">成功率 {str(rate24) + '%' if rate24 is not None else '—'}</div></div>
  <div class="kpi"><div class="k">近 24 小时失败</div><div class="v {fail_cls}">{failed24}</div><div class="d">进程运行 {escape(data['uptime_text'])}</div></div>
</div>
<div class="row2">
  <div class="card chart"><h3>近 24 小时调用趋势 <span class="legend"><span class="dot blue"></span>成功　<span class="dot red"></span>失败</span></h3>
    {_trend_svg(data['hourly'])}</div>
  <div class="card"><h3>错误分布（近 24 小时）</h3>{err_rows}
    <p class="hint" style="margin:10px 0 0">点服务卡 → 页内切到「日志审计」并按该接口过滤。</p></div>
</div>
<h3 style="font-size:13px;margin:0 0 10px">服务健康卡</h3>
<div class="svcs">{svc_html}</div>
<div class="card"><h3>最近异常事件</h3>{ev_html}
  <p class="hint" style="margin:8px 0 0">探针最近检测：{escape(str(data['checked_at']))} · 每 {max(PROBE_INTERVAL // 60, 1)} 分钟一轮。</p></div>
{hist_html}
"""
    if frag:
        return body
    script = """<script>
var _sig='',_busy=false;
function _stamp(){var e=document.getElementById('refreshedAt');if(e){var d=new Date();e.textContent='异步刷新 30 秒 · 数据时间 '+d.toTimeString().slice(0,8);}}
function _swap(sig){
  _busy=true;
  fetch('/admin/login?tab=dash&frag=1',{headers:{'Accept':'text/html'}}).then(function(r){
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
    var s=JSON.stringify({t:d.totals24h,u:d.uptime_text,c:d.checked_at});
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


def _render_services(data: dict, try_res: dict | None = None) -> str:
    rows = []
    for s in data["services"]:
        rows.append(
            f"<tr><td><b>{escape(s['name'])}</b><br><span class='muted'>#{escape(s['tag'])}</span></td>"
            f"<td><code>{escape(s['table'])}</code></td>"
            f"<td><code>{escape(s['route'])}</code></td>"
            f"<td><code>{escape(s['dir_name'])}</code><br><span class='muted'>{escape(s['url_prefix'])}</span></td>"
            f"<td><code>{escape(s['output_dir'])}</code></td>"
            f"<td><a href='/admin/login?tab=logs&path={escape(s['route'])}'>查看该接口日志</a>"
            f" <form method='post' action='/admin/services/try_run' style='display:inline;margin:0'>"
            f"<input type='hidden' name='tag' value='{escape(s['tag'])}' />"
            f"<button type='submit' class='mini' title='真实只读查询 + 内存渲染，不写缓存'>试跑</button></form></td></tr>"
        )
    body_rows = "\n".join(rows) if rows else "<tr><td colspan='6' style='text-align:center;color:#5f7698;padding:24px'>注册表为空</td></tr>"
    body = f"""
<p class="hint" style="margin:0 0 12px">当前进程已注册的全部 API 服务，数据源为 flows 注册表（路由、探针、日志下拉、SPA 白名单都由它生成）。新增流程只需在 flows.py 加一行定义并新建对应 service 与模板。</p>
{_try_run_html(try_res)}
<div class="tbl-wrap" style="margin-top:0"><table>
<thead><tr><th>流程</th><th>泛微主表</th><th>build 接口</th><th>缓存目录名 / URL 前缀</th><th>落盘目录</th><th>运维</th></tr></thead>
<tbody>{body_rows}</tbody></table></div>"""
    return _shell_html("services", body)


_LOG_LIMIT_DEFAULT = 200
_LOG_LIMIT_MAX = 500
_LOG_EXPORT_MAX = 5000
_LOG_CSV_COLS = ("timestamp", "client_ip", "path", "requestid", "action", "status_code",
                 "duration_ms", "msg", "error_stage", "error_detail", "trace_id")


def _log_query(req_q: str, path_q: str, action_q: str, limit: int, page: int, export: bool = False) -> str:
    from urllib.parse import urlencode

    q = {"tab": "logs"}
    if req_q:
        q["requestid"] = req_q
    if path_q:
        q["path"] = path_q
    if action_q:
        q["action"] = action_q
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
    w.writerow(("时间", "来源IP", "接口", "请求ID", "动作", "状态码", "耗时(ms)", "说明", "错误阶段", "错误详情", "trace_id"))
    for r in rows:
        w.writerow([_csv_safe(r.get(c)) for c in _LOG_CSV_COLS])
    fn = f"logs_{time.strftime('%Y%m%d_%H%M%S')}.csv"
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{fn}"'})


def _render_logs(data: dict, args) -> str:
    req_q = (args.get("requestid") or "").strip()
    path_q = (args.get("path") or "").strip()
    action_q = (args.get("action") or "").strip()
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

    rows_html = []
    for r in logs:
        sc = int(r.get("status_code") or 0)
        badge_cls = "err" if _is_fail(r) else ("ok" if r.get("action") == "read_existing" else "warn")
        err_html = f"<br><small style='color:#fca5a5'>{escape(str(r.get('error_detail') or ''))}</small>" if r.get("error_detail") else ""
        stage_html = f" <small style='color:#fca5a5'>[{escape(str(r.get('error_stage')))}]</small>" if r.get("error_stage") else ""
        tid = str(r.get("trace_id") or "").strip()
        tid_html = f"<br><code>{escape(tid)}</code>" if tid else ""
        rows_html.append(
            f"<tr><td>{escape(str(r.get('timestamp') or ''))}{tid_html}</td>"
            f"<td>{escape(str(r.get('client_ip') or ''))}</td>"
            f"<td>{escape(str(r.get('path') or ''))}</td>"
            f"<td><b>{escape(str(r.get('requestid') or '—'))}</b></td>"
            f"<td><span class='tag {badge_cls}'>{escape(str(r.get('action') or sc))} ({sc})</span></td>"
            f"<td>{escape(str(r.get('duration_ms') or 0))} ms</td>"
            f"<td>{escape(str(r.get('msg') or ''))}{stage_html}{err_html}</td></tr>"
        )
    body_rows = "\n".join(rows_html) if rows_html else "<tr><td colspan='7' style='text-align:center;color:#5f7698;padding:24px'>暂无匹配日志</td></tr>"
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
  <select name="path"><option value="">全部接口</option>{flow_options_html}</select>
  <select name="action">
    <option value="">全部动作</option>
    <option value="read_existing" {"selected" if action_q == "read_existing" else ""}>read_existing</option>
    <option value="overwrite_and_read" {"selected" if action_q == "overwrite_and_read" else ""}>overwrite_and_read</option>
    <option value="error" {"selected" if action_q == "error" else ""}>error</option>
  </select>
  <button type="submit">查询</button>
  <a href="/admin/login?tab=logs" style="font-size:13px">重置</a>
  <a href="{escape(_log_query(req_q, path_q, action_q, limit, page, export=True))}" style="font-size:13px">导出筛选结果 CSV</a>
</form>
<div class="tbl-wrap"><table>
<thead><tr><th>时间</th><th>来源IP</th><th>接口</th><th>单据ID</th><th>结果/状态</th><th>耗时</th><th>说明与异常</th></tr></thead>
<tbody>{body_rows}</tbody></table></div>
<p class="hint" style="margin:10px 0 0">第 {page} 页 · 每页 {limit} 条 · 本页 {total_cnt} 条
{f'<a href="{escape(_log_query(req_q, path_q, action_q, limit, page - 1))}">上一页</a>' if page > 1 else ""}
{f'<a href="{escape(_log_query(req_q, path_q, action_q, limit, page + 1))}">下一页</a>' if has_next else ""}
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


def _render_settings(msg: str = "", msg_kind: str = "err") -> str:
    from auth_admin import current_token
    tok = current_token()
    state = "已设置口令" if tok else "尚未设置口令（当前后台不校验登录，内网可直接进）"
    msg_html = f'<div class="msg {escape(msg_kind)}">{escape(msg)}</div>' if msg else ""

    cfg_rows = "\n".join(
        f'<tr><th scope="row" style="width:180px">{escape(k)}</th><td>{v}</td></tr>'
        for k, v in _settings_rows()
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
        deploy_rows = '<tr><td colspan="4" style="text-align:center;color:#5f7698;padding:20px">暂无发布记录</td></tr>'

    ops = read_ops_audit(20)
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
        ops_rows = '<tr><td colspan="7" style="text-align:center;color:#5f7698;padding:20px">暂无记录</td></tr>'

    audit = _read_admin_audit(20)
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
        audit_rows = '<tr><td colspan="5" style="text-align:center;color:#5f7698;padding:20px">暂无记录</td></tr>'

    body = f"""
<div class="card" style="max-width:520px">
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

<div class="card" style="margin-top:16px">
  <h3>当前生效配置（只读）</h3>
  <p class="hint" style="margin:0 0 10px">配置在进程启动时从 .env 读取；修改 .env 后需重启 worker 才生效。口令只展示长度/空白/#/引号特征，不显示明文。</p>
  <div class="tbl-wrap cfgtbl" style="margin-top:0"><table><tbody>{cfg_rows}</tbody></table></div>
</div>

<div class="card" style="margin-top:16px">
  <h3>发布记录（最近 10 条）</h3>
  <p class="hint" style="margin:0 0 10px">来源 logs/deploy.jsonl；deploy.ps1 / reload.sh 重启成功后自动追加（时间/版本/提交号/操作人），只读。</p>
  <div class="tbl-wrap" style="margin-top:0"><table>
    <thead><tr><th>时间</th><th>版本</th><th>提交号</th><th>操作人</th></tr></thead>
    <tbody>{deploy_rows}</tbody></table></div>
</div>

<div class="card" style="margin-top:16px">
  <h3>近期运维操作（最近 20 条）</h3>
  <p class="hint" style="margin:0 0 10px">来源 logs/admin_ops.jsonl（清空缓存等带审计的写操作），只读。</p>
  <div class="tbl-wrap" style="margin-top:0"><table>
    <thead><tr><th>时间</th><th>操作</th><th>流程</th><th>操作人</th><th>来源 IP</th><th>结果</th><th>说明</th></tr></thead>
    <tbody>{ops_rows}</tbody></table></div>
</div>

<div class="card" style="margin-top:16px">
  <h3>近期操作（最近 20 条）</h3>
  <p class="hint" style="margin:0 0 10px">来源 logs/admin_auth.jsonl，仅登录/退出/改口令记录，只读。</p>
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
<div class="card" style="margin-bottom:16px;border-color:rgba(251,191,36,.38)">
  <h3>告警通道尚未就绪（可用上方「告警配置」直接改，或在 .env 改后重启 worker）</h3>
  <p class="hint" style="margin:0;color:#cbd9ee">泛微 E9 口径（.env）：<code>EXIT_OA_MSG_ENABLED=1</code>、<code>EXIT_OA_MSG_URL</code>（OA 根地址 http://host:port，自动补 /api/ec/dev/...）、
  <code>EXIT_OA_MSG_APPID</code>（OA 库 ECOLOGY_BIZ_EC.APPID）、<code>EXIT_OA_MSG_CODE</code>（消息来源对外 code，即 ECOLOGY_MESSAGE_TYPE.typecode）、
  <code>EXIT_OA_MSG_SENDER</code>（创建人 creater：系统 id/登录名/工号/姓名）、<code>EXIT_OA_MSG_RECEIVERS</code>（接收人 userIdList，逗号分隔）。
  <code>EXIT_OA_MSG_TOKEN_URL</code> 留空即可（默认取 URL 的 scheme://host:port）；<code>EXIT_OA_MSG_CPK</code> 留空按 123。
  token 由 regist + applytoken 自动换取并缓存。备用 Webhook 填 <code>EXIT_ALERT_WEBHOOK_URL</code>。启用开关/接收人/阈值/冷却/Webhook 都可在上方表单直接保存（写 .env 并本进程热生效）。</p>
  <p class="hint" style="margin:8px 0 0;color:#9fb4d0">OA 侧配置位置：<b>后台 → 应用中心 → 消息中心 → 消息类型设置</b>（相关菜单：消息中心配置 / 提醒设置维护 / 消息推送日志）。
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
            f'<td>{"已通知" if r.get("notified") else "未通知"}</td>'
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
        body_rows = '<tr><td colspan="10" style="text-align:center;color:#5f7698;padding:20px">暂无告警记录（探针每轮检测后由状态机自动写入）</td></tr>'

    opts_svc = "".join(
        f'<option value="{escape(s)}"{" selected" if s == svc else ""}>{escape(label)}</option>'
        for s, label in (("", "全部服务"), ("db", "数据库"), ("719", "出门证"), ("720", "临时出门证"), ("724", "内部物资出门证")))
    opts_ev = "".join(
        f'<option value="{escape(k)}"{" selected" if k == ev else ""}>{escape(v)}</option>'
        for k, v in (("", "全部事件"),) + tuple((k, _ALERT_EVENT_LABEL[k]) for k in notify.EVENTS))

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
<div class="card" style="margin-bottom:16px">
  <h3>告警通道 {'' if st['enabled'] else '<span class="tag warn">干跑模式</span>'}</h3>
  <p style="margin:0 0 8px;font-size:13px;color:#cfe0f5">{chan}</p>
  <p class="hint" style="margin:0 0 6px">{escape(rule_txt)}</p>
  <p class="hint" style="margin:0 0 12px">{escape(last_txt)}</p>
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


def _render_login_or_shell(data: dict) -> str:
    tab = (request.args.get("tab") or "dash").strip().lower()
    if tab not in TABS:
        tab = "dash"
    if tab == "dash":
        return _render_dash(data, frag=(request.args.get("frag") == "1"))
    if tab == "services":
        return _render_services(data)
    if tab == "logs":
        return _render_logs(data, request.args)
    if tab == "alerts":
        return _render_alerts()
    return _render_settings()


# ============================ 路由 ============================

@console_bp.route("/admin/login", methods=["GET"])
def admin_login_page():
    """统一入口：未登录渲染登录卡，已登录渲染对应页签（默认大盘）。

    未登录时不 302 到自身（那会形成 ?next=/admin/login 死循环），直接渲染登录卡。
    """
    if not is_admin_allowed():
        nxt = request.args.get("next") or "/admin/login"
        return render_login_page(nxt)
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
