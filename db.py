import logging
import re
from html import unescape
import pymssql
from config import SQLSERVER_CONFIG
from flows import get_flow
from services.common import text

logger = logging.getLogger(__name__)

# 错误码 -> 处置建议的统一来源。db_check 里那份给运维手工跑，这里给 503 响应用，
# 同一张表两处读，不会漂移。
from db_check import ERROR_HINTS, extract_error_code  # noqa: E402


def describe_db_error(cause: Exception) -> tuple:
    """返回 (错误码, 处置建议)。取不到码就 (None, "")，绝不编造。"""
    code = extract_error_code(cause)
    if code is None:
        return None, ""
    return code, ERROR_HINTS.get(code, "")


def describe_connect_error(cause: Exception) -> str:
    """连接失败时给运维一句话：错在哪 + 目标是谁。

    只写"数据库连接失败"等于没说——运维要的是"哪个库、哪个账号、该改什么"。
    """
    code, hint = describe_db_error(cause)
    cfg = SQLSERVER_CONFIG
    target = f"{cfg['server']}:{cfg['port']}/{cfg['database']}，账号 {cfg['user']}"
    return f"错误 {code}：{hint}；目标 {target}" if hint else f"目标 {target}"


class DbError(RuntimeError):
    """数据库访问失败，带上出错阶段。

    定位问题最费时间的往往不是报错本身，而是"这一步查的是哪张表"。
    把阶段名一起抛出来，日志里 `error_stage` 就能直接指向具体查询，
    不用再去翻代码里第几个 execute。
    """

    def __init__(self, stage: str, cause: Exception):
        """stage 形如 "724.detail"，直接指出是哪一步查询失败。"""
        self.stage = stage
        self.cause = cause
        super().__init__(f"[{stage}] {type(cause).__name__}: {cause}")


def run_query(cursor, stage: str, sql: str, params=None):
    """执行 SQL 并把失败包装成 DbError（带阶段名）。返回 cursor 便于链式 fetch。"""
    try:
        cursor.execute(sql, params)
    except Exception as e:
        logger.error("SQL 执行失败 stage=%s err=%s", stage, e)
        raise DbError(stage, e) from e
    return cursor


def fetch_one(cursor, stage: str, sql: str, params=None):
    """执行 + 取一行，两步都包进 DbError。

    为什么不能在外面单独 cursor.fetchone()：连上库、拿到结果集之后连接断了，
    异常是在 fetch 阶段抛的，run_query 已经返回，那个异常就成了"未包装的
    pymssql 错误" → 路由按未知异常返回 500「服务处理异常」，运维看不出是库的问题。
    """
    run_query(cursor, stage, sql, params)
    try:
        return cursor.fetchone()
    except Exception as e:
        logger.error("SQL 取数失败 stage=%s err=%s", stage, e)
        raise DbError(stage, e) from e


def fetch_all(cursor, stage: str, sql: str, params=None):
    """执行 + 取全部行，同 fetch_one。"""
    run_query(cursor, stage, sql, params)
    try:
        return cursor.fetchall()
    except Exception as e:
        logger.error("SQL 取数失败 stage=%s err=%s", stage, e)
        raise DbError(stage, e) from e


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
    """建连。连不上时抛 DbError，stage 固定为 connect，便于和"查表失败"区分开。

    ⚠ 中文不要走 SQL LIKE：charset=cp936 时 `WHERE name LIKE '%消息%'`（带不带 N 前缀、
    参数化与否）在 SQL Server 侧恒返回 0 行，字面量 `SELECT N'消息'` 却正常。
    中文检索一律 `SELECT <列> FROM <表>` 取回后在 Python 侧 `"消息" in v` 过滤。
    """
    try:
        return pymssql.connect(
            server=SQLSERVER_CONFIG["server"],
            port=SQLSERVER_CONFIG["port"],
            user=SQLSERVER_CONFIG["user"],
            password=SQLSERVER_CONFIG["password"],
            database=SQLSERVER_CONFIG["database"],
            charset=SQLSERVER_CONFIG["charset"],
            # 超时走 config 的 OA_DB_LOGIN_TIMEOUT / OA_DB_TIMEOUT（.get 兜底旧配置，保证兼容）
            login_timeout=int(SQLSERVER_CONFIG.get("login_timeout") or 5),
            timeout=int(SQLSERVER_CONFIG.get("timeout") or 10),
        )
    except Exception as e:
        logger.error(
            "数据库连接失败 server=%s:%s user=%s db=%s err=%s",
            SQLSERVER_CONFIG["server"], SQLSERVER_CONFIG["port"],
            SQLSERVER_CONFIG["user"], SQLSERVER_CONFIG["database"], e,
        )
        raise DbError("connect", e) from e


