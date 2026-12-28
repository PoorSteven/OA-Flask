"""泛微 OA 消息通道（R-01）+ 告警规则/状态机（R-02）。

对外函数（就这几个，其他都是内部实现）：
- send_oa_message(text, title="") -> bool 发一条泛微 OA 消息（未启用时空发，返回 False）
- send_test_message() -> (bool, str) 后台「发送测试消息」按钮用
- notify_alert_event(evt) -> bool   按事件文案发 OA 消息；OA 没发出去且有 Webhook 时兜底
- evaluate_alerts(result) -> None   由 probe.run_checks() 落盘后调用，推进状态机
- read_alerts(limit, service, event) 后台告警页读历史（倒序）
- ack_alert(service, operator)      人工确认一条告警（幂等）
- get_mute() / set_mute(minutes, operator, reason) / clear_mute(operator)
                                    告警静默窗口（存 alert_state.json 的 mute 字段，静默期内 trigger/recover 不发送、事件照常记录）
- channel_status()                  后台告警页顶部通道状态
- load_state() -> dict              当前状态（测试用）

约束：发送失败一律吞掉只记日志，绝不阻塞探针与主业务；
secret / token 不进日志、不进异常文案、不落 notify.jsonl；
状态 logs/alert_state.json 原子写（tmp + os.replace），历史 logs/alerts.jsonl 滚动保留末 500 行，
发送记录 logs/notify.jsonl 只留末行（即"上次发送结果"）。

【泛微 E9 接口口径（e-cology9 /api/ec/dev）】
1) 注册：POST {base}/api/ec/dev/auth/regist
   header: appid、cpk（异构系统公钥，实际不校验，可传 123）
   返回: {status, code, spk(系统公钥), secrit(密钥，官方拼写)}
2) 取 token：POST {base}/api/ec/dev/auth/applytoken
   header: appid、time(token 有效期秒)、secret = RSA(spk, secrit) 的 base64
   返回: {status, code, token, expiresIn}
3) 发消息：POST {base}/api/ec/dev/message/sendCustomMessageSingle
   header: appid、token、skipsession=1；body 为 form-urlencoded：
   code(消息来源 code，OA 后台新建)、userIdList(接收人 OA 系统 id，逗号分隔)、
   creater、title、context、linkUrl
   URL 取 EXIT_OA_MSG_URL（完整地址，或只给 OA 根地址时自动补 /api/ec/dev/message/sendCustomMessageSingle）。
依赖 rsa（纯 Python）；RSA 公钥可能是标准 SPKI PEM 也可能是无头 base64，统一兼容。
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

import config as _cfg

logger = logging.getLogger(__name__)

try:
    import rsa as _rsa
except Exception:  # 依赖缺失时只降级为"取不到 token"，不让模块导入失败
    _rsa = None

ALERT_STATE_FILE = os.path.join(_cfg.LOG_DIR, "alert_state.json")
ALERTS_FILE = os.path.join(_cfg.LOG_DIR, "alerts.jsonl")
NOTIFY_LOG_FILE = os.path.join(_cfg.LOG_DIR, "notify.jsonl")

EVENTS = ("trigger", "recover", "silence", "ack")
MAX_ALERT_LINES = 500          # alerts.jsonl 滚动上限（行）
TOKEN_TTL = 1800               # tokens 默认有效期（秒）；服务端返回 expiresIn 时以其为准
_SEND_PATH = "/api/ec/dev/message/sendCustomMessageSingle"
_LOCK = threading.Lock()       # 多 worker / 多线程并发读改写状态文件时做进程内串行
# spk/secrit 来自 regist（只注册一次），token 用于发消息；都带过期时间，进程内复用
_token = {"value": "", "exp": 0.0, "spk": "", "secrit": ""}
_last_send = {"ts": "", "ok": None, "kind": "", "detail": ""}

# ------------------------------------------------------------------ 配置读取
# 一律现读 config 模块属性，测试用 monkeypatch 改 config.OA_MSG 就能生效。
def _oa() -> dict:
    return _cfg.OA_MSG


def _receivers() -> list:
    return list(_oa().get("receivers") or [])


def _endpoint() -> str:
    """消息接口完整 URL：EXIT_OA_MSG_URL 给根地址时自动补标准路径。"""
    url = str(_oa().get("url") or "").strip()
    if not url:
        return ""
    if "/api/" in url:
        return url
    return url.rstrip("/") + _SEND_PATH


def _base() -> str:
    """auth/regist、auth/applytoken 的前缀（scheme://host[:port]），可用 token_url 覆盖。"""
    override = str(_oa().get("token_url") or "").strip()
    if override:
        return override.rstrip("/")
    u = urllib.parse.urlsplit(_endpoint())
    return f"{u.scheme}://{u.netloc}" if u.scheme and u.netloc else ""


