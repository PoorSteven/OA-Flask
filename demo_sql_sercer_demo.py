import os
import pymssql

conn = pymssql.connect(
    server="192.168.70.65",
    port=1433,
    user="sa",
    password=os.getenv("OA_DB_PASSWORD", ""),
    database="ecology",
    charset="cp936",   # 若建连报编码错，可先注释掉这一行测通连接
    login_timeout=5,
    timeout=10,
)
cur = conn.cursor(as_dict=True)
cur.execute("SELECT DB_NAME() AS db_name")
print(cur.fetchone())
conn.close()