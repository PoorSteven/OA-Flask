"""宿主机运行状态采集（R-15）：CPU/内存/磁盘/负载/进程/日志目录。

零新增依赖（纯 stdlib + Windows ctypes），双平台：
- Linux：/proc/stat、/proc/meminfo、os.getloadavg()；
- Windows：kernel32.GetSystemTimes、GlobalMemoryStatusEx、GetProcessMemoryInfo；负载「不支持」。

约定：
- 任何单项采集失败只回落 None（页面显示「—/暂无数据」），绝不抛出到页面或探针主链路。
- 采样结果进程内缓存 5 秒（大盘 30s 轮询不反复读 /proc）。
- 趋势点追加 `logs/sys_metrics.jsonl`，滚动保留最近 MAX_LINES 行。
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import shutil
import sys
import threading
import time
from datetime import datetime

import config as _cfg

logger = logging.getLogger(__name__)

METRICS_FILE = os.path.join(_cfg.LOG_DIR, "sys_metrics.jsonl")
MAX_LINES = 2000
CACHE_TTL = 5.0
THRESH_OK = 60       # <60 正常
THRESH_BAD = 80      # >=80 告警；60~80 偏高
DISK_FREE_MIN = 10   # 磁盘剩余 <10% 标红
SAMPLE_SECONDS = 0.1

_MODULE_START = time.time()
_lock = threading.Lock()
_cache = {"ts": 0.0, "data": None}
_IS_WIN = os.name == "nt"
_IS_LINUX = sys.platform.startswith("linux")


def level_of(pct) -> str:
    """百分比 → ok/warn/bad/na（59→ok、60→warn、80→bad）。"""
    if pct is None:
        return "na"
    try:
        v = float(pct)
    except (TypeError, ValueError):
        return "na"
    if v < THRESH_OK:
        return "ok"
    if v < THRESH_BAD:
        return "warn"
    return "bad"


# ------------------------------------------------------------------ 采样原语
def _sample_cpu_linux() -> dict:
    def _read():
        with open("/proc/stat", "r", encoding="utf-8") as f:
            parts = f.readline().split()
        vals = [int(x) for x in parts[1:9]]
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        return sum(vals), idle

    t1, i1 = _read()
    time.sleep(SAMPLE_SECONDS)
    t2, i2 = _read()
    total = t2 - t1
    pct = round((1 - (i2 - i1) / total) * 100.0, 1) if total > 0 else None
    return {"percent": max(0.0, min(100.0, pct)) if pct is not None else None,
            "cores": os.cpu_count()}


def _sample_cpu_win() -> dict:
    class _FT(ctypes.Structure):
        _fields_ = [("lo", ctypes.c_uint32), ("hi", ctypes.c_uint32)]

    def _v(ft):
        return (ft.hi << 32) | ft.lo

    k32 = ctypes.windll.kernel32

    def _read():
        idle, kern, user = _FT(), _FT(), _FT()
        if not k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)):
            return None
        idle_v, total_v = _v(idle), _v(kern) + _v(user)
        return total_v, idle_v

    a = _read()
    time.sleep(SAMPLE_SECONDS)
    b = _read()
    if not a or not b:
        return {"percent": None, "cores": os.cpu_count()}
    total = b[0] - a[0]
    pct = round((1 - (b[1] - a[1]) / total) * 100.0, 1) if total > 0 else None
    return {"percent": max(0.0, min(100.0, pct)) if pct is not None else None,
            "cores": os.cpu_count()}


def sample_cpu() -> dict:
    empty = {"percent": None, "cores": os.cpu_count()}
    try:
        if _IS_WIN:
            return _sample_cpu_win()
        if _IS_LINUX:
            return _sample_cpu_linux()
    except Exception:
        logger.debug("CPU 采样失败", exc_info=True)
    return empty


def sample_load() -> dict | None:
    """1/5/15 分钟负载；Windows 或取不到返回 None（页面显示「不支持」）。"""
    if not hasattr(os, "getloadavg"):
        return None
    try:
        a, b, c = os.getloadavg()
        return {"avg1": round(float(a), 3), "avg5": round(float(b), 3), "avg15": round(float(c), 3)}
    except Exception:
        return None


def _sample_mem_linux() -> dict:
    info = {}
    with open("/proc/meminfo", "r", encoding="utf-8") as f:
        for line in f:
            k, _, rest = line.partition(":")
            try:
                info[k.strip()] = int(rest.strip().split()[0])  # kB
            except (IndexError, ValueError):
                continue
    total_kb = info.get("MemTotal")
    if not total_kb:
        return {"total_gb": None, "used_gb": None, "percent": None}
    avail_kb = info.get("MemAvailable")
    if avail_kb is None:
        avail_kb = info.get("MemFree", 0) + info.get("Buffers", 0) + info.get("Cached", 0)
    used_kb = max(0, total_kb - avail_kb)
    total_gb = round(total_kb / 1024.0 / 1024.0, 1)
    used_gb = round(used_kb / 1024.0 / 1024.0, 1)
    pct = round(used_kb * 100.0 / total_kb, 1) if total_kb else None
    return {"total_gb": total_gb, "used_gb": used_gb, "percent": pct}


def _sample_mem_win() -> dict:
    class _MS(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_uint32), ("dwMemoryLoad", ctypes.c_uint32),
            ("ullTotalPhys", ctypes.c_uint64), ("ullAvailPhys", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64), ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64), ("ullAvailVirtual", ctypes.c_uint64),
            ("ullAvailExtendedVirtual", ctypes.c_uint64),
        ]

    st = _MS()
    st.dwLength = ctypes.sizeof(_MS)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
        return {"total_gb": None, "used_gb": None, "percent": None}
    total_b = int(st.ullTotalPhys)
    avail_b = int(st.ullAvailPhys)
    used_b = max(0, total_b - avail_b)
    return {
        "total_gb": round(total_b / 1024.0 ** 3, 1),
        "used_gb": round(used_b / 1024.0 ** 3, 1),
        "percent": round(used_b * 100.0 / total_b, 1) if total_b else None,
    }


def sample_mem() -> dict:
    empty = {"total_gb": None, "used_gb": None, "percent": None}
    try:
        if _IS_WIN:
            return _sample_mem_win()
        if _IS_LINUX:
            return _sample_mem_linux()
    except Exception:
        logger.debug("内存采样失败", exc_info=True)
    return empty


def _disk_one(name: str, path: str) -> dict:
    out = {"name": name, "path": path, "total_gb": None, "used_gb": None,
           "free_gb": None, "percent": None, "free_percent": None, "level": "na", "low": False}
    try:
        u = shutil.disk_usage(path)
        if not u.total:
            return out
        used = int(u.used)
        free = int(u.free)
        pct = round(used * 100.0 / u.total, 1)
        free_pct = round(free * 100.0 / u.total, 1)
        out.update({
            "total_gb": round(u.total / 1024.0 ** 3, 1),
            "used_gb": round(used / 1024.0 ** 3, 1),
            "free_gb": round(free / 1024.0 ** 3, 1),
            "percent": pct, "free_percent": free_pct,
            "low": free_pct < DISK_FREE_MIN,
            "level": "bad" if free_pct < DISK_FREE_MIN else level_of(pct),
        })
    except Exception:
        logger.debug("磁盘采样失败 %s", path, exc_info=True)
    return out


def sample_disks() -> list:
    """项目盘与日志盘（同一分区只出现一次，避免大盘重复两行）。"""
    base = os.path.abspath(_cfg.BASE_DIR)
    logdir = os.path.abspath(_cfg.LOG_DIR)
    same = os.path.splitdrive(base)[0].lower() == os.path.splitdrive(logdir)[0].lower() and (
        os.path.splitdrive(base)[0] != "" or os.path.commonpath([base, logdir]) == base)
    items = [("项目盘", base)]
    if not same:
        items.append(("日志盘", logdir))
    return [_disk_one(n, p) for n, p in items]


def _rss_win() -> float | None:
    # 64 位进程句柄若按默认 c_int 传会被截断，GetProcessMemoryInfo 直接失败 → 必须显式 argtypes
    from ctypes import wintypes

    class _PMC(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    pmc = _PMC()
    pmc.cb = ctypes.sizeof(_PMC)
    try:
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        h = k32.GetCurrentProcess()
        ps = ctypes.windll.psapi.GetProcessMemoryInfo
        ps.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PMC), wintypes.DWORD]
        ps.restype = wintypes.BOOL
        if not ps(h, ctypes.byref(pmc), pmc.cb):
            return None
    except Exception:
        return None
    return round(int(pmc.WorkingSetSize) / 1024.0 / 1024.0, 1)


def _rss_linux() -> float | None:
    try:
        with open("/proc/self/statm", "r", encoding="utf-8") as f:
            rss_pages = int(f.read().split()[1])
        return round(rss_pages * os.sysconf("SC_PAGE_SIZE") / 1024.0 / 1024.0, 1)
    except Exception:
        return None


def _threads() -> int | None:
    try:
        if _IS_LINUX:
            with open("/proc/self/status", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("Threads:"):
                        return int(line.split()[1])
        return threading.active_count()
    except Exception:
        return None


def _uptime_text(sec: float) -> str:
    sec = max(0, int(sec))
    if sec < 3600:
        return f"{sec // 60} 分钟"
    if sec < 86400:
        return f"{sec // 3600} 小时 {(sec % 3600) // 60} 分"
    return f"{sec // 86400} 天 {(sec % 86400) // 3600} 小时"


def sample_proc() -> dict:
    start = _MODULE_START
    try:
        import app as _appmod
        start = float(getattr(_appmod, "_PROCESS_START_TS", start) or start)
    except Exception:
        pass
    import platform as _pf
    return {
        "pid": os.getpid(),
        "python": "%d.%d.%d" % sys.version_info[:3],
        "hostname": _pf.node() or "",
        "platform": f"{_pf.system()} {_pf.release()}",
        "started_ts": start,
        "started_at": datetime.fromtimestamp(start).strftime("%Y-%m-%d %H:%M:%S"),
        "uptime_seconds": int(max(0, time.time() - start)),
        "uptime_text": _uptime_text(time.time() - start),
        "rss_mb": (_rss_win() if _IS_WIN else (_rss_linux() if _IS_LINUX else None)),
        "threads": _threads(),
    }


def sample_logs(path: str = "") -> dict:
    """日志目录汇总：总大小 MB、文件数、最大文件（不含大小敏感内容）。"""
    d = path or _cfg.LOG_DIR
    out = {"path": d, "total_mb": None, "files": None, "largest": ""}
    try:
        total, files, largest, largest_size = 0, 0, "", -1
        for name in os.listdir(d):
            p = os.path.join(d, name)
            if not os.path.isfile(p):
                continue
            try:
                sz = os.path.getsize(p)
            except OSError:
                continue
            total += sz
            files += 1
            if sz > largest_size:
                largest_size, largest = sz, name
        out.update({"total_mb": round(total / 1024.0 / 1024.0, 2), "files": files,
                    "largest": largest})
    except Exception:
        logger.debug("日志目录采样失败", exc_info=True)
    return out


# ------------------------------------------------------------------ 汇总（5s 缓存）
def _empty() -> dict:
    return {
        "ok": False,
        "cpu": {"percent": None, "cores": os.cpu_count(), "level": "na"},
        "load": None,
        "mem": {"total_gb": None, "used_gb": None, "percent": None, "level": "na"},
        "disks": [],
        "proc": {},
        "logs": {"path": _cfg.LOG_DIR, "total_mb": None, "files": None, "largest": ""},
        "levels": {"cpu": "na", "mem": "na", "disk": "na"},
        "host_alert_enabled": False,
    }


def _host_alert_enabled() -> bool:
    try:
        from console_config import load_config
        return bool((load_config().get("patrol") or {}).get("host_alert_enabled"))
    except Exception:
        return False


def collect(force: bool = False) -> dict:
    """采集全部宿主机指标；5 秒内复用上次结果，任何异常回落空结构不抛出。"""
    now = time.time()
    if not force:
        with _lock:
            if _cache["data"] is not None and (now - _cache["ts"]) < CACHE_TTL:
                return json.loads(json.dumps(_cache["data"]))
    try:
        cpu = sample_cpu()
        cpu["level"] = level_of(cpu.get("percent"))
        mem = sample_mem()
        mem["level"] = level_of(mem.get("percent"))
        disks = sample_disks() or []
        dlevels = [d.get("level") for d in disks]
        disk_level = "na"
        if "bad" in dlevels:
            disk_level = "bad"
        elif "warn" in dlevels:
            disk_level = "warn"
        elif "ok" in dlevels:
            disk_level = "ok"
        data = {
            "ok": True,
            "ts": now,
            "cpu": cpu, "load": sample_load(), "mem": mem, "disks": disks,
            "proc": sample_proc(), "logs": sample_logs(),
            "levels": {"cpu": cpu.get("level") or "na", "mem": mem.get("level") or "na",
                       "disk": disk_level},
            "host_alert_enabled": _host_alert_enabled(),
        }
    except Exception:
        logger.exception("宿主机指标采集失败（回落空结构）")
        data = _empty()
    with _lock:
        _cache["ts"], _cache["data"] = time.time(), data
    return json.loads(json.dumps(data))


def _health_row(sample: dict) -> dict | None:
    """把采样压缩成趋势点：无有效数值时返回 None（不写空行）。"""
    try:
        cpu = (sample.get("cpu") or {}).get("percent")
        mem = (sample.get("mem") or {}).get("percent")
        disks = sample.get("disks") or []
        disk = max((d.get("percent") for d in disks if d.get("percent") is not None), default=None)
        if cpu is None and mem is None and disk is None:
            return None
        return {"ts": int(time.time()), "cpu": cpu, "mem": mem, "disk": disk}
    except Exception:
        return None


def append_metrics(sample: dict | None = None) -> bool:
    """追加一行趋势点并滚动截断到 MAX_LINES 行；失败只记日志不抛。"""
    try:
        row = _health_row(sample if sample is not None else collect())
        if not row:
            return False
        os.makedirs(os.path.dirname(METRICS_FILE) or ".", exist_ok=True)
        with open(METRICS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        with open(METRICS_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()
        if len(lines) > MAX_LINES:
            tmp = f"{METRICS_FILE}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(lines[-MAX_LINES:])
            os.replace(tmp, METRICS_FILE)
        return True
    except Exception:
        logger.exception("写入 sys_metrics.jsonl 失败（忽略）")
        return False


def read_metrics(hours: int = 24) -> list:
    """读近 hours 小时内趋势点（旧→新），坏行跳过；无文件返回 []。"""
    cutoff = time.time() - max(1, int(hours)) * 3600
    try:
        with open(METRICS_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return []
    out = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and int(row.get("ts") or 0) >= cutoff:
            out.append(row)
    return out
