import json
from datetime import datetime
from db import (
    get_db_connection,
    resolve_user_name,
    resolve_org_name,
    resolve_select_label,
    query_flow_logs,
)


def query_doc_bundle_720(requestid: str) -> dict:
    req_str = str(requestid).strip()
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor(as_dict=True)

        cursor.execute(
            "SELECT TOP 1 * FROM formtable_main_720 WHERE CAST(requestId AS NVARCHAR(64)) = %s",
            (req_str,),
        )
        main_row = cursor.fetchone()

        bill_no = ""
        sqdw = ""
        sqbm = ""
        sqr = ""
        sqrq = ""
        cclx = ""
        wzccly = ""
        yjfcsj = ""
        plate_no = ""
        bz = ""
        detail_rows = []

        if main_row:
            main_id = main_row.get("id")
            bill_no = str(main_row.get("lcbh") or "").strip()
            sqdw = resolve_org_name(cursor, main_row.get("sqdw"), "company")
            sqbm = resolve_org_name(cursor, main_row.get("sqbm"), "dept")
            sqr = resolve_user_name(cursor, main_row.get("sqr"))
            sqrq = str(main_row.get("sqrq") or "").strip()
            cclx = resolve_select_label(cursor, "formtable_main_720", "cclx", main_row.get("cclx"))
            wzccly = str(main_row.get("wzccly") or "").strip()
            yjfcsj = str(main_row.get("yjfcsj") or "").strip()
            plate_no = str(main_row.get("cphm") or "").strip()
            bz = str(main_row.get("bz") or "").strip()

            cursor.execute(
                "SELECT * FROM formtable_main_720_dt1 WHERE mainid = %s ORDER BY id ASC",
                (main_id,),
            )
            dt_list = cursor.fetchall()
            for idx, r in enumerate(dt_list, start=1):
                raw_sl = r.get("sl")
                sl_str = "" if raw_sl is None else str(raw_sl).strip()
                detail_rows.append({
                    "no": idx,
                    "name": str(r.get("wzmcjgg") or "").strip(),
                    "unit": str(r.get("dw") or "").strip(),
                    "qty": sl_str,
                    "note": str(r.get("bz") or "").strip(),
                })
        else:
            raise LookupError(f"单据不存在或未归档: {req_str}")

        flow_logs = query_flow_logs(cursor, req_str)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        return {
            "requestid": req_str,
            "type": "LSCC",
            "typeName": "物资临时出厂凭单",
            "no": bill_no,
            "status": "已审批",
            "cclx": cclx,
            "sqdw": sqdw,
            "sqbm": sqbm,
            "sqr": sqr,
            "sqrq": sqrq,
            "yjfcsj": yjfcsj,
            "plate": plate_no,
            "bz": bz,
            "reason": wzccly,
            "items": detail_rows,
            "flowLogs": flow_logs,
            "snapshotAt": now_str,
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def build_h5_html_720(doc_data: dict, data_hash: str = "") -> str:
    data_json = json.dumps(doc_data, ensure_ascii=False).replace("</", "<\\/")
    hash_comment = f"<!-- DATA_HASH: {data_hash} -->\n" if data_hash else ""

    return f"""{hash_comment}<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
<meta name="robots" content="noindex,nofollow" />
<meta name="theme-color" content="#0b4f42" />
<title>物资临时出厂凭单 · 扫码核验</title>
<style>
  :root{{
    --ink:#10201b; --ink2:#33463f; --mut:#6c7c75; --line:#e4ebe7; --bg:#f3f6f4;
    --brand:#0e6f57; --brand-d:#0b4f42; --brand-l:#e8f4ef;
    --ok:#17694a; --ok-bg:#e9f5ee;
    --warn:#8a5300; --warn-bg:#fdf2dd; --warn-line:#ecd6a8;
    --bad:#98241c; --bad-bg:#fbecea; --bad-line:#efc9c4;
    --r:14px;
  }}
  *{{box-sizing:border-box;-webkit-tap-highlight-color:transparent}}
  html,body{{margin:0;padding:0;background:var(--bg);color:var(--ink);font-size:15px;line-height:1.62;
    font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
    -webkit-font-smoothing:antialiased}}
  .mono{{font-family:ui-monospace,"SF Mono","Cascadia Mono",Consolas,"Courier New",monospace;font-variant-numeric:tabular-nums}}
  .wrap{{max-width:720px;margin:0 auto;padding:14px 14px 34px}}
  .hero{{position:relative;overflow:hidden;border-radius:18px;padding:18px 18px 16px;color:#fff;
    background:linear-gradient(152deg,#0b5145 0%,#0e6f57 52%,#12876a 100%);
    box-shadow:0 10px 24px -14px rgba(11,79,66,.55)}}
  .hero::after{{content:"";position:absolute;right:-56px;top:-64px;width:190px;height:190px;border-radius:50%;
    background:radial-gradient(circle at 30% 30%,rgba(255,255,255,.20),rgba(255,255,255,0) 68%)}}
  .hero .kick{{font-size:12.5px;letter-spacing:.14em;opacity:.82;display:flex;align-items:center;gap:7px}}
  .hero .kick i{{width:6px;height:6px;border-radius:50%;background:#9fe3c8;display:inline-block}}
  .no-row{{display:flex;align-items:flex-end;justify-content:space-between;gap:12px;margin-top:8px;flex-wrap:wrap}}
  .no{{font-size:27px;font-weight:700;letter-spacing:.02em;line-height:1.1;text-shadow:0 1px 0 rgba(0,0,0,.12);cursor:pointer}}
  .badge{{flex:0 0 auto;font-size:12.5px;font-weight:600;padding:5px 11px;border-radius:999px;
    background:rgba(255,255,255,.16);border:1px solid rgba(255,255,255,.34);backdrop-filter:blur(2px)}}
  .badge.bad{{background:#ffd9d4;color:#8f2018;border-color:#ffd9d4}}
  .chips{{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}}
  .chip{{font-size:12.5px;padding:4px 10px;border-radius:8px;background:rgba(255,255,255,.14);
    border:1px solid rgba(255,255,255,.24);white-space:nowrap}}
  .chip b{{font-weight:600}}
  .state{{display:flex;gap:9px;align-items:flex-start;margin-top:12px;padding:11px 14px;border-radius:12px;
    font-size:14px;font-weight:600;border:1px solid transparent}}
  .state .ic{{flex:0 0 18px;height:18px;margin-top:2px;border-radius:50%;display:flex;align-items:center;
    justify-content:center;font-size:11px;color:#fff;font-weight:700}}
  .state.ok{{background:var(--ok-bg);color:var(--ok);border-color:#c8e5d4}}
  .state.ok .ic{{background:var(--ok)}}
  .state.warn{{background:var(--warn-bg);color:var(--warn);border-color:var(--warn-line)}}
  .state.warn .ic{{background:var(--warn)}}
  .state.bad{{background:var(--bad-bg);color:var(--bad);border-color:var(--bad-line)}}
  .state.bad .ic{{background:var(--bad)}}
  .card{{margin-top:12px;background:#fff;border:1px solid var(--line);border-radius:var(--r);overflow:hidden;
    box-shadow:0 3px 14px -10px rgba(16,32,27,.22)}}
  .hd{{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:12px 15px;
    border-bottom:1px solid var(--line);background:linear-gradient(180deg,#fbfdfc,#fff)}}
  .hd h3{{margin:0;font-size:14.5px;font-weight:600;letter-spacing:.01em;display:flex;align-items:center;gap:8px}}
  .hd h3::before{{content:"";width:3px;height:14px;border-radius:2px;background:var(--brand)}}
  .hd em{{font-style:normal;font-size:12.5px;color:var(--mut);font-weight:400}}
  .body{{padding:4px 15px 12px}}
  .grid2{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:0 16px}}
  .it{{padding:9px 0;border-bottom:1px dashed #eef2ef;min-width:0}}
  .it:last-child{{border-bottom:0}}
  .it .k{{font-size:12.5px;color:var(--mut)}}
  .it .v{{margin-top:2px;font-size:14.5px;font-weight:600;color:var(--ink);word-break:break-word}}
  .it.span2{{grid-column:1/-1}}
  .plate{{display:inline-flex;align-items:center;gap:0;border-radius:7px;overflow:hidden;
    border:1px solid #28433d;background:#20322d;color:#fff;padding:2px 0;box-shadow:0 2px 6px -3px rgba(0,0,0,.4)}}
  .plate .p1{{font-size:12px;padding:2px 6px 2px 8px;opacity:.9;border-right:1px solid rgba(255,255,255,.22)}}
  .plate .p2{{font-size:14.5px;font-weight:700;letter-spacing:.11em;padding:2px 10px 2px 8px}}
  .quote{{margin:8px 0 10px;padding:11px 13px;border-radius:10px;background:#f7faf8;border:1px solid #e8f0eb;
    font-size:14px;color:var(--ink2);line-height:1.72;position:relative}}
  .quote::before{{content:"";position:absolute;left:0;top:11px;bottom:11px;width:3px;border-radius:3px;background:#bcdccb}}
  .items{{padding:0}}
  .row{{display:flex;gap:10px;align-items:flex-start;padding:11px 15px;border-bottom:1px solid #f0f4f2}}
  .row:last-child{{border-bottom:0}}
  .idx{{flex:0 0 22px;height:22px;border-radius:7px;background:var(--brand-l);color:var(--brand-d);
    font-size:12px;font-weight:700;display:flex;align-items:center;justify-content:center;margin-top:1px}}
  .nm{{flex:1 1 auto;min-width:0}}
  .nm .n{{font-size:14.5px;font-weight:600;word-break:break-word}}
  .nm .s{{font-size:12.5px;color:var(--mut);margin-top:1px}}
  .qty{{flex:0 0 auto;text-align:right;white-space:nowrap}}
  .qty b{{font-size:16px;font-weight:700;letter-spacing:.01em}}
  .qty span{{font-size:12.5px;color:var(--mut);margin-left:3px}}
  .sum{{display:flex;justify-content:space-between;align-items:center;padding:11px 15px;background:#f8fbf9;
    border-top:1px solid var(--line);font-size:13.5px;color:var(--mut)}}
  .sum b{{font-size:15px;color:var(--ink)}}
  .flow-list{{padding:14px 15px}}
  .flow-item{{position:relative;padding-left:22px;padding-bottom:16px;border-left:2px solid #cfe3d8}}
  .flow-item:last-child{{padding-bottom:2px;border-left-color:transparent}}
  .flow-dot{{
    position:absolute;left:-6px;top:3px;width:10px;height:10px;border-radius:50%;
    background:var(--brand);border:2px solid #fff;box-shadow:0 0 0 1px var(--brand);
  }}
  .flow-item.done .flow-dot{{background:var(--ok);box-shadow:0 0 0 1px var(--ok)}}
  .flow-item.pending .flow-dot{{background:#d99b16;box-shadow:0 0 0 1px #d99b16}}
  .flow-head{{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}}
  .flow-node{{font-weight:600;font-size:14px;color:var(--ink)}}
  .flow-time{{font-size:12px;color:var(--mut)}}
  .flow-actor{{font-size:13px;color:var(--ink2);margin-top:3px}}
  .flow-remark{{
    margin-top:6px;padding:7px 10px;background:#f7faf8;border:1px solid #e8f0eb;border-radius:8px;
    font-size:12.5px;color:var(--ink2);word-break:break-word;
  }}
  .tips{{padding:12px 15px 14px;font-size:13.5px;color:var(--ink2);line-height:1.8}}
  .tips ol{{margin:0;padding-left:18px}}
  .tips li::marker{{color:var(--brand);font-weight:700}}
  .foot{{margin-top:16px;text-align:center;font-size:12.5px;color:var(--mut);line-height:1.8}}
  .foot .note{{color:#8a978f}}
  .toast{{position:fixed;left:50%;bottom:26px;transform:translate(-50%,14px);background:#12231e;color:#fff;
    font-size:13.5px;padding:9px 16px;border-radius:999px;opacity:0;pointer-events:none;
    transition:opacity .18s ease,transform .18s ease;z-index:99;box-shadow:0 8px 20px -8px rgba(0,0,0,.5)}}
  .toast.on{{opacity:1;transform:translate(-50%,0)}}
  @media (min-width:560px){{
    .no{{font-size:30px}}
    .wrap{{padding:18px 18px 40px}}
  }}
  @media print{{
    body{{background:#fff}}
    .hero{{background:#fff;color:#000;border:1px solid #999;box-shadow:none}}
    .hero::after{{display:none}}
    .badge,.chip{{background:#fff;color:#000;border-color:#999}}
    .card{{box-shadow:none;border-color:#bbb}}
    .toast{{display:none}}
  }}
</style>
</head>
<body>
<div class="wrap" id="app"></div>
<div class="toast" id="toast">已复制单据编号</div>
<script type="application/json" id="doc-data">{data_json}</script>
<script>
(function () {{
  'use strict';
  function readDoc() {{
    var el = document.getElementById('doc-data');
    var txt = el ? (el.textContent || '').trim() : '';
    if (txt && txt !== 'null') {{
      try {{
        var o = JSON.parse(txt);
        if (o && typeof o === 'object') return o;
      }} catch (e) {{}}
    }}
    return {{}};
  }}
  function esc(s) {{
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {{
      return {{ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }}[c];
    }});
  }}
  function judge(doc) {{
    if (doc.status === '已作废') {{
      return {{ c: 'bad', ic: '×', t: '已作废，禁止放行。如遇此单请留置并联系开具部门' }};
    }}
    return {{ c: 'ok', ic: '✓', t: '单据有效，请核对车牌号码、物资明细与审批流转记录后放行' }};
  }}
  function render(doc) {{
    var st = judge(doc);
    var h = [];
    var no = doc.no || ('LSCC-' + (doc.requestid || ''));
    h.push('<div class="hero">'
      + '<div class="kick"><i></i>' + esc(doc.typeName || '物资临时出厂凭单') + ' · 扫码核验</div>'
      + '<div class="no-row"><div class="no mono" id="noTap" title="点击复制编号">' + esc(no) + '</div>'
      + '<div class="badge' + (st.c === 'bad' ? ' bad' : '') + '">' + esc(doc.status || '已审批') + '</div></div>');
    var chips = [];
    if (doc.cclx) chips.push('出厂类型 <b>' + esc(doc.cclx) + '</b>');
    if (doc.sqrq) chips.push('开具 ' + esc(doc.sqrq));
    if (doc.items && doc.items.length) chips.push('物资 ' + doc.items.length + ' 项');
    if (chips.length) {{
      h.push('<div class="chips">');
      chips.forEach(function (c) {{ h.push('<div class="chip">' + c + '</div>'); }});
      h.push('</div>');
    }}
    h.push('</div>');
    h.push('<div class="state ' + st.c + '"><div class="ic">' + esc(st.ic) + '</div><div>' + esc(st.t) + '</div></div>');
    var kv = [];
    function it(k, v, span2) {{
      kv.push('<div class="it' + (span2 ? ' span2' : '') + '"><div class="k">' + esc(k) + '</div>'
        + '<div class="v">' + v + '</div></div>');
    }}
    if (doc.sqdw) it('申请单位', esc(doc.sqdw), true);
    if (doc.sqbm) it('开具部门', esc(doc.sqbm));
    if (doc.sqr) it('经办人', esc(doc.sqr));
    if (doc.cclx) it('出厂类型', esc(doc.cclx));
    if (doc.sqrq) it('开具日期', '<span class="mono">' + esc(doc.sqrq) + '</span>');
    if (doc.yjfcsj) it('预计返厂时间', '<span class="mono">' + esc(doc.yjfcsj) + '</span>');
    if (doc.plate) {{
      var p = String(doc.plate), first = /^[京津沪渝冀豫云辽黑湘皖鲁新苏浙赣鄂桂甘晋蒙陕吉闽贵粤青藏川宁琼使领]/.test(p[0]) ? p[0] : '';
      it('车牌号码', '<span class="plate"><span class="p1">' + esc(first || '车牌') + '</span>'
        + '<span class="p2 mono">' + esc(first ? p.slice(1) : p) + '</span></span>');
    }}
    if (doc.bz) it('备注', esc(doc.bz), true);
    if (kv.length) {{
      h.push('<div class="card"><div class="hd"><h3>单据信息</h3><em>数据库同步</em></div>'
        + '<div class="body"><div class="grid2">' + kv.join('') + '</div></div></div>');
    }}
    if (doc.reason) {{
      h.push('<div class="card"><div class="hd"><h3>物资出厂理由</h3></div>'
        + '<div class="body"><div class="quote">' + esc(doc.reason) + '</div></div></div>');
    }}
    if (doc.items && doc.items.length) {{
      h.push('<div class="card"><div class="hd"><h3>物资明细</h3><em>' + doc.items.length + ' 项</em></div>'
        + '<div class="items">');
      doc.items.forEach(function (x, i) {{
        var nm = esc(x.name || '');
        var note = x.note ? esc(x.note) : '';
        h.push('<div class="row"><div class="idx">' + (x.no || i + 1) + '</div>'
          + '<div class="nm"><div class="n">' + nm + '</div>'
          + (note ? '<div class="s">备注：' + note + '</div>' : '') + '</div>'
          + '<div class="qty"><b class="mono">' + esc(x.qty == null || x.qty === '' ? '—' : x.qty) + '</b>'
          + '<span>' + esc(x.unit || '') + '</span></div></div>');
      }});
      h.push('</div><div class="sum"><span>合计品类</span><b>' + doc.items.length + ' 项 / 随车出厂</b></div></div>');
    }}
    var flows = doc.flowLogs || [];
    h.push('<div class="card"><div class="hd"><h3>审批与流转</h3><em>'
      + (flows.length ? (flows.length + ' 个节点') : '暂无记录') + '</em></div><div class="flow-list">');
    if (flows.length) {{
      flows.forEach(function (fl) {{
        var stClass = fl.state === 'pending' ? 'pending' : 'done';
        var badge = fl.action ? ' · ' + esc(fl.action) : '';
        var remarkHtml = fl.remark ? '<div class="flow-remark">意见/说明：' + esc(fl.remark) + '</div>' : '';
        h.push('<div class="flow-item ' + stClass + '">'
          + '<div class="flow-dot"></div>'
          + '<div class="flow-head">'
          + '<span class="flow-node">' + esc(fl.node || '审批节点') + badge + '</span>'
          + '<span class="flow-time mono">' + esc(fl.time || '') + '</span>'
          + '</div>'
          + '<div class="flow-actor">' + esc(fl.actor || '—') + '</div>'
          + remarkHtml
          + '</div>');
      }});
    }} else {{
      h.push('<div style="color:var(--mut);font-size:13px;">未获取到流转明细，请以纸质单据签批为准。</div>');
    }}
    h.push('</div></div>');
    h.push('<div class="card"><div class="hd"><h3>门卫核验要点</h3></div><div class="tips"><ol>'
      + '<li>核对<b>车牌号码</b>与本页一致，车辆装载与明细相符。</li>'
      + '<li>逐项清点<b>物资名称及规格</b>与数量，与明细逐条对上。</li>'
      + '<li>确认<b>审批与流转记录</b>齐全，纸质单编号与本页一致后放行。</li>'
      + '</ol></div></div>');
    h.push('<div class="foot">单据标识：<span class="mono">' + esc(doc.requestid || '—')
      + '</span> · 生成时间：<span class="mono">' + esc(doc.snapshotAt || '—') + '</span><br>'
      + '<span class="note">本页仅为辅助核验，签字与印章仍以纸质单据为准</span></div>');
    document.getElementById('app').innerHTML = h.join('');
    document.title = '物资临时出厂凭单 ' + no + ' · 扫码核验';
    bind();
  }}
  function bind() {{
    var tap = document.getElementById('noTap');
    if (!tap) return;
    tap.addEventListener('click', function () {{
      var txt = (tap.textContent || '').replace(/[^A-Za-z0-9-]/g, '');
      var done = function () {{
        var t = document.getElementById('toast');
        if (!t) return;
        t.textContent = '已复制 ' + txt;
        t.classList.add('on');
        clearTimeout(t._tm);
        t._tm = setTimeout(function () {{ t.classList.remove('on'); }}, 1600);
      }};
      try {{
        if (navigator.clipboard && navigator.clipboard.writeText) {{
          navigator.clipboard.writeText(txt).then(done, done);
        }} else {{
          var ta = document.createElement('textarea');
          ta.value = txt; ta.style.position = 'fixed'; ta.style.opacity = '0';
          document.body.appendChild(ta); ta.select();
          document.execCommand('copy'); document.body.removeChild(ta); done();
        }}
      }} catch (e) {{ done(); }}
    }});
  }}
  render(readDoc());
}})();
</script>
</body>
</html>"""