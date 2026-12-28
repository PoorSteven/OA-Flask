import hashlib
import hmac
import json
import os
import re
import threading
import time
import uuid

from config import H5_HMAC_SECRET, H5_PAGE_TTL_SECONDS, CACHE_TTL_SECONDS, PUBLIC_BASE_URL


def text(val) -> str:
    """安全取值转文本，三个流程统一走这里。

    不能用 `str(val or "").strip()`：数量等数值字段为 0 时会被吞成空串，
    门卫看到的是「—」而不是「0」。
    """
    return "" if val is None else str(val).strip()


def safe_compare(a: str, b: str) -> bool:
    """常量时间比较，且不对非 ASCII 崩溃。

    hmac.compare_digest 传 str 时只接受 ASCII，一个中文 Token 头就会抛
    TypeError → 500 + 堆栈。统一按 UTF-8 字节比较，既保持恒定时间又安全。
    """
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


# 模板里留的唯一占位。生成时整段替换成真数据岛，模板本身不含任何 Python 拼接
DATA_ISLAND_PLACEHOLDER = '<script type="application/json" id="doc-data">null</script>'


def make_h5_builder(template_file: str):
    """按模板路径造一个 build(doc_data, data_hash) 函数，三个流程共用同一套注入逻辑。

    只把 JSON 塞进数据岛，不往 HTML 里拼业务字段（防存储型 XSS）。
    """

    def build(doc_data: dict, data_hash: str = "") -> str:
        """把业务数据注入模板的数据岛，返回完整 HTML。

        data_hash 会写成两处：头部注释（供下次比对）和 token 字段（724 页显示核验码）。
        `</` 转义为 `<\\/` 防止备注里出现 `</script>` 提前闭合数据岛。
        """
        # token 即页面核验码（724 模板会显示前 12 位）。注入发生在这里，
        # 不参与 calc_doc_fingerprint，所以不影响缓存判重。
        doc = dict(doc_data, token=data_hash or "")
        data_json = json.dumps(doc, ensure_ascii=False).replace("</", "<\\/")
        with open(template_file, "r", encoding="utf-8") as f:
            html = f.read()
        if DATA_ISLAND_PLACEHOLDER not in html:
            raise RuntimeError(f"模板缺少数据岛占位: {template_file}")

        island = f'<script type="application/json" id="doc-data">{data_json}</script>'
        prefix = f"<!-- DATA_HASH: {data_hash} -->\n" if data_hash else ""
        return prefix + html.replace(DATA_ISLAND_PLACEHOLDER, island, 1)

    return build


def calc_doc_fingerprint(doc_data: dict) -> str:
    """对渲染数据算指纹，用于判断"数据是否变了"。

    只对业务字段算，剔除 snapshotAt（每次查库都会变，留着等于永远不同）；
    键排序后再序列化，保证同样的数据得到同样的哈希。
    """
    ignored_keys = {"generatedAt", "snapshotAt"}
    payload = {k: v for k, v in doc_data.items() if k not in ignored_keys}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.md5(raw).hexdigest()


def extract_existing_fingerprint(file_path: str) -> str:
    """从已生成页面的头部注释里取指纹；文件不存在或没这段注释都返回空串。"""
    if not os.path.isfile(file_path):
        return ""
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            head = f.read(300)
        m = re.search(r"<!--\s*DATA_HASH:\s*([a-f0-9]{32})\s*-->", head)
        return m.group(1) if m else ""
    except Exception:
        return ""


def read_html_file(file_path: str) -> str:
    """读已落盘的页面（统一 utf-8，与写入一致）。"""
    with open(file_path, "r", encoding="utf-8") as f:
        return f.read()


def format_display_path(file_path: str) -> str:
    """转成日志/返回值里的展示路径：绝对路径 + 正斜杠（Windows 下也好看）。"""
    return os.path.abspath(file_path).replace("\\", "/")


# ---------------- H5 访问签名 / 过期 ----------------

def sign_page(req_id: str, exp: int) -> str:
    """签名串 = '{requestid}.{exp}'，HMAC-SHA256 十六进制前 16 位。

    exp=0 表示「不过期」（二维码印在纸质单上，单位寿命多长就得能扫多久），
    签名仍绑死单号，转发到别的单号上依旧无效。
    """
    msg = f"{req_id}.{exp}".encode("utf-8")
    return hmac.new(H5_HMAC_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:16]


def make_page_url(url_prefix: str, req_id: str) -> str:
    """未配置密钥时返回裸 URL（旧行为，永不过期）；
    配置了密钥则附带 s=签名；EXIT_PAGE_TTL_SECONDS>0 时再带 e=过期时间。
    配了 EXIT_PUBLIC_BASE_URL 则返回绝对地址，OA 无需再拼域名。
    """
    base = f"{url_prefix}/{req_id}.html"
    if H5_HMAC_SECRET:
        if H5_PAGE_TTL_SECONDS > 0:
            exp = int(time.time()) + H5_PAGE_TTL_SECONDS
            base = f"{base}?e={exp}&s={sign_page(req_id, exp)}"
        else:
            base = f"{base}?s={sign_page(req_id, 0)}"
    return f"{PUBLIC_BASE_URL}{base}" if PUBLIC_BASE_URL else base


