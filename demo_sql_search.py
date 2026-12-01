import os
import re
from html import unescape
from flask import Flask, request, jsonify
import pymssql

app = Flask(__name__)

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
}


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


def resolve_org_or_user_name(cursor, raw_val, kind: str) -> str:
    """
    若字段存的是数字 ID（如分部/部门/人员ID），尝试查名称；
    若本身已是文本或查不到，则返回原值。
    """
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
        elif kind == "user":
            cursor.execute("SELECT lastname FROM hrmresource WHERE id = %s", (int(s),))
            row = cursor.fetchone()
            if row and row.get("lastname"):
                return str(row["lastname"]).strip()
    except Exception:
        pass
    return s


def query_all_by_requestid(requestid: str) -> dict:
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor(as_dict=True)

        # 1. 查询主表 formtable_main_719
        main_sql = """
        SELECT TOP 1 *
        FROM formtable_main_719
        WHERE CAST(requestid AS NVARCHAR(64)) = %s
        """
        cursor.execute(main_sql, (str(requestid).strip(),))
        main_row = cursor.fetchone()

        main_info = None
        detail_rows = []

        if main_row:
            main_id = main_row.get("id")
            main_info = {
                "id": main_id,
                "requestid": str(main_row.get("requestid") or ""),
                "流程编号": str(main_row.get("lcbh") or "").strip(),
                "申请单位": resolve_org_or_user_name(cursor, main_row.get("sqdw"), "company"),
                "申请部门": resolve_org_or_user_name(cursor, main_row.get("sqbm"), "dept"),
                "申请人": resolve_org_or_user_name(cursor, main_row.get("sqr"), "user"),
                "申请日期": str(main_row.get("sqrq") or "").strip(),
                "相关附件": str(main_row.get("xgfj") or "").strip(),
                "备注": str(main_row.get("bz") or "").strip(),
                "客户名称": str(main_row.get("khmc") or "").strip(),
                "物资出厂理由": str(main_row.get("wzccly") or "").strip(),
                "销售合同号": str(main_row.get("xshth") or "").strip(),
                "车牌号码": str(main_row.get("cphm") or "").strip(),
                "raw_main": main_row,
            }

            # 2. 查询明细表 formtable_main_719_dt1
            dt_sql = """
            SELECT *
            FROM formtable_main_719_dt1
            WHERE mainid = %s
            ORDER BY id ASC
            """
            cursor.execute(dt_sql, (main_id,))
            dt_list = cursor.fetchall()
            for idx, r in enumerate(dt_list, start=1):
                detail_rows.append({
                    "序号": idx,
                    "id": r.get("id"),
                    "物资名称": str(r.get("wzmc") or "").strip(),
                    "规格型号": str(r.get("ggxh") or "").strip(),
                    "单位": str(r.get("dw") or "").strip(),
                    "数量": str(r.get("sl") or "").strip(),
                    "单价（元）": str(r.get("djy") or "").strip(),
                    "金额（元）": str(r.get("jey") or "").strip(),
                    "备注": str(r.get("bz") or "").strip(),
                })

        # 3. 查询流转记录 workflow_requestlog
        log_sql = """
        SELECT
            l.LOGID,
            l.requestid,
            l.nodeid,
            ISNULL(n.nodename, N'节点 ' + CAST(l.nodeid AS NVARCHAR(32))) AS nodename,
            l.operator,
            ISNULL(h.lastname, N'用户ID:' + CAST(l.operator AS NVARCHAR(32))) AS operator_name,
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
        cursor.execute(log_sql, (str(requestid).strip(),))
        log_list = cursor.fetchall()

        flow_logs = []
        for r in log_list:
            code = str(r.get("logtype") or "").strip().lower()
            action = LOGTYPE_TEXT.get(code, code or "流转")
            op_date = str(r.get("operatedate") or "").strip()
            op_time = str(r.get("operatetime") or "").strip()
            flow_logs.append({
                "logid": r.get("LOGID"),
                "nodeid": r.get("nodeid"),
                "node": str(r.get("nodename") or "审批节点").strip(),
                "actor": str(r.get("operator_name") or "—").strip(),
                "action": action,
                "time": f"{op_date} {op_time}".strip(),
                "remark": format_remark(r.get("remark")),
                "raw_remark": r.get("remark") or "",
            })

        return {
            "requestid": str(requestid).strip(),
            "main": main_info,
            "details": detail_rows,
            "flowLogs": flow_logs,
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


# 默认以 requestid=353193 作为测试案例接口
@app.route("/api/test/query-353228", methods=["GET"])
@app.route("/api/test/query", methods=["GET"])
def api_test_query():
    req_id = (request.args.get("requestid") or "353193").strip()
    try:
        data = query_all_by_requestid(req_id)
        print('data=>',data)
        return jsonify({
            "code": 200,
            "msg": "查询成功",
            "data": data,
        })
    except Exception as e:
        return jsonify({
            "code": 500,
            "msg": f"查询异常: {e}",
        }), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5001)