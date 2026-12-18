"""进程内指标计数器：给 /metrics 端点供数（Prometheus 文本格式）。

为什么不用现成 prometheus_client：本服务依赖只有 5 个包，多装一个只为
计数三类指标不划算。这里就是 dict + Lock，几十行，够毕设和运维用。

口径：
- 按 response 2xx/4xx/5xx 分开计数，不含 /healthz /readyz /metrics 自身
  （探活每秒打一次会把真实流量指标淹没，单独用 uptime 看存活）。
- generation 按 flow tag 分（719/720/724/726），404/503/500 都算失败，
  503 单独成行方便告警"库挂了"。
- 计数进程级内存：gunicorn 4 worker 各数各的（prometheus 官方口径叫
  process 指标，本进程内口径足够自用告警；要全局聚合以后再换 multiprocess 模式）。
"""
import threading
from collections import Counter

_lock = threading.Lock()
_http_total = Counter()          # (\method, status_class) -> n
_gen_total = Counter()           # flow tag -> n
_gen_failed = Counter()          # flow tag -> n
_db_total = Counter()            # 成功查库次数
_db_failed = Counter()           # stage -> n（看哪一步最常挂）
_last_duration_ms = {}           # path -> 最近一次耗时（gauge 近似值）
_started_ts = None

_SKIP_PATHS = frozenset(("/healthz", "/readyz", "/metrics"))
# 后台统一入口 /admin/login 及其页签切换、旧地址重定向、数据接口都不计进业务流量
_SKIP_PREFIXES = ("/admin/",)


def record_http(method: str, path: str, status: int, duration_ms):
    """记一次 HTTP 请求。health/metrics 自身不计入（防探活淹没真实流量）。"""
    if path in _SKIP_PATHS or path.startswith(_SKIP_PREFIXES):
        return
    sc = "2xx" if 200 <= status < 300 else ("5xx" if status >= 500 else "4xx")
    with _lock:
        _http_total[(method, sc)] += 1
        if duration_ms is not None:
            _last_duration_ms[path] = round(float(duration_ms), 1)


def record_generation(tag: str, ok: bool = True):
    """记一次页面生成成功/失败（失败含 404/503/500，503 另行看 db_failed）。"""
    with _lock:
        _gen_total[tag] += 1
        if not ok:
            _gen_failed[tag] += 1


def record_db(ok: bool, stage: str = ""):
    """记一次查库结果。失败按 stage 分开，能看出是哪一步最常挂。"""
    with _lock:
        if ok:
            _db_total["ok"] += 1
        else:
            _db_failed[stage or "unknown"] += 1


def render() -> str:
    """渲染 Prometheus 文本格式（0.0.4）。gz 压缩不做，端点本身很小。"""
    lines = [
        "# HELP oa_http_requests_total HTTP requests by method and status class",
        "# TYPE oa_http_requests_total counter",
    ]
    with _lock:
        for (method, sc), n in sorted(_http_total.items()):
            lines.append(f'oa_http_requests_total{{method="{method}",status="{sc}"}} {n}')
        lines += [
            "# HELP oa_page_generation_total Page generations by flow",
            "# TYPE oa_page_generation_total counter",
            "# HELP oa_page_generation_failed_total Failed generations by flow",
            "# TYPE oa_page_generation_failed_total counter",
        ]
        for tag, n in sorted(_gen_total.items()):
            lines.append(f'oa_page_generation_total{{flow="{tag}"}} {n}')
        for tag, n in sorted(_gen_failed.items()):
            lines.append(f'oa_page_generation_failed_total{{flow="{tag}"}} {n}')
        lines += [
            "# HELP oa_db_queries_total DB query outcomes",
            "# TYPE oa_db_queries_total counter",
        ]
        for k, n in sorted(_db_total.items()):
            lines.append(f'oa_db_queries_total{{result="{k}"}} {n}')
        for k, n in sorted(_db_failed.items()):
            lines.append(f'oa_db_queries_total{{result="failed",stage="{k}"}} {n}')
        lines += [
            "# HELP oa_last_duration_ms Last request duration by path (ms)",
            "# TYPE oa_last_duration_ms gauge",
        ]
        for p, v in sorted(_last_duration_ms.items()):
            # path 标签只收已注册的接口（app.py 的 record_metrics 只喂已知路径），
            # 未知路径（404 探测）不入表，避免攻击者用任意路径把指标基数打爆。
            lines.append(f'oa_last_duration_ms{{path="{p}"}} {v}')
    return "\n".join(lines) + "\n"
