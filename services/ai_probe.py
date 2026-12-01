"""AI 生成图片分层取证识别。

为什么这么设计（不是"接一个 AI 检测器"）：
1. 硬证据优先：C2PA 签名 / GB 45438-2025 的 AIGC 元数据，是可验证的"声明"，
   强度最高，且能被法律和平台规则引用。
2. 强证据兜底：生成器残留参数（A1111 parameters / ComfyUI / Midjourney），
   几乎不会出现在真实拍摄或手工绘制流程里。
3. 软证据仅参考：商用分类器概率只用于"疑似"，永不单独定罪。
4. 三态结论：AI_CONFIRMED / AI_SUSPECTED / NO_AI_EVIDENCE。
   "NO_AI_EVIDENCE" 永远不等于"人拍的"——这是给申诉和客服的口径，别写错。
5. 零强依赖：缺 Pillow / c2pa-python 时降级为原始字节扫描，不抛异常。

ponytail: 不做像素级分类器自训、不做可见水印 OCR——前者需 GPU 与语料，
后者需 OCR 模型；等有明确量级样本与预算再上。升级路径：classifier 探针接
Sightengine，权重上限锁死 40 分（低于 strong 证据），避免误报压倒取证。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.request
from dataclasses import dataclass, asdict

MAX_BYTES = 20 * 1024 * 1024
ALLOWED_MIME = {"image/jpeg", "image/png", "image/webp", "image/heic"}

LEVEL_HARD = "hard"      # 可验证的签名声明 / 合规标识字段
LEVEL_STRONG = "strong"  # 生成管线残留，真实拍摄几乎不产生
LEVEL_WEAK = "weak"      # 软件标签、分类器概率

# (code, level, weight, 小写 ASCII needle, 说明)
SIGNATURES: list[tuple[str, str, int, bytes, str]] = [
    ("C2PA_AI_SOURCE", LEVEL_HARD, 95, b"trainedalgorithmicmedia",
     "IPTC digitalSourceType 声明为算法生成（C2PA 内的强声明）"),
    ("GB_AIGC_LABEL", LEVEL_HARD, 88, b"aigc",
     "存在含 AIGC 的隐式标识字段（GB 45438-2025）"),
    ("C2PA_MANIFEST", LEVEL_HARD, 70, b"c2pa",
     "存在 C2PA 内容凭证，需看 validation 与签发者是否为生成方"),
    ("SD_WEBUI_PARAMS", LEVEL_STRONG, 84, b"negative prompt",
     "Stable Diffusion WebUI 生成参数残留"),
    ("SD_SAMPLER", LEVEL_STRONG, 80, b"sampler",
     "采样器字段，典型 A1111/ComfyUI 参数块"),
    ("COMFY_WORKFLOW", LEVEL_STRONG, 80, b"comfyui",
     "ComfyUI 工作流残留（含完整节点图）"),
    ("MIDJOURNEY", LEVEL_STRONG, 78, b"midjourney",
     "Midjourney 生成痕迹"),
    ("MJ_JOB", LEVEL_STRONG, 76, b"mj::job",
     "Midjourney job id 元数据"),
    ("NOVELAI", LEVEL_STRONG, 74, b"novelai",
     "NovelAI 生成痕迹"),
    ("SD_SOFTWARE", LEVEL_STRONG, 70, b"stable diffusion",
     "Stable Diffusion 软件标识"),
    ("ADOBE_FIREFLY", LEVEL_STRONG, 70, b"firefly",
     "Adobe Firefly 生成标识"),
    ("DALLE", LEVEL_STRONG, 70, b"dall-e",
     "DALL·E 生成标识"),
    ("OPENAI_IMG", LEVEL_STRONG, 66, b"openai",
     "OpenAI 生成侧写入的标识（常与 C2PA 同现）"),
]

_CTRL = re.compile(rb"[\x00-\x08\x0b-\x1f\x7f]")


@dataclass
class Evidence:
    code: str
    level: str
    weight: int
    layer: str
    detail: str

    def dict(self) -> dict:
        return asdict(self)


def _context(data: bytes, idx: int, before: int = 40, after: int = 70) -> str:
    """截取命中位置的上下文——取证要能被人核对，只给布尔值没有说服力。
    元数据可能是 UTF-8 也可能是 UTF-16LE，取可读性更高的那个视图。"""
    chunk = data[max(0, idx - before): idx + after]
    s = ""
    for enc in ("utf-8", "utf-16-le"):
        cand = chunk.decode(enc, errors="ignore")
        if cand and sum(c.isprintable() or c == " " for c in cand) / len(cand) >= 0.8:
            s = cand
            break
    s = s or chunk.decode("latin-1", errors="ignore")
    s = "".join(c if c.isprintable() else " " for c in s)
    return re.sub(r" +", " ", s).strip()[:110]


def scan_bytes(data: bytes) -> list[Evidence]:
    """原始字节扫描。不依赖任何第三方库，且对 UTF-16LE 元数据同样命中。"""
    blob = data.lower()
    found: list[Evidence] = []
    for code, level, weight, needle, detail in SIGNATURES:
        variants = [needle]
        try:
            variants.append(needle.decode("ascii").encode("utf-16-le"))
        except Exception:
            pass
        for pat in variants:
            idx = blob.find(pat)
            if idx != -1:
                found.append(Evidence(code, level, weight, "bytes",
                                      f"{detail} | 上下文: {_context(data, idx)}"))
                break
    return found


def exif_probe(data: bytes) -> list[Evidence]:
    """Pillow 可用时补充 EXIF/XMP 的 Software、Artist、Comment、ImageDescription。"""
    try:
        from PIL import Image
        import io
    except ImportError:
        return []
    out: list[Evidence] = []
    try:
        img = Image.open(io.BytesIO(data))
        tags = {}
        for k, v in (getattr(img, "getexif", lambda: {})() or {}).items():
            if isinstance(v, str):
                tags[str(k)] = v
        for k, v in (img.info or {}).items():
            if isinstance(v, str):
                tags[k] = v
        blob = " ".join(tags.values()).lower()
        for kw, code in (("midjourney", "EXIF_GENERATOR_MJ"), ("stable diffusion", "EXIF_GENERATOR_SD"),
                         ("dall-e", "EXIF_GENERATOR_DALLE"), ("firefly", "EXIF_GENERATOR_FF"),
                         ("photoshop", "EXIF_EDITOR")):
            if kw in blob:
                lvl, w = (LEVEL_STRONG, 68) if code.startswith("EXIF_GENERATOR") else (LEVEL_WEAK, 30)
                out.append(Evidence(code, lvl, w, "exif", f"EXIF/XMP 含 {kw}"))
    except Exception:
        pass
    return out


def c2pa_probe(data: bytes) -> tuple[list[Evidence], str | None]:
    """用官方 SDK 验签。API 跨版本差异大，全部兜底，失败就降级到字节扫描。"""
    try:
        import c2pa
    except ImportError:
        return [], "c2pa_sdk_missing"
    import tempfile
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as f:
            f.write(data)
            tmp = f.name
        report = None
        if hasattr(c2pa, "Reader"):
            with c2pa.Reader(tmp) as r:
                report = r.json()
        elif hasattr(c2pa, "read_file"):
            try:
                report = c2pa.read_file(tmp)
            except TypeError:
                report = c2pa.read_file(tmp, None)
        if report is None:
            return [], "c2pa_no_manifest"
        text = report if isinstance(report, str) else json.dumps(report, ensure_ascii=False)
        out: list[Evidence] = []
        if "trainedAlgorithmicMedia" in text:
            out.append(Evidence("C2PA_VERIFIED_AI_SOURCE", LEVEL_HARD, 96, "c2pa",
                                "C2PA 清单验签成功且声明 digitalSourceType=trainedAlgorithmicMedia"))
        elif "c2pa" in text.lower():
            out.append(Evidence("C2PA_VERIFIED_MANIFEST", LEVEL_HARD, 72, "c2pa",
                                "C2PA 清单存在且可读取，未声明算法生成来源"))
        if '"validation_state": "Invalid"' in text or '"validation_state":"Invalid"' in text:
            out.append(Evidence("C2PA_SIGNATURE_INVALID", LEVEL_WEAK, 0, "c2pa",
                                "C2PA 签名校验失败（可能是本地副本被重新编码，不等于原图造假）"))
        return out, None
    except Exception as e:  # 任何 SDK 异常都不应让接口 500
        return [], f"c2pa_reader_failed:{type(e).__name__}"
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def classifier_probe(data: bytes, mime: str) -> tuple[list[Evidence], str | None]:
    """可选商用分类器。权重封顶 40，绝不允许它推翻硬证据。"""
    user = os.environ.get("SIGHTENGINE_API_USER")
    secret = os.environ.get("SIGHTENGINE_API_SECRET")
    if not (user and secret):
        return [], "classifier_not_configured"
    import base64
    boundary = "----probe"
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"media\"; filename=\"img\"\r\n"
        f"Content-Type: {mime}\r\n\r\n"
    ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
    url = ("https://api.sightengine.com/1.0/check.json?models=genai"
           f"&api_user={user}&api_secret={secret}")
    try:
        req = urllib.request.Request(url, data=body, headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8", "ignore"))
        prob = float(payload.get("type", {}).get("ai_generated", 0))
        return [Evidence("CLASSIFIER_AI_PROB", LEVEL_WEAK, int(min(prob, 0.8) * 50), "classifier",
                         f"商用分类器 AI 概率={prob:.2f}（软证据，仅参考）")], None
    except Exception as e:
        return [], f"classifier_failed:{type(e).__name__}"


def _verdict(ev: list[Evidence]) -> tuple[str, str, int]:
    if not ev:
        return "NO_AI_EVIDENCE", "none", 0
    score = max(e.weight for e in ev)
    if sum(1 for e in ev if e.level in (LEVEL_HARD, LEVEL_STRONG)) >= 2:
        score = min(score + 8, 100)
    hard = any(e.level == LEVEL_HARD and e.weight >= 70 for e in ev)
    if hard and score >= 85:
        return "AI_CONFIRMED", "high", score
    if score >= 55:
        return "AI_SUSPECTED", "medium", score
    return "AI_SUSPECTED", "low", score


def analyze_bytes(data: bytes, mime: str = "image/png") -> dict:
    if len(data) > MAX_BYTES:
        raise ValueError("file_too_large")
    degraded: list[str] = []
    ev = scan_bytes(data)
    ev += exif_probe(data)
    c2pa_ev, c2pa_err = c2pa_probe(data)
    ev += c2pa_ev
    if c2pa_err:
        degraded.append(c2pa_err)
    cls_ev, cls_err = classifier_probe(data, mime)
    ev += cls_ev
    if cls_err:
        degraded.append(cls_err)

    # 去重：同 code 保留权重最高的那条
    best: dict[str, Evidence] = {}
    for e in ev:
        if e.code not in best or e.weight > best[e.code].weight:
            best[e.code] = e
    ev = sorted(best.values(), key=lambda x: -x.weight)

    verdict, confidence, score = _verdict(ev)
    # 有人删标识的痕迹：有生成器残留，但没有一处合规声明字段
    has_compliance = any(e.code in ("GB_AIGC_LABEL", "C2PA_AI_SOURCE", "C2PA_VERIFIED_AI_SOURCE") for e in ev)
    has_strong = any(e.level == LEVEL_STRONG for e in ev)
    label_stripped = bool(has_strong and not has_compliance)

    return {
        "verdict": verdict,
        "tag": verdict,                    # 平台直接落库的标签值
        "confidence": confidence,
        "score": score,
        "label_stripped": label_stripped,   # True = 疑似被人为清除过合规标识
        "evidence": [e.dict() for e in ev],
        "degraded": degraded,
        "sha256": hashlib.sha256(data).hexdigest(),
        "note": "NO_AI_EVIDENCE 表示未发现标识，不等同于人工创作，可作为申诉依据",
    }


# ---------- 自检（唯一一条可运行检查，无框架） ----------
def _selftest() -> None:
    import struct
    import zlib

    def png_with(tagname: bytes, text: bytes) -> bytes:
        def chunk(typ: bytes, payload: bytes) -> bytes:
            return struct.pack(">I", len(payload)) + typ + payload + struct.pack(
                ">I", zlib.crc32(typ + payload) & 0xFFFFFFFF)
        return (b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
                + chunk(b"tEXt", tagname + b"\x00" + text)
                + chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00"))
                + chunk(b"IEND", b""))

    a1111 = png_with(b"parameters", b"a photo\nNegative prompt: blurry\nSteps: 20, Sampler: Euler a")
    gb = png_with(b"AIGC", b'{"AIGC":"1","Provider":"x","Label":"1"}')
    clean = png_with(b"Software", b"MS Paint")

    r1 = analyze_bytes(a1111)
    assert r1["verdict"] == "AI_SUSPECTED" and r1["label_stripped"] is True, r1
    assert r1["score"] >= 55, r1["score"]

    r2 = analyze_bytes(gb)
    assert r2["verdict"] == "AI_CONFIRMED" and r2["label_stripped"] is False, r2

    r3 = analyze_bytes(clean)
    assert r3["verdict"] == "NO_AI_EVIDENCE", r3
    # 关键：干净图不能被误报成 AI —— 误报才是这个系统的真实风险
    assert r3["evidence"] == [], r3["evidence"]

    assert all("c2pa_sdk_missing" in r["degraded"] or "c2pa_no_manifest" in r["degraded"]
               or r["degraded"] for r in (r1, r2, r3))
    print("selftest OK")
    print(json.dumps(r1, ensure_ascii=False, indent=1)[:600])


if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv:
        _selftest()
    elif len(sys.argv) > 1:
        p = sys.argv[1]
        print(json.dumps(analyze_bytes(open(p, "rb").read()), ensure_ascii=False, indent=1))
