import json
import logging
import os
from collections import deque
from datetime import datetime
from html import escape
from flask import Blueprint, request, jsonify
from config import LOG_DIR, ACCESS_LOG_FILE, MAX_LOG_BYTES, API_AUTH_TOKEN

logger = logging.getLogger(__name__)
admin_bp = Blueprint("admin_logs", __name__)


def get_client_ip() -> str:
    xff = (request.headers.get("X-Forwarded-For") or "").strip()
    if xff:
        return xff.split(",")[0].strip()
    return (request.remote_addr or "").strip()


def rotate_log_if_needed():
    if not os.path.isfile(ACCESS_LOG_FILE):
        return
    try:
        if os.path.getsize(ACCESS_LOG_FILE) >= MAX_LOG_BYTES:
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_path = os.path.join(LOG_DIR, f"api_access_{ts}.jsonl")
            os.replace(ACCESS_LOG_FILE, backup_path)
    except Exception:
        logger.exception("切分访问日志文件失败")


def record_api_log(entry: dict):
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        rotate_log_if_needed()
        with open(ACCESS_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        logger.exception("写入访问日志失败")


def read_recent_logs(limit: int = 200, req_filter: str = "", path_filter: str = "", action_filter: str = "") -> list:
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


@admin_bp.route("/admin/logs", methods=["GET"])
def admin_logs_page():
    if API_AUTH_TOKEN:
        q_token = (request.args.get("token") or request.headers.get("X-Api-Token") or "").strip()
        if q_token != API_AUTH_TOKEN:
            return jsonify({"code": 401, "msg": "未授权访问日志后台"}), 401

    req_q = (request.args.get("requestid") or "").strip()
    path_q = (request.args.get("path") or "").strip()
    action_q = (request.args.get("action") or "").strip()
    logs = read_recent_logs(limit=200, req_filter=req_q, path_filter=path_q, action_filter=action_q)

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
        rows_html.append(
            f"<tr>"
            f"<td>{escape(str(r.get('timestamp') or ''))}</td>"
            f"<td>{escape(str(r.get('client_ip') or ''))}</td>"
            f"<td>{escape(str(r.get('path') or ''))}</td>"
            f"<td><b>{escape(str(r.get('requestid') or '—'))}</b></td>"
            f"<td><span class='tag {badge_cls}'>{escape(str(r.get('action') or sc))} ({sc})</span></td>"
            f"<td>{escape(str(r.get('duration_ms') or 0))} ms</td>"
            f"<td>{escape(str(r.get('msg') or ''))}{err_html}</td>"
            f"</tr>"
        )

    body_rows = "\n".join(rows_html) if rows_html else "<tr><td colspan='7' style='text-align:center;color:#666;'>暂无匹配日志</td></tr>"
    token_qs = f"token={escape(request.args.get('token') or '')}" if API_AUTH_TOKEN else ""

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
</style>
</head>
<body>
<div class="wrap">
  <div class="top">
    <h1>API 访问监控与异常日志</h1>
    <a href="/admin/logs?{token_qs}" style="font-size:13px;color:#2563eb;text-decoration:none;">刷新最新记录</a>
  </div>
  <div class="stats">
    <div class="st"><div class="k">当前筛选记录数</div><div class="v">{total_cnt}</div></div>
    <div class="st"><div class="k">指纹一致（直接读取）</div><div class="v">{read_cnt}</div></div>
    <div class="st"><div class="k">首次生成/变更覆盖</div><div class="v">{write_cnt}</div></div>
    <div class="st"><div class="k">异常/拦截次数</div><div class="v">{err_cnt}</div></div>
    <div class="st"><div class="k">平均响应耗时</div><div class="v">{avg_ms} ms</div></div>
  </div>
  <form class="flt" method="get" action="/admin/logs">
    {f'<input type="hidden" name="token" value="{escape(request.args.get("token") or "")}" />' if API_AUTH_TOKEN else ''}
    <input type="text" name="requestid" placeholder="按 requestid 筛选" value="{escape(req_q)}" />
    <select name="path">
      <option value="">全部接口</option>
      <option value="/api/exit-permit/build-by-req" {"selected" if path_q == "/api/exit-permit/build-by-req" else ""}>出门证 (719)</option>
      <option value="/api/temp-exit-permit/build-by-req" {"selected" if path_q == "/api/temp-exit-permit/build-by-req" else ""}>临时出厂凭单 (720)</option>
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