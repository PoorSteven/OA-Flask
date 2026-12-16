import ipaddress
import json
import logging
import os
from collections import deque
from datetime import datetime
from html import escape
from flask import Blueprint, request, jsonify, redirect, session, url_for
from config import LOG_DIR, ACCESS_LOG_FILE, MAX_LOG_BYTES, LOG_KEEP_COUNT, API_AUTH_TOKEN
from services.common import safe_compare

logger = logging.getLogger(__name__)
admin_bp = Blueprint("admin_logs", __name__)

# 探针是"可观测性"，它自己坏掉绝不能连累日志后台打不开——后台正是排障用的那张网。
# 所以延迟导入 + 兜底，导入失败时页面顶部显示一条"探针不可用"，日志照常能看。
try:
    from probe import get_health, INTERVAL as PROBE_INTERVAL
except Exception:  # pragma: no cover - 只在环境缺依赖时触发
    logger.warning("探针模块导入失败，后台将不显示健康面板", exc_info=True)
    PROBE_INTERVAL = 3600

    def get_health(force: bool = False) -> dict:
        return {"checked_at": "探针不可用", "checked_ts": 0, "all_ok": False,
                "db": {"ok": False, "ms": 0, "msg": "探针模块导入失败，见服务日志"},
                "apis": {}}



def get_client_ip() -> str:
    """ProxyFix 已在 app.py 里改写 remote_addr，这里直接用，不再无条件信任 XFF。"""
    return (request.remote_addr or "").strip()


def rotate_log_if_needed():
    """访问日志超过 MAX_LOG_BYTES 就改名归档，只保留最近 LOG_KEEP_COUNT 个。

    按文件名字符串倒序删（带时间戳，字典序即时间序），不依赖 mtime。
    """
    if not os.path.isfile(ACCESS_LOG_FILE):
        return
    try:
        if os.path.getsize(ACCESS_LOG_FILE) < MAX_LOG_BYTES:
            return
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = os.path.join(LOG_DIR, f"api_access_{ts}.jsonl")
        os.replace(ACCESS_LOG_FILE, backup_path)

        # 只保留最近 N 个，避免磁盘被历史日志吃满
        backups = sorted(
            (f for f in os.listdir(LOG_DIR) if f.startswith("api_access_") and f.endswith(".jsonl")),
            reverse=True,
        )
        for name in backups[max(LOG_KEEP_COUNT, 1):]:
            try:
                os.remove(os.path.join(LOG_DIR, name))
            except OSError:
                logger.warning("删除过期日志失败: %s", name)
    except Exception:
        logger.exception("切分访问日志文件失败")


