import os
import pymssql

SERVER = "192.168.70.65"
PORT = 1433
USER = "sa"
PASSWORD = os.getenv("OA_DB_PASSWORD", "")
DATABASE = "ecology"

# 可填真实 requestid 测试某张单据，如 "353012"；留空则查最新几条
TEST_REQUEST_ID = ""


def main():
    conn = None
    try:
        print(f"正在连接 SQL Server {SERVER}:{PORT}（库：{DATABASE}）...")
        conn = pymssql.connect(
            server=SERVER,
            port=PORT,
            user=USER,
            password=PASSWORD,
            database=DATABASE,
            charset="a",
            login_timeout=5,
            timeout=10,
        )
        cursor = conn.cursor(as_dict=True)

        cursor.execute("SELECT @@VERSION AS version_info, DB_NAME() AS current_db")
        ver = cursor.fetchone()
        print("连接成功！当前库：", ver.get("current_db"))
        print("SQL Server 版本：", str(ver.get("version_info", "")).splitlines()[0])

        # 顺便查一下 workflow_requestlog 的实际列名
        cursor.execute("""
            SELECT COLUMN_NAME
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_NAME = 'workflow_requestlog'
            ORDER BY ORDINAL_POSITION
        """)
        cols = [c["COLUMN_NAME"] for c in cursor.fetchall()]
        print("workflow_requestlog 列名：", cols)

        if TEST_REQUEST_ID.strip():
            sql = """
            SELECT TOP 20
                l.requestid,
                l.nodeid,
                ISNULL(n.nodename, N'节点 ' + CAST(l.nodeid AS NVARCHAR(32))) AS nodename,
                ISNULL(h.lastname, N'用户ID:' + CAST(l.operator AS NVARCHAR(32))) AS operator_name,
                l.logtype,
                l.operatedate,
                l.operatetime,
                l.remark
            FROM workflow_requestlog l
            LEFT JOIN workflow_nodebase n ON l.nodeid = n.id
            LEFT JOIN hrmresource h ON l.operator = h.id
            WHERE l.requestid = %s
            ORDER BY l.operatedate ASC, l.operatetime ASC
            """
            cursor.execute(sql, (TEST_REQUEST_ID.strip(),))
        else:
            sql = """
            SELECT TOP 5
                l.requestid,
                l.nodeid,
                l.operator,
                l.logtype,
                l.operatedate,
                l.operatetime,
                l.remark
            FROM workflow_requestlog l
            ORDER BY l.operatedate DESC, l.operatetime DESC
            """
            cursor.execute(sql)

        rows = cursor.fetchall()
        print(f"读取到 {len(rows)} 条记录：")
        for idx, r in enumerate(rows, start=1):
            print(f"  [{idx}] {r}")

    except Exception as e:
        print("连接或读取失败：", repr(e))
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


if __name__ == "__main__":
    main()