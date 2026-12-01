import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# 路径配置（生产环境可通过环境变量 SPA_ROOT_DIR 覆盖）
SPA_ROOT_DIR = os.path.normpath(
    os.getenv("SPA_ROOT_DIR") or os.path.join(BASE_DIR, "data", "www", "spa")
)

EXIT_OUTPUT_DIR = os.path.normpath(os.path.join(SPA_ROOT_DIR, "H5", "exit"))
EXIT_PUBLIC_URL_PREFIX = "/spa/H5/exit"

TEMP_EXIT_OUTPUT_DIR = os.path.normpath(os.path.join(SPA_ROOT_DIR, "H5", "temp-exit"))
TEMP_EXIT_PUBLIC_URL_PREFIX = "/spa/H5/temp-exit"

# 日志配置
LOG_DIR = os.path.normpath(os.path.join(BASE_DIR, "logs"))
ACCESS_LOG_FILE = os.path.join(LOG_DIR, "api_access.jsonl")
MAX_LOG_BYTES = 20 * 1024 * 1024  # 20MB 轮转

# 数据库配置（优先读环境变量）
SQLSERVER_CONFIG = {
    "server": os.getenv("OA_DB_SERVER", "192.168.70.65"),
    "port": int(os.getenv("OA_DB_PORT", "1433")),
    "user": os.getenv("OA_DB_USER", "sa"),
    "password": os.getenv("OA_DB_PASSWORD", ""),  # 必填：不要把真实密码写进仓库
    "database": os.getenv("OA_DB_NAME", "ecology"),
    "charset": os.getenv("OA_DB_CHARSET", "cp936"),
}

# 接口与后台鉴权 Token（留空则不校验）
API_AUTH_TOKEN = os.getenv("EXIT_PERMIT_API_TOKEN", "").strip()