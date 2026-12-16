# -*- coding: utf-8 -*-
"""
数据库连通性诊断。不依赖 Flask，填完 .env 后直接运行：

    D:\\Python\\python.exe db_check.py

会依次检查：配置是否齐全 -> TCP 端口 -> 登录认证 -> 目标库与关键表。
把 pymssql 的原始错误码翻译成可执行的处置建议。
"""
import re
import socket
import sys

from config import SQLSERVER_CONFIG, check_db_config

# SQL Server 常见错误码 -> 处置建议。探针(probe.py)也读这张表，别再各写一份。
# 分五层记：网络 / 认证 / 库 / 查询 / 锁与超时，运维看到码就知道该找谁。
ERROR_HINTS = {
    # --- 认证 ---
    18456: "登录被拒（认证失败）。按 State 号细分（在 SSMS『错误日志』里能看到 State）："
           "State 5/8=密码错（核对 OA_DB_PASSWORD，注意首尾空格与 # 被当注释），"
           "State 7=账号被禁用或密码过期，State 11=登录名不存在，"
           "State 38=该账号无权访问目标库（至少给 db_datareader）",
    18452: "登录来自不受信任的域，且未与 Windows 身份验证关联 → 混合验证模式未开启。",
    18470: "账号已被锁定（多半是密码错误次数过多），先去 SSMS 解锁。",
    # --- 库 ---
    4060: "无法打开登录请求的数据库（库名不存在或该账号无权限访问）。核对 OA_DB_NAME。",
    942: "数据库处于离线状态，SSMS 里执行 ALTER DATABASE ... SET ONLINE。",
    945: "数据库正在恢复/还原中，等它恢复完。",
    # --- 网络 ---
    20002: "TDS 连接失败 → 网络/端口/实例名问题（服务未起、防火墙、端口非 1433、连到了别的服务）。",
    20009: "无法连接 SQL Server（服务未启动、实例名或端口不对、防火墙拦截 1433）。",
    20047: "连接被对端重置（网络抖动、交换机/防火墙掐断、服务器重启中）。",
    20018: "服务器返回通用错误，真正原因看紧随其后的 SQL Server 消息。",
    # --- 查询 ---
    208: "对象名无效 → 表不存在（库名指错、OA 升级删了表）。",
    207: "列名无效 → 字段名被改（OA 升级改过表单字段），核对 service 里的 SELECT。",
    229: "SELECT 权限被拒 → 只读账号缺 db_datareader，联系 DBA 授权。",
    245: "类型转换失败 → 参数类型和列类型不匹配（如 requestId 传了非数字）。",
    # --- 锁与超时 ---
    1205: "死锁牺牲品 → OA 正在写同一张表，重试通常就好。",
    -2: "查询超时（超过 timeout=10s）→ 大表扫描、缺索引、或库被长时间锁住。",
}


def extract_error_code(exc):
    """从 pymssql 异常里挖出 SQL Server 错误码。

    pymssql 的 args 形态很不统一，全都要认：
      (code, msg)                  → 20002
      ((code, msg),)               → 4060
      "Login failed for user 'x'. (18456)"   ← 码只在正文里
      "DB-Lib error message 20009, ..."      ← DB-Lib 层的码
      (20002, b'...')              → bytes
      "Query timeout expired (-2)" → 负数码
    """
    for arg in getattr(exc, "args", ()) or ():
        if isinstance(arg, int) and not isinstance(arg, bool):
            return arg
        if isinstance(arg, tuple) and arg and isinstance(arg[0], int):
            return arg[0]

    # args 里没有 int，就只能从正文捞。bytes 先解码，否则 str() 会得到 "b'...'"。
    parts = [
        a.decode("utf-8", "replace") if isinstance(a, bytes) else str(a)
        for a in (getattr(exc, "args", ()) or ())
    ]
    text = " ".join(parts)
    # 两种正文形态：'(18456)' 与 '(207, b"Invalid column name")'，
    # 后者是 pymssql 把整个 args 塞进一个字符串的样子，逗号后还有消息。
    m = (re.search(r"\(\s*(-?\d{1,6})\s*[,)]", text)
         or re.search(r"error message\s+(-?\d{1,6})", text, re.I))
    return int(m.group(1)) if m else None

PROBE_SQL = """
SELECT
    DB_NAME()                        AS current_db,
    SUSER_SNAME()                    AS login_name,
    @@VERSION                       AS version_info,
    (SELECT COUNT(*) FROM sys.tables WHERE name = 'workflow_requestbase') AS has_requestbase,
    (SELECT COUNT(*) FROM sys.tables WHERE name = 'hrmresource')         AS has_hrmresource
"""


def step(n, title):
    """打印第 n 步的抬头，便于对着输出定位。"""
    print(f"\n[{n}] {title}")


def main():
    """配置 → TCP → 认证 → 目标库，四步逐项验证；任一步失败立即返回 1。"""
    cfg = SQLSERVER_CONFIG
    server, port = cfg["server"], cfg["port"]

    step(1, "检查配置")
    err = check_db_config()
    print(f"  server={server}:{port}  user={cfg['user']}  db={cfg['database']}  charset={cfg['charset']}")
    if err:
        print("  [失败] " + err)
        return 1
    print(f"  [OK] 密码已设置（长度 {len(cfg['password'])}）")

    step(2, f"TCP 探测 {server}:{port}")
    sock = socket.socket()
    sock.settimeout(5)
    try:
        sock.connect((server, port))
        print("  [OK] 端口可连通 → 问题若仍存在，必在认证层")
    except Exception as e:
        print(f"  [失败] {type(e).__name__}: {e}")
        print("  → 查 SQL Server 服务是否运行、TCP/IP 协议是否启用、防火墙是否放行 1433")
        return 1
    finally:
        sock.close()

    step(3, "登录并查询")
    try:
        import pymssql
    except ImportError:
        print("  [失败] 当前解释器未安装 pymssql。用运行 app.py 的同一个解释器执行本脚本。")
        return 1

    conn = None
    ok = False
    try:
        conn = pymssql.connect(
            server=server, port=port, user=cfg["user"], password=cfg["password"],
            database=cfg["database"], charset=cfg["charset"],
            login_timeout=5, timeout=10,
        )
        cur = conn.cursor(as_dict=True)
        cur.execute(PROBE_SQL)
        row = cur.fetchone()
        print(f"  [OK] 登录成功，当前库：{row['current_db']}  登录名：{row['login_name']}")
        print(f"       SQL Server：{str(row['version_info']).splitlines()[0]}")
        print(f"       workflow_requestbase 存在：{bool(row['has_requestbase'])}"
              f"   hrmresource 存在：{bool(row['has_hrmresource'])}")
        if not row["has_requestbase"]:
            print("  [警告] 缺 workflow_requestbase，OA_DB_NAME 可能指向了错的库")
        ok = True
    except Exception as e:
        print(f"  [失败] {type(e).__name__}: {e}")
        code = extract_error_code(e)
        hint = ERROR_HINTS.get(code)
        if hint:
            print(f"\n  >>> 错误 {code} 处置：{hint}")
        else:
            print("\n  >>> 未收录的错误码，把上面原文发我，我按消息内容判断")
        print("\n  自查清单：")
        print("   - SSMS 用同样的账号密码能否登录？能 → 密码没问题，查是否连错实例/库")
        print("   - sa 是否被禁用？（对象资源管理器→安全性→登录名→sa→状态）")
        print("   - 是否只开了 Windows 身份验证？（服务器属性→安全性）")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    if not ok:
        return 1

    step(4, "结论")
    print("  [完成] 配置、网络、认证、目标库全部正常，服务可以启动。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
