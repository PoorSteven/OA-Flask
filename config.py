from __future__ import annotations  # 注解延迟求值：兼容 Python <3.10（dict | None 写法在 3.9 加载时求值即报错）

import json
import os
import time as _time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# 加载 .env：必须早于下面所有 os.getenv，否则读到的全是默认值
_ENV_FILE = os.path.join(BASE_DIR, ".env")
try:
    from dotenv import load_dotenv

    if os.path.isfile(_ENV_FILE):
        load_dotenv(_ENV_FILE, override=False)
except ImportError:  # 未装 python-dotenv 时退化为纯环境变量，不中断启动
    pass


def _env_int(name: str, default: int) -> int:
    """环境变量转 int：非法值（如误写字母）回落默认值，不让 import 期直接抛 ValueError。

    不能用 `int(os.getenv(name) or default)`：配 "0" 时会被 or 吞掉
    （H5_PAGE_TTL_SECONDS=0 是「只签名不过期」的合法值，PROXY_FIX_COUNT 同理）。
    必须定义在所有调用点之前，模块级代码从上往下执行。
    """
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


# 时区钉死为东八区：容器/服务器常是 UTC，datetime.now() 会整体差 8 小时，
# 日志和页面上的时间是给门卫看的，差 8 小时等于没法用。
# 想换时区在 .env 写 APP_TZ=Asia/Tokyo，不要改系统 TZ。
# 只在支持 tzset 的平台（Linux/容器）设 TZ；Windows 的 C 运行时不认 "Asia/Shanghai"
# 这种 IANA 名，设了反而把本地时间当成 UTC（差 8 小时），Windows 直接用系统时区。
if hasattr(_time, "tzset"):
    os.environ["TZ"] = os.getenv("APP_TZ") or "Asia/Shanghai"
    _time.tzset()

# 路径配置（生产环境可通过环境变量 SPA_ROOT_DIR 覆盖）
SPA_ROOT_DIR = os.path.normpath(
    os.getenv("SPA_ROOT_DIR") or os.path.join(BASE_DIR, "data", "www", "spa")
)

EXIT_OUTPUT_DIR = os.path.normpath(os.path.join(SPA_ROOT_DIR, "H5", "exit"))
EXIT_PUBLIC_URL_PREFIX = "/spa/H5/exit"

TEMP_EXIT_OUTPUT_DIR = os.path.normpath(os.path.join(SPA_ROOT_DIR, "H5", "temp-exit"))
TEMP_EXIT_PUBLIC_URL_PREFIX = "/spa/H5/temp-exit"

# 内部物资出门证（formtable_main_724）
INTERNAL_EXIT_OUTPUT_DIR = os.path.normpath(os.path.join(SPA_ROOT_DIR, "H5", "internal-exit"))
INTERNAL_EXIT_PUBLIC_URL_PREFIX = "/spa/H5/internal-exit"

# 测试流程「物资出门线上审批流程(测试)」（formtable_main_726，字段同 719）
TEST_EXIT_OUTPUT_DIR = os.path.normpath(os.path.join(SPA_ROOT_DIR, "H5", "test-exit"))
TEST_EXIT_PUBLIC_URL_PREFIX = "/spa/H5/test-exit"

# H5 对外访问的站点根地址，例如 http://192.168.70.49:5000
# 留空 = 接口只返回相对路径 /spa/H5/exit/xxx.html（OA 侧需自己拼域名）
# 填写 = 接口直接返回完整 URL，OA 拿到即可生成二维码，不用再拼
PUBLIC_BASE_URL = (os.getenv("EXIT_PUBLIC_BASE_URL") or "").strip().rstrip("/")

# 日志配置
LOG_DIR = os.path.normpath(os.path.join(BASE_DIR, "logs"))
ACCESS_LOG_FILE = os.path.join(LOG_DIR, "api_access.jsonl")
MAX_LOG_BYTES = _env_int("LOG_MAX_BYTES", 20 * 1024 * 1024)  # 默认 20MB 轮转
LOG_KEEP_COUNT = _env_int("LOG_KEEP_COUNT", 10)  # 轮转后保留的历史文件数
# 进程日志（含异常堆栈）级别。排障时设 DEBUG，平时 INFO
LOG_LEVEL = (os.getenv("LOG_LEVEL") or "INFO").strip().upper()

# 单次请求体上限（字节），默认 32MB。挡住"一个超大 POST 吃光 worker 内存"。
# 这是所有路由的总闸；各接口若有更严的业务限制，在接口内部再收一层。
MAX_CONTENT_LENGTH = _env_int("EXIT_MAX_CONTENT_LENGTH", 32 * 1024 * 1024)

