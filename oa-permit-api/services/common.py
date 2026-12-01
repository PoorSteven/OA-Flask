import hashlib
import hmac
import json
import os
import re
import time

from config import (
    HMAC_SECRET,
    PAGE_TTL_SECONDS,
    CACHE_TTL_SECONDS,
)

_HASH_RE = re.compile(r"<!--\s*DATA_HASH:\s*([a-f0-9]{32})\s*-->")


def calc_doc_fingerprint(doc_data: dict) -> str:
    ignored = {"generatedAt", "snapshotAt"}
    payload = {k: v for k, v in doc_data.items() if k not in ignored}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.md5(raw).hexdigest()


def extract_existing_fingerprint(file_path: str) -> str:
    if not os.path.isfile(file_path):
        return ""
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            head = f.read(300)
        m = _HASH_RE.search(head)
        return m.group(1) if m else ""
    except Exception:
        return ""


def _cache_fresh(file_path: str, now: float) -> bool:
    """文件未超过 TTL 才算新鲜；超时则强制重新查库（应对作废/变更）。"""
    try:
        return (now - os.path.getmtime(file_path)) < CACHE_TTL_SECONDS
    except OSError:
        return False


def read_html_file(file_path: str) -> str:
    with open(file_path, "r", encoding="utf-8") as f:
        return f.read()


def format_display_path(file_path: str) -> str:
    return os.path.abspath(file_path).replace("\\", "/")


# ---- H5 访问签名（可选）----

def _sign(req_id: str, exp: int) -> str:
    msg = f"{req_id}.{exp}".encode("utf-8")
    return hmac.new(HMAC_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:16]


def make_page_url(url_prefix: str, req_id: str) -> str:
    """HMAC_SECRET 为空时返回无签名 URL（沿用旧行为）。"""
    base = f"{url_prefix}/{req_id}.html"
    if not HMAC_SECRET:
        return base
    exp = int(time.time()) + PAGE_TTL_SECONDS
    return f"{base}?e={exp}&s={_sign(req_id, exp)}"


def verify_page_url(req_id: str, exp: str, sig: str) -> bool:
    """HMAC_SECRET 为空时不校验；否则校验过期时间与签名。"""
    if not HMAC_SECRET:
        return True
    try:
        exp_i = int(exp)
    except (TypeError, ValueError):
        return False
    if int(time.time()) > exp_i:
        return False
    expected = _sign(req_id, exp_i)
    return hmac.compare_digest(expected, sig or "")


def generate_or_read_page(req_id: str, output_dir: str, url_prefix: str, query_fn, render_fn) -> dict:
    doc_data = query_fn(req_id)  # 查不到单据时由 query_fn 抛 LookupError
    new_hash = calc_doc_fingerprint(doc_data)

    os.makedirs(output_dir, exist_ok=True)
    file_path = os.path.join(output_dir, f"{req_id}.html")
    now = time.time()

    file_exists = os.path.isfile(file_path)
    old_hash = extract_existing_fingerprint(file_path) if file_exists else ""
    fresh = _cache_fresh(file_path, now) if file_exists else False

    if file_exists and fresh and old_hash and old_hash == new_hash:
        existing_html = read_html_file(file_path)
        return _result("read_existing", "指纹一致且在缓存有效期内，直接读取现有单页",
                       req_id, new_hash, file_path, url_prefix, existing_html)

    html_str = render_fn(doc_data, data_hash=new_hash)

    # 原子写入：先写临时文件再 os.replace，避免并发/中断产生半截 HTML
    tmp_path = f"{file_path}.{os.getpid()}.{int(now * 1000)}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(html_str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, file_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    saved_html = read_html_file(file_path)
    reason = ("本地单页不存在，已生成新版本" if not file_exists else
              ("缓存已过期，已重新查库并覆盖" if not fresh else "指纹已变更，已覆盖旧单页"))
    return _result("overwrite_and_read", reason, req_id, new_hash, file_path, url_prefix, saved_html)


def _result(action, msg, req_id, new_hash, file_path, url_prefix, html):
    return {
        "code": 200,
        "msg": msg,
        "action": action,
        "fileExists": True,
        "requestid": req_id,
        "hash": new_hash,
        "file": format_display_path(file_path),
        "url": make_page_url(url_prefix, req_id),
        "htmlLength": len(html),
    }
