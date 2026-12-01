"""AI 生成图片识别接口。

POST /api/ai-detect
  - multipart/form-data 字段 file（推荐，图片平台上传流程直接对接）
  - 或原始二进制 body + Content-Type: image/*（内部批处理/管道更省事）
返回 verdict / tag / confidence / label_stripped / evidence / sha256

不做 URL 入参：服务端主动下载外部 URL 是 SSRF 面，调用方自己取字节更干净。
ponytail: 单张同步识别，不做队列。等单机扛不住再上 Celery；
批次由调用方并发即可，接口本身无状态、可水平扩。
"""

from __future__ import annotations

from flask import Blueprint, request, jsonify

from services.ai_probe import analyze_bytes, ALLOWED_MIME, MAX_BYTES

ai_bp = Blueprint("ai_detect", __name__)


@ai_bp.route("/api/ai-detect", methods=["POST"])
def ai_detect():
    token = request.headers.get("X-Api-Token")
    import os
    expect = os.environ.get("AI_DETECT_TOKEN")
    if expect and token != expect:
        return jsonify({"error": "unauthorized"}), 401

    mime = "image/png"
    f = request.files.get("file")
    if f is not None:
        data = f.read(MAX_BYTES + 1)
        mime = (f.mimetype or "").lower() or "image/png"
    else:
        data = request.get_data(cache=False)
        mime = (request.mimetype or "").split(";")[0].lower()

    if not data:
        return jsonify({"error": "empty_body"}), 400
    if len(data) > MAX_BYTES:
        return jsonify({"error": "file_too_large", "max_bytes": MAX_BYTES}), 413
    if mime not in ALLOWED_MIME:
        return jsonify({"error": "unsupported_media_type", "mime": mime,
                        "allowed": sorted(ALLOWED_MIME)}), 415

    try:
        return jsonify(analyze_bytes(data, mime))
    except Exception as e:  # 识别失败不能把上传流程拖死
        return jsonify({"error": "analysis_failed", "detail": type(e).__name__}), 500