# 进程内限流（固定窗口，按 client_ip 计数）：默认关。
# EXIT_RATE_LIMIT_PER_MINUTE=60 开启；窗口秒数默认 60。
# ponytail: 计数在进程内、4 worker 不共享，要全局精确限流时换 Redis 存储层。
RATE_LIMIT_PER_MINUTE = _env_int("EXIT_RATE_LIMIT_PER_MINUTE", 0)
RATE_LIMIT_WINDOW_SECONDS = _env_int("EXIT_RATE_LIMIT_WINDOW_SECONDS", 60)

# 扫码页单 IP 错误熔断（默认开）：同一 IP 在窗口内 403/404 超阈值，封一个窗口，
# 挡住遍历单号 / 暴力签名；误触发的正常用户等一个窗口即自动恢复。
SPA_FAIL_MAX_PER_WINDOW = _env_int("SPA_FAIL_MAX_PER_WINDOW", 30)
SPA_FAIL_WINDOW_SECONDS = _env_int("SPA_FAIL_WINDOW_SECONDS", 60)

# 数据库配置（优先读环境变量）
# user 默认用只读账号 oaflask：本服务只做 SELECT，用 sa 等于把写权限挂在网上
SQLSERVER_CONFIG = {
    "server": os.getenv("OA_DB_SERVER", "192.168.70.65"),
    "port": _env_int("OA_DB_PORT", 1433),
    "user": os.getenv("OA_DB_USER", "oaflask"),
    "password": os.getenv("OA_DB_PASSWORD", ""),  # 必填：只从 .env/环境变量读，不写死
    "database": os.getenv("OA_DB_NAME", "ecology"),
    "charset": os.getenv("OA_DB_CHARSET", "cp936"),
    "login_timeout": _env_int("OA_DB_LOGIN_TIMEOUT", 5),   # 登录超时（秒）
    "timeout": _env_int("OA_DB_TIMEOUT", 10),               # 查询超时（秒）
}

# 应用版本：/healthz 响应暴露，方便核对线上到底跑哪一版（毕设答辩也能截图自证）
# R-09：优先环境变量 APP_VERSION，其次同目录 version.json（deploy.ps1 生成），缺省 1.1.0
# 1.1.0：完成节点 ID 化、720 上级主管、后台 security 异常请求面板（相对 1.0.0）
APP_AUTHOR = "胡绍楠"
VERSION_FILE = os.path.join(BASE_DIR, "version.json")


