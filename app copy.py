import os
from datetime import datetime
from html import escape
from flask import Flask, request, jsonify

app = Flask(__name__)

# 静态 H5 文件输出目录（需与 Web / Nginx 映射的 /spa/H5/exit/ 一致）
OUTPUT_DIR = "C:/Users/Administrator/Desktop/Flask/data/www/spa/H5/exit"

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

DETAIL_FIELD_ORDER = [
    "序号",
    "物资名称",
    "规格型号",
    "单位",
    "数量",
    "单价（元）",
    "金额（元）",
    "备注",
]


@app.after_request
def add_cors_headers(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return resp


def render_exit_permit_html(requestid: str, main_fields: dict, detail_rows: list) -> str:
    gen_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    bill_no = str(main_fields.get("流程编号") or requestid)

    kv_items = []
    for label in MAIN_FIELD_ORDER:
        val = main_fields.get(label, "")
        kv_items.append(
            f'<div class="kv"><span class="label">{escape(label)}</span>'
            f'<span class="val">{escape(str(val if val is not None else ""))}</span></div>'
        )
    # 若有额外传入的字段也一并附在后面，避免遗漏
    for k, v in main_fields.items():
        if k not in MAIN_FIELD_ORDER:
            kv_items.append(
                f'<div class="kv"><span class="label">{escape(str(k))}</span>'
                f'<span class="val">{escape(str(v if v is not None else ""))}</span></div>'
            )

    th_html = "".join(f"<th>{escape(col)}</th>" for col in DETAIL_FIELD_ORDER)

    if detail_rows:
        tr_list = []
        for idx, row in enumerate(detail_rows, start=1):
            tds = []
            for col in DETAIL_FIELD_ORDER:
                if col == "序号":
                    cell_val = row.get("序号") if row.get("序号") not in (None, "") else idx
                else:
                    cell_val = row.get(col, "")
                tds.append(f"<td>{escape(str(cell_val if cell_val is not None else ''))}</td>")
            tr_list.append("<tr>" + "".join(tds) + "</tr>")
        tr_html = "".join(tr_list)
    else:
        tr_html = f'<tr><td colspan="{len(DETAIL_FIELD_ORDER)}" style="text-align:center;color:#888;">无明细数据</td></tr>'

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>出门证核验 - {escape(bill_no)}</title>
  <style>
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif;
      margin: 14px;
      background: #f5f7fa;
      color: #1f2329;
    }}
    .banner {{
      background: #ecfdf5;
      border: 1px solid #10b981;
      color: #065f46;
      padding: 10px 12px;
      border-radius: 8px;
      font-weight: 600;
      margin-bottom: 12px;
      font-size: 13px;
    }}
    .card {{
      background: #ffffff;
      border-radius: 8px;
      padding: 12px;
      margin-bottom: 12px;
      box-shadow: 0 1px 3px rgba(0, 0, 0, 0.06);
    }}
    .card-title {{
      font-weight: 600;
      font-size: 15px;
      margin-bottom: 8px;
      padding-bottom: 6px;
      border-bottom: 1px solid #eef0f3;
    }}
    .kv {{
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      padding: 7px 0;
      border-bottom: 1px dashed #f0f2f5;
      font-size: 13px;
    }}
    .kv:last-child {{
      border-bottom: none;
    }}
    .label {{
      color: #646a73;
      flex-shrink: 0;
      margin-right: 12px;
    }}
    .val {{
      font-weight: 500;
      text-align: right;
      word-break: break-all;
    }}
    .table-wrap {{
      overflow-x: auto;
      -webkit-overflow-scrolling: touch;
    }}
    table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 12px;
    }}
    th, td {{
      border: 1px solid #e5e6eb;
      padding: 7px 8px;
      text-align: left;
      white-space: nowrap;
    }}
    th {{
      background: #f2f3f5;
      font-weight: 600;
    }}
  </style>
</head>
<body>
  <div class="banner">出厂单据核验信息（生成时间：{escape(gen_time)}）</div>

  <div class="card">
    <div class="card-title">单据基本信息</div>
    {"".join(kv_items)}
  </div>

  <div class="card">
    <div class="card-title">物资明细清单（共 {len(detail_rows)} 条）</div>
    <div class="table-wrap">
      <table>
        <thead><tr>{th_html}</tr></thead>
        <tbody>{tr_html}</tbody>
      </table>
    </div>
  </div>
</body>
</html>"""


@app.route("/api/exit-permit/push-build", methods=["POST", "OPTIONS"])
def push_build():
    if request.method == "OPTIONS":
        return "", 204

    data = request.get_json(silent=True) or {}
    requestid = str(data.get("requestid") or "").strip()
    if not requestid:
        return jsonify({"code": 400, "msg": "缺少 requestid"}), 400

    main_fields = data.get("mainFields") or {}
    detail_rows = data.get("detailRows") or []

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    html_str = render_exit_permit_html(requestid, main_fields, detail_rows)

    file_path = os.path.join(OUTPUT_DIR, f"{requestid}.html")
    with open(file_path, "w", encoding="utf-8") as f:
        f.write(html_str)

    return jsonify({
        "code": 200,
        "msg": "生成成功",
        "requestid": requestid,
        "url": f"C:/Users/Administrator/Desktop/Flask/spa/H5/exit/{requestid}.html"
    })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)