"""数据库 + 三个业务 API 的轻量健康探针。

为什么不常驻后台线程：gunicorn 起 4 个 worker，每个都开线程就是 4 倍探测、
还要加锁去重。改成"结果落盘 + 按需刷新"——谁打开后台发现结果超过
EXIT_PROBE_INTERVAL_SECONDS（默认 3600 秒）就顺手检测一次。多 worker 同时
检测的结果是一样的，最多多连两次库，无害。

探针跑的是三个 service 的**真实查询函数**，不是另写一套 SQL。
这样 OA 升级改了字段名、代码忘了跟着改（SQL Server 报 207 列名无效）时，
探针会当场变红——这是"有时候能用有时候不能用"里最难发现的一类。

命令行单独跑一次（想真·每小时探测就挂 cron）：
    venv/bin/python probe.py
    venv/bin/python probe.py --json
"""
import argparse
import json
import logging
import os
import time
from datetime import datetime

from config import BASE_DIR, SQLSERVER_CONFIG
from db import DbError, get_db_connection
from db_check import ERROR_HINTS, extract_error_code
from services.exit_719 import query_doc_bundle_719
from services.temp_exit_720 import query_doc_bundle_720
from services.internal_exit_724 import query_doc_bundle_724

logger = logging.getLogger(__name__)

HEALTH_FILE = os.path.join(BASE_DIR, "logs", "health.json")
# 结果有效期：超过这个秒数，下次打开后台就重新检测
INTERVAL = int(os.getenv("EXIT_PROBE_INTERVAL_SECONDS") or 3600)
# 单个探针的最长容忍耗时，超过仍算成功但会标黄提示慢
SLOW_MS = 3000

# (标识, 显示名, 主表, 查询函数)。表名是代码里写死的常量，不来自用户输入。
FLOWS = (
    ("719", "出门证", "formtable_main_719", query_doc_bundle_719),
    ("720", "物资临时出厂凭单", "formtable_main_720", query_doc_bundle_720),
    ("724", "内部物资出门证", "formtable_main_724", query_doc_bundle_724),
)


def _ms(t0: float) -> int:
    return int(round((time.perf_counter() - t0) * 1000))


def _classify(exc: Exception) -> dict:
    """异常 → 错误码 / 处置建议 / 出错阶段 / 原文。DbError 会带 stage。"""
    cause = exc.cause if isinstance(exc, DbError) else exc
    code = extract_error_code(cause)
    return {
        "code": code,
        "hint": ERROR_HINTS.get(code, ""),
        "stage": exc.stage if isinstance(exc, DbError) else "",
        "detail": f"{type(cause).__name__}: {cause}",
    }


def _result(ok: bool, ms: int, msg: str, **extra) -> dict:
    r = {"ok": ok, "ms": ms, "msg": msg, "slow": ok and ms >= SLOW_MS,
         "code": None, "hint": "", "stage": "", "detail": ""}
    r.update(extra)
    return r


def _close(conn):
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def check_db() -> dict:
    """只验连通与登录，不碰业务表。"""
    t0 = time.perf_counter()
    target = f"{SQLSERVER_CONFIG['server']}:{SQLSERVER_CONFIG['port']}/{SQLSERVER_CONFIG['database']}"
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor(as_dict=True)
        cur.execute("SELECT DB_NAME() AS db, SUSER_SNAME() AS login")
        row = cur.fetchone() or {}
        return _result(True, _ms(t0),
                       f"登录正常 · 库 {row.get('db')} · 账号 {row.get('login')}",
                       target=target)
    except Exception as e:
        r = _result(False, _ms(t0),
                    f"连接或登录失败（{SQLSERVER_CONFIG['user']}@{target}）",
                    target=target, **_classify(e))
        # get_db_connection 已经给了 stage=connect；登录类的错会带 18456 等码
        r["stage"] = r["stage"] or "connect"
        return r
    finally:
        _close(conn)


