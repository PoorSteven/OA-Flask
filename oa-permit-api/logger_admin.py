import json
import logging
import os
from collections import deque
from datetime import datetime
from html import escape
from flask import Blueprint, request, jsonify

from config import (
    LOG_DIR, ACCESS_LOG_FILE, MAX_LOG_BYTES, LOG_KEEP_COUNT, API_AUTH_TOKEN,
)

logger = logging.getLogger(__name__)
admin_bp = Blueprint("admin_logs", __name__)


def get_client_ip() -> str:
    # 不再无条件信任 X-Forwarded-For；需要时由 app.py 的 ProxyFix 处理 remote_addr
    return (request.remote_addr or "").strip()


def _log_files():
    try:
        return sorted(
            os.path.join(LOG_DIR, f) for f in os.listdir(LOG_DIR)
            if f.startswith("api_access_") and f.endswith(".jsonl")
        )
    except OSError:
        return []


def rotate_log_if_needed():
    if not os.path.isfile(ACCESS_LOG_FILE):
        return
    try:
        if os.path.getsize(ACCESS_LOG_FILE) >= MAX_LOG_BYTES:
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            os.replace(ACCESS_LOG_FILE, os.path.join(LOG_DIR, f"api_access_{ts}.jsonl"))
        # 只保留最近 N 个轮转文件
        backups = _log_files()
        for old in backups[:-LOG_KEEP_COUNT] if LOG_KEEP_COUNT > 0 else backups:
            try:
                os.remove(old)
            except OSError:
                logger.exception("删除过期日志失败: %s", old)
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


def _authorized() -> bool:
    if not API_AUTH_TOKEN:
        return True
    return (request.headers.get("X-Api-Token") or "").strip() == API_AUTH_TOKEN


@admin_bp.route("/admin/logs/data", methods=["GET"])
def admin_logs_data():
    if not _authorized():
        return jsonify({"code": 401, "msg": "未授权访问日志后台"}), 401
    logs = read_recent_logs(
        limit=200,
        req_filter=(request.args.get("requestid") or "").strip(),
        path_filter=(request.args.get("path") or "").strip(),
        action_filter=(request.args.get("action") or "").strip(),
    )
    return jsonify({"code": 200, "logs": logs})