def record_api_log(entry: dict):
    """追加一行 JSON 到访问日志。

    写日志失败绝不向上抛：日志只是可观测性，不能因为磁盘满就让业务请求 500。
    """
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        rotate_log_if_needed()
        with open(ACCESS_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        logger.exception("写入访问日志失败")


def read_recent_logs(limit: int = 200, req_filter: str = "", path_filter: str = "", action_filter: str = "") -> list:
    """从最新的往回想读日志，返回最近 limit 条（新的在前）。

    用 deque 限制内存：日志文件可能几十 MB，全读进内存没必要。
    单行 JSON 解析失败只跳过该行——写到一半断电会产生半行，不该让整个后台打不开。
    """
    if not os.path.isfile(ACCESS_LOG_FILE):
        return []
    buf = deque(maxlen=max(limit * 4, 1000))
    try:
        with open(ACCESS_LOG_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                    if req_filter and req_filter not in str(item.get("requestid") or ""):
                        continue
                    if path_filter and path_filter not in str(item.get("path") or ""):
                        continue
                    if action_filter and action_filter != str(item.get("action") or ""):
                        continue
                    buf.append(item)
                except Exception:
                    continue
    except Exception:
        logger.exception("读取访问日志失败")
    rows = list(buf)[-limit:]
    rows.reverse()
    return rows


def _is_private(ip: str) -> bool:
    """内网/本机地址判定。用 stdlib，不手写前缀匹配（IPv6、172.16-31 段才不会漏）。"""
    try:
        return ipaddress.ip_address(ip).is_private
    except ValueError:
        return False


def _authorized() -> bool:
    """后台是否已登录。

    内网访问直接放行：日志是内网运维用的，5000 又暴露在公网，
    让内网同事每次输 Token 只会逼大家把 Token 贴在便签上。
    从公网 IP 访问仍要登录 —— 那道门是防扫描器的，不是防自己人。
    """
    if not API_AUTH_TOKEN:
        return True
    if _is_private(get_client_ip()):
        return True
    return session.get("admin_ok") is True


_LOGIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<meta name="robots" content="noindex,nofollow" />
<title>日志后台登录</title>
<style>body{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;background:#f4f6f9;
display:flex;align-items:center;justify-content:center;height:100vh;margin:0}
form{background:#fff;padding:28px;border-radius:12px;border:1px solid #e5e7eb;min-width:300px}
h2{margin:0 0 16px;font-size:17px}input,button{width:100%;box-sizing:border-box;padding:9px 11px;
border:1px solid #d1d5db;border-radius:6px;font-size:14px;margin-bottom:10px}
button{background:#2563eb;color:#fff;border-color:#2563eb;cursor:pointer}</style></head>
<body><form method="post"><h2>日志后台登录</h2>
<input type="password" name="token" placeholder="X-Api-Token" autocomplete="current-password" autofocus />
<button type="submit">登录</button>__MSG__</form></body></html>"""


def _render_probe_panel(health: dict) -> str:
    """页面顶部的探针面板：数据库 + 三个 API 各一个色块。

    异常展开处置建议（错误码翻译 + 出错阶段），运维看到红块就知道要动什么，
    不用再去翻 gunicorn_error.log 找堆栈。
    """
    checked_at = escape(str(health.get("checked_at") or "未检测"))
    all_ok = bool(health.get("all_ok"))
    interval_min = max(PROBE_INTERVAL // 60, 1)

    # 数据为空的兜底（检测整体失败时 get_health 会返回空 db/apis）
    db = health.get("db") or {"ok": False, "ms": 0, "msg": "尚无检测结果"}
    apis = health.get("apis") or {}

    cards = []
    entries = [("数据库连接", db)]
    entries += [(f"API {tag}（{a.get('name') or tag}）", a) for tag, a in apis.items()]
    for label, r in entries:
        ok = bool(r.get("ok"))
        cls = "ok" if ok else "bad"
        if ok and r.get("slow"):
            cls = "slow"
        icon = {"ok": "✓", "slow": "!", "bad": "✗"}[cls]
        detail = (
            f"<div class='pd'>{escape(str(r.get('msg') or ''))}</div>"
            f"<div class='pt'>{escape(str(r.get('ms') or 0))} ms</div>"
        )
        if not ok:
            extra = []
            if r.get("code"):
                extra.append(f"错误码 {escape(str(r['code']))}：{escape(str(r.get('hint') or '未收录'))}")
            if r.get("stage"):
                extra.append(f"出错阶段 {escape(str(r['stage']))}")
            if r.get("detail"):
                extra.append(escape(str(r["detail"])))
            if extra:
                detail += "<div class='pdx'>" + "<br>".join(extra) + "</div>"
        cards.append(
            f"<div class='pc {cls}'><div class='ph'><span class='pi'>{icon}</span>{escape(label)}</div>"
            f"{detail}</div>"
        )

    banner = (
        "<span class='pb ok'>全部正常</span>" if all_ok
        else "<span class='pb bad'>存在异常，请看下方红色块</span>"
    )
    return f"""<div class="probe">
  <div class="probe-top">
    <div><b>服务健康探针</b> {banner}
      <span class="pn">上次检测 {checked_at} · 每 {interval_min} 分钟自动重测</span>
    </div>
    <a class="pr" href="/admin/logs?probe=1">立即检测</a>
  </div>
  <div class="pgrid">{''.join(cards)}</div>
</div>"""


@admin_bp.route("/admin/logs", methods=["GET", "POST"])
def admin_logs_page():
    """日志后台：内网直接看，公网才要 Token 登录（会话级）。

    页面上方 5 个统计块来自当前筛选结果，不是全量统计。
    """
    if request.method == "POST" and not _authorized():
        supplied = (request.form.get("token") or "").strip()
        if safe_compare(supplied, API_AUTH_TOKEN):
            session["admin_ok"] = True
            return redirect(url_for("admin_logs.admin_logs_page"))
        return _LOGIN_HTML.replace("__MSG__", '<p style="color:#b91c1c;font-size:13px;">Token 不正确</p>'), 401
    if not _authorized():
        return _LOGIN_HTML.replace("__MSG__", ""), 401

    req_q = (request.args.get("requestid") or "").strip()
    path_q = (request.args.get("path") or "").strip()
    action_q = (request.args.get("action") or "").strip()
    logs = read_recent_logs(limit=200, req_filter=req_q, path_filter=path_q, action_filter=action_q)

    # 探针放在鉴权之后：未登录的人不该能触发查库，也不该看到库名账号。
    # ?probe=1 立即重测；否则缓存超过 1 小时才自动重测。
    health = get_health(force=request.args.get("probe") == "1")

    total_cnt = len(logs)
    read_cnt = sum(1 for x in logs if x.get("action") == "read_existing")
    write_cnt = sum(1 for x in logs if x.get("action") == "overwrite_and_read")
    err_cnt = sum(1 for x in logs if int(x.get("status_code") or 0) >= 400 or x.get("action") == "error")
    avg_ms = round(sum(float(x.get("duration_ms") or 0) for x in logs) / total_cnt, 1) if total_cnt else 0

    rows_html = []
    for r in logs:
        sc = int(r.get("status_code") or 0)
        badge_cls = "err" if (sc >= 400 or r.get("action") == "error") else ("ok" if r.get("action") == "read_existing" else "warn")
        err_html = f"<br><small class='err-txt'>{escape(str(r.get('error_detail') or ''))}</small>" if r.get("error_detail") else ""
        # 出错阶段（如 724.detail）直接标红显示，排障时一眼看出是哪一步查失败
        stage_html = f" <small class='err-txt'>[{escape(str(r.get('error_stage')))}]</small>" if r.get("error_stage") else ""
        rows_html.append(
            f"<tr>"
            f"<td>{escape(str(r.get('timestamp') or ''))}</td>"
            f"<td>{escape(str(r.get('client_ip') or ''))}</td>"
            f"<td>{escape(str(r.get('path') or ''))}</td>"
            f"<td><b>{escape(str(r.get('requestid') or '—'))}</b></td>"
            f"<td><span class='tag {badge_cls}'>{escape(str(r.get('action') or sc))} ({sc})</span></td>"
            f"<td>{escape(str(r.get('duration_ms') or 0))} ms</td>"
            f"<td>{escape(str(r.get('msg') or ''))}{stage_html}{err_html}</td>"
            f"</tr>"
        )

    body_rows = "\n".join(rows_html) if rows_html else "<tr><td colspan='7' style='text-align:center;color:#666;'>暂无匹配日志</td></tr>"
    # 内网自动放行时没有"登录"这回事，退出按钮只对真的登录过的人有意义
    show_logout = bool(API_AUTH_TOKEN) and not _is_private(get_client_ip())
    logout_html = '<a href="/admin/logout" style="font-size:13px;color:#6b7280;text-decoration:none;">退出</a>' if show_logout else ""

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<meta name="robots" content="noindex,nofollow" />
<title>API 访问与异常日志后台</title>
<style>
  body{{font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;margin:0;background:#f4f6f9;color:#1f2937}}
  .wrap{{max-width:1280px;margin:0 auto;padding:20px}}
  .top{{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px;margin-bottom:16px}}
  h1{{margin:0;font-size:20px}}
  .stats{{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin-bottom:16px}}
  .st{{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:14px}}
  .st .k{{font-size:12px;color:#6b7280}}
  .st .v{{font-size:22px;font-weight:700;margin-top:4px}}
  .flt{{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:12px 14px;margin-bottom:16px;display:flex;gap:10px;flex-wrap:wrap;align-items:center}}
  input,select,button{{padding:7px 10px;border:1px solid #d1d5db;border-radius:6px;font-size:13px}}
  button{{background:#2563eb;color:#fff;border-color:#2563eb;cursor:pointer}}
  .tbl-box{{background:#fff;border:1px solid #e5e7eb;border-radius:10px;overflow-x:auto}}
  table{{width:100%;border-collapse:collapse;font-size:13px}}
  th,td{{padding:9px 10px;border-bottom:1px solid #f0f2f5;text-align:left;vertical-align:top;white-space:nowrap}}
  td:last-child{{white-space:normal;max-width:420px;word-break:break-word}}
  th{{background:#f9fafb;color:#374151;font-weight:600}}
  .tag{{display:inline-block;padding:2px 8px;border-radius:999px;font-size:12px;font-weight:600}}
  .tag.ok{{background:#dcfce7;color:#166534}}
  .tag.warn{{background:#fef3c7;color:#92400e}}
  .tag.err{{background:#fee2e2;color:#991b1b}}
  .err-txt{{color:#b91c1c}}
  .probe{{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:14px;margin-bottom:16px}}
  .probe-top{{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:12px}}
  .probe-top b{{font-size:15px}}
  .pn{{font-size:12px;color:#6b7280;margin-left:6px}}
  .pb{{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:600;margin-left:6px}}
  .pb.ok{{background:#dcfce7;color:#166534}}
  .pb.bad{{background:#fee2e2;color:#991b1b}}
  .pr{{font-size:13px;color:#2563eb;text-decoration:none;border:1px solid #dbeafe;background:#eff6ff;padding:5px 11px;border-radius:6px}}
  .pgrid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:10px}}
  .pc{{border:1px solid #e5e7eb;border-left-width:4px;border-radius:8px;padding:10px 12px;background:#fafafa}}
  .pc.ok{{border-left-color:#16a34a;background:#f0fdf4}}
  .pc.slow{{border-left-color:#d97706;background:#fffbeb}}
  .pc.bad{{border-left-color:#dc2626;background:#fef2f2}}
  .ph{{font-size:13px;font-weight:600;display:flex;align-items:center;gap:6px}}
  .pi{{font-weight:800}}
  .pc.ok .pi{{color:#16a34a}} .pc.slow .pi{{color:#d97706}} .pc.bad .pi{{color:#dc2626}}
  .pd{{font-size:12px;color:#374151;margin-top:5px;word-break:break-word}}
  .pt{{font-size:12px;color:#9ca3af;margin-top:2px}}
  .pdx{{font-size:12px;color:#b91c1c;margin-top:6px;line-height:1.5;word-break:break-word}}
</style>
</head>
<body>
<div class="wrap">
  <div class="top">
    <h1>API 访问监控与异常日志</h1>
    <div style="display:flex;gap:14px;align-items:center;">
      <a href="/admin/logs" style="font-size:13px;color:#2563eb;text-decoration:none;">刷新最新记录</a>
      {logout_html}
    </div>
  </div>
  {_render_probe_panel(health)}
  <div class="stats">
    <div class="st"><div class="k">当前筛选记录数</div><div class="v">{total_cnt}</div></div>
    <div class="st"><div class="k">指纹一致（直接读取）</div><div class="v">{read_cnt}</div></div>
    <div class="st"><div class="k">首次生成/变更覆盖</div><div class="v">{write_cnt}</div></div>
    <div class="st"><div class="k">异常/拦截次数</div><div class="v">{err_cnt}</div></div>
    <div class="st"><div class="k">平均响应耗时</div><div class="v">{avg_ms} ms</div></div>
  </div>
  <form class="flt" method="get" action="/admin/logs">
    <input type="text" name="requestid" placeholder="按 requestid 筛选" value="{escape(req_q)}" />
    <select name="path">
      <option value="">全部接口</option>
      <option value="/api/exit-permit/build-by-req" {"selected" if path_q == "/api/exit-permit/build-by-req" else ""}>出门证 (719)</option>
      <option value="/api/temp-exit-permit/build-by-req" {"selected" if path_q == "/api/temp-exit-permit/build-by-req" else ""}>临时出厂凭单 (720)</option>
      <option value="/api/internal-exit-permit/build-by-req" {"selected" if path_q == "/api/internal-exit-permit/build-by-req" else ""}>内部物资出门证 (724)</option>
    </select>
    <select name="action">
      <option value="">全部动作</option>
      <option value="read_existing" {"selected" if action_q == "read_existing" else ""}>read_existing</option>
      <option value="overwrite_and_read" {"selected" if action_q == "overwrite_and_read" else ""}>overwrite_and_read</option>
      <option value="error" {"selected" if action_q == "error" else ""}>error</option>
    </select>
    <button type="submit">查询</button>
  </form>
  <div class="tbl-box">
    <table>
      <thead>
        <tr>
          <th>时间</th><th>来源IP</th><th>接口</th><th>单据ID</th><th>结果/状态</th><th>耗时</th><th>说明与异常</th>
        </tr>
      </thead>
      <tbody>
        {body_rows}
      </tbody>
    </table>
  </div>
</div>
</body>
</html>"""


@admin_bp.route("/admin/logout", methods=["GET"])
def admin_logout():
    """清掉会话里的登录标记，回到登录页。"""
    session.pop("admin_ok", None)
    return redirect(url_for("admin_logs.admin_logs_page"))