def format_remark(raw_remark) -> str:
    """签批意见转纯文本。

    处理顺序：`<br>` / `</p>` 先换成换行（保留分段），再去掉其余标签，
    最后 HTML 实体反转义。多段用「；」拼成一行（H5 上一行显示更紧凑）。
    """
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
    """人员 id 转姓名。id<3 视为系统管理员；查不到返回「未知人员(id)」而不是原样吐 id，
    这样页面上能一眼看出是"映射失败"而不是"字段本来就是数字"。"""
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


def resolve_user_names(cursor, raw_val) -> str:
    """多人字段（逗号/分号分隔的人员 id）转「张三、李四」。空值返回空串。

    泛微 type=17 浏览按钮在库里存 text，多人是 `id1,id2,id3`，单人就是 `id`。
    """
    if raw_val is None:
        return ""
    s = str(raw_val).strip()
    if not s:
        return ""
    parts = [p.strip() for p in re.split(r"[,，;；、\s]+", s) if p.strip()]
    return "、".join(resolve_user_name(cursor, p) for p in parts)


def resolve_org_name(cursor, raw_val, kind: str) -> str:
    """组织 id 转名称。kind="company" 查 hrmsubcompany，"dept" 查 hrmdepartment。

    必须按调用方声明的 kind 精确查一张表：泛微里部门 id 与单位 id 会发生重号
    （如 id=13 部门是「风控法务部」、单位是「精工复合材料有限公司」），
    "两张表都试一遍"必然出错。查不到时原样返回 id，便于发现字段配错。
    """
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
    """下拉框 selectvalue 转显示名（如 720 的 cclx）。

    通过 workflow_billfield 定位字段、workflow_selectitem 取选项名，
    所以只需传表名和字段名，不用在代码里写死 fieldid。
    查不到（字段没配选项 / 选项已删除）时原样返回 value。
    """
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


def parse_node_id_list(raw: str) -> list:
    """把「逗号分隔的节点 ID」字符串解析成去重后的 int 列表（保持出现顺序）。

    空串/全空白 → []。非数字 token 忽略；重复 ID 只留首个，避免 SQL IN 冗余。
    供后台「完成节点」输入框的解析与校验共用（console_config 只校验格式，
    实际命中判定在 query_flow_status 里走 nodeid IN(...)，与中文 LIKE 约束自洽）。
    """
    out = []
    seen = set()
    for tok in re.split(r"[,，;；\s]+", str(raw or "").strip()):
        tok = tok.strip()
        if not tok:
            continue
        if not tok.isdigit():
            continue
        nid = int(tok)
        if nid in seen:
            continue
        seen.add(nid)
        out.append(nid)
    return out


def query_flow_status(cursor, req_id: int, complete_node: str = "") -> tuple:
    """返回 (状态文案, 严重级别)，级别 ok/warn/bad 决定前端横幅颜色。

    currentnodetype 是 E9 的流程态：0 未提交、1 审批中、2 已退回、3 已归档。
    门卫扫的是纸面单，未归档的单子绝不能显示成"已审批"，否则等于放行未批物资。

    complete_node：可选「完成节点」的 ID 串（workflow_nodebase.id，逗号分隔，
    后台服务目录里只填 ID，节点名只在渲染时做展示，不做匹配依据）。
    给了则放宽口径 —— 只要流转日志里该节点（按 nodeid 精确 IN 匹配）已出现一条
    「批准(logtype=0)」记录，即使 currentnodetype 仍是 1(审批中)、流程尚未归档，
    也直接抬升为「已审批/ok」。后续增删中间节点、节点改名/重名都不影响，
    因为匹配的是稳定的 int 主键，不是会重名的节点名。
    留空 = 老行为，只有归档(3)才算完成。
    参数用 int 直接比 requestid：该列本身是 int，CAST 成 NVARCHAR 会让索引失效。
    """
    run_query(
        cursor, "flow.status",
        "SELECT TOP 1 currentnodetype, deleted FROM workflow_requestbase WHERE requestid = %s",
        (req_id,),
    )
    row = cursor.fetchone()
    if not row:
        return "流程不存在", "bad"
    if str(row.get("deleted") or "0").strip() == "1":
        return "已作废", "bad"
    ntype = str(row.get("currentnodetype") or "").strip()
    base = {
        "0": ("待提交", "warn"),
        "1": ("审批中", "warn"),
        "2": ("已退回", "bad"),
        "3": ("已审批", "ok"),
    }.get(ntype, ("状态未知", "bad"))
    # 归档(3)已是最完成态，或没配完成节点，直接返回老口径
    if ntype == "3" or not complete_node:
        return base
    # 已退回(2)是异常态，不因完成节点被抬升（退回的单子必须人工处理）
    if ntype == "2":
        return base
    hit = _has_node_approved(cursor, req_id, parse_node_id_list(complete_node))
    if hit:
        return ("已审批", "ok")
    return base