def _configured() -> bool:
    """通道是否具备发送条件：OA 地址 + 接收人 userIdList + 消息来源 code + appid。"""
    o = _oa()
    return bool(_endpoint() and _receivers() and o.get("code") and o.get("appid") and _base())


# ------------------------------------------------------------------ HTTP（唯一出口）
def _http_post(url: str, data: bytes, content_type: str, headers: dict | None = None) -> tuple:
    """POST。返回 (ok, status_or_0, parsed_json_or_None, err_text)。绝不抛异常。"""
    try:
        req = urllib.request.Request(
            url, data=data, method="POST",
            headers={"Content-Type": content_type, **(headers or {})},
        )
        timeout = _oa().get("timeout") or 3
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(65536).decode("utf-8", "replace")
            try:
                return True, resp.status, json.loads(body), ""
            except ValueError:
                return True, resp.status, None, ""
    except urllib.error.HTTPError as e:
        return False, e.code, None, f"HTTP {e.code}"
    except Exception as e:  # URLError / timeout / 连接拒绝 / DNS，全是可预期失败
        return False, 0, None, f"{type(e).__name__}: {str(e)[:120]}"


def _http_post_json(url: str, payload: dict, headers: dict | None = None) -> tuple:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return _http_post(url, data, "application/json; charset=utf-8", headers)


def _http_post_form(url: str, fields: dict, headers: dict | None = None) -> tuple:
    data = urllib.parse.urlencode({k: v for k, v in fields.items() if v is not None}).encode("utf-8")
    return _http_post(url, data, "application/x-www-form-urlencoded; charset=utf-8", headers)


def _scrub(text: str) -> str:
    """把 secret / token 从任何要写日志的文本里抹掉。"""
    out = str(text or "")
    for secret in (_oa().get("secret") or "", _token.get("secrit") or "", _token.get("value") or ""):
        if secret:
            out = out.replace(str(secret), "***")
    return out


def _biz_ok(ok: bool, js) -> tuple:
    """泛微返回 {status:true, code:0|"0", msg:"ok"}：status 为假或 code 非 0 都算失败。"""
    if not ok:
        return False, "请求失败"
    if not isinstance(js, dict):
        return False, "返回非 JSON"
    if js.get("status") is False:
        return False, str(js.get("msg") or "status=false")[:120]
    code = js.get("code")
    if code not in (None, 0, "0"):
        return False, f"业务码 {code}：{js.get('msg') or ''}"[:120]
    return True, ""


# ------------------------------------------------------------------ RSA / token
def _rsa_encrypt(pub_b64: str, plain: str) -> str:
    """用系统公钥 spk（标准 base64 DER，PKCS#1 或 SPKI 均可）做 RSA/PKCS1v1.5 加密，返回 base64 密文。"""
    if _rsa is None:
        raise RuntimeError("缺少 rsa 依赖（pip install rsa）")
    key = "".join(str(pub_b64 or "").split())
    if not key:
        raise ValueError("公钥为空")
    if key.startswith("-----"):
        key = "".join(ln.strip() for ln in str(pub_b64).splitlines() if ln and not ln.startswith("-----"))
    der = base64.b64decode(key)
    try:
        pk = _rsa.PublicKey.load_pkcs1_openssl_der(der)   # SPKI（-----BEGIN PUBLIC KEY-----）
    except Exception:
        pk = _rsa.PublicKey._load_pkcs1_der(der)          # PKCS#1（-----BEGIN RSA PUBLIC KEY-----）
    return base64.b64encode(_rsa.encrypt(str(plain).encode("utf-8"), pk)).decode("ascii")


def _regist() -> tuple:
    """注册取 spk + secrit（成功注入 _token 并返回 (spk, secrit)；失败返回 ("","")）。"""
    o = _oa()
    url = _base() + "/api/ec/dev/auth/regist"
    # cpk 传异构系统公钥；官方不校验，缺省用 "123" 占位
    ok, _st, js, err = _http_post_json(url, {}, {"appid": o.get("appid", ""), "cpk": o.get("cpk") or "123"})
    good, why = _biz_ok(ok, js)
    spk = str((js or {}).get("spk") or "") if good else ""
    # 官方拼写 secrit；部分版本同时返回 secret 同值，两者都兼容
    secrit = str((js or {}).get("secrit") or (js or {}).get("secret") or "") if good else ""
    if not (spk and secrit):
        logger.warning("OA 注册失败：%s", _scrub(why or err or "返回无 spk/secrit"))
        return "", ""
    _token["spk"], _token["secrit"] = spk, secrit
    return spk, secrit


