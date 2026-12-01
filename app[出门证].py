import hashlib
import json
import os
import re
from datetime import datetime
from html import unescape
from flask import Flask, request, jsonify, make_response, send_from_directory
import pymssql

app = Flask(__name__)

# =====================================================================
# 路径配置：
# 1. 本地 Windows 测试时默认落到当前脚本所在目录下的 data/www/spa/H5/exit
# 2. 部署到服务器时，可将 SPA_ROOT_DIR 改为实际目录（如 "/www/wwwroot/Jg-Recruit/spa"）
# =====================================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SPA_ROOT_DIR = os.path.normpath(os.path.join(BASE_DIR, "data", "www", "spa"))
OUTPUT_DIR = os.path.normpath(os.path.join(SPA_ROOT_DIR, "H5", "exit"))
PUBLIC_URL_PREFIX = "/spa/H5/exit"

# OA 数据库连接配置
SQLSERVER_CONFIG = {
    "server": "192.168.70.65",
    "port": 1433,
    "user": "sa",
    "password": os.getenv("OA_DB_PASSWORD", ""),
    "database": "ecology",
    "charset": "cp936",
}

LOGTYPE_TEXT = {
    "0": "批准",
    "1": "保存",
    "2": "提交",
    "3": "退回",
    "4": "重新打开",
    "5": "删除",
    "6": "激活",
    "7": "转发",
    "9": "批注",
    "a": "意见征询",
    "b": "转办",
    "e": "强制收回",
    "i": "干预",
    "t": "自动流转",
}

MAIN_FIELD_ORDER = [
    "流程编号",
    "申请单位",
    "申请部门",
    "申请人",
    "申请日期",
    "客户名称",
    "物资出厂理由",
    "销售合同号",
    "车牌号码",
    "备注",
]


@app.before_request
def handle_preflight():
    if request.method == "OPTIONS":
        resp = make_response("", 204)
        origin = request.headers.get("Origin") or "*"
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Access-Control-Allow-Methods"] = "POST, GET, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        resp.headers["Access-Control-Max-Age"] = "86400"
        return resp


@app.after_request
def add_cors_headers(resp):
    origin = request.headers.get("Origin") or "*"
    resp.headers["Access-Control-Allow-Origin"] = origin
    resp.headers["Access-Control-Allow-Methods"] = "POST, GET, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    return resp


@app.route("/spa/<path:filename>")
def serve_spa_file(filename):
    resp = make_response(send_from_directory(SPA_ROOT_DIR, filename))
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


def get_db_connection():
    return pymssql.connect(
        server=SQLSERVER_CONFIG["server"],
        port=SQLSERVER_CONFIG["port"],
        user=SQLSERVER_CONFIG["user"],
        password=SQLSERVER_CONFIG["password"],
        database=SQLSERVER_CONFIG["database"],
        charset=SQLSERVER_CONFIG["charset"],
        login_timeout=5,
        timeout=10,
    )


def format_remark(raw_remark) -> str:
    if raw_remark is None:
        return ""
    s = str(raw_remark)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.IGNORECASE)
    s = re.sub(r"</p\s*>", "\n", s, flags=re.IGNORECASE)
    s = re.sub(r"<[^>]+>", "", s)
    s = unescape(s)
    parts = [line.strip() for line in s.splitlines() if line.strip() and line.strip() != "\xa0"]
    return "；".join(parts)


def resolve_user_name(cursor, raw_val) -> str:
    """人员 ID >= 3 正常从 hrmresource 查姓名，其余一律返回 '系统管理员'。"""
    if raw_val is None:
        return "系统管理员"
    s = str(raw_val).strip()
    if not s or not s.isdigit():
        return s if s else "系统管理员"

    uid = int(s)
    if uid < 3:
        return "系统管理员"

    try:
        cursor.execute("SELECT lastname FROM hrmresource WHERE id = %s", (uid,))
        row = cursor.fetchone()
        if row and row.get("lastname") and str(row["lastname"]).strip():
            return str(row["lastname"]).strip()
    except Exception:
        pass
    return "系统管理员"


def resolve_org_name(cursor, raw_val, kind: str) -> str:
    if raw_val is None:
        return ""
    s = str(raw_val).strip()
    if not s:
        return ""
    if not s.isdigit():
        return s

    try:
        if kind == "company":
            cursor.execute("SELECT subcompanyname FROM hrmsubcompany WHERE id = %s", (int(s),))
            row = cursor.fetchone()
            if row and row.get("subcompanyname"):
                return str(row["subcompanyname"]).strip()
        elif kind == "dept":
            cursor.execute("SELECT departmentname FROM hrmdepartment WHERE id = %s", (int(s),))
            row = cursor.fetchone()
            if row and row.get("departmentname"):
                return str(row["departmentname"]).strip()
    except Exception:
        pass
    return s


