import logging
import re
from html import unescape
import pymssql
from config import SQLSERVER_CONFIG

logger = logging.getLogger(__name__)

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
    if raw_val is None:
        return "系统管理员"
    s = str(raw_val).strip()
    if not s:
        return "系统管理员"
    if not s.isdigit():
        return s

    uid = int(s)
    if uid < 3:
        return "系统管理员"

    try:
        cursor.execute("SELECT lastname FROM hrmresource WHERE id = %s", (uid,))
        row = cursor.fetchone()
        if row and row.get("lastname") and str(row["lastname"]).strip():
            return str(row["lastname"]).strip()
    except Exception:
        logger.exception("查询人员姓名失败，id=%s", uid)
    return f"未知人员({uid})"


def resolve_org_name(cursor, raw_val, kind: str) -> str:
    if raw_val is None:
        return ""
    s = str(raw_val).strip()
    if not s or not s.isdigit():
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
        logger.exception("查询组织名称失败，kind=%s, id=%s", kind, s)
    return s


def resolve_select_label(cursor, table_name: str, field_name: str, raw_val) -> str:
    if raw_val is None:
        return ""
    s = str(raw_val).strip()
    if not s or not s.isdigit():
        return s

    try:
        sql = """
        SELECT TOP 1 s.selectname
        FROM workflow_selectitem s
        INNER JOIN workflow_billfield f ON s.fieldid = f.id
        WHERE f.billid = (
            SELECT TOP 1 id FROM workflow_bill WHERE LOWER(tablename) = LOWER(%s)
        )
        AND LOWER(f.fieldname) = LOWER(%s)
        AND s.selectvalue = %s
        AND ISNULL(s.cancel, '0') <> '1'
        """
        cursor.execute(sql, (table_name, field_name, int(s)))
        row = cursor.fetchone()
        if row and row.get("selectname"):
            return str(row["selectname"]).strip()
    except Exception:
        logger.exception("查询下拉选项失败，table=%s, field=%s, val=%s", table_name, field_name, s)
    return s


def query_flow_logs(cursor, req_str: str) -> list:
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

        if op_id_raw.isdigit():
            uid = int(op_id_raw)
            if uid < 3:
                actor_str = "系统管理员"
            elif op_name_raw:
                actor_str = op_name_raw
            else:
                actor_str = f"未知人员({uid})"
        else:
            actor_str = op_name_raw or "系统管理员"

        flow_logs.append({
            "node": str(r.get("nodename") or "审批节点").strip(),
            "actor": actor_str,
            "action": action,
            "time": f"{op_date} {op_time}".strip(),
            "remark": format_remark(r.get("remark")),
            "state": "done",
        })
    return flow_logs