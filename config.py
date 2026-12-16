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

# 时区钉死为东八区：容器/服务器常是 UTC，datetime.now() 会整体差 8 小时，
# 日志和页面上的时间是给门卫看的，差 8 小时等于没法用。
# 想换时区在 .env 写 APP_TZ=Asia/Tokyo，不要改系统 TZ。
# tzset 在 Windows 上不存在，跳过（Windows 自带本地时区，不依赖 TZ）。
os.environ["TZ"] = os.getenv("APP_TZ") or "Asia/Shanghai"
if hasattr(_time, "tzset"):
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

# H5 对外访问的站点根地址，例如 http://192.168.70.49:5000
# 留空 = 接口只返回相对路径 /spa/H5/exit/xxx.html（OA 侧需自己拼域名）
# 填写 = 接口直接返回完整 URL，OA 拿到即可生成二维码，不用再拼
PUBLIC_BASE_URL = (os.getenv("EXIT_PUBLIC_BASE_URL") or "").strip().rstrip("/")

# 日志配置
LOG_DIR = os.path.normpath(os.path.join(BASE_DIR, "logs"))
ACCESS_LOG_FILE = os.path.join(LOG_DIR, "api_access.jsonl")
MAX_LOG_BYTES = int(os.getenv("LOG_MAX_BYTES") or 20 * 1024 * 1024)  # 默认 20MB 轮转
LOG_KEEP_COUNT = int(os.getenv("LOG_KEEP_COUNT") or 10)  # 轮转后保留的历史文件数
# 进程日志（含异常堆栈）级别。排障时设 DEBUG，平时 INFO
LOG_LEVEL = (os.getenv("LOG_LEVEL") or "INFO").strip().upper()

# 单次请求体上限（字节），默认 32MB。挡住"一个超大 POST 吃光 worker 内存"。
# AI 识别接口自己限 20MB 图片，这里是所有路由的总闸。
MAX_CONTENT_LENGTH = int(os.getenv("EXIT_MAX_CONTENT_LENGTH") or 32 * 1024 * 1024)

# 数据库配置（优先读环境变量）
# user 默认用只读账号 oaflask：本服务只做 SELECT，用 sa 等于把写权限挂在网上
SQLSERVER_CONFIG = {
    "server": os.getenv("OA_DB_SERVER", "192.168.70.65"),
    "port": int(os.getenv("OA_DB_PORT", "1433")),
    "user": os.getenv("OA_DB_USER", "oaflask"),
    "password": os.getenv("OA_DB_PASSWORD", ""),  # 必填：只从 .env/环境变量读，不写死
    "database": os.getenv("OA_DB_NAME", "ecology"),
    # "timeout":os.getenv("OA_DB_timeout", "10"),
    "charset": os.getenv("OA_DB_CHARSET", "cp936"),
}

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
H5_PAGE_TTL_SECONDS = int(os.getenv("EXIT_PAGE_TTL_SECONDS") or 0)

# 本地单页缓存有效期（秒）：超时强制重新查库，避免作废后旧页仍被扫出"有效"
CACHE_TTL_SECONDS = int(os.getenv("EXIT_CACHE_TTL_SECONDS") or 86400)

# 反向代理可信层数：0 = 不信任 X-Forwarded-For
PROXY_FIX_COUNT = int(os.getenv("EXIT_PROXY_FIX_COUNT") or 0)

# 日志后台登录态签名密钥。留空则进程启动时随机生成（重启后需重新登录）
SECRET_KEY = os.getenv("EXIT_SECRET_KEY", "").strip()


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