def query_doc_bundle(requestid: str) -> dict:
    req_str = str(requestid).strip()
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor(as_dict=True)

        # 1. 查询主表 formtable_main_719
        cursor.execute(
            "SELECT TOP 1 * FROM formtable_main_719 WHERE CAST(requestId AS NVARCHAR(64)) = %s",
            (req_str,),
        )
        main_row = cursor.fetchone()

        main_dict = {}
        detail_rows = []
        bill_no = ""
        plate_no = ""
        apply_date = ""

        if main_row:
            main_id = main_row.get("id")
            bill_no = str(main_row.get("lcbh") or "").strip()
            plate_no = str(main_row.get("cphm") or "").strip()
            apply_date = str(main_row.get("sqrq") or "").strip()

            main_dict = {
                "流程编号": bill_no,
                "申请单位": resolve_org_name(cursor, main_row.get("sqdw"), "company"),
                "申请部门": resolve_org_name(cursor, main_row.get("sqbm"), "dept"),
                "申请人": resolve_user_name(cursor, main_row.get("sqr")),
                "申请日期": apply_date,
                "客户名称": str(main_row.get("khmc") or "").strip(),
                "物资出厂理由": str(main_row.get("wzccly") or "").strip(),
                "销售合同号": str(main_row.get("xshth") or "").strip(),
                "车牌号码": plate_no,
                "备注": str(main_row.get("bz") or "").strip(),
            }

            # 2. 查询明细表 formtable_main_719_dt1
            cursor.execute(
                "SELECT * FROM formtable_main_719_dt1 WHERE mainid = %s ORDER BY id ASC",
                (main_id,),
            )
            dt_list = cursor.fetchall()
            for idx, r in enumerate(dt_list, start=1):
                detail_rows.append({
                    "no": idx,
                    "name": str(r.get("wzmc") or "").strip(),
                    "spec": str(r.get("ggxh") or "").strip(),
                    "unit": str(r.get("dw") or "").strip(),
                    "qty": str(r.get("sl") or "").strip(),
                    "price": str(r.get("djy") or "").strip(),
                    "amount": str(r.get("jey") or "").strip(),
                    "remark": str(r.get("bz") or "").strip(),
                })

        # 3. 查询流转记录 workflow_requestlog
        log_sql = """
        SELECT
            l.LOGID,
            l.nodeid,
            ISNULL(n.nodename, CAST(l.nodeid AS NVARCHAR(32))) AS nodename,
            l.operator,
            h.lastname AS operator_name,
            l.logtype,
            l.operatedate,
            l.operatetime,
            l.remark
        FROM workflow_requestlog l
        LEFT JOIN workflow_nodebase n ON l.nodeid = n.id
        LEFT JOIN hrmresource h ON l.operator = h.id
        WHERE CAST(l.requestid AS NVARCHAR(64)) = %s
        ORDER BY l.operatedate ASC, l.operatetime ASC, l.LOGID ASC
        """
        cursor.execute(log_sql, (req_str,))
        log_list = cursor.fetchall()

        flow_logs = []
        for r in log_list:
            code = str(r.get("logtype") or "").strip().lower()
            action = LOGTYPE_TEXT.get(code, code or "流转")
            op_date = str(r.get("operatedate") or "").strip()
            op_time = str(r.get("operatetime") or "").strip()
            op_id_raw = str(r.get("operator") or "").strip()
            op_name_raw = str(r.get("operator_name") or "").strip()

            if op_id_raw.isdigit() and int(op_id_raw) >= 3 and op_name_raw:
                actor_str = op_name_raw
            else:
                actor_str = "系统管理员"

            flow_logs.append({
                "node": str(r.get("nodename") or "审批节点").strip(),
                "actor": actor_str,
                "action": action,
                "time": f"{op_date} {op_time}".strip(),
                "remark": format_remark(r.get("remark")),
                "state": "done",
            })

        fields = [{"k": k, "v": main_dict.get(k, "")} for k in MAIN_FIELD_ORDER if k in main_dict]
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        return {
            "requestid": req_str,
            "typeName": "出门证",
            "no": bill_no,
            "plateNo": plate_no,
            "applyDate": apply_date,
            "status": "已审批",
            "fields": fields,
            "items": detail_rows,
            "flowLogs": flow_logs,
            "generatedAt": now_str,
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def calc_doc_fingerprint(doc_data: dict) -> str:
    """仅基于核心单据字段、明细与流转记录计算指纹，忽略 generatedAt。"""
    payload = {
        "requestid": doc_data.get("requestid"),
        "typeName": doc_data.get("typeName"),
        "no": doc_data.get("no"),
        "plateNo": doc_data.get("plateNo"),
        "applyDate": doc_data.get("applyDate"),
        "status": doc_data.get("status"),
        "fields": doc_data.get("fields", []),
        "items": doc_data.get("items", []),
        "flowLogs": doc_data.get("flowLogs", []),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.md5(raw).hexdigest()


def extract_existing_fingerprint(file_path: str) -> str:
    if not os.path.isfile(file_path):
        return ""
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            head = f.read(300)
        m = re.search(r"<!--\s*DATA_HASH:\s*([a-f0-9]{32})\s*-->", head)
        return m.group(1) if m else ""
    except Exception:
        return ""


def read_html_file(file_path: str) -> str:
    with open(file_path, "r", encoding="utf-8") as f:
        return f.read()


def format_display_path(file_path: str) -> str:
    return os.path.abspath(file_path).replace("\\", "/")


def build_h5_html(doc_data: dict, data_hash: str = "") -> str:
    data_json = json.dumps(doc_data, ensure_ascii=False).replace("</", "<\\/")
    hash_comment = f"<!-- DATA_HASH: {data_hash} -->\n" if data_hash else ""

    return f"""{hash_comment}<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no" />
<title>出入厂单据核验</title>
<style>
  :root{{
    --ink:#1f2933; --sub:#667485; --line:#e4e8f0; --bg:#f3f5f8; --card:#ffffff;
    --ok:#246b43; --okbg:#ebf6ef; --okbd:#b8dec7;
    --warn:#7c5812; --warnbg:#fdf5e3; --warnbd:#edd69d;
    --bad:#8f3535; --badbg:#f9ebeb; --badbd:#e4bebe;
    --brand:#3b5b88; --brand-dark:#2b4468;
  }}
  *{{box-sizing:border-box;-webkit-tap-highlight-color:transparent}}
  html,body{{
    margin:0;padding:0;background:var(--bg);color:var(--ink);
    font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;
    font-size:15px;line-height:1.55;
  }}
  .wrap{{max-width:720px;margin:0 auto;padding:12px 12px 28px;position:relative;z-index:1}}
  .wm{{position:fixed;inset:0;pointer-events:none;z-index:0;overflow:hidden;opacity:.045}}
  .wm span{{position:absolute;white-space:nowrap;transform:rotate(-18deg);font-size:14px;color:#2b4468}}
  .hd{{
    background:linear-gradient(135deg,var(--brand) 0%,var(--brand-dark) 100%);
    color:#fff;border-radius:12px;padding:14px 16px;
    box-shadow:0 4px 12px rgba(43,68,104,.14);
  }}
  .hd .top-bar{{display:flex;justify-content:space-between;align-items:center;gap:8px}}
  .hd .t{{font-size:12px;opacity:.88;letter-spacing:.6px}}
  .hd .no{{font-size:20px;font-weight:700;margin-top:4px;letter-spacing:.4px;word-break:break-all}}
  .hd .plate-bar{{
    margin-top:10px;padding-top:10px;border-top:1px solid rgba(255,255,255,.16);
    display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;font-size:13px;
  }}
  .plate-tag{{
    background:rgba(255,255,255,.16);padding:3px 10px;border-radius:6px;font-weight:600;
  }}
  .pill{{
    font-size:12px;padding:3px 10px;border-radius:999px;
    background:#fff;color:var(--brand);font-weight:600;white-space:nowrap;
  }}
  .pill.ok{{background:var(--okbg);color:var(--ok)}}
  .pill.warn{{background:var(--warnbg);color:var(--warn)}}
  .pill.bad{{background:var(--badbg);color:var(--bad)}}
  .banner{{
    margin-top:10px;border-radius:10px;padding:10px 12px;font-size:13.5px;
    display:flex;gap:8px;align-items:flex-start;
  }}
  .banner.ok{{background:var(--okbg);color:var(--ok);border:1px solid var(--okbd)}}
  .banner.warn{{background:var(--warnbg);color:var(--warn);border:1px solid var(--warnbd)}}
  .banner.bad{{background:var(--badbg);color:var(--bad);border:1px solid var(--badbd)}}
  .card{{
    background:var(--card);border:1px solid var(--line);border-radius:12px;
    margin-top:12px;overflow:hidden;box-shadow:0 1px 3px rgba(15,23,42,.03);
  }}
  .card h3{{
    margin:0;padding:11px 14px;font-size:15px;font-weight:600;
    border-bottom:1px solid var(--line);background:#fafbfd;
    display:flex;justify-content:space-between;align-items:center;gap:8px;
  }}
  .card h3 em{{font-style:normal;font-size:12px;color:var(--sub);font-weight:400}}
  .kv{{padding:2px 14px 8px}}
  .kv .it{{
    display:flex;justify-content:space-between;gap:12px;
    padding:8px 0;border-bottom:1px dashed #eef1f6;font-size:14px;
  }}
  .kv .it:last-child{{border-bottom:0}}
  .kv .k{{flex:0 0 92px;color:var(--sub)}}
  .kv .v{{flex:1;min-width:0;text-align:right;word-break:break-word;font-weight:500}}
  .tbl-wrap{{overflow-x:auto;-webkit-overflow-scrolling:touch}}
  table{{width:100%;border-collapse:collapse;font-size:13px;min-width:480px}}
  th,td{{padding:9px 8px;border-bottom:1px solid #eef1f6;text-align:left;vertical-align:top}}
  th{{background:#f7f9fc;color:#41505f;font-weight:600;font-size:12px;white-space:nowrap}}
  td.num,th.num{{text-align:right;font-variant-numeric:tabular-nums}}
  .sub-note{{display:block;color:var(--sub);font-size:12px;margin-top:2px;white-space:normal}}
  .tot{{
    display:flex;justify-content:space-between;align-items:center;
    padding:10px 14px;font-size:14px;background:#fafbfd;border-top:1px solid var(--line);
  }}
  .tot b{{font-size:15px;color:var(--brand-dark);font-variant-numeric:tabular-nums}}
  .flow-list{{padding:14px}}
  .flow-item{{position:relative;padding-left:22px;padding-bottom:16px;border-left:2px solid #dce3ee}}
  .flow-item:last-child{{padding-bottom:2px;border-left-color:transparent}}
  .flow-dot{{
    position:absolute;left:-6px;top:3px;width:10px;height:10px;border-radius:50%;
    background:var(--brand);border:2px solid #fff;box-shadow:0 0 0 1px var(--brand);
  }}
  .flow-item.done .flow-dot{{background:#2e7d4f;box-shadow:0 0 0 1px #2e7d4f}}
  .flow-item.pending .flow-dot{{background:#d99b16;box-shadow:0 0 0 1px #d99b16}}
  .flow-head{{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}}
  .flow-node{{font-weight:600;font-size:14px;color:var(--ink)}}
  .flow-time{{font-size:12px;color:var(--sub);font-variant-numeric:tabular-nums}}
  .flow-actor{{font-size:13px;color:#41505f;margin-top:3px}}
  .flow-remark{{
    margin-top:6px;padding:7px 10px;background:#f6f8fb;border-radius:6px;
    font-size:12.5px;color:#4b5868;word-break:break-word;
  }}
  .src{{font-size:12px;color:var(--sub);text-align:center;margin-top:16px;line-height:1.75}}
</style>
</head>
<body>
<div class="wm" id="wm"></div>
<div class="wrap">
  <div class="hd">
    <div class="top-bar">
      <div class="t" id="docType">出入厂单据核验</div>
      <div class="pill" id="statusPill">已审批</div>
    </div>
    <div class="no" id="docNo">—</div>
    <div class="plate-bar">
      <span>车牌号码：<strong class="plate-tag" id="plateNo">—</strong></span>
      <span id="applyDateHead">开具日期：—</span>
    </div>
  </div>
  <div class="banner ok" id="banner" style="display:none"><span id="bannerTxt"></span></div>
  <div class="card">
    <h3>验单信息 <em id="sourceTag">数据库同步</em></h3>
    <div class="kv" id="kv"></div>
  </div>
  <div class="card" id="itemCard" style="display:none">
    <h3>物资明细 <em id="itemCount"></em></h3>
    <div class="tbl-wrap">
      <table id="itemTable">
        <thead>
          <tr>
            <th style="width:42px">#</th>
            <th>物资名称 / 规格型号</th>
            <th style="width:54px">单位</th>
            <th style="width:64px" class="num">数量</th>
            <th style="width:82px" class="num">单价(元)</th>
            <th style="width:88px" class="num">金额(元)</th>
            <th>备注</th>
          </tr>
        </thead>
        <tbody></tbody>
      </table>
    </div>
    <div class="tot"><span>物资金额合计</span><b id="total">—</b></div>
  </div>
  <div class="card" id="flowCard">
    <h3>审批与流转 <em id="flowCount"></em></h3>
    <div class="flow-list" id="flowList"></div>
  </div>
  <div class="src">
    <div id="srcLine">单据标识 —</div>
    <div>本页仅为辅助核验，签字与印章仍以纸质单据为准</div>
  </div>
</div>
<script>
window.__DOC_DATA__ = {data_json};
(function(){{
  var doc = window.__DOC_DATA__ || {{}};
  function $(id){{ return document.getElementById(id); }}
  function esc(s){{
    return String(s == null ? "" : s).replace(/[&<>"']/g, function(c){{
      return {{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c];
    }});
  }}
  function statusMeta(s){{
    if(s === "已作废") return {{cls:"bad", txt:"已作废｜不得放行", desc:"单据已作废或撤销，请暂扣物资并联系相关部门。"}};
    if(s === "已超期") return {{cls:"warn", txt:"已超期｜需补审批", desc:"超出有效时限，请确认是否需补充审批后放行。"}};
    return {{cls:"ok", txt:"单据有效｜请核对放行", desc:"请核对车牌号码、物资明细与审批流转记录，并与纸质单据一致后放行。"}};
  }}
  function renderDoc(d){{
    $("docType").textContent = (d.typeName || "出入厂单据") + " · 扫码核验";
    $("docNo").textContent = d.no || ("请求ID：" + (d.requestid || "—"));
    $("plateNo").textContent = d.plateNo || "—";
    $("applyDateHead").textContent = "开具日期：" + (d.applyDate || "—");
    var statusText = d.status || "已审批";
    var meta = statusMeta(statusText);
    var pill = $("statusPill");
    pill.className = "pill " + (meta.cls === "ok" ? "" : meta.cls);
    pill.textContent = statusText;
    var ban = $("banner");
    ban.className = "banner " + meta.cls;
    ban.style.display = "flex";
    $("bannerTxt").textContent = meta.txt + "。" + meta.desc;

    var kv = $("kv"); kv.innerHTML = "";
    var fields = d.fields || [];
    if(!fields.length){{
      kv.innerHTML = '<div class="it"><div class="k">提示</div><div class="v">暂无验单字段数据</div></div>';
    }}else{{
      fields.forEach(function(f){{
        var row = document.createElement("div"); row.className = "it";
        row.innerHTML = '<div class="k">' + esc(f.k) + '</div><div class="v">' + esc(f.v || "—") + '</div>';
        kv.appendChild(row);
      }});
    }}

    var items = d.items || [];
    if(items.length){{
      var tb = $("itemTable").querySelector("tbody"); tb.innerHTML = "";
      var sum = 0, hasAmount = false;
      items.forEach(function(it, idx){{
        var amtNum = Number(String(it.amount == null ? "" : it.amount).replace(/,/g, ""));
        if(!isNaN(amtNum) && String(it.amount).trim() !== ""){{ sum += amtNum; hasAmount = true; }}
        var specHtml = it.spec ? '<span class="sub-note">' + esc(it.spec) + '</span>' : "";
        var tr = document.createElement("tr");
        tr.innerHTML =
          '<td>' + esc(it.no || (idx + 1)) + '</td>' +
          '<td><strong>' + esc(it.name || "—") + '</strong>' + specHtml + '</td>' +
          '<td>' + esc(it.unit || "—") + '</td>' +
          '<td class="num">' + esc(it.qty == null || it.qty === "" ? "—" : it.qty) + '</td>' +
          '<td class="num">' + esc(it.price == null || it.price === "" ? "—" : it.price) + '</td>' +
          '<td class="num">' + esc(it.amount == null || it.amount === "" ? "—" : it.amount) + '</td>' +
          '<td>' + esc(it.remark || "—") + '</td>';
        tb.appendChild(tr);
      }});
      $("itemCard").style.display = "block";
      $("itemCount").textContent = items.length + " 项";
      $("total").textContent = d.total ? ("¥ " + d.total) : (hasAmount ? ("¥ " + sum.toFixed(2)) : "—");
    }}

    var flows = d.flowLogs || [];
    var flowBox = $("flowList"); flowBox.innerHTML = "";
    $("flowCount").textContent = flows.length ? (flows.length + " 个节点") : "暂无记录";
    if(!flows.length){{
      flowBox.innerHTML = '<div style="color:var(--sub);font-size:13px;">未获取到流转明细，请以纸质单据签批为准。</div>';
    }}else{{
      flows.forEach(function(fl){{
        var stClass = fl.state === "pending" ? "pending" : "done";
        var item = document.createElement("div"); item.className = "flow-item " + stClass;
        var badge = fl.action ? ' · ' + esc(fl.action) : '';
        var remarkHtml = fl.remark ? '<div class="flow-remark">意见/说明：' + esc(fl.remark) + '</div>' : '';
        item.innerHTML =
          '<div class="flow-dot"></div>' +
          '<div class="flow-head">' +
            '<span class="flow-node">' + esc(fl.node || "审批节点") + badge + '</span>' +
            '<span class="flow-time">' + esc(fl.time || "") + '</span>' +
          '</div>' +
          '<div class="flow-actor">' + esc(fl.actor || "—") + '</div>' +
          remarkHtml;
        flowBox.appendChild(item);
      }});
    }}
    $("srcLine").textContent = "单据标识：" + (d.requestid || "—") + " · 生成时间：" + (d.generatedAt || "—");
  }}

  (function wm(){{
    var box = $("wm"); if(!box) return;
    var txt = "出厂核验 " + new Date().toLocaleDateString("zh-CN");
    for(var i = 0; i < 10; i++){{
      var s = document.createElement("span"); s.textContent = txt;
      s.style.top = (i * 10 + 2) + "%"; s.style.left = (i % 2 ? 4 : 22) + "%";
      box.appendChild(s);
    }}
  }})();

  renderDoc(doc);
}})();
</script>
</body>
</html>"""


@app.route("/api/exit-permit/build-by-req", methods=["POST", "GET", "OPTIONS"])
def build_by_req():
    if request.method == "OPTIONS":
        return "", 204

    payload = request.get_json(silent=True) or {}
    req_id = str(payload.get("requestid") or request.values.get("requestid") or "").strip()
    if not req_id:
        return jsonify({"code": 400, "msg": "缺少 requestid"}), 400

    try:
        doc_data = query_doc_bundle(req_id)
        new_hash = calc_doc_fingerprint(doc_data)

        os.makedirs(OUTPUT_DIR, exist_ok=True)
        file_path = os.path.join(OUTPUT_DIR, f"{req_id}.html")
        display_file = format_display_path(file_path)

        file_exists = os.path.isfile(file_path)
        old_hash = extract_existing_fingerprint(file_path) if file_exists else ""

        # 1. 本地单页存在 且 指纹一致：不覆盖写盘，直接读取已有单页
        if file_exists and old_hash and old_hash == new_hash:
            existing_html = read_html_file(file_path)
            return jsonify({
                "code": 200,
                "msg": "本地单页已存在且指纹一致，直接读取现有单页",
                "action": "read_existing",
                "fileExists": True,
                "requestid": req_id,
                "hash": new_hash,
                "file": display_file,
                "url": f"{PUBLIC_URL_PREFIX}/{req_id}.html",
                "htmlLength": len(existing_html),
            })

        # 2. 本地单页不存在 或 指纹不一致：生成新版本覆盖写盘，再读取返回
        html_str = build_h5_html(doc_data, data_hash=new_hash)
        with open(file_path, "w", encoding="utf-8") as f:
            f.write(html_str)

        saved_html = read_html_file(file_path)
        reason = "本地单页不存在，已生成新版本并读取" if not file_exists else "指纹已变更，已覆盖旧单页并读取"
        return jsonify({
            "code": 200,
            "msg": reason,
            "action": "overwrite_and_read",
            "fileExists": file_exists,
            "requestid": req_id,
            "hash": new_hash,
            "file": display_file,
            "url": f"{PUBLIC_URL_PREFIX}/{req_id}.html",
            "htmlLength": len(saved_html),
        })
    except Exception as e:
        return jsonify({
            "code": 500,
            "msg": f"处理失败: {e}",
            "requestid": req_id,
        }), 500


if __name__ == "__main__":
    print("OUTPUT_DIR =", format_display_path(OUTPUT_DIR))
    app.run(host="0.0.0.0", port=5000)