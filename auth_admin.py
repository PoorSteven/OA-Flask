"""后台登录中心：统一登录、登出、令牌轮换与登录审计。

这是所有 /admin/* 页面（日志审计、运维大盘、服务目录、系统设置）的唯一登录入口。

设计要点（与现有行为兼容，不推翻）：
- 凭证仍是 EXIT_PERMIT_API_TOKEN 一个口令（config.API_AUTH_TOKEN），
  不引入第二套账号体系——本服务已用它鉴权 OA 调用方，后台登录复用同一口令。
  改口令 = 改 .env 里 EXIT_PERMIT_API_TOKEN，改完老的全部入口（OA 调用 + 后台登录）同口径失效。
- 会话标记 session["admin_ok"] 与 logger_admin._authorized() 完全同源，
  改密时轮换 SECRET_KEY，靠 Flask 签名失效让所有旧会话 cookie 自然失效——
  不需要再单独维护一个“已登录名单”。
- 内网免登录策略保留（config.ADMIN_REQUIRE_LOGIN=0 时）：内网 IP 直通，
  公网未登录统一 302 到这里。置 1 时所有来源强制登录。
- 登录失败限流在进程内（滑动窗口，失败时间戳列表）：同一 IP 在窗口内失败满阈值即锁定，
  防口令爆破；计数与 metrics 一样是进程内口径（已知取舍，要全局需 Redis，属明天再说）。
- 登录/登出/改密全部追加进 logs/admin_auth.jsonl（与业务无关的运维审计，
  与 api_access.jsonl 分开，避免把登录尝试淹没在业务流量里）。

页面（统一入口 /admin/login，登录后页内页签切换，页面渲染在 console_admin）：
- POST /admin/login           校验口令，成功种会话并按 next 回跳（白名单校验防开放重定向）
- GET  /admin/login           由 console_admin.admin_login_page 渲染：未登录=登录卡，已登录=页签
- GET|POST /admin/logout      清会话跳登录页
- POST /admin/change-token    校验旧口令 → 写 .env → 热更新内存配置 → 轮换 SECRET_KEY
- GET  /admin/change-token    由 console_admin 兼容重定向到 /admin/login?tab=settings

注：本模块不直接 import config.API_AUTH_TOKEN 的静态快照值——改口令要热生效，
所有取口令的地方统一走 current_token()，它优先读服务进程内的可写配置（下方 _runtime_token）。
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from flask import Blueprint, current_app, redirect, request, session, url_for

import config as _config
from config import BASE_DIR, LOG_DIR
from logger_admin import trim_jsonl_if_needed
from services.common import safe_compare

logger = logging.getLogger(__name__)

auth_bp = Blueprint("admin_auth", __name__)

AUTH_LOG_FILE = os.path.join(LOG_DIR, "admin_auth.jsonl")

# 改口令后要热生效，内存里存一份“当前口令”，初始值取 config.API_AUTH_TOKEN。
_runtime_token_lock = threading.Lock()
_runtime_token = [(_config.API_AUTH_TOKEN or "").strip()]

# 登录失败限流（滑动窗口 + 锁定期）：ip -> [失败时间戳列表]；ip -> 锁定截止时间戳
# 两个字典都按 IP 上限裁剪，防止伪造源 IP 刷出无界字典把内存吃光
_login_lock = threading.Lock()
_login_state = {}
_login_lock_until = {}
_LOGIN_MAX_TRACKED_IPS = 4096


def _trim_login_tracked(now: float, window: int) -> None:
    """调用方须持 _login_lock。先清过期 IP，仍超上限就按最近一次失败时间淘汰最旧的。"""
    for ip in list(_login_state):
        ts = _login_state.get(ip) or []
        if not ts or now - ts[-1] >= window:
            _login_state.pop(ip, None)
            _login_lock_until.pop(ip, None)
    excess = len(_login_state) - _LOGIN_MAX_TRACKED_IPS
    if excess <= 0:
        return
    oldest = sorted(_login_state.items(), key=lambda kv: kv[1][-1] if kv[1] else 0.0)[:excess]
    for ip, _ts in oldest:
        _login_state.pop(ip, None)
        _login_lock_until.pop(ip, None)


def current_token() -> str:
    """返回当前生效口令（内存热值，改口令后立即以此为准）。"""
    with _runtime_token_lock:
        return _runtime_token[0]


def _set_runtime_token(value: str):
    with _runtime_token_lock:
        _runtime_token[0] = (value or "").strip()


def _write_token_to_env(new_token: str) -> bool:
    """把 EXIT_PERMIT_API_TOKEN 写回 .env（替换已有行，没有则追加）。

    只改这一行，其余配置原样保留；写失败返回 False，由调用方报错，不谎报成功。
    """
    path = os.path.join(BASE_DIR, ".env")
    key = "EXIT_PERMIT_API_TOKEN"
    new_line = f"{key}={new_token}"
    try:
        lines = []
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                lines = f.read().splitlines()
        replaced = False
        out = []
        for line in lines:
            stripped = line.strip()
            if stripped.startswith(key + "=") or stripped.startswith(key + " ="):
                out.append(new_line)
                replaced = True
            else:
                out.append(line)
        if not replaced:
            out.append(new_line)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return True
    except OSError:
        logger.exception("写入 .env 失败: %s", path)
        return False


# ------------------------- 登录审计 -------------------------

def record_auth_event(event: str, ok: bool, detail: str = ""):
    """追加一行登录审计到 logs/admin_auth.jsonl。写失败只记进程日志，绝不向上抛。"""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        entry = {
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "event": event,
            "ok": bool(ok),
            "ip": (request.remote_addr or "").strip() if request else "",
            "detail": detail,
        }
        with open(AUTH_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        trim_jsonl_if_needed(AUTH_LOG_FILE)
    except Exception:
        logger.exception("写入登录审计失败")


# ------------------------- 登录失败限流 -------------------------

def _login_limits():
    return (_config.LOGIN_MAX_FAILS, _config.LOGIN_WINDOW_SECONDS, _config.LOGIN_LOCK_SECONDS)


def is_login_locked(ip: str) -> bool:
    """该 IP 当前是否处于锁定中。

    两道判据：①处在 LOGIN_LOCK_SECONDS 锁定期内 → 直接锁（窗口滑走也照锁，
    否则攻击者只要卡着窗口边缘慢速爆破就能绕过）；②未锁定但滑动窗口内
    失败次数 >= 阈值 → 锁并起一个新锁定期。
    """
    max_fails, window, _lock_secs = _login_limits()
    if max_fails <= 0:
        return False
    now = time.time()
    with _login_lock:
        until = _login_lock_until.get(ip, 0.0)
        if until > now:
            return True
        if until:
            # 锁定期已过：清掉旧锁与旧计数，重新开始计数
            _login_lock_until.pop(ip, None)
            _login_state.pop(ip, None)
        fails = [t for t in _login_state.get(ip, []) if now - t < window]
        if fails:
            _login_state[ip] = fails
        else:
            _login_state.pop(ip, None)
        return len(fails) >= max_fails


def _register_login_fail(ip: str):
    max_fails, window, lock_secs = _login_limits()
    if max_fails <= 0:
        return
    now = time.time()
    with _login_lock:
        fails = [t for t in _login_state.get(ip, []) if now - t < window]
        fails.append(now)
        _login_state[ip] = fails
        if len(fails) >= max_fails:
            _login_lock_until[ip] = now + lock_secs
        _trim_login_tracked(now, window)


def _clear_login_fail(ip: str):
    with _login_lock:
        _login_state.pop(ip, None)
        _login_lock_until.pop(ip, None)


# ------------------------- 会话与守卫 -------------------------

def is_authenticated() -> bool:
    """是否持有有效后台会话（session 标记 admin_ok=True）。

    改密轮换 SECRET_KEY 后旧 cookie 的签名失效，这里自然读不到标记，
    不需要额外维护会话名单——这是刻意的，少维护一份状态就少一处漂移。
    """
    return session.get("admin_ok") is True


def _is_private_ip(ip: str) -> bool:
    import ipaddress
    try:
        return ipaddress.ip_address(ip).is_private
    except ValueError:
        return False


def _allow_intranet_pass() -> bool:
    """内网免登录总开关：config.ADMIN_REQUIRE_LOGIN=1 时谁都不免。"""
    return not _config.ADMIN_REQUIRE_LOGIN


def require_admin(next_path: str = "/admin/login"):
    """守卫：已登录或内网直通放行（返回 None），否则返回跳登录页的响应。

    日志页/大盘/服务目录/系统设置共用这一道。next_path 必须是站内 /admin/* 路径，
    登录成功后跳回原页，省得运维点完链接还要再找。
    """
    if is_authenticated():
        return None
    ip = (request.remote_addr or "").strip()
    if _allow_intranet_pass() and _is_private_ip(ip):
        return None
    safe_next = _safe_next(next_path)
    return redirect(url_for("admin_auth.admin_login", next=safe_next))


def is_admin_allowed() -> bool:
    """当前请求是否可进入后台（已登录，或内网直通且未开启强制登录）。"""
    if is_authenticated():
        return True
    ip = (request.remote_addr or "").strip()
    return _allow_intranet_pass() and _is_private_ip(ip)


def _safe_next(raw: str) -> str:
    """回跳路径白名单：只允许站内 /admin/* 相对路径，防开放重定向。"""
    nxt = (raw or "").strip()
    if not nxt.startswith("/admin/"):
        return "/admin/login"
    # 排除 //evil.com、/admin/%5cevil 一类 tricks：urlsplit 后必须无 scheme、无 netloc、路径仍以 /admin/ 开头
    parts = urlsplit(nxt)
    if parts.scheme or parts.netloc:
        return "/admin/login"
    if not parts.path.startswith("/admin/"):
        return "/admin/login"
    return nxt


# ------------------------- 页面与路由 -------------------------

def _login_page(next_path: str, msg: str = "", msg_kind: str = "err") -> str:
    """登录卡渲染委托给 console_admin（样式与后台外壳同一份 CSS）。"""
    from console_admin import render_login_page
    return render_login_page(next_path, msg, msg_kind)


@auth_bp.route("/admin/login", methods=["POST"])
def admin_login():
    """登录提交：校验口令 + 限流 + 审计。GET 由 console_admin.admin_login_page 渲染。"""
    nxt = _safe_next(request.form.get("next") or request.args.get("next") or "/admin/login")
    ip = (request.remote_addr or "").strip()
    if is_login_locked(ip):
        record_auth_event("login", False, "locked")
        return _login_page(nxt, "登录尝试过于频繁，已锁定，请稍后再试。"), 429

    supplied = (request.form.get("token") or "").strip()
    expected = current_token()
    # Token 没配（空）时后台不设防——与旧行为一致，内网部署可接受
    if not expected:
        session["admin_ok"] = True
        session["admin_login_ts"] = int(time.time())
        return redirect(nxt)

    if safe_compare(supplied, expected):
        _clear_login_fail(ip)
        session["admin_ok"] = True
        session["admin_login_ts"] = int(time.time())
        if request.form.get("remember") == "1":
            session.permanent = True
            current_app.permanent_session_lifetime = timedelta(days=_config.ADMIN_REMEMBER_DAYS)
        else:
            session.permanent = False
            current_app.permanent_session_lifetime = timedelta(seconds=_config.ADMIN_SESSION_TTL_SECONDS)
        record_auth_event("login", True, "ok")
        return redirect(nxt)

    _register_login_fail(ip)
    record_auth_event("login", False, "bad_token")
    return _login_page(nxt, "口令不正确，请重新输入。"), 401


@auth_bp.route("/admin/logout", methods=["GET", "POST"])
def admin_logout_view():
    """退出登录：清会话跳回登录页。"""
    record_auth_event("logout", True, "ok")
    session.clear()
    return redirect("/admin/login")


@auth_bp.route("/admin/change-token", methods=["POST"])
def admin_change_token():
    """修改后台口令：校验旧口令 → 写 .env → 热更新内存 → 轮换 SECRET_KEY 让旧会话失效。

    必须已登录（内网直通也算登录态，但改口令这种写操作要求口令本身——
    额外要求请求里带上旧口令，防止内网免登的人在不知口令的情况下改掉口令把管理员锁在门外）。
    失败时重新渲染系统设置页（同一 /admin/login 外壳）并带错误提示。
    """
    if not is_admin_allowed():
        return redirect("/admin/login")
    from console_admin import _render_settings

    old = (request.form.get("old_token") or "").strip()
    new1 = (request.form.get("new_token") or "").strip()
    new2 = (request.form.get("new_token2") or "").strip()
    cur = current_token()

    if cur and not safe_compare(old, cur):
        record_auth_event("change_token", False, "old_token_mismatch")
        return _render_settings("当前口令不正确，修改已拒绝。"), 401
    if len(new1) < 8:
        return _render_settings("新口令至少 8 位。"), 400
    if new1 != new2:
        return _render_settings("两次输入的新口令不一致。"), 400
    if not _write_token_to_env(new1):
        record_auth_event("change_token", False, "env_write_failed")
        return _render_settings("写入 .env 失败，口令未修改。请检查目录权限与进程日志。"), 500

    _set_runtime_token(new1)
    # 轮换密钥：所有旧 cookie 签名失效，自己也要重新登录一次
    current_app.secret_key = secrets.token_urlsafe(48)
    session.clear()
    record_auth_event("change_token", True, "ok")
    return redirect("/admin/login")