def _get_oa_token() -> str:
    """取 token（regist 一次 + applytoken），有效期内进程内复用；失败返回空串。"""
    o = _oa()
    if not _base():
        return ""
    now = time.time()
    if _token["value"] and _token["exp"] > now:
        return _token["value"]
    if not (_token["spk"] and _token["secrit"]):
        if not _regist()[0]:
            return ""
    try:
        ttl = max(60, int(o.get("token_ttl") or TOKEN_TTL))
        secret_enc = _rsa_encrypt(_token["spk"], _token["secrit"])
    except Exception as e:
        logger.warning("OA 加密 secrit 失败：%s", type(e).__name__)
        _token["spk"] = _token["secrit"] = ""   # 公钥不可用，下次重新注册
        return ""
    url = _base() + "/api/ec/dev/auth/applytoken"
    ok, _st, js, err = _http_post_json(url, {}, {
        "appid": o.get("appid", ""), "time": str(ttl), "secret": secret_enc,
    })
    good, why = _biz_ok(ok, js)
    tok = str((js or {}).get("token") or "") if good else ""
    if not tok:
        logger.warning("获取 OA token 失败：%s", _scrub(why or err or "返回体无 token"))
        return ""
    exp_in = 0
    try:
        exp_in = int((js or {}).get("expiresIn") or 0)
    except (TypeError, ValueError):
        exp_in = 0
    _token["value"] = tok
    _token["exp"] = now + (exp_in if 60 <= exp_in <= 86400 else ttl) - 60  # 提前 60s 过期留余量
    return tok


# ------------------------------------------------------------------ 发送
def _msg_fields(text: str, title: str) -> dict:
    o = _oa()
    return {
        "code": str(o.get("code") or ""),
        "userIdList": ",".join(_receivers()),
        "creater": str(o.get("sender") or ""),
        "title": title[:120],
        "context": text,
    }


def _log_send(kind: str, ok: bool, detail: str) -> None:
    _last_send.update(ts=datetime.now().strftime("%Y-%m-%d %H:%M:%S"), ok=bool(ok), kind=kind, detail=_scrub(detail)[:200])
    try:
        os.makedirs(os.path.dirname(NOTIFY_LOG_FILE), exist_ok=True)
        tmp = f"{NOTIFY_LOG_FILE}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(_last_send, ensure_ascii=False) + "\n")
        os.replace(tmp, NOTIFY_LOG_FILE)
    except Exception:
        logger.exception("写 notify.jsonl 失败")


def send_oa_message(text: str, title: str = "") -> bool:
    """发一条泛微 OA 消息。未启用=空发只记日志返回 False；任何异常都吞掉返回 False。"""
    # 运维总开关：EXIT_OPS_ENABLED=0 时一键隔离全部 OA 推送副作用
    if not getattr(_cfg, "OPS_ENABLED", True):
        logger.info("[OA消息·运维隔离] EXIT_OPS_ENABLED=0，跳过发送")
        return False
    kind = "oa"
    try:
        o = _oa()
        if not o.get("enabled"):
            logger.info("[OA消息·未启用] %s", _scrub(text)[:200])
            _log_send(kind, False, "未启用（EXIT_OA_MSG_ENABLED=0），空发")
            return False
        if not _configured():
            logger.warning("[OA消息·未配置] 缺 OA 地址/接收人 userid/消息来源 code/appid，跳过一次发送")
            _log_send(kind, False, "未配置（缺 OA 地址/接收人/CODE/APPID），未发送")
            return False
        tok = _get_oa_token()
        if not tok:
            _log_send(kind, False, "取 token 失败（检查 APPID 是否已注册/网络/rsa）")
            return False
        head = (title or str(text).splitlines()[0] if str(text).strip() else "OA-Flask 通知")[:120]
        headers = {"appid": str(o.get("appid") or ""), "token": tok, "skipsession": "1"}
        ok, status, js, err = _http_post_form(_endpoint(), _msg_fields(text, head), headers)
        good, why = _biz_ok(ok, js)
        if not good:
            detail = why if ok else (err or f"HTTP {status}")
            logger.warning("OA 消息发送失败：%s", _scrub(detail))
            _log_send(kind, False, detail)
            return False
        logger.info("OA 消息已发送给 %d 人", len(_receivers()))
        _log_send(kind, True, f"已发送给 {len(_receivers())} 人")
        return True
    except Exception as e:  # 兜底：绝不让通知把探针/页面带崩
        logger.exception("OA 消息发送异常")
        _log_send(kind, False, f"{type(e).__name__}: {str(e)[:100]}")
        return False


