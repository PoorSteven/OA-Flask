import os
from datetime import datetime

from config import BASE_DIR
import console_config
from db import (
    get_db_connection,
    resolve_user_name,
    resolve_org_name,
    query_flow_logs,
    query_flow_status,
    fetch_all,
    fetch_one,
)
from services.common import text, make_h5_builder

# 724 版式：HTML 全在模板里，这里只负责查库组装数据
TEMPLATE_FILE = os.path.join(BASE_DIR, "templates", "internal_exit.html")
build_h5_html_724 = make_h5_builder(TEMPLATE_FILE)


def query_doc_bundle_724(requestid) -> dict:
    """查库组装内部物资出门证的渲染数据。

    参数 requestid 必须是 int（requestId 为 int 列，走索引）。
    单据不存在抛 LookupError；数据库异常抛 DbError（带阶段名）。
    """
    req_id = int(requestid)
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor(as_dict=True)

        main_row = fetch_one(
            cursor, "724.main",
            "SELECT TOP 1 * FROM formtable_main_724 WHERE requestId = %s",
            (req_id,),
        )
        if not main_row:
            raise LookupError(f"单据不存在: {req_id}")

        main_id = main_row.get("id")

        detail_list = fetch_all(
            cursor, "724.detail",
            "SELECT * FROM formtable_main_724_dt1 WHERE mainid = %s ORDER BY id ASC",
            (main_id,),
        )
        detail_rows = [
            {
                "no": idx,
                "name": text(r.get("wzmcjgg")),
                "qty": text(r.get("sl")),
                "note": text(r.get("bz")),
            }
            for idx, r in enumerate(detail_list, start=1)
        ]

        flow_logs = query_flow_logs(cursor, req_id)
        status_text, status_level = query_flow_status(
            cursor, req_id, complete_node=console_config.get_service_complete_node("724"),
        )

        return {
            "requestid": str(req_id),
            "type": "INT",
            "typeName": "内部物资出门证",
            "no": text(main_row.get("lcbh")),
            "status": status_text,
            "statusLevel": status_level,
            "sqdw": resolve_org_name(cursor, main_row.get("sqdw"), "company"),
            "sqbm": resolve_org_name(cursor, main_row.get("sqbm"), "dept"),
            "sqr": resolve_user_name(cursor, main_row.get("sqr")),
            "sqrq": text(main_row.get("sqrq")),
            "plate": text(main_row.get("cph")),
            # 接收方三字段。浏览按钮 type 各不相同，必须按控件类型查对应的表：
            #   jsdw type=194 单位 → hrmsubcompany
            #   jsbm type=57  部门 → hrmdepartment
            #   jsr  type=17  人员 → hrmresource
            # 同一 id 在不同表里可能是不同的对象，不能"两张表都试一遍"。
            # jsdw/jsbm/jsr 存字符串，sqdw/sqbm/sqr 存 int；
            # resolve_* 内部统一走 str(val).isdigit()，两种形态都能解析。
            "recvUnit": resolve_org_name(cursor, main_row.get("jsdw"), "company"),
            "recvDept": resolve_org_name(cursor, main_row.get("jsbm"), "dept"),
            "recvPerson": resolve_user_name(cursor, main_row.get("jsr")),
            "reason": text(main_row.get("ccly")),
            "bz": text(main_row.get("bz")),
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
