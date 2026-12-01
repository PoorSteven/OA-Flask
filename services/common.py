import hashlib
import json
import os
import re


def calc_doc_fingerprint(doc_data: dict) -> str:
    ignored_keys = {"generatedAt", "snapshotAt"}
    payload = {k: v for k, v in doc_data.items() if k not in ignored_keys}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.md5(raw).hexdigest()


def extract_existing_fingerprint(file_path: str) -> str:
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
    with open(file_path, "r", encoding="utf-8") as f:
        return f.read()


def format_display_path(file_path: str) -> str:
    return os.path.abspath(file_path).replace("\\", "/")


def generate_or_read_page(req_id: str, output_dir: str, url_prefix: str, query_fn, render_fn) -> dict:
    doc_data = query_fn(req_id)
    new_hash = calc_doc_fingerprint(doc_data)

    os.makedirs(output_dir, exist_ok=True)
    file_path = os.path.join(output_dir, f"{req_id}.html")
    display_file = format_display_path(file_path)

    file_exists = os.path.isfile(file_path)
    old_hash = extract_existing_fingerprint(file_path) if file_exists else ""

    if file_exists and old_hash and old_hash == new_hash:
        existing_html = read_html_file(file_path)
        return {
            "code": 200,
            "msg": "本地单页已存在且指纹一致，直接读取现有单页",
            "action": "read_existing",
            "fileExists": True,
            "requestid": req_id,
            "hash": new_hash,
            "file": display_file,
            "url": f"{url_prefix}/{req_id}.html",
            "htmlLength": len(existing_html),
        }

    html_str = render_fn(doc_data, data_hash=new_hash)
    with open(file_path, "w", encoding="utf-8") as f:
        f.write(html_str)

    saved_html = read_html_file(file_path)
    reason = "本地单页不存在，已生成新版本并读取" if not file_exists else "指纹已变更，已覆盖旧单页并读取"
    return {
        "code": 200,
        "msg": reason,
        "action": "overwrite_and_read",
        "fileExists": file_exists,
        "requestid": req_id,
        "hash": new_hash,
        "file": display_file,
        "url": f"{url_prefix}/{req_id}.html",
        "htmlLength": len(saved_html),
    }