def send_webhook(text: str) -> bool:
    """备用 Webhook（企业微信/钉钉群机器人通用 text 体）。未配置返回 False。"""
    url = _cfg.ALERT_WEBHOOK_URL
    if not url:
        return False
    try:
        ok, _status, _js, err = _http_post_json(url, {"msgtype": "text", "text": {"content": text}})
        _log_send("webhook", ok, "已发送" if ok else err)
        return ok
    except Exception:
        logger.exception("Webhook 发送异常")
        return False


def notify_alert_event(evt: dict) -> bool:
    """按告警事件发通知。OA 没发出去时，若配了 Webhook 再兜底一次。返回是否有任一通道成功。"""
    try:
        text = format_alert_text(evt)
        head = {"trigger": "【OA-Flask告警】", "recover": "【OA-Flask恢复】", "ack": "【OA-Flask确认】"}.get(
            evt.get("event") or "", "【OA-Flask】") + str(evt.get("name") or evt.get("service") or "服务")
        # 标题沿用现网前缀，正文走 R-14 模板
        if send_oa_message(text, head):
            return True
        return send_webhook(text)
    except Exception:
        logger.exception("告警通知异常")
        return False


# ------------------------------------------------------------------ 文案模板（R-14）
_TPL_VAR = re.compile(r"\{([a-z_]{1,24})\}")
_TPL_CTRL = re.compile(r"[\x00-\x1f\x7f]+")


def _tpl_defaults() -> dict:
    """内置默认模板（与现网文案逐字一致）；配置模块不可用时也能发消息。"""
    try:
        from console_config import DEFAULT_TEMPLATES
        return dict(DEFAULT_TEMPLATES)
    except Exception:
        return {
            "test": "【OA-Flask测试】运维后台测试消息 · {stamp}",
            "daily_summary": "【OA-Flask巡检】{date} · {ok_count}/{total} 服务正常 · 近24h调用 {calls} 次（失败 {fails}）· 错误 Top：{err_top}",
            "alert_trigger": "【OA-Flask告警】{name} 连续失败 · 错误码{code} · 阶段{stage} · {ts}\n{detail}",
            "alert_recover": "【OA-Flask恢复】{name} 已恢复 · {ts}",
            "alert_ack": "【OA-Flask确认】{name} 已确认 · 操作人 {operator} · {ts}",
        }


def _tpl_body(tpl_id: str) -> str:
    """取模板正文：配置里有就用配置的，读取失败/缺失回落默认；非法正文回落默认。"""
    d = _tpl_defaults()
    default = d.get(tpl_id, "")
    try:
        from console_config import load_config, _valid_template
        cfg = (load_config().get("templates") or {}).get(tpl_id)
        if isinstance(cfg, str) and _valid_template(cfg)[0]:
            return cfg
    except Exception:
        pass
    return default


def _render_body(body: str, vars_map: dict) -> str:
    """按给定正文渲染（R-13/R-14 后台预览与发送共用同一套变量规则）。"""
    vals = {}
    for k, v in (vars_map or {}).items():
        txt = "" if v is None else str(v)
        txt = _TPL_CTRL.sub(" ", txt).strip()
        if k == "detail":
            txt = txt[:300]
        vals[str(k)] = txt

    def _sub(m):
        k = m.group(1)
        return vals[k] if k in vals else m.group(0)

    return _TPL_VAR.sub(_sub, body or "")


def render_template(tpl_id: str, vars_map: dict) -> str:
    """渲染模板：{key} 白名单变量（a-z_ 1~24），未知变量原样保留，空值替空串。

    detail 类长文本截断 300 字并去控制字符/换行，避免伪造多行 OA 消息。
    """
    return _render_body(_tpl_body(tpl_id), vars_map)