def _read_version_file() -> dict:
    """读 version.json；文件缺失/坏 JSON/非对象一律返回 {}，绝不抛出（验收要求）。"""
    try:
        # utf-8-sig：Windows PowerShell 5.1 的 Set-Content -Encoding utf8 会写 BOM，不能因此解析失败
        with open(VERSION_FILE, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _read_git_commit(version_meta: dict | None = None) -> str:
    """提交号：环境变量 APP_GIT_COMMIT > version.json 的 commit > unknown。"""
    env = (os.getenv("APP_GIT_COMMIT") or "").strip()
    if env:
        return env
    meta = version_meta if version_meta is not None else _read_version_file()
    commit = str(meta.get("commit") or "").strip()
    return commit or "unknown"


_VER_META = _read_version_file()
APP_VERSION = (os.getenv("APP_VERSION") or str(_VER_META.get("version") or "") or "1.1.0").strip() or "1.1.0"
APP_GIT_COMMIT = _read_git_commit(_VER_META)
DEPLOY_LOG_FILE = os.path.join(LOG_DIR, "deploy.jsonl")


def record_deploy(operator: str = "") -> dict:
    """R-09：追加一条发布记录到 logs/deploy.jsonl（时间/版本/提交号/操作人）。

    由 deploy.ps1 / reload.sh 重启成功后调用；写失败只吞掉（不阻断部署）。
    """
    entry = {
        "ts": _time.strftime("%Y-%m-%d %H:%M:%S"),
        "version": APP_VERSION,
        "commit": APP_GIT_COMMIT,
        "operator": (operator or os.getenv("USER") or os.getenv("USERNAME") or "unknown").strip(),
    }
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(DEPLOY_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass
    return entry

# 接口与后台鉴权 Token（留空则不校验）
API_AUTH_TOKEN = os.getenv("EXIT_PERMIT_API_TOKEN", "").strip()

# CORS 白名单。内置默认值 + .env 追加，二者叠加（不是覆盖）：
#   OA 有三个入口——域名 oa.jgtec.com.cn(=60.190.213.101)、外网 60.190.213.101、内网 192.168.70.66。
#   漏一个，从那个入口打开表单就会在浏览器报 CORS 错。
# 为什么要叠加：以前写的是 `os.getenv(...) or _CORS_DEFAULT`，.env 里只要填了
# 一个地址，默认值就整体作废，另外两个入口当场 403。改 .env 不该有这种连带伤害。
# 匹配只看主机名（忽略协议和端口）：http/https、加不加端口都算命中同一个主机。
_CORS_DEFAULT = (
    "http://oa.jgtec.com.cn,https://oa.jgtec.com.cn,"
    "http://60.190.213.101,https://60.190.213.101,"
    "http://192.168.70.66,https://192.168.70.66"
)
# 去重但保序，免得同一个主机出现两次
CORS_ORIGINS = list(
    dict.fromkeys(
        o.strip()
        for o in (_CORS_DEFAULT + "," + (os.getenv("EXIT_CORS_ORIGINS") or "")).split(",")
        if o.strip()
    )
)
# 仅调试：置 1 则反射任意 Origin
CORS_REFLECT_ANY = os.getenv("EXIT_CORS_REFLECT_ANY", "").strip() == "1"

# H5 访问签名/过期。EXIT_H5_HMAC_SECRET 留空 = 不签名
# EXIT_PAGE_TTL_SECONDS = 0（默认）= 只签名不过期：二维码印在纸质单上，
#   纸质单能挂多久，链接就得更久能扫；签名仍绑死单号，无法挪用到别的单。
# 填正数 = 带 e=过期秒戳，超时 403。
H5_HMAC_SECRET = os.getenv("EXIT_H5_HMAC_SECRET", "").strip()
H5_PAGE_TTL_SECONDS = _env_int("EXIT_PAGE_TTL_SECONDS", 0)

# 本地单页缓存有效期（秒）：超时强制重新查库，避免作废后旧页仍被扫出"有效"
CACHE_TTL_SECONDS = _env_int("EXIT_CACHE_TTL_SECONDS", 86400)

# 历史单页保留天数（P1-3）：mtime 超过 N 天的 data/www/spa/**/*.html 可在服务卡「清理过期」手动清理
SPA_CACHE_KEEP_DAYS = _env_int("EXIT_SPA_CACHE_KEEP_DAYS", 30)

# 反向代理可信层数：0 = 不信任 X-Forwarded-For
PROXY_FIX_COUNT = _env_int("EXIT_PROXY_FIX_COUNT", 0)

# 日志后台登录态签名密钥。留空则进程启动时随机生成（重启后需重新登录）
SECRET_KEY = os.getenv("EXIT_SECRET_KEY", "").strip()

# ---- 后台登录中心（auth_admin.py 用）----
# 内网免登录总开关：默认 0 = 保持旧策略（内网 IP 直通、公网要登录）。
# 置 1 = 所有来源都必须登录（哪怕内网办公网段有人也能进后台时用）。
ADMIN_REQUIRE_LOGIN = os.getenv("EXIT_ADMIN_REQUIRE_LOGIN", "0").strip() == "1"
# 登录态有效期（秒）：默认 8 小时；勾「记住我」时用 REMEMBER 天数（默认 7 天）。
ADMIN_SESSION_TTL_SECONDS = _env_int("EXIT_ADMIN_SESSION_TTL_SECONDS", 8 * 3600)
ADMIN_REMEMBER_DAYS = _env_int("EXIT_ADMIN_REMEMBER_DAYS", 7)
# 登录失败限流：同一 IP 在 LOGIN_WINDOW_SECONDS 窗口内失败满 LOGIN_MAX_FAILS 次，
# 锁定 LOGIN_LOCK_SECONDS 秒。窗口计数在进程内（与 /metrics 同口径限制）。
LOGIN_MAX_FAILS = _env_int("EXIT_LOGIN_MAX_FAILS", 5)
LOGIN_WINDOW_SECONDS = _env_int("EXIT_LOGIN_WINDOW_SECONDS", 600)
LOGIN_LOCK_SECONDS = _env_int("EXIT_LOGIN_LOCK_SECONDS", 600)


# ---- 告警与泛微 OA 消息通道（notify.py 用）----
# R-01：EXIT_OA_MSG_ENABLED=0（默认）时全部空发只记日志，便于本地自测
# 口径：泛微 E9 /api/ec/dev —— regist(appid+cpk)→applytoken(appid+secret RSA)→sendCustomMessageSingle
# URL 填 OA 根地址即可（自动补 /api/ec/dev/message/sendCustomMessageSingle），也可填完整消息接口地址
OA_MSG = {
    "enabled": os.getenv("EXIT_OA_MSG_ENABLED", "0").strip() == "1",
    "url": os.getenv("EXIT_OA_MSG_URL", "").strip(),
    "token_url": os.getenv("EXIT_OA_MSG_TOKEN_URL", "").strip(),   # 可空：空则用 url 的 scheme://host[:port]
    "appid": os.getenv("EXIT_OA_MSG_APPID", "").strip(),           # OA 库 ECOLOGY_BIZ_EC 里的 appid
    "cpk": os.getenv("EXIT_OA_MSG_CPK", "").strip(),               # 注册用，官方不校验，缺省 "123"
    "code": os.getenv("EXIT_OA_MSG_CODE", "").strip(),             # OA 后台「消息来源」code
    "sender": os.getenv("EXIT_OA_MSG_SENDER", "").strip(),         # 创建人 creater：OA 系统 id / 登录名 / 编号 / 姓名
    "receivers": [x.strip() for x in (os.getenv("EXIT_OA_MSG_RECEIVERS") or "").split(",") if x.strip()],
    "timeout": max(1, _env_int("EXIT_OA_MSG_TIMEOUT", 3)),
    "token_ttl": max(300, _env_int("EXIT_OA_MSG_TOKEN_TTL", 1800)),
}
OA_MSG_ENABLED = OA_MSG["enabled"]
# 备用 Webhook（企业微信/钉钉群机器人）：不填不发；OA 发送失败时也用它兜底
ALERT_WEBHOOK_URL = os.getenv("EXIT_ALERT_WEBHOOK_URL", "").strip()
# R-02：连续失败 N 次触发、连续成功 N 次恢复、同服务冷却期内不重复提醒
ALERT_FAIL_THRESHOLD = max(1, _env_int("EXIT_ALERT_FAIL_THRESHOLD", 2))
ALERT_RECOVER_THRESHOLD = max(1, _env_int("EXIT_ALERT_RECOVER_THRESHOLD", 2))
ALERT_COOLDOWN_SECONDS = max(0, _env_int("EXIT_ALERT_COOLDOWN_SECONDS", 1800))
# R-03：每日巡检摘要推送时刻（HH:MM，留空=不发日报）；当天首轮探针在此时刻之后才推送
PROBE_DAILY_SUMMARY_AT = os.getenv("EXIT_PROBE_DAILY_SUMMARY_AT", "08:30").strip()
# 运维总开关（一键隔离）：0 时探针/告警/OA推送/宿主机监控全部跳过，业务 API 不受影响；
# 部署后若运维链路出现意外问题，置 0 即可让所有运维副作用立即失效，无需回滚代码
OPS_ENABLED = os.getenv("EXIT_OPS_ENABLED", "1").strip() != "0"

# ---- R-11：告警配置界面化（只允许读写以下白名单键；口令/数据库/HMAC 等键永不暴露）----
ALERT_ENV_KEYS = (
    "EXIT_OA_MSG_ENABLED",
    "EXIT_OA_MSG_RECEIVERS",
    "EXIT_ALERT_FAIL_THRESHOLD",
    "EXIT_ALERT_RECOVER_THRESHOLD",
    "EXIT_ALERT_COOLDOWN_SECONDS",
    "EXIT_ALERT_WEBHOOK_URL",
)

_ALERT_INT_KEYS = {
    "EXIT_ALERT_FAIL_THRESHOLD": ("ALERT_FAIL_THRESHOLD", 1, 1000),
    "EXIT_ALERT_RECOVER_THRESHOLD": ("ALERT_RECOVER_THRESHOLD", 1, 1000),
    "EXIT_ALERT_COOLDOWN_SECONDS": ("ALERT_COOLDOWN_SECONDS", 0, 604800),
}


def write_env_keys(updates: dict) -> tuple:
    """R-11：把白名单键写回 .env（其余行原样保留，原子替换）。返回 (ok, 错误说明)。

    只认 ALERT_ENV_KEYS，口令/数据库/HMAC 等键一律拒绝写入——
    这是白名单不是黑名单，新增可改项只能改 ALERT_ENV_KEYS 这一处。
    """
    bad = [k for k in updates if k not in ALERT_ENV_KEYS]
    if bad:
        return False, "不允许写入非白名单键：" + ",".join(bad)
    for k, v in updates.items():
        if any(c in str(v) for c in "\r\n"):
            return False, f"{k} 的值不能包含换行"
    path = _ENV_FILE
    try:
        # 按原始字节逐行保留各自的换行符（.env 常是 CRLF/LF 混排），只替换命中的键所在行，
        # 其余行一个字节都不动 —— 否则保存一次就把整个文件的 diff 刷红。
        raw_lines = []
        eol = "\n"
        if os.path.isfile(path):
            with open(path, "rb") as fb:
                raw = fb.read()
            eol = "\r\n" if b"\r\n" in raw else "\n"
            raw_lines = raw.splitlines(keepends=True)
        out, seen = [], set()
        for rb in raw_lines:
            text = rb.decode("utf-8")
            line = text.rstrip("\r\n")
            ending = text[len(line):]
            s = line.strip()
            key = s.split("=", 1)[0].strip() if (s and not s.startswith("#") and "=" in s) else ""
            if key in updates:
                if key in seen:      # 重复键收敛为一条
                    continue
                out.append(f"{key}={updates[key]}{ending or eol}")
                seen.add(key)
            else:
                out.append(text)
        body = "".join(out)
        if body and not body.endswith(("\n", "\r")):
            body += eol
        for k in updates:
            if k not in seen:
                body += f"{k}={updates[k]}{eol}"
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return True, ""
    except OSError as e:
        return False, f"写入 {path} 失败：{type(e).__name__}"


def apply_alert_env(updates: dict) -> None:
    """把已写入的白名单值热更新到当前进程（重启后 .env 依然生效）。

    只动白名单键对应的内存配置，不碰数据库/口令/HMAC 等。
    """
    global OA_MSG_ENABLED, ALERT_WEBHOOK_URL, ALERT_FAIL_THRESHOLD
    global ALERT_RECOVER_THRESHOLD, ALERT_COOLDOWN_SECONDS
    if "EXIT_OA_MSG_ENABLED" in updates:
        OA_MSG_ENABLED = updates["EXIT_OA_MSG_ENABLED"] == "1"
        OA_MSG["enabled"] = OA_MSG_ENABLED
    if "EXIT_OA_MSG_RECEIVERS" in updates:
        OA_MSG["receivers"] = [x.strip() for x in updates["EXIT_OA_MSG_RECEIVERS"].split(",") if x.strip()]
    if "EXIT_ALERT_WEBHOOK_URL" in updates:
        ALERT_WEBHOOK_URL = updates["EXIT_ALERT_WEBHOOK_URL"]
    for key, (attr, lo, hi) in _ALERT_INT_KEYS.items():
        if key not in updates:
            continue
        try:
            val = int(str(updates[key]).strip())
        except (TypeError, ValueError):
            continue
        globals()[attr] = max(lo, min(hi, val))

# 明显是模板占位符、不能当成真实值
_PLACEHOLDERS = {"请填写", "changeme", "change_me", "your_password", "<password>", "todo"}


def _is_placeholder(value: str) -> bool:
    """判断密码是否仍是模板占位符（如「请填写」），这类值必然登录失败。"""
    return value.strip().lower() in _PLACEHOLDERS or value.strip().startswith("请填写")


def check_db_config() -> str:
    """启动自检：返回空串表示配置齐全，否则返回错误说明。

    空密码或沿用模板占位符是 18456(Login failed) 最常见的原因，
    提前拦住比请求时抛 500 更好排查。
    """
    pwd = SQLSERVER_CONFIG["password"]
    if not pwd or _is_placeholder(pwd):
        reason = "未设置" if not pwd else f"仍是模板占位符「{pwd}」"
        return (
            f"OA_DB_PASSWORD {reason}（来源：{_ENV_FILE} 与环境变量）。\n"
            f"  请编辑 {_ENV_FILE}，把 OA_DB_PASSWORD= 改成只读账号 "
            f"{SQLSERVER_CONFIG['user']} 的真实密码。\n"
            f"  目标库：{SQLSERVER_CONFIG['server']}:{SQLSERVER_CONFIG['port']}"
            f"/{SQLSERVER_CONFIG['database']}"
        )
    return ""

if __name__ == "__main__":
    # 部署脚本调用：python config.py record-deploy [operator]
    import sys as _sys
    if len(_sys.argv) >= 2 and _sys.argv[1] == "record-deploy":
        _op = _sys.argv[2] if len(_sys.argv) > 2 else ""
        print(json.dumps(record_deploy(_op), ensure_ascii=False))
