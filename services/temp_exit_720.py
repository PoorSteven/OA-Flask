import os
from datetime import datetime

from config import BASE_DIR
import console_config
from db import (
    get_db_connection,
    resolve_user_name,
    resolve_org_name,
    resolve_select_label,
    query_flow_logs,
    query_flow_status,
    fetch_all,
    fetch_one,
)
from services.common import text, make_h5_builder

# 720 版式：HTML 全在模板里，这里只负责查库组装数据
TEMPLATE_FILE = os.path.join(BASE_DIR, "templates", "temp_exit_720.html")
build_h5_html_720 = make_h5_builder(TEMPLATE_FILE)


def query_doc_bundle_720(requestid) -> dict:
    """查库组装物资临时出厂凭单的渲染数据。

    参数 requestid 必须是 int（同 719，requestId 为 int 列，走索引）。
    单据不存在抛 LookupError；数据库异常抛 DbError（带阶段名）。
    """
    req_id = int(requestid)
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor(as_dict=True)

        main_row = fetch_one(
            cursor, "720.main",
            "SELECT TOP 1 * FROM formtable_main_720 WHERE requestId = %s",
            (req_id,),
        )
        if not main_row:
            raise LookupError(f"单据不存在: {req_id}")

        main_id = main_row.get("id")
        bill_no = text(main_row.get("lcbh"))
        plate_no = text(main_row.get("cphm"))

        detail_list = fetch_all(
            cursor, "720.detail",
            "SELECT * FROM formtable_main_720_dt1 WHERE mainid = %s ORDER BY id ASC",
            (main_id,),
        )
        detail_rows = [
            {
                "no": idx,
                "name": text(r.get("wzmcjgg")),
                "unit": text(r.get("dw")),
                "qty": text(r.get("sl")),
                "note": text(r.get("bz")),
            }
            for idx, r in enumerate(detail_list, start=1)
        ]

        flow_logs = query_flow_logs(cursor, req_id)
        status_text, status_level = query_flow_status(
            cursor, req_id, complete_node=console_config.get_service_complete_node("720"),
        )

        # sffhcq 单选（0=是 / 1=否）。选"否"时 OA 侧不再要求填返厂时间，
        # 但历史值可能残留在库里，这里统一抹掉，避免门卫看到作废的时间。
        back_campus = resolve_select_label(
            cursor, "formtable_main_720", "sffhcq", main_row.get("sffhcq")
        )
        expect_back = text(main_row.get("yjfcsj")) if back_campus != "否" else ""

        return {
            "requestid": str(req_id),
            "type": "LSCC",
            "typeName": "物资临时出厂凭单",
            "no": bill_no,
            "status": status_text,
            "statusLevel": status_level,
            # cclx 是下拉框，存的是 selectvalue，要翻成中文选项名
            "cclx": resolve_select_label(cursor, "formtable_main_720", "cclx", main_row.get("cclx")),
            "sqdw": resolve_org_name(cursor, main_row.get("sqdw"), "company"),
            "sqbm": resolve_org_name(cursor, main_row.get("sqbm"), "dept"),
            "sqr": resolve_user_name(cursor, main_row.get("sqr")),
            "sjzg": resolve_user_name(cursor, main_row.get("sjzg")),
            "sqrq": text(main_row.get("sqrq")),
            "backCampus": back_campus,
            "yjfcsj": expect_back,
            "plate": plate_no,
            "bz": text(main_row.get("bz")),
            "reason": text(main_row.get("wzccly")),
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