def verify_page_token(req_id: str, exp: str, sig: str) -> tuple:
    """返回 (ok, reason)。未配置密钥时直接放行。

    e 可缺省（=永不过期），但签名里绑了 exp 值，所以带过期签名的 URL
    不能靠删掉 e 来绕过过期检查。
    """
    if not H5_HMAC_SECRET:
        return True, ""
    if not sig:
        return False, "缺少签名参数"
    exp_int = 0
    if exp:
        try:
            exp_int = int(exp)
        except ValueError:
            return False, "签名参数格式错误"
    if not safe_compare(sig, sign_page(req_id, exp_int)):
        return False, "签名校验失败"
    if exp_int and time.time() > exp_int:
        return False, "链接已过期"
    return True, ""


# ---------------- 页面生成与缓存 ----------------

# 按文件路径的生成锁：同一张单被 OA 连环重试/双击触发时，只让一个请求查库+写盘，
# 其余在锁上等一下再走缓存读——避免 4 个 worker 各查一次库、各写一遍 tmp 文件。
_path_locks = {}
_path_locks_guard = threading.Lock()


def _lock_for(file_path: str) -> threading.Lock:
    with _path_locks_guard:
        lk = _path_locks.get(file_path)
        if lk is None:
            lk = threading.Lock()
            _path_locks[file_path] = lk
        return lk


def _atomic_write(file_path: str, html_str: str) -> None:
    """tmp + os.replace：避免并发/异常时门卫扫到半截 HTML。

    tmp 名带 uuid4 后缀：多进程同 pid 极不可能，但多线程同进程同 pid 是常态，
    旧命名（只拼 pid）在同进程并发写同一文件时会互相覆盖 tmp。
    """
    tmp = f"{file_path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(html_str)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, file_path)


def generate_or_read_page(req_id: str, output_dir: str, url_prefix: str, query_fn, render_fn) -> dict:
    """核心入口：每次先查库比对指纹，一致才复用缓存页，不一致立即重渲染覆盖。

    决策顺序（改动这里务必同步 MANUAL 第 5 章）：
      1. 先查库 → 算指纹。
      2. 文件存在、mtime 在 CACHE_TTL_SECONDS 内、且旧指纹 == 新指纹 → 直接读缓存。
      3. 否则渲染 → 原子写盘覆盖。
    这样审批节点变化/表单修改后，下次请求立刻看到最新状态（不等 24h TTL）。
    数据库不可用时抛 DbError；已生成的静态页仍可经 /spa/ 直接访问（不经过这里）。
    返回值里的 action 只有 read_existing 和 overwrite_and_read 两种。
    """
    os.makedirs(output_dir, exist_ok=True)
    file_path = os.path.join(output_dir, f"{req_id}.html")
    display_file = format_display_path(file_path)
    page_url = make_page_url(url_prefix, req_id)

    # 并发合并：同一文件的生成串行化。锁只是进程内（gunicorn 多 worker 之间不互斥），
    # 但 OA 的连环重试多半落在同一 worker 上重复打，这里先收掉最常见的那部分；
    # 跨进程的原子性靠 _atomic_write 的 tmp+replace 保证（读者永远读到完整文件）。
    with _lock_for(file_path):
        return _generate_or_read_page_locked(req_id, file_path, display_file, page_url, url_prefix, query_fn, render_fn)


def _generate_or_read_page_locked(req_id, file_path, display_file, page_url, url_prefix, query_fn, render_fn) -> dict:
    """generate_or_read_page 的锁内实现，单独拆出是为了让外层只管拿锁。"""

    file_exists = os.path.isfile(file_path)

    # 每次都先查库：审批流转/表单修改后，缓存页必须能立刻跟上。
    # 旧实现 TTL 内直接返回旧页（不查库），导致财务审批完扫码仍是「审批中」。
    doc_data = query_fn(req_id)
    new_hash = calc_doc_fingerprint(doc_data)
    old_hash = extract_existing_fingerprint(file_path) if file_exists else ""

    fresh = False
    if file_exists and CACHE_TTL_SECONDS > 0:
        try:
            fresh = (time.time() - os.path.getmtime(file_path)) < CACHE_TTL_SECONDS
        except OSError:
            fresh = False

    # 指纹一致且仍在 TTL 内：数据没变，直接读文件，不重渲染不写盘
    if file_exists and fresh and old_hash and old_hash == new_hash:
        existing_html = read_html_file(file_path)
        return {
            "code": 200,
            "msg": "单页与数据库一致，直接读取缓存",
            "action": "read_existing",
            "fileExists": True,
            "requestid": req_id,
            "hash": old_hash,
            "file": display_file,
            "url": page_url,
            "htmlLength": len(existing_html),
        }

    html_str = render_fn(doc_data, data_hash=new_hash)
    _atomic_write(file_path, html_str)

    saved_html = read_html_file(file_path)
    if not file_exists:
        reason = "本地单页不存在，已生成新版本并读取"
    elif old_hash != new_hash:
        reason = "数据库数据已变更，已覆盖旧单页并读取"
    else:
        reason = "缓存已过期，已重新查库覆盖并读取"
    return {
        "code": 200,
        "msg": reason,
        "action": "overwrite_and_read",
        "fileExists": file_exists,
        "requestid": req_id,
        "hash": new_hash,
        "file": display_file,
        "url": page_url,
        "htmlLength": len(saved_html),
    }