# ------------------------------------------------------------------ 文案
def format_alert_text(evt: dict) -> str:
    name = evt.get("name") or evt.get("service") or "服务"
    event = evt.get("event") or "trigger"
    ts = evt.get("ts") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ts = ts[5:16] if len(ts) >= 16 else ts
    vars_map = {
        "name": name, "code": evt.get("code") or "", "stage": evt.get("stage") or "",
        "ts": ts, "detail": evt.get("detail") or evt.get("msg") or "",
        "operator": evt.get("operator") or "",
    }
    tpl_id = {"trigger": "alert_trigger", "recover": "alert_recover", "ack": "alert_ack"}.get(event, "")
    if tpl_id:
        return render_template(tpl_id, vars_map)
    head = {"trigger": "【OA-Flask告警】", "recover": "【OA-Flask恢复】", "ack": "【OA-Flask确认】"}.get(event, "【OA-Flask】")
    parts = [f"{head}{name}"]
    if event == "recover":
        parts.append("已恢复")
    else:
        parts.append("连续失败" if event == "trigger" else "已确认")
    if evt.get("code"):
        parts.append(f"错误码{evt['code']}")
    if evt.get("stage"):
        parts.append(f"阶段{evt['stage']}")
    parts.append(ts)
    tail = str(evt.get("detail") or evt.get("msg") or "").strip()
    text = " · ".join(p for p in parts if p)
    return f"{text}\n{tail[:300]}" if tail else text


def send_test_message() -> tuple:
    """后台『发送测试消息』：返回 (ok, 可读说明)。R-11：OA 发不出去时自动走备用 Webhook 兜底。"""
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        text = render_template("test", {"stamp": stamp})
    except Exception:
        text = f"【OA-Flask测试】运维后台测试消息 · {stamp}"
    has_hook = bool(_cfg.ALERT_WEBHOOK_URL)
    if not _oa().get("enabled"):
        if has_hook:
            ok = send_webhook(text)
            return (True, "OA 消息未启用（EXIT_OA_MSG_ENABLED=0），已改用备用 Webhook 发出。") if ok else \
                (False, "OA 消息未启用，备用 Webhook 也发送失败，详见「上次发送结果」与进程日志。")
        return False, "OA 消息未启用（EXIT_OA_MSG_ENABLED=0），未配置备用 Webhook，仅记录日志未实际发送。"
    if not _configured():
        if has_hook:
            ok = send_webhook(text)
            return (True, "OA 消息未配置完整，已改用备用 Webhook 发出。") if ok else \
                (False, "OA 消息未配置完整，备用 Webhook 也发送失败，详见「上次发送结果」与进程日志。")
        return False, "OA 消息未配置完整（缺 OA 地址 / 接收人 userid / 消息来源 CODE / APPID），未发送。"
    ok = send_oa_message(text, "OA-Flask 测试消息")
    if ok:
        return True, "测试消息已发送，请登录 OA 消息中心查看。"
    if has_hook:
        hok = send_webhook(text)
        return (True, "OA 消息发送失败，已由备用 Webhook 兜底发出，详见「上次发送结果」。") if hok else \
            (False, "OA 消息与备用 Webhook 均发送失败，详见「上次发送结果」与进程日志。")
    return False, "测试消息发送失败，详见下方「上次发送结果」与进程日志。"


# ------------------------------------------------------------------ 状态文件
def _default_server() -> dict:
    return {"fail_streak": 0, "ok_streak": 0, "alerting": False, "fired_at": 0, "last_notified_at": 0,
            "name": "", "last_event": "", "last_detail": "", "acked_at": 0}


