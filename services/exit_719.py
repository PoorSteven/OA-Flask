import os
from datetime import datetime

from config import BASE_DIR
import console_config
from db import (
    get_db_connection,
    resolve_user_name,
    resolve_user_names,
    resolve_org_name,
    query_flow_logs,
    query_flow_status,
    fetch_all,
    fetch_one,
)
from services.common import text, make_h5_builder

# 719 版式：HTML 全在模板里，这里只负责查库组装数据
TEMPLATE_FILE = os.path.join(BASE_DIR, "templates", "exit_719.html")
build_h5_html_719 = make_h5_builder(TEMPLATE_FILE)

# 主表字段的展示顺序。与 formtable_main_719 的列名一一对应，
# 改顺序只影响页面上的排版，不影响取数。
MAIN_FIELD_ORDER_719 = [
    "流程编号",
    "申请单位",
    "申请部门",
    "申请人",
    "申请日期",
    "客户名称",
    "物资出厂理由",
    "销售合同号",
    "车牌号码",
    "指定财务审核",
    "备注",
]


def query_doc_bundle_719(requestid) -> dict:
    """查库组装出门证的渲染数据。

    参数 requestid 必须是 int：requestId 列是 int 型，
    传字符串会逼 SQL Server 放弃索引做全表扫描（几千条单子就是几百毫秒）。

    单据不存在抛 LookupError（路由层转 404，不生成空白页）；
    数据库异常抛 DbError（带出错阶段，日志里可直接定位到哪一步）。
    """
    req_id = int(requestid)
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor(as_dict=True)

        main_row = fetch_one(
            cursor, "719.main",
            "SELECT TOP 1 * FROM formtable_main_719 WHERE requestId = %s",
            (req_id,),
        )
        if not main_row:
            raise LookupError(f"单据不存在: {req_id}")

        main_id = main_row.get("id")
        bill_no = text(main_row.get("lcbh"))
        plate_no = text(main_row.get("cphm"))
        apply_date = text(main_row.get("sqrq"))

        # 表单原始值是 id / 编码，这里逐个翻译成中文名（查不到则原样返回）
        main_dict = {
            "流程编号": bill_no,
            "申请单位": resolve_org_name(cursor, main_row.get("sqdw"), "company"),
            "申请部门": resolve_org_name(cursor, main_row.get("sqbm"), "dept"),
            "申请人": resolve_user_name(cursor, main_row.get("sqr")),
            "申请日期": apply_date,
            "客户名称": text(main_row.get("khmc")),
            "物资出厂理由": text(main_row.get("wzccly")),
            "销售合同号": text(main_row.get("xshth")),
            "车牌号码": plate_no,
            "指定财务审核": resolve_user_names(cursor, main_row.get("zdcwsh")),
            "备注": text(main_row.get("bz")),
        }

        # 明细行。text() 不能用 `x or ""`：数量 0 会被吞成空串
        detail_list = fetch_all(
            cursor, "719.detail",
            "SELECT * FROM formtable_main_719_dt1 WHERE mainid = %s ORDER BY id ASC",
            (main_id,),
        )
        detail_rows = [
            {
                "no": idx,
                "name": text(r.get("wzmc")),
                "spec": text(r.get("ggxh")),
                "unit": text(r.get("dw")),
                "qty": text(r.get("sl")),
                "price": text(r.get("djy")),
                "amount": text(r.get("jey")),
                "remark": text(r.get("bz")),
            }
            for idx, r in enumerate(detail_list, start=1)
        ]

        flow_logs = query_flow_logs(cursor, req_id)
        status_text, status_level = query_flow_status(
            cursor, req_id, complete_node=console_config.get_service_complete_node("719"),
        )

        # fields 只输出白名单里的键，避免把临时计算出的列也塞进页面
        fields = [{"k": k, "v": main_dict.get(k, "")} for k in MAIN_FIELD_ORDER_719 if k in main_dict]

        return {
            "requestid": str(req_id),
            "type": "OUT",
            "typeName": "出门证",
            "no": bill_no,
            "plateNo": plate_no,
            "applyDate": apply_date,
            "status": status_text,
            "statusLevel": status_level,
            "fields": fields,
            "items": detail_rows,
            "flowLogs": flow_logs,
            "snapshotAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