def check_flow(tag: str, name: str, table: str, query_fn) -> dict:
    """取该流程最新一张单，跑一遍真实查询函数。

    验的是"这个 API 现在能不能出数据"：表在不在、字段有没有被改、账号有没有
    SELECT 权限、以及 service 代码本身有没有异常——全都覆盖。
    """
    t0 = time.perf_counter()
    conn = None
    # 探针自己的 stage 前缀，让运维能分清是"探针探不动"还是"业务查询挂了"
    stage = f"{tag}.probe"
    try:
        conn = get_db_connection()
        cur = conn.cursor(as_dict=True)
        # table 来自模块常量 FLOWS，不是外部输入，可以拼进 SQL
        cur.execute(f"SELECT TOP 1 requestId FROM {table} ORDER BY requestId DESC")
        row = cur.fetchone()
    except Exception as e:
        r = _result(False, _ms(t0), f"读不到主表 {table}", **_classify(e))
        r["stage"] = r["stage"] or stage
        return r
    finally:
        _close(conn)

    if not row or row.get("requestId") is None:
        # 表能读但没数据：不算故障，只是没法端到端验
        return _result(True, _ms(t0), f"表 {table} 可读，库里暂无单据")

    rid = row["requestId"]
    try:
        doc = query_fn(rid)
        items = doc.get("items") or []
        return _result(True, _ms(t0), f"查询成功 · 样例单 {rid} · 明细 {len(items)} 行", requestid=str(rid))
    except LookupError:
        # 刚查到的主表行却查不到：主表与业务查询不一致，值得报出来
        return _result(False, _ms(t0), f"样例单 {rid} 主表有、业务查询查不到", requestid=str(rid))
    except Exception as e:
        return _result(False, _ms(t0), f"查询失败（样例单 {rid}）",
                       requestid=str(rid), **_classify(e))


def run_checks() -> dict:
    """跑全部探针并落盘。任何单个探针失败都不影响其它探针出结果。"""
    t0 = time.perf_counter()
    db = check_db()
    apis = {}
    for tag, name, table, fn in FLOWS:
        try:
            apis[tag] = dict(check_flow(tag, name, table, fn), name=name)
        except Exception as e:  # 探针自己不能崩
            logger.exception("探针 %s 异常", tag)
            apis[tag] = _result(False, 0, "探针自身异常", name=name, **_classify(e))

    data = {
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "checked_ts": int(time.time()),
        "total_ms": _ms(t0),
        "db": db,
        "apis": apis,
        "all_ok": db["ok"] and all(a["ok"] for a in apis.values()),
    }
    _save(data)
    return data


def _save(data: dict) -> None:
    """写 health.json。写失败只记日志：探针挂了不能影响后台页面打开。"""
    try:
        os.makedirs(os.path.dirname(HEALTH_FILE), exist_ok=True)
        tmp = f"{HEALTH_FILE}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, HEALTH_FILE)
    except Exception:
        logger.exception("写入健康检查结果失败")


def load_cached() -> dict:
    """只读缓存，不触发检测。文件不存在/损坏返回 None。"""
    try:
        with open(HEALTH_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def get_health(force: bool = False) -> dict:
    """后台页面入口：缓存还新就直接用，过期或强制才真的检测一次。

    检测最坏情况耗时约 = 登录超时 5s + 3 个流程各 5s，只在数据库整片挂掉时发生；
    这时页面慢几秒换来的是"一眼看出库没了"，值得。
    """
    if not force:
        cached = load_cached()
        if cached and (time.time() - int(cached.get("checked_ts") or 0)) < INTERVAL:
            return cached
    try:
        return run_checks()
    except Exception:
        logger.exception("健康检查整体失败")
        cached = load_cached() or {}
        return dict(cached, checked_at="检测失败", all_ok=False, db={}, apis={})


def main() -> int:
    ap = argparse.ArgumentParser(description="数据库与三个 API 的健康探针")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    ap.add_argument("--quiet", action="store_true", help="只输出结论，不打印明细")
    args = ap.parse_args()

    data = run_checks()
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0 if data["all_ok"] else 1

    if not args.quiet:
        print(f"检测时间：{data['checked_at']}   总耗时 {data['total_ms']} ms")
        for label, r in [("数据库", data["db"])] + [
            (f"API {t}（{a['name']}）", a) for t, a in data["apis"].items()
        ]:
            mark = "OK  " if r["ok"] else "FAIL"
            print(f"  [{mark}] {label:24s} {r['ms']:>5} ms  {r['msg']}")
            if not r["ok"]:
                if r.get("code"):
                    print(f"         错误码 {r['code']}：{r['hint'] or '未收录'}")
                if r.get("stage"):
                    print(f"         出错阶段：{r['stage']}")
                print(f"         原文：{r['detail']}")
    print("全部正常" if data["all_ok"] else "存在异常，见上")
    return 0 if data["all_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
