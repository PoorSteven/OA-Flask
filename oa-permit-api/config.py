import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


# ---- 路径 ----
SPA_ROOT_DIR = os.path.normpath(
    os.getenv("SPA_ROOT_DIR") or os.path.join(BASE_DIR, "data", "www", "spa")
)
EXIT_OUTPUT_DIR = os.path.normpath(os.path.join(SPA_ROOT_DIR, "H5", "exit"))
EXIT_PUBLIC_URL_PREFIX = "/spa/H5/exit"
TEMP_EXIT_OUTPUT_DIR = os.path.normpath(os.path.join(SPA_ROOT_DIR, "H5", "temp-exit"))
TEMP_EXIT_PUBLIC_URL_PREFIX = "/spa/H5/temp-exit"

# ---- 日志 ----
LOG_DIR = os.path.normpath(os.path.join(BASE_DIR, "logs"))
ACCESS_LOG_FILE = os.path.join(LOG_DIR, "api_access.jsonl")
MAX_LOG_BYTES = _env_int("LOG_MAX_BYTES", 20 * 1024 * 1024)  # 20MB
LOG_KEEP_COUNT = _env_int("LOG_KEEP_COUNT", 10)  # 轮转文件保留数

# ---- 数据库（优先环境变量，无默认值防误连）----
SQLSERVER_CONFIG = {
    "server": os.getenv("OA_DB_SERVER", "192.168.70.65"),
    "port": _env_int("OA_DB_PORT", 1433),
    "user": os.getenv("OA_DB_USER", "sa"),
    "password": os.getenv("OA_DB_PASSWORD", ""),
    "database": os.getenv("OA_DB_NAME", "ecology"),
    "charset": os.getenv("OA_DB_CHARSET", "cp936"),
}

# ---- 接口鉴权（内容不保密时默认关闭；置为非空即开启，采用 fail-closed）----
API_AUTH_TOKEN = os.getenv("EXIT_PERMIT_API_TOKEN", "").strip()

# ---- H5 访问签名 / 过期（可选）----
# HMAC_SECRET 为空 => 不签名、永不过期（沿用旧行为）
# HMAC_SECRET 非空 => 生成的 URL 带 e(过期时间戳) + s(签名)，过期后 403
HMAC_SECRET = os.getenv("EXIT_H5_HMAC_SECRET", "").strip()
PAGE_TTL_SECONDS = _env_int("EXIT_PAGE_TTL_SECONDS", 86400)  # 默认 24h

# ---- 本地单页缓存有效期：超过该秒数即使指纹一致也重新查库 ----
CACHE_TTL_SECONDS = _env_int("EXIT_CACHE_TTL_SECONDS", 86400)

# ---- CORS 白名单：逗号分隔；为空则不输出 CORS 头（同源部署推荐）----
CORS_ORIGINS = {
    o.strip() for o in os.getenv("EXIT_CORS_ORIGINS", "").split(",") if o.strip()
}

# ---- 反向代理：可信代理层数。0 表示不信任 X-Forwarded-For ----
PROXY_FIX_COUNT = _env_int("EXIT_PROXY_FIX_COUNT", 0)

# ---- 是否允许反射任意 Origin（仅调试用，生产保持 0）----
CORS_REFLECT_ANY = os.getenv("EXIT_CORS_REFLECT_ANY", "").strip() == "1"
