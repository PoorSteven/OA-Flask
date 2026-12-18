import os
from datetime import datetime

from config import BASE_DIR
from db import (
    DbError,
    get_db_connection,
    resolve_user_name,
    resolve_org_name,
    query_flow_logs,
    query_flow_status,
    run_query,
    fetch_all,
    fetch_one,
)
from services.common import text, make_h5_builder

# 726 测试流程：字段与 719 一致，但使用独立的测试版模板（带「测试版」徽章与演示参数）
TEMPLATE_FILE = os.path.join(BASE_DIR, "templates", "test_exit_726.html")
build_h5_html_726 = make_h5_builder(TEMPLATE_FILE)

MAIN_FIELD_ORDER_726 = [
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


def query_doc_bundle_726(requestid) -> dict:
    """查库组装测试流程（formtable_main_726）的渲染数据。

    参数 requestid 必须是 int（requestId 为 int 列，走索引）。
    单据不存在抛 LookupError；数据库异常抛 DbError（带阶段名）。
    """
    req_id = int(requestid)
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor(as_dict=True)

        main_row = fetch_one(
            cursor, "726.main",
            "SELECT TOP 1 * FROM formtable_main_726 WHERE requestId = %s",
            (req_id,),
        )
        if not main_row:
            raise LookupError(f"单据不存在: {req_id}")

        main_id = main_row.get("id")
        bill_no = text(main_row.get("lcbh"))
        plate_no = text(main_row.get("cphm"))
        apply_date = text(main_row.get("sqrq"))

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
            "备注": text(main_row.get("bz")),
        }

        detail_list = fetch_all(
            cursor, "726.detail",
            "SELECT * FROM formtable_main_726_dt1 WHERE mainid = %s ORDER BY id ASC",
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
        status_text, status_level = query_flow_status(cursor, req_id)

        fields = [{"k": k, "v": main_dict.get(k, "")} for k in MAIN_FIELD_ORDER_726 if k in main_dict]

        return {
            "requestid": str(req_id),
            "type": "OUT",
            "typeName": "物资出门线上审批流程(测试)",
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