@admin_bp.route("/admin/logs", methods=["GET"])
def admin_logs_page():
    # 页面本身只是空壳、不含数据；数据由 /admin/logs/data 单独鉴权返回。
    # token 由访问者在页面输入框填写并存 sessionStorage，不写进 URL/HTML。
    return """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<meta name="robots" content="noindex,nofollow" />
<title>API 访问与异常日志后台</title>
<style>
  body{font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;margin:0;background:#f4f6f9;color:#1f2937}
  .wrap{max-width:1280px;margin:0 auto;padding:20px}
  .top{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px;margin-bottom:16px}
  h1{margin:0;font-size:20px}
  .stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin-bottom:16px}
  .st{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:14px}
  .st .k{font-size:12px;color:#6b7280}
  .st .v{font-size:22px;font-weight:700;margin-top:4px}
  .flt{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:12px 14px;margin-bottom:16px;display:flex;gap:10px;flex-wrap:wrap;align-items:center}
  input,select,button{padding:7px 10px;border:1px solid #d1d5db;border-radius:6px;font-size:13px}
  button{background:#2563eb;color:#fff;border-color:#2563eb;cursor:pointer}
  .tbl-box{background:#fff;border:1px solid #e5e7eb;border-radius:10px;overflow-x:auto}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th,td{padding:9px 10px;border-bottom:1px solid #f0f2f5;text-align:left;vertical-align:top;white-space:nowrap}
  td:last-child{white-space:normal;max-width:420px;word-break:break-word}
  th{background:#f9fafb;color:#374151;font-weight:600}
  .tag{display:inline-block;padding:2px 8px;border-radius:999px;font-size:12px;font-weight:600}
  .tag.ok{background:#dcfce7;color:#166534}
  .tag.warn{background:#fef3c7;color:#92400e}
  .tag.err{background:#fee2e2;color:#991b1b}
  .err-txt{color:#b91c1c}
</style>
</head>
<body>
<div class="wrap">
  <div class="top"><h1>API 访问监控与异常日志</h1>
    <div><input type="password" id="tk" placeholder="X-Api-Token（可选）" style="width:180px" />
    <button id="refresh">刷新最新记录</button></div>
  </div>
  <div class="stats">
    <div class="st"><div class="k">当前筛选记录数</div><div class="v" id="s-total">0</div></div>
    <div class="st"><div class="k">指纹一致（直接读取）</div><div class="v" id="s-read">0</div></div>
    <div class="st"><div class="k">首次生成/变更覆盖</div><div class="v" id="s-write">0</div></div>
    <div class="st"><div class="k">异常/拦截次数</div><div class="v" id="s-err">0</div></div>
    <div class="st"><div class="k">平均响应耗时</div><div class="v" id="s-avg">0 ms</div></div>
  </div>
  <form class="flt" id="flt">
    <input type="text" name="requestid" placeholder="按 requestid 筛选" />
    <select name="path">
      <option value="">全部接口</option>
      <option value="/api/exit-permit/build-by-req">出门证 (719)</option>
      <option value="/api/temp-exit-permit/build-by-req">临时出厂凭单 (720)</option>
    </select>
    <select name="action">
      <option value="">全部动作</option>
      <option value="read_existing">read_existing</option>
      <option value="overwrite_and_read">overwrite_and_read</option>
      <option value="error">error</option>
    </select>
    <button type="submit">查询</button>
  </form>
  <div class="tbl-box"><table>
    <thead><tr>
      <th>时间</th><th>来源IP</th><th>接口</th><th>单据ID</th><th>结果/状态</th><th>耗时</th><th>说明与异常</th>
    </tr></thead>
    <tbody id="rows"><tr><td colspan="7" style="text-align:center;color:#666;">加载中…</td></tr></tbody>
  </table></div>
</div>
<script>
(function(){{
  var tk = document.getElementById('tk');
  tk.value = sessionStorage.getItem('oa_log_token') || '';
  tk.addEventListener('change', function(){{ sessionStorage.setItem('oa_log_token', tk.value); }});
  function esc(s){{return String(s==null?'':s).replace(/[&<>"']/g,function(c){{return {{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c];}});}}
  function q(){{var o={{}}; new FormData(document.getElementById('flt')).forEach(function(v,k){{if(v)o[k]=v;}}); return o;}}
  function load(){{
    var p = new URLSearchParams(q());
    var h = {{}}; if (tk.value) h['X-Api-Token'] = tk.value;
    fetch('/admin/logs/data?' + p.toString(), {{headers:h}})
      .then(function(r){{return r.json();}})
      .then(function(d){{
        if (d.code !== 200) {{ document.getElementById('rows').innerHTML='<tr><td colspan="7">'+esc(d.msg)+'</td></tr>'; return; }}
        var logs=d.logs||[], total=logs.length;
        var read=logs.filter(function(x){{return x.action==='read_existing';}}).length;
        var write=logs.filter(function(x){{return x.action==='overwrite_and_read';}}).length;
        var err=logs.filter(function(x){{return Number(x.status_code||0)>=400||x.action==='error';}}).length;
        var avg=total?Math.round(logs.reduce(function(a,x){{return a+Number(x.duration_ms||0);}},0)/total*10)/10:0;
        document.getElementById('s-total').textContent=total;
        document.getElementById('s-read').textContent=read;
        document.getElementById('s-write').textContent=write;
        document.getElementById('s-err').textContent=err;
        document.getElementById('s-avg').textContent=avg+' ms';
        if(!total){{document.getElementById('rows').innerHTML='<tr><td colspan="7" style="text-align:center;color:#666;">暂无匹配日志</td></tr>';return;}}
        document.getElementById('rows').innerHTML=logs.map(function(r){{
          var sc=Number(r.status_code||0);
          var cls=(sc>=400||r.action==='error')?'err':(r.action==='read_existing'?'ok':'warn');
          var eb=r.error_detail?'<br><small class="err-txt">'+esc(r.error_detail)+'</small>':'';
          return '<tr>'
            +'<td>'+esc(r.timestamp)+'</td><td>'+esc(r.client_ip)+'</td><td>'+esc(r.path)+'</td>'
            +'<td><b>'+esc(r.requestid||'—')+'</b></td>'
            +'<td><span class="tag '+cls+'">'+esc(r.action||sc)+' ('+sc+')</span></td>'
            +'<td>'+esc(r.duration_ms||0)+' ms</td><td>'+esc(r.msg||'')+eb+'</td></tr>';
        }}).join('');
      }});
  }}
  document.getElementById('flt').addEventListener('submit',function(e){{e.preventDefault();load();}});
  document.getElementById('refresh').addEventListener('click',load);
  load();
}})();
</script>
</body>
</html>"""