def query_flow_meta(tag: str, req_id: int) -> dict:
    """返回单据的 OA 流程元数据：{"workflowid": int|None, "bill_no": str|None}。

    只读，绝不向上抛 DbError：日志审计只做辅助展示，查 meta 失败不应让
    后台日志页 500。查不到记录（或单号根本不存在）两字段皆为 None——
    后台按此列即可快速把「有人扫不存在的单号」与正常订单区分开。
    """
    flow = get_flow(tag)
    if not flow or not (1 <= req_id <= 10 ** 18):
        return {"workflowid": None, "bill_no": None}
    out = {"workflowid": None, "bill_no": None}
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor(as_dict=True)
        run_query(cursor, "flow.meta.base",
                  "SELECT TOP 1 workflowid FROM workflow_requestbase WHERE requestid = %s",
                  (req_id,))
        row = cursor.fetchone()
        if row and row.get("workflowid") is not None:
            out["workflowid"] = int(row["workflowid"])
        run_query(cursor, f"flow.meta.{tag}",
                  f"SELECT TOP 1 lcbh FROM {flow.table} WHERE requestId = %s",
                  (req_id,))
        row = cursor.fetchone()
        if row:
            out["bill_no"] = text(row.get("lcbh")) or None
    except Exception:  # noqa: BLE001 - 审计展示兜底，绝不因查 meta 让后台 500
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return out


def _has_node_approved(cursor, req_id: int, node_ids: list) -> bool:
    """流程在给定节点 ID 集合上是否已有一条「批准」(logtype=0) 的流转日志。

    用 nodeid IN (...) 精确匹配（int 主键，不走 SQL LIKE，避免 cp936 下中文 LIKE
    恒 0 行的坑），命中任一目标节点且 logtype=0 即视为已完成审批。
    node_ids 为空时直接返回 False（调用方已过滤空串，这里是防御性兜底）。
    """
    ids = [i for i in node_ids if isinstance(i, int) and i > 0]
    if not ids:
        return False
    placeholders = ",".join(["%s"] * len(ids))
    run_query(
        cursor, "flow.complete_node",
        f"""
        SELECT l.logtype
        FROM workflow_requestlog l
        WHERE l.requestid = %s AND l.nodeid IN ({placeholders})
        """,
        (req_id,) + tuple(ids),
    )
    for r in cursor.fetchall():
        code = str(r.get("logtype") or "").strip().lower()
        if code == "0":
            return True
    return False


def query_flow_node_options(cursor, bill_table: str) -> list:
    """列出某流程（泛微主表名）在 OA 侧的全部可选审批节点，返回 [(id, nodename)]。

    链路（全部走 int 主键 JOIN，无中文 LIKE，与 cp936 约束自洽；关联列名均与
    query_flow_logs / resolve_select_label 里已在线上验证过的用法一致）：
    workflow_bill(tablename) → billid → workflow_base(id, formid=billid) →
    workflowid → workflow_flownode(workflowid, nodeid) → workflow_nodebase(id, nodename)。
    用于后台服务目录把「该流程能选哪些完成节点」渲染成 ID→名称对照，
    操作员只填 ID、不用记节点名。查不到（表名写错/无权限）返回空列表，
    调用方自行决定降级展示，不抛异常。
    """
    try:
        run_query(
            cursor, "flow.node_options",
            """
            SELECT DISTINCT n.id, ISNULL(n.nodename, CAST(n.id AS NVARCHAR(32))) AS nodename
            FROM workflow_nodebase n
            INNER JOIN workflow_flownode fn ON fn.nodeid = n.id
            INNER JOIN workflow_base b ON b.id = fn.workflowid
            INNER JOIN workflow_bill f ON f.id = b.formid
            WHERE LOWER(f.tablename) = LOWER(%s)
            ORDER BY n.id ASC
            """,
            (str(bill_table or ""),),
        )
        rows = cursor.fetchall()
        out = []
        for r in rows:
            nid = r.get("id")
            try:
                nid = int(nid)
            except (TypeError, ValueError):
                continue
            name = str(r.get("nodename") or "").strip()
            out.append((nid, name or f"节点{nid}"))
        return out
    except Exception:
        logger.exception("查询流程可选节点失败，table=%s", bill_table)
        return []


def query_flow_logs(cursor, req_id: int) -> list:
    """流转日志，按时间升序。logtype 编码翻成中文，备注去 HTML 标签。

    参数用 int 直接比 requestid，理由同 query_flow_status。
    """
    run_query(
        cursor, "flow.logs",
        """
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
        WHERE l.requestid = %s
        ORDER BY l.operatedate ASC, l.operatetime ASC, l.LOGID ASC
        """,
        (req_id,),
    )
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