def load_state() -> dict:
    """读 logs/alert_state.json；不存在/损坏返回 {}（按空状态重建，不抛）。"""
    try:
        with open(ALERT_STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(state: dict) -> None:
    try:
        os.makedirs(os.path.dirname(ALERT_STATE_FILE), exist_ok=True)
        tmp = f"{ALERT_STATE_FILE}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, ALERT_STATE_FILE)
    except Exception:
        logger.exception("写 alert_state.json 失败")


def _append_alert(entry: dict) -> None:
    """追加一行到 alerts.jsonl，超 MAX_ALERT_LINES 滚动保留末尾。失败只记日志。

    先按字节数换行判断，没超就不 readlines + 重写——告警追加是热路径，
    每来一条告警就整文件重写一次没必要。
    """
    try:
        os.makedirs(os.path.dirname(ALERTS_FILE), exist_ok=True)
        with open(ALERTS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        with open(ALERTS_FILE, "rb") as f:
            if f.read().count(b"\n") <= MAX_ALERT_LINES:
                return
        with open(ALERTS_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()
        tmp = f"{ALERTS_FILE}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(lines[-MAX_ALERT_LINES:])
        os.replace(tmp, ALERTS_FILE)
    except Exception:
        logger.exception("写 alerts.jsonl 失败")


# ------------------------------------------------------------------ 状态机（R-02）
def _alert_svc_cfg() -> dict:
    """R-13：告警侧巡检项配置（enabled_alert）；读取失败回落默认，绝不抛出。"""
    try:
        from console_config import load_config, DEFAULT_SERVICES, SERVICE_KEYS
        got = load_config().get("services") or {}
        return {k: (got.get(k) or DEFAULT_SERVICES.get(k) or {}) for k in SERVICE_KEYS}
    except Exception:
        return {}


def _service_results(result: dict) -> list:
    """把一轮探针结果摊平成 [(service, name, r), ...]：db + 每个 API。

    R-13：`enabled_alert=False` 的巡检项不进告警状态机（只停告警，不影响巡检与业务）；
    已停用巡检（disabled）的项同样不告警。
    """
    scfg = _alert_svc_cfg()
    out = []
    db = (result or {}).get("db") or {}
    if db and db.get("disabled"):
        db = {}
    if db and (scfg.get("db") or {}).get("enabled_alert", True) is not False:
        out.append(("db", db.get("name") or "数据库", db))
        # 库挂了时各 API 探针必然一起失败，全部告警会刷 3 条重复消息；只留 db 一条
        if not db.get("ok"):
            return out
    apis = (result or {}).get("apis") or {}
    # R-15：宿主机项 server 不属于巡检项配置，直接放行（开关由 host_alert_enabled 控制）
    host = apis.get("server") if isinstance(apis.get("server"), dict) else None
    if host is not None:
        out.append(("server", host.get("name") or "server", host))
    flow_names = {}
    try:
        from flows import FLOWS as _FLOWS
        flow_names = {f.tag: f.name for f in _FLOWS}
    except Exception:
        pass
    for tag, r in apis.items():
        r = r or {}
        if r.get("disabled"):
            continue
        if (scfg.get(tag) or {}).get("enabled_alert", True) is False:
            continue
        name = r.get("name") or flow_names.get(tag) or tag
        out.append((tag, name, r))
    return out


def _make_event(service: str, name: str, r: dict, event: str, ts: str, detail: str = "") -> dict:
    return {
        "id": f"{service}-{int(time.time() * 1000)}-{event}",
        "ts": ts, "service": service, "tag": name, "event": event,
        "ok": bool(r.get("ok")), "ms": r.get("ms"), "code": r.get("code"),
        "stage": r.get("stage"), "detail": detail or str(r.get("msg") or ""),
        "notified": False, "acked": False, "operator": "", "muted": False,
    }


def _transition(state: dict, service: str, name: str, r: dict, now: float, ts: str,
                muted: bool = False) -> list:
    """推进单个服务状态，返回待落盘的新事件列表（含 silence，已发通知的含 notified）。

    muted=True 时（P0-1 静默窗口内）：trigger/recover 事件照常落盘并推进状态机，
    但不调用通知通道，事件标 muted=True、notified=False；窗口结束后故障仍在则按冷却规则重新触发通知。
    """
    st = state.get(service)
    if not isinstance(st, dict):
        st = _default_server()
    st["name"] = name
    state[service] = st
    events = []
    if r.get("ok"):
        st["fail_streak"] = 0
        st["ok_streak"] = int(st.get("ok_streak") or 0) + 1
        if st.get("alerting") and st["ok_streak"] >= max(1, int(_cfg.ALERT_RECOVER_THRESHOLD)):
            evt = _make_event(service, name, r, "recover", ts, f"连续成功 {st['ok_streak']} 次，恢复正常")
            st["alerting"] = False
            st["fired_at"] = 0
            st["last_event"] = "recover"
            st["last_detail"] = evt["detail"]
            st["acked_at"] = 0
            if muted:
                evt["muted"] = True
                evt["notified"] = False
            else:
                evt["notified"] = bool(notify_alert_event(evt))
            if evt["notified"]:
                st["last_notified_at"] = int(now)
            events.append(evt)
        return events

    # 失败分支
    st["ok_streak"] = 0
    st["fail_streak"] = int(st.get("fail_streak") or 0) + 1
    threshold = max(1, int(_cfg.ALERT_FAIL_THRESHOLD))
    if st["fail_streak"] < threshold:
        return events  # 未达阈值：只记状态不告警
    cooldown = max(0, int(_cfg.ALERT_COOLDOWN_SECONDS))
    detail = str(r.get("msg") or "") + (f" · 连续失败 {st['fail_streak']} 次" if st["fail_streak"] > 1 else "")
    last_fired = int(st.get("fired_at") or 0)
    # 冷却按 fired_at 算：通知通道没配好（没发出去）也照样冷却，否则每轮探针都会刷一条 trigger
    in_cooldown = bool(last_fired and (now - last_fired) < cooldown) and bool(st.get("alerting"))
    if in_cooldown:
        # 冷却期内不重复：只记 silence（不改 fired_at / last_notified_at / alerting）
        events.append(_make_event(service, name, r, "silence", ts, detail))
        return events
    st["alerting"] = True
    st["fired_at"] = int(now)
    evt = _make_event(service, name, r, "trigger", ts, detail)
    st["last_event"] = "trigger"
    st["last_detail"] = detail
    st["acked_at"] = 0
    if muted:
        evt["muted"] = True
        evt["notified"] = False
    else:
        evt["notified"] = bool(notify_alert_event(evt))
    if evt["notified"]:
        st["last_notified_at"] = int(now)
    events.append(evt)
    return events


def evaluate_alerts(result: dict) -> list:
    """一轮探针结果 → 状态机。返回本轮新产生的事件（测试断言用）。

    加锁串行 + 先读后写；单个服务出错不影响其它服务，整体异常只记日志不抛。
    运维总开关 EXIT_OPS_ENABLED=0 时直接跳过，不读不写不通知。
    """
    if not getattr(_cfg, "OPS_ENABLED", True):
        return []
    events = []
    try:
        with _LOCK:
            state = load_state()
            if not isinstance(state.get("services"), dict):
                state["services"] = {}
            svcs = state["services"]
            now = time.time()
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            try:
                muted = float((state.get("mute") or {}).get("until") or 0) > now
            except (AttributeError, TypeError, ValueError):
                muted = False
            for service, name, r in _service_results(result):
                try:
                    events.extend(_transition(svcs, service, name, r, now, ts, muted=muted))
                except Exception:
                    logger.exception("告警状态机处理 %s 失败", service)
            for evt in events:
                _append_alert(evt)
            state["updated_at"] = ts
            _save_state(state)
    except Exception:
        logger.exception("evaluate_alerts 整体失败（不影响探针结果）")
    return events


# ------------------------------------------------------------------ 告警静默窗口（P0-1）
def get_mute(now: float | None = None) -> dict:
    """当前静默窗口状态（存 alert_state.json 的 mute 字段）；无配置/坏数据返回 active=False，不抛。"""
    now = time.time() if now is None else float(now)
    m = load_state().get("mute")
    if not isinstance(m, dict):
        m = {}
    try:
        until = float(m.get("until") or 0)
    except (TypeError, ValueError):
        until = 0.0
    active = until > now
    left = int(until - now) if active else 0
    left_text = (f"{left // 60} 分钟" if left >= 60 else (f"{left} 秒" if left > 0 else ""))
    until_text = ""
    if active:
        until_text = str(m.get("until_text") or datetime.fromtimestamp(until).strftime("%Y-%m-%d %H:%M:%S"))
    return {
        "active": active,
        "until": until,
        "until_text": until_text,
        "minutes": int(m.get("minutes") or 0) if active else 0,
        "left_seconds": left,
        "left_text": left_text,
        "reason": str(m.get("reason") or "") if active else "",
        "operator": str(m.get("operator") or "") if active else "",
        "set_at": str(m.get("set_at") or "") if active else "",
    }


def set_mute(minutes, operator: str = "", reason: str = "") -> tuple:
    """开启告警静默窗口（1~1440 分钟）；返回 (ok, 说明)。"""
    if isinstance(minutes, bool):
        return False, "静默时长不合法"
    try:
        mins = int(minutes)
    except (TypeError, ValueError):
        return False, "静默时长不合法"
    if not (1 <= mins <= 1440):
        return False, "静默时长需为 1~1440 分钟"
    with _LOCK:
        state = load_state()
        until = time.time() + mins * 60
        until_text = datetime.fromtimestamp(until).strftime("%Y-%m-%d %H:%M:%S")
        state["mute"] = {
            "until": until, "until_text": until_text, "minutes": mins,
            "reason": str(reason or "")[:100], "operator": operator or "后台操作员",
            "set_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        _save_state(state)
    return True, f"告警已静默 {mins} 分钟，至 {until_text}"


def clear_mute(operator: str = "") -> tuple:
    """取消静默（立即恢复告警通知）；返回 (ok, 说明)。"""
    with _LOCK:
        state = load_state()
        m = state.get("mute")
        try:
            was_active = isinstance(m, dict) and float(m.get("until") or 0) > time.time()
        except (TypeError, ValueError):
            was_active = False
        state.pop("mute", None)
        _save_state(state)
    return True, ("已取消告警静默，后续告警恢复正常发送" if was_active else "当前没有生效中的静默窗口")


# ------------------------------------------------------------------ 后台读/操作
def read_alerts(limit: int = 50, service: str = "", event: str = "") -> list:
    """读 alerts.jsonl 末尾 limit 条（倒序），可按服务/事件筛选；坏行跳过。"""
    out = []
    try:
        with open(ALERTS_FILE, "rb") as f:
            lines = f.readlines()[-_alert_read_lines(limit, service, event):]
    except OSError:
        return []
    for raw in reversed(lines):
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if service and str(row.get("service") or "") != service:
            continue
        if event and str(row.get("event") or "") != event:
            continue
        out.append(row)
        if len(out) >= max(1, int(limit)):
            break
    return out


def _alert_read_lines(limit: int, service: str, event: str) -> int:
    """尾部读多少行才够筛出 limit 条：无筛选就 limit，有筛选放宽 20 倍留余量。"""
    n = max(1, int(limit))
    return n if not (service or event) else min(MAX_ALERT_LINES, n * 20)


def ack_alert(service: str, operator: str = "", event: str = "") -> tuple:
    """人工确认：给该服务当前 alerting 打 ack（幂等——已确认未恢复时不重复写）。

    返回 (ok, 说明)。同时写一条 event=ack 的历史，并更新状态文件里的 acked_at。
    """
    if not service:
        return False, "缺少服务标识"
    with _LOCK:
        state = load_state()
        svcs = state.get("services") if isinstance(state.get("services"), dict) else {}
        st = svcs.get(service)
        if not isinstance(st, dict):
            return False, "没有该服务的告警状态"
        if not st.get("alerting"):
            return True, "该服务当前没有未恢复的告警，无需确认"
        if st.get("acked_at"):
            return True, "该告警此前已确认"
        now = time.time()
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        st["acked_at"] = int(now)
        st["last_event"] = "ack"
        evt = {
            "id": f"{service}-{int(now * 1000)}-ack", "ts": ts, "service": service,
            "tag": st.get("name") or service, "event": "ack", "ok": False, "ms": None,
            "code": None, "stage": None,
            "detail": f"人工确认（{operator or '未知'}）",
            "notified": False, "acked": True, "operator": operator or "",
        }
        _append_alert(evt)
        state["updated_at"] = ts
        _save_state(state)
        return True, "已确认"


def unacked_count() -> int:
    """未确认告警数：处于 alerting 且尚未人工确认（acked_at=0）的服务数。"""
    state = load_state()
    svcs = state.get("services") if isinstance(state.get("services"), dict) else {}
    return sum(1 for v in svcs.values()
               if isinstance(v, dict) and v.get("alerting") and not v.get("acked_at"))


def channel_status() -> dict:
    """后台顶部通道状态：是否启用、是否配齐、接收人数、上次发送结果、状态机摘要。"""
    o = _oa()
    try:
        with open(NOTIFY_LOG_FILE, "r", encoding="utf-8") as f:
            last = json.loads(f.readlines()[-1])
    except (OSError, ValueError, IndexError):
        last = None
    state = load_state()
    svcs = state.get("services") if isinstance(state.get("services"), dict) else {}
    alerted = [k for k, v in svcs.items() if isinstance(v, dict) and v.get("alerting")]
    return {
        "enabled": bool(o.get("enabled")),
        "configured": _configured(),
        "receivers": len(_receivers()),
        "webhook": bool(_cfg.ALERT_WEBHOOK_URL),
        "last": last if isinstance(last, dict) else None,
        "alerting": alerted,
        "fail_threshold": int(_cfg.ALERT_FAIL_THRESHOLD),
        "recover_threshold": int(_cfg.ALERT_RECOVER_THRESHOLD),
        "cooldown": int(_cfg.ALERT_COOLDOWN_SECONDS),
        "updated_at": state.get("updated_at") or "",
        "mute": get_mute(),
        "unacked": unacked_count(),
    }
