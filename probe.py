"""数据库 + 全部已注册业务流程的轻量健康探针。

为什么不常驻后台线程：gunicorn 起 4 个 worker，每个都开线程就是 4 倍探测、
还要加锁去重。改成"结果落盘 + 按需刷新"——谁打开后台发现结果超过
EXIT_PROBE_INTERVAL_SECONDS（默认 3600 秒）就顺手检测一次。多 worker 同时
检测的结果是一样的，最多多连两次库，无害。

探针跑的是各 service 的**真实查询函数**（经 flows 注册表），不是另写一套 SQL。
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
import sys
import threading
import time
from datetime import datetime, timedelta

import console_config as _ccfg
from config import BASE_DIR, SQLSERVER_CONFIG
from db import DbError, get_db_connection
from db_check import ERROR_HINTS, extract_error_code
from flows import FLOWS

logger = logging.getLogger(__name__)

HEALTH_FILE = os.path.join(BASE_DIR, "logs", "health.json")
# R-03：每轮探针结果追加一行，滚动保留最近 MAX_HISTORY_LINES 行
HISTORY_FILE = os.path.join(BASE_DIR, "logs", "probe_history.jsonl")
MAX_HISTORY_LINES = 2000
# 结果有效期：超过这个秒数，下次打开后台就重新检测
INTERVAL = int(os.getenv("EXIT_PROBE_INTERVAL_SECONDS") or 3600)
# 单个探针的最长容忍耗时，超过仍算成功但会标黄提示慢
SLOW_MS = 3000
# 调度循环空闲/轮询间隔（秒）：无配置时按此间隔空转，避免忙等
_SCHED_POLL_SECONDS = 60

# 流程清单（含表名/查询函数）统一从 flows 注册表来：新增流程只改 flows.py 一行。
# 兼容导出：外部若有 `from probe import FLOWS` 取 ((tag,name,table,fn),...) 4 元组，保留同形态。
_FLOWS_DEFS = FLOWS
FLOWS = tuple((f.tag, f.name, f.table, f.query_fn) for f in _FLOWS_DEFS)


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


def _svc_cfg() -> dict:
    """R-13：读取巡检项明细配置（db + 注册表各流程 tag）；读取失败回落默认，绝不抛出。"""
    try:
        return _ccfg.load_config().get("services") or {}
    except Exception:
        return {}


def _apply_conf(r: dict, c: dict, name: str) -> dict:
    """套用巡检项配置：显示名、慢阈值；停用巡检时不跑查询，结果标 disabled。"""
    c = c or {}
    r = dict(r)
    r["name"] = (c.get("display_name") or name or "").strip() or name
    try:
        slow_ms = int(c.get("slow_ms", SLOW_MS))
    except (TypeError, ValueError):
        slow_ms = SLOW_MS
    r["slow"] = bool(r.get("ok") and int(r.get("ms") or 0) >= slow_ms)
    r["slow_ms"] = slow_ms
    return r


def _disabled_result(name: str, c: dict) -> dict:
    return _result(True, 0, "已停用巡检（后台巡检配置关闭）", disabled=True,
                   name=((c or {}).get("display_name") or name or "").strip() or name,
                   slow_ms=int((c or {}).get("slow_ms", SLOW_MS) or 0))


def run_checks() -> dict:
    """跑全部探针并落盘。任何单个探针失败都不影响其它探针出结果。"""
    t0 = time.perf_counter()
    svcs = _svc_cfg()
    db_c = svcs.get("db") or {}
    if db_c.get("enabled_check", True):
        db = _apply_conf(check_db(), db_c, "数据库")
    else:
        db = _disabled_result("数据库", db_c)
    apis = {}
    for tag, name, table, fn in FLOWS:
        c = svcs.get(tag) or {}
        try:
            if c.get("enabled_check", True):
                apis[tag] = _apply_conf(check_flow(tag, name, table, fn), c, name)
            else:
                apis[tag] = _disabled_result(name, c)
        except Exception as e:  # 探针自己不能崩
            logger.exception("探针 %s 异常", tag)
            apis[tag] = _apply_conf(_result(False, 0, "探针自身异常", **_classify(e)), c, name)

    data = {
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "checked_ts": int(time.time()),
        "total_ms": _ms(t0),
        "db": db,
        "apis": apis,
        "all_ok": db["ok"] and all(a["ok"] for a in apis.values()),
    }
    _save(data)
    # R-03：本轮结果追加到 probe_history.jsonl（失败只记日志，不影响探针）
    try:
        _append_history(data)
    except Exception:
        logger.exception("写探针历史失败（忽略，探针结果已落盘）")
    # R-15：每轮追加宿主机趋势点（失败不影响探针）
    try:
        import sysmon

        sample = sysmon.collect()
        sysmon.append_metrics(sample)
        _evaluate_host_alerts(sample)
    except Exception:
        logger.exception("宿主机指标采集/告警失败（忽略）")
    # R-02 告警状态机 + R-03 每日巡检摘要 + R-15 宿主机指标：全部归在"运维副作用"，
    # 总开关 EXIT_OPS_ENABLED=0 时一键跳过；各步异常都被吞，绝不阻断探针主结果落盘
    if getattr(_ccfg, "OPS_ENABLED", True):
        try:
            from notify import evaluate_alerts

            evaluate_alerts(data)
        except Exception:
            logger.exception("告警评估失败（忽略，探针结果已落盘）")
        try:
            _maybe_daily_summary(data)
        except Exception:
            logger.exception("每日巡检摘要失败（忽略）")
    else:
        logger.info("EXIT_OPS_ENABLED=0：跳过告警评估与每日巡检摘要（运维链路隔离）")
    return data

def _evaluate_host_alerts(sample: dict) -> None:
    """R-15 延伸：宿主机阈值告警（默认关）。开启后 CPU/内存/磁盘任一进入 warn（>=60%）
    或 bad（>=80% / 磁盘剩余<10%）即视为失败，以服务名 server 复用现有告警状态机
    （同一阈值失败次数、冷却期、恢复阈值）。
    """
    if not getattr(_ccfg, "OPS_ENABLED", True):
        return
    if not (sample or {}).get("host_alert_enabled"):
        return
    lv = (sample or {}).get("levels") or {}
    bad = []
    if lv.get("cpu") in ("warn", "bad"):
        bad.append(f"CPU {sample['cpu'].get('percent')}%")
    if lv.get("mem") in ("warn", "bad"):
        bad.append(f"内存 {sample['mem'].get('percent')}%")
    if lv.get("disk") in ("warn", "bad"):
        for d in sample.get("disks") or []:
            if d.get("level") in ("warn", "bad"):
                bad.append(f"{d.get('name')} 剩余 {d.get('free_percent')}%" if d.get("low")
                           else f"{d.get('name')} 已用 {d.get('percent')}%")
    name = (sample.get("proc") or {}).get("hostname") or "server"
    r = {"ok": not bad, "ms": 0, "name": name,
         "msg": ("、".join(bad) + " 超过阈值") if bad else "宿主机指标正常",
         "slow": False, "code": 500 if bad else None, "hint": "",
         "stage": "host.metrics" if bad else "", "detail": ""}
    try:
        from notify import evaluate_alerts

        evaluate_alerts({"db": {}, "apis": {"server": r}})
    except Exception:
        logger.exception("宿主机告警评估失败（忽略）")


# ------------------------------------------------------------------ R-03 历史与日报
def _history_entry(data: dict) -> dict:
    apis = data.get("apis") or {}
    return {
        "ts": data.get("checked_at") or "",
        "all_ok": bool(data.get("all_ok")),
        "db_ok": bool((data.get("db") or {}).get("ok")),
        "apis": [{"tag": t, "ok": bool((r or {}).get("ok")),
                  "ms": (r or {}).get("ms"), "code": (r or {}).get("code"),
                  "disabled": bool((r or {}).get("disabled"))}
                 for t, r in apis.items()],
    }

def _append_history(data: dict) -> None:
    """追加一行到 probe_history.jsonl，超 MAX_HISTORY_LINES 保留最近若干行。

    先用字节级数换行判断是否需要裁剪：普通轮次只多一次字节读，不建 2000 个
    str 对象、不做整文件重写。探针每几分钟一轮，省下的都是纯开销。
    """
    os.makedirs(os.path.dirname(HISTORY_FILE), exist_ok=True)
    with open(HISTORY_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(_history_entry(data), ensure_ascii=False) + "\n")
    try:
        with open(HISTORY_FILE, "rb") as f:
            if f.read().count(b"\n") <= MAX_HISTORY_LINES:
                return
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()
        tmp = f"{HISTORY_FILE}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(lines[-MAX_HISTORY_LINES:])
        os.replace(tmp, HISTORY_FILE)
    except OSError:
        pass

def read_history(limit: int = 10) -> list:
    """读最近 limit 轮探针历史（旧→新），坏行跳过；无文件返回 []。"""
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return []
    out = []
    for line in lines[-max(1, int(limit)):]:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out

def _summary_text(data: dict) -> str:
    """每日巡检摘要文案：日期 · 正常服务数 · 近24h调用 · 错误 Top（R-14 走模板）。"""
    apis = {t: r for t, r in (data.get("apis") or {}).items() if not (r or {}).get("disabled")}
    db_r = data.get("db") or {}
    db_on = not db_r.get("disabled")
    total = (1 if db_on else 0) + len(apis)
    ok_n = (1 if (db_on and db_r.get("ok")) else 0) + sum(1 for r in apis.values() if (r or {}).get("ok"))
    day = (data.get("checked_at") or "")[5:10]
    calls, fails, err_top = 0, 0, ""
    try:
        from logger_admin import aggregate_logs_since

        rows = aggregate_logs_since(time.time() - 24 * 3600)
        calls = len(rows)
        cnt = {}
        for r in rows:
            sc = int(r.get("status_code") or 0)
            if sc >= 400 or r.get("action") == "error":
                fails += 1
                cnt[sc or 500] = cnt.get(sc or 500, 0) + 1
        err_top = "、".join(f"{c}×{n}" for c, n in sorted(cnt.items(), key=lambda x: -x[1])[:3]) or "无"
    except Exception:
        pass
    try:
        from notify import render_template

        return render_template("daily_summary", {
            "date": day, "ok_count": str(ok_n), "total": str(total),
            "calls": str(calls), "fails": str(fails), "err_top": err_top,
        })
    except Exception:
        return (f"【OA-Flask巡检】{day} · {ok_n}/{total} 服务正常 · 近24h调用 {calls} 次"
                f"（失败 {fails}）· 错误 Top：{err_top}")

def _patrol_times() -> list:
    """当天巡检时间点列表 [(hh, mm, "HH:MM"), ...] 升序。

    配置中心（logs/console_config.json）存在时以 patrol.times 为准（R-13 可编辑多次）；
    文件不存在时回落 .env 的 EXIT_PROBE_DAILY_SUMMARY_AT 单时间点（升级前行为不变）。
    """
    import config as _c

    times = []
    if os.path.exists(_ccfg.CONFIG_FILE):
        times = list((_ccfg.load_config().get("patrol") or {}).get("times") or [])
    else:
        at = str(getattr(_c, "PROBE_DAILY_SUMMARY_AT", "") or "").strip()
        times = [at] if at else []
    out = []
    for t in times:
        try:
            hh, mm = [int(x) for x in str(t).split(":")[:2]]
        except ValueError:
            continue
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            out.append((hh, mm, f"{hh:02d}:{mm:02d}"))
    return sorted(set(out))


def _daily_summary_slot() -> "str | None":
    """当前该发的巡检时间点标签（"HH:MM"）；未到点 / 无配置 / 今天已发过返回 None。

    供后台自动调度（以及 _maybe_daily_summary 之前）判断"到了点但还没发"：
    只有当天已过最后一个巡检时间点且该 日期@时间点尚未发送时才返回该时间点，
    这样调度循环就不会每分钟都空跑 run_checks。
    """
    from notify import load_state

    now = datetime.now()
    times = _patrol_times()
    due = [t for t in times if (now.hour, now.minute) >= (t[0], t[1])]
    if not due:
        return None
    slot = due[-1][2]
    today = now.strftime("%Y-%m-%d")
    key = f"{today}@{slot}"
    try:
        state = load_state()
    except Exception:
        return slot
    if state.get("last_daily_summary_date") == today:
        if not state.get("last_daily_summary_slot"):
            return None          # 旧版只记日期：视为当天已发
        if state.get("last_daily_summary_slot") == key:
            return None
    return slot


def _maybe_daily_summary(data: dict) -> bool:
    """跨过当天最近一个巡检时间点后发一条摘要；去重键 日期@时间点，一天每个时间点最多一条。"""
    times = _patrol_times()
    if not times:
        return False
    now = datetime.now()
    due = [t for t in times if (now.hour, now.minute) >= (t[0], t[1])]
    if not due:
        return False
    slot = due[-1][2]
    today = now.strftime("%Y-%m-%d")
    key = f"{today}@{slot}"
    from notify import _LOCK, _save_state, load_state, send_oa_message

    with _LOCK:
        state = load_state()
        if state.get("last_daily_summary_date") == today:
            if not state.get("last_daily_summary_slot"):
                return False          # 旧版只记日期：视为当天已发
            if state.get("last_daily_summary_slot") == key:
                return False
        if not send_oa_message(_summary_text(data), "OA-Flask 每日巡检摘要"):
            return False
        state["last_daily_summary_date"] = today
        state["last_daily_summary_slot"] = key
        _save_state(state)
    return True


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


def _cache_fresh(cached) -> bool:
    """落盘缓存是否仍在有效期内。checked_ts 损坏/缺失/未来时间一律不新鲜。

    三处共用同一判据（后台页、/readyz、自检）：以前三处各写一份，
    曾出现 checked_ts 被写坏（0/字符串）时一处放行另一处拦截的漂移。
    """
    if not cached:
        return False
    try:
        age = time.time() - int(cached.get("checked_ts") or 0)
    except (TypeError, ValueError):
        return False
    return 0 <= age < INTERVAL


def get_health(force: bool = False) -> dict:
    """后台页面入口：缓存还新就直接用，过期或强制才真的检测一次。

    检测最坏情况耗时约 = 登录超时 5s + 3 个流程各 5s，只在数据库整片挂掉时发生；
    这时页面慢几秒换来的是"一眼看出库没了"，值得。
    """
    if not force:
        cached = load_cached()
        if _cache_fresh(cached):
            return cached
    try:
        return run_checks()
    except Exception:
        logger.exception("健康检查整体失败")
        cached = load_cached() or {}
        return dict(cached, checked_at="检测失败", all_ok=False, db={}, apis={})


def main() -> int:
    ap = argparse.ArgumentParser(description="数据库与各注册 API 的健康探针")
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

_SCHEDULER_RUNNING = False

class _ProcFileLock:
    """Process-level mutex (cross-process): only one holder at a time per path."""
    def __init__(self, path=None):
        import os
        self.path = path or os.path.join(BASE_DIR, "logs", ".probe_sched.lock")
        self._fd = None
    def acquire(self):
        """Non-blocking acquire."""
        if sys.platform.startswith("win"):
            import msvcrt
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError:
                os.close(fd)
                return False
            self._fd = fd
            return True
        import fcntl
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self._fd = fd
        return True
    def release(self):
        if self._fd is None:
            return
        try:
            if sys.platform.startswith("win"):
                import msvcrt
                msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            try:
                os.close(self._fd)
            finally:
                self._fd = None

def _next_patrol_wait():
    """seconds until next patrol time, None if not configured."""
    from datetime import time as _dtime
    times = _patrol_times()
    if not times:
        return None
    now = datetime.now()
    for hh, mm, _label in times:
        target = datetime.combine(now.date(), _dtime(hh, mm))
        if target > now:
            return max(0.0, (target - now).total_seconds())
    base = datetime.combine(now.date(), _dtime(0, 0)) + timedelta(days=1)
    hh, mm = times[0][0], times[0][1]
    target = base.replace(hour=hh, minute=mm)
    return max(0.0, (target - now).total_seconds())

def _patrol_loop():
    while True:
        try:
            slot = _daily_summary_slot()
            if slot is not None:
                lock = _ProcFileLock()
                if lock.acquire():
                    try:
                        if _daily_summary_slot() is not None:
                            try:
                                run_checks()
                            except Exception:
                                logger.exception("Patrol scheduler trigger run_checks failed")
                    finally:
                        lock.release()
            wait = _next_patrol_wait()
            if wait is None:
                time.sleep(_SCHED_POLL_SECONDS)
            else:
                time.sleep(min(wait, _SCHED_POLL_SECONDS))
        except Exception:
            logger.exception("Patrol scheduler loop error, retrying in %ds", _SCHED_POLL_SECONDS)
            time.sleep(_SCHED_POLL_SECONDS)

def start_patrol_scheduler():
    global _SCHEDULER_RUNNING
    # 运维总开关：EXIT_OPS_ENABLED=0 时一键隔离全部运维副作用（含调度线程）
    if not getattr(_ccfg, "OPS_ENABLED", True):
        logger.info("EXIT_OPS_ENABLED=0：巡检调度线程未启动（运维链路隔离）")
        return False
    if str(os.getenv("EXIT_PATROL_SCHEDULER", "1")) == "0":
        return False
    if _SCHEDULER_RUNNING:
        return False
    _SCHEDULER_RUNNING = True
    t = threading.Thread(target=_patrol_loop, name="probe-patrol-scheduler", daemon=True)
    t.start()
    return True
