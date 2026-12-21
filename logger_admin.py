from __future__ import annotations  # 注解延迟求值：兼容 Python <3.10（dict | None 写法在 3.9 加载时求值即报错）

import json
import logging
import os
import time
from collections import deque
from datetime import datetime
from flask import g, request
from config import LOG_DIR, ACCESS_LOG_FILE, MAX_LOG_BYTES, LOG_KEEP_COUNT

logger = logging.getLogger(__name__)


def get_client_ip() -> str:
    """ProxyFix 已在 app.py 里改写 remote_addr，这里直接用，不再无条件信任 XFF。"""
    return (request.remote_addr or "").strip()


def recent_health() -> dict | None:
    """只读探针落盘缓存（logs/health.json），不触发查库。

    供 /readyz 用：readiness 只需要「最近一轮探针测过且全绿」这个判定，
    不该让每次探活都去查一次库（库挂时探活请求会跟着一起挂）。
    缓存超过一个探针周期（probe.INTERVAL）就作废返回 None——宁可误报
    not_ready 让运维去跑一次 `probe.py`，也不拿着老黄历放行（fail-closed）。
    部署侧用 cron 定时跑 `probe.py` 即可让缓存持续新鲜，详见 DEPLOY 文档。
    """
    try:
        from probe import INTERVAL, load_cached
        data = load_cached()
    except Exception:
        logger.warning("读取探针缓存失败", exc_info=True)
        return None
    # 新鲜度判据与 probe._cache_fresh 同一份口径（容忍上限探针周期；
    # 恰好等于 INTERVAL 的临界值取舍不影响运维结论）。
    if not data:
        return None
    try:
        from probe import _cache_fresh
        return data if _cache_fresh(data) else None
    except Exception:
        logger.warning("探针缓存新鲜度判定失败", exc_info=True)
        return None


def rotate_log_if_needed():
    """访问日志超过 MAX_LOG_BYTES 就改名归档，只保留最近 LOG_KEEP_COUNT 个。

    按文件名字符串倒序删（带时间戳，字典序即时间序），不依赖 mtime。
    """
    if not os.path.isfile(ACCESS_LOG_FILE):
        return
    try:
        if os.path.getsize(ACCESS_LOG_FILE) < MAX_LOG_BYTES:
            return
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = os.path.join(LOG_DIR, f"api_access_{ts}.jsonl")
        os.replace(ACCESS_LOG_FILE, backup_path)

        # 只保留最近 N 个，避免磁盘被历史日志吃满
        backups = sorted(
            (f for f in os.listdir(LOG_DIR) if f.startswith("api_access_") and f.endswith(".jsonl")),
            reverse=True,
        )
        for name in backups[max(LOG_KEEP_COUNT, 1):]:
            try:
                os.remove(os.path.join(LOG_DIR, name))
            except OSError:
                logger.warning("删除过期日志失败: %s", name)
    except Exception:
        logger.exception("切分访问日志文件失败")


def record_api_log(entry: dict):
    """追加一行 JSON 到访问日志。

    写日志失败绝不向上抛：日志只是可观测性，不能因为磁盘满就让业务请求 500。
    trace_id 在这里统一注入：app.py 的 before_request 已把请求追踪 ID 放进
    flask.g，6 个调用点不用各自抄；后台日志页可按它把一次请求的所有记录串起来。
    """
    try:
        tid = getattr(g, "trace_id", None)
        if tid and "trace_id" not in entry:
            entry = dict(entry, trace_id=tid)
    except Exception:
        pass  # 无请求上下文时（脚本/启动期）静默跳过，日志照常写
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        rotate_log_if_needed()
        with open(ACCESS_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        logger.exception("写入访问日志失败")


def _log_files(include_archives: bool) -> list:
    """当前访问日志 +（可选）轮转归档 api_access_*.jsonl，按文件名升序（旧→新）。"""
    files = []
    if include_archives:
        d = os.path.dirname(ACCESS_LOG_FILE)
        try:
            files.extend(os.path.join(d, n) for n in sorted(os.listdir(d))
                         if n.startswith("api_access_") and n.endswith(".jsonl"))
        except OSError:
            pass
    if os.path.isfile(ACCESS_LOG_FILE):
        files.append(ACCESS_LOG_FILE)
    return files


def aggregate_logs_since(since_ts: float, include_archives: bool = False) -> list:
    """读取 since_ts 之后（unix 秒）的全部访问日志，按时间新→旧返回。

    供运维大盘聚合用：和 read_recent_logs 的区别是它不设条数上限、
    按时间窗过滤。单行解析失败跳过，文件不存在返回空列表。
    include_archives=True 时连轮转归档一起读（7 天趋势要跨过轮转边界）。
    """
    files = _log_files(include_archives)
    if not files:
        return []
    rows = []
    try:
        for path in files:
            rows.extend(_iter_file_since(path, since_ts))
    except Exception:
        logger.exception("聚合访问日志失败")
        return []
    rows.reverse()
    return rows


def _iter_file_since(path: str, since_ts: float) -> list:
    """单个日志文件里 timestamp >= since_ts 的行（新→旧由调用方统一 reverse）。"""
    out = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except Exception:
                    continue
                ts_raw = str(item.get("timestamp") or "")
                try:
                    # timestamp 格式 "%Y-%m-%d %H:%M:%S.%f"，可能带毫秒也可能不带
                    dt = datetime.strptime(ts_raw[:19], "%Y-%m-%d %H:%M:%S")
                    ts = dt.timestamp()
                except (ValueError, TypeError):
                    continue
                if ts >= since_ts:
                    out.append(item)
    except OSError:
        logger.warning("读取访问日志失败，跳过：%s", path)
        return []
    return out


def read_recent_logs(limit: int = 200, req_filter: str = "", path_filter: str = "", action_filter: str = "",
                     offset: int = 0) -> list:
    """从最新的往回想读日志，返回按时间倒序（新的在前）的 [offset, offset+limit) 条。

    用 deque 限制内存：日志文件可能几十 MB，全读进内存没必要。
    单行 JSON 解析失败只跳过该行——写到一半断电会产生半行，不该让整个后台打不开。
    """
    if not os.path.isfile(ACCESS_LOG_FILE):
        return []
    limit = max(1, int(limit))
    offset = max(0, int(offset))
    need = limit + offset
    buf = deque(maxlen=max(need, limit * 4, 1000))
    try:
        with open(ACCESS_LOG_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                    if req_filter and req_filter not in str(item.get("requestid") or ""):
                        continue
                    if path_filter and path_filter not in str(item.get("path") or ""):
                        continue
                    if action_filter and action_filter != str(item.get("action") or ""):
                        continue
                    buf.append(item)
                except Exception:
                    continue
    except Exception:
        logger.exception("读取访问日志失败")
    rows = list(buf)
    rows.reverse()  # 最新的在前
    return rows[offset:offset + limit]


# 页面（/admin/logs 的日志审计页、探针面板、登录卡）已统一迁到 console_admin，
# 全部渲染在 /admin/login?tab=logs，本模块只保留日志读写与聚合这一层。
