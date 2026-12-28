"""后台可编辑配置的统一存储（R-16）。

单文件：`logs/console_config.json`，`schema_version:1`，三个分区：

- `patrol`    每日巡检计划：`count`（1~24）、`times`（`HH:MM` 列表，数量=count、去重、升序）、
              `host_alert_enabled`（宿主机阈值告警开关，默认关）。
- `services`  `db` + 注册表各流程 tag（当前 719/720/724/726）巡检明细：`display_name`、`enabled_check`、`enabled_alert`、
              `slow_ms`（0~60000）、`note`、`in_daily_summary`。
- `templates` 五个 OA 消息模板：`test/daily_summary/alert_trigger/alert_recover/alert_ack`。

读写约定：
- 写入：白名单 + 类型/范围校验（任一非法整体拒绝，不碰旧文件）；临时文件 + `os.replace`
  原子写；写前保留上一版为 `console_config.bak`；`threading.Lock` 防并发写。
- 读取：按 (mtime, size) 缓存；文件缺失/坏 JSON/字段非法逐项回落默认值并在返回值里标
  `_degraded=True` 与 `_errors=[...]`；绝不抛出到请求或探针主链路。
- 审计：写 `logs/admin_ops.jsonl`，事件 `config_save` / `config_reset` / `config_import`，
  只记分区与变更键名，不记模板正文。
"""
from __future__ import annotations

import copy
import json
import logging
import os
import re
import shutil
import threading
from datetime import datetime

import config as _cfg

logger = logging.getLogger(__name__)

CONFIG_FILE = os.path.join(_cfg.LOG_DIR, "console_config.json")
BAK_FILE = os.path.join(_cfg.LOG_DIR, "console_config.bak")
OPS_LOG_FILE = os.path.join(_cfg.LOG_DIR, "admin_ops.jsonl")
SCHEMA_VERSION = 1

SECTIONS = ("patrol", "services", "templates")
# 服务键随 flows 注册表自动扩展：db + 每个注册流程的 tag（新增流程无需再改这里）
from flows import FLOWS as _FLOWS  # noqa: E402  (只依赖 config，无循环导入)

SERVICE_KEYS = ("db",) + tuple(f.tag for f in _FLOWS)
TEMPLATE_IDS = ("test", "daily_summary", "alert_trigger", "alert_recover", "alert_ack")

DEFAULT_PATROL = {"count": 1, "times": ["08:30"], "host_alert_enabled": False}

DEFAULT_SERVICES = {
    "db": {"display_name": "数据库", "enabled_check": True, "enabled_alert": True,
           "slow_ms": 3000, "note": "", "in_daily_summary": True},
    "719": {"display_name": "出门证", "enabled_check": True, "enabled_alert": True,
            "slow_ms": 3000, "note": "", "in_daily_summary": True, "complete_node": ""},
    "720": {"display_name": "物资临时出厂凭单", "enabled_check": True, "enabled_alert": True,
            "slow_ms": 3000, "note": "", "in_daily_summary": True, "complete_node": ""},
    "724": {"display_name": "内部物资出门证", "enabled_check": True, "enabled_alert": True,
            "slow_ms": 3000, "note": "", "in_daily_summary": True, "complete_node": ""},
    "726": {"display_name": "物资出门线上审批(测试)", "enabled_check": True, "enabled_alert": True,
            "slow_ms": 3000, "note": "测试流程，毕业演示专用", "in_daily_summary": True,
            "complete_node": ""},
}

# 默认正文与现网文案一致（回归基线，改版前先跑 selftest 默认渲染断言）
DEFAULT_TEMPLATES = {
    "test": "【OA-Flask测试】运维后台测试消息 · {stamp}",
    "daily_summary": "【OA-Flask巡检】{date} · {ok_count}/{total} 服务正常 · 近24h调用 {calls} 次（失败 {fails}）· 错误 Top：{err_top}",
    "alert_trigger": "【OA-Flask告警】{name} 连续失败 · 错误码{code} · 阶段{stage} · {ts}\n{detail}",
    "alert_recover": "【OA-Flask恢复】{name} 已恢复 · {ts}",
    "alert_ack": "【OA-Flask确认】{name} 已确认 · 操作人 {operator} · {ts}",
}

_SERVICE_FIELDS = ("display_name", "enabled_check", "enabled_alert", "slow_ms", "note", "in_daily_summary", "complete_node")
_NAME_MAX, _NOTE_MAX, _TEMPLATE_MAX, _SLOW_MAX = 30, 200, 500, 60000
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_BRACES_OK = re.compile(r"(?:[^{}]|\{[^{}]*\})*", re.S)

_lock = threading.Lock()
_cache = {"key": None, "data": None}

def default_config() -> dict:
    """默认配置的深拷贝（调用方可随意修改，不污染模块默认值）。"""
    return {
        "schema_version": SCHEMA_VERSION,
        "patrol": copy.deepcopy(DEFAULT_PATROL),
        "services": copy.deepcopy(DEFAULT_SERVICES),
        "templates": dict(DEFAULT_TEMPLATES),
    }

def _wrap_defaults() -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "patrol": copy.deepcopy(DEFAULT_PATROL),
        "services": copy.deepcopy(DEFAULT_SERVICES),
        "templates": dict(DEFAULT_TEMPLATES),
    }

# ---------------- 校验（save/import 严格：有错即拒；load 宽容：逐项回落默认） ----------------

def _check_patrol(raw) -> tuple:
    errs = []
    d = DEFAULT_PATROL
    if not isinstance(raw, dict):
        return copy.deepcopy(d), ["patrol 需为对象"]
    for k in raw:
        if k not in ("count", "times", "host_alert_enabled"):
            errs.append(f"patrol 含未知字段 {k}")
    cnt = raw.get("count", d["count"])
    times = raw.get("times", list(d["times"]))
    bad = []
    if isinstance(cnt, bool) or not isinstance(cnt, int) or not (1 <= cnt <= 24):
        bad.append("count 需为 1~24 的整数")
    if not (isinstance(times, list) and all(isinstance(t, str) and _HHMM.match(t) for t in times)):
        bad.append("times 需为 HH:MM 列表")
    elif len(set(times)) != len(times):
        bad.append("times 不能重复")
    elif not bad and len(times) != cnt:
        bad.append("times 数量必须等于 count")
    if bad:
        errs.extend("patrol." + b for b in bad)
        cnt, times = d["count"], list(d["times"])
    else:
        times = sorted(times)
    host = raw.get("host_alert_enabled", d["host_alert_enabled"])
    if not isinstance(host, bool):
        errs.append("patrol.host_alert_enabled 需为布尔值")
        host = d["host_alert_enabled"]
    return {"count": cnt, "times": list(times), "host_alert_enabled": host}, errs

def _check_service(key: str, raw) -> tuple:
    d = DEFAULT_SERVICES[key]
    out = copy.deepcopy(d)
    errs = []
    if not isinstance(raw, dict):
        return out, [f"services.{key} 需为对象"]
    for k, v in raw.items():
        if k not in _SERVICE_FIELDS:
            errs.append(f"services.{key} 含未知字段 {k}")
        elif k == "display_name":
            if not isinstance(v, str) or not v.strip() or len(v.strip()) > _NAME_MAX:
                errs.append(f"services.{key}.display_name 需为 1~{_NAME_MAX} 字文本")
            else:
                out[k] = v.strip()
        elif k == "note":
            if not isinstance(v, str) or len(v) > _NOTE_MAX:
                errs.append(f"services.{key}.note 需为 ≤{_NOTE_MAX} 字文本")
            else:
                out[k] = v
        elif k == "slow_ms":
            if isinstance(v, bool) or not isinstance(v, int) or not (0 <= v <= _SLOW_MAX):
                errs.append(f"services.{key}.slow_ms 需为 0~{_SLOW_MAX} 整数")
            else:
                out[k] = v
        elif k == "complete_node":
            # 完成节点 = workflow_nodebase.id（逗号分隔、可多填），只认非负整数字符串；
            # 空串 = 未配 = 归档口径。不用节点名匹配：同名节点跨流程会串、节点改名即失效，
            # int 主键稳定，且匹配走 nodeid IN(...)，与「中文不走 SQL LIKE」约束自洽。
            if not isinstance(v, str) or len(v) > 128:
                errs.append(f"services.{key}.complete_node 需为 ≤128 字文本（逗号分隔的节点 ID）")
            else:
                out[k] = v.strip()
        else:
            if not isinstance(v, bool):
                errs.append(f"services.{key}.{k} 需为布尔值")
            else:
                out[k] = v
    return out, errs

def _check_services(raw) -> tuple:
    if not isinstance(raw, dict):
        return copy.deepcopy(DEFAULT_SERVICES), ["services 需为对象"]
    errs = [f"services 含未知键 {k}" for k in raw if k not in SERVICE_KEYS]
    out = copy.deepcopy(DEFAULT_SERVICES)
    for k in SERVICE_KEYS:
        if k in raw:
            out[k], es = _check_service(k, raw[k])
            errs.extend(es)
    return out, errs

def _valid_template(body) -> tuple:
    if not isinstance(body, str):
        return False, "需为字符串"
    if not body.strip():
        return False, "不能为空"
    if len(body) > _TEMPLATE_MAX:
        return False, f"不能超过 {_TEMPLATE_MAX} 字"
    if not _BRACES_OK.fullmatch(body):
        return False, "变量花括号未闭合或嵌套"
    return True, ""

def _check_templates(raw) -> tuple:
    if not isinstance(raw, dict):
        return dict(DEFAULT_TEMPLATES), ["templates 需为对象"]
    errs = [f"templates 含未知键 {k}" for k in raw if k not in TEMPLATE_IDS]
    out = dict(DEFAULT_TEMPLATES)
    for k in TEMPLATE_IDS:
        if k in raw:
            ok, msg = _valid_template(raw[k])
            if ok:
                out[k] = raw[k]
            else:
                errs.append(f"templates.{k} {msg}")
    return out, errs

# ---------------- 读取 ----------------

def _read_checked(raw: dict) -> dict:
    """把任意 dict 整理成合法配置；非法项回落默认并汇总错误文案（不抛出）。"""
    out = _wrap_defaults()
    errors = []
    for k in raw:
        if k not in ("schema_version",) + SECTIONS:
            errors.append(f"未知顶层字段 {k}")
    if "schema_version" in raw and raw["schema_version"] != SCHEMA_VERSION:
        errors.append(f"schema_version={raw['schema_version']} 不受支持，已整体回落默认")
        return _wrap_defaults()
    if "patrol" in raw:
        out["patrol"], es = _check_patrol(raw["patrol"])
        errors.extend(es)
    if "services" in raw:
        out["services"], es = _check_services(raw["services"])
        errors.extend(es)
    if "templates" in raw:
        out["templates"], es = _check_templates(raw["templates"])
        errors.extend(es)
    out["_degraded"] = bool(errors)
    out["_errors"] = errors
    return out

def load_config() -> dict:
    """读配置并与默认值合并；文件缺失/坏 JSON/非法字段逐项回落默认，永不抛出。"""
    try:
        st = os.stat(CONFIG_FILE)
        mkey = (getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)), st.st_size)
    except OSError:
        d = _wrap_defaults()
        d.update({"_degraded": False, "_errors": []})
        return d
    if _cache["key"] == mkey and _cache["data"] is not None:
        return copy.deepcopy(_cache["data"])
    errors = []
    raw = {}
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raise ValueError("顶层需为对象")
    except (OSError, ValueError, TypeError) as e:
        raw = {}
        errors.append(f"配置文件不可读，已整体回落默认：{type(e).__name__}")
    out = _read_checked(raw) if raw else _wrap_defaults()
    if errors:
        out["_degraded"] = True
        out["_errors"] = errors + out.get("_errors", [])
    _cache["key"], _cache["data"] = mkey, copy.deepcopy(out)
    return out

# ---------------- 写入 ----------------

def _audit(event: str, ok: bool, section: str = "", keys: list = None, detail: str = "",
           operator: str = "", ip: str = "") -> None:
    try:
        os.makedirs(os.path.dirname(OPS_LOG_FILE) or ".", exist_ok=True)
        entry = {
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "event": event,
            "ok": bool(ok),
            "tag": "",
            "operator": operator or "后台操作员",
            "ip": ip or "",
            "section": section,
            "keys": sorted(keys or []),
            "detail": detail,
        }
        with open(OPS_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        logger.exception("写入配置变更审计失败")

def _persist(sections: dict) -> None:
    """原子写：上一版留 .bak，临时文件 + os.replace；失败向上抛，由调用方转成 (False, 说明)。"""
    body = {"schema_version": SCHEMA_VERSION}
    for s in SECTIONS:
        body[s] = sections[s]
    os.makedirs(os.path.dirname(CONFIG_FILE) or ".", exist_ok=True)
    if os.path.exists(CONFIG_FILE):
        try:
            shutil.copyfile(CONFIG_FILE, BAK_FILE)
        except OSError:
            logger.warning("备份 console_config.bak 失败，继续写新配置")
    tmp = f"{CONFIG_FILE}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(body, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_FILE)
    _cache["key"], _cache["data"] = None, None

def save_section(section: str, data: dict, operator: str = "", ip: str = "") -> tuple:
    """校验并保存一个分区（可只传要改的字段）；返回 (ok, 说明)。非法输入不写文件并记失败审计。"""
    keys = sorted(data) if isinstance(data, dict) else []
    if section not in SECTIONS:
        return False, f"未知分区 {section}"
    if not isinstance(data, dict):
        _audit("config_save", False, section, keys, "数据需为对象", operator, ip)
        return False, "数据需为对象"
    with _lock:
        cur = load_config()
        merged = {s: copy.deepcopy(cur[s]) for s in SECTIONS}
        errs = []
        if section == "patrol":
            p = dict(merged["patrol"])
            p.update(data)
            merged["patrol"], errs = _check_patrol(p)
        elif section == "services":
            for k, v in data.items():
                if k not in SERVICE_KEYS:
                    errs.append(f"未知服务键 {k}")
                    continue
                if not isinstance(v, dict):
                    errs.append(f"services.{k} 需为对象")
                    continue
                one = dict(merged["services"].get(k, DEFAULT_SERVICES[k]))
                for f in v:
                    if f not in _SERVICE_FIELDS:
                        errs.append(f"services.{k} 含未知字段 {f}")
                    else:
                        one[f] = v[f]
                merged["services"][k], es = _check_service(k, one)
                errs.extend(es)
        else:
            tpl = dict(merged["templates"])
            for k, v in data.items():
                if k not in TEMPLATE_IDS:
                    errs.append(f"未知模板 {k}")
                    continue
                ok, msg = _valid_template(v)
                if ok:
                    tpl[k] = v
                else:
                    errs.append(f"templates.{k} {msg}")
            merged["templates"] = tpl
        if errs:
            msg = "；".join(errs)
            _audit("config_save", False, section, keys, msg, operator, ip)
            return False, msg
        try:
            _persist(merged)
        except Exception as e:
            logger.exception("写入 console_config.json 失败")
            _audit("config_save", False, section, keys, f"写入失败：{type(e).__name__}", operator, ip)
            return False, "写入配置失败"
    _audit("config_save", True, section, keys, "保存成功", operator, ip)
    return True, "已保存"

def reset_section(section: str, operator: str = "", ip: str = "") -> tuple:
    """把一个分区恢复为默认值并写盘；返回 (ok, 说明)。"""
    if section not in SECTIONS:
        return False, f"未知分区 {section}"
    with _lock:
        cur = load_config()
        merged = {s: copy.deepcopy(cur[s]) for s in SECTIONS}
        defaults = _wrap_defaults()
        merged[section] = defaults[section]
        try:
            _persist(merged)
        except Exception as e:
            logger.exception("恢复默认配置失败")
            _audit("config_reset", False, section, [], f"写入失败：{type(e).__name__}", operator, ip)
            return False, "写入配置失败"
    _audit("config_reset", True, section, [], "恢复默认", operator, ip)
    return True, "已恢复默认"

def get_service_complete_node(tag: str) -> str:
    """某流程在「服务目录」里配置的完成节点 ID 串（console_config.json services 分区）。

    值是 `workflow_nodebase.id` 的逗号分隔串（如 "45,46"），空串=未配=按归档口径。
    后台改后即时生效（load_config 按 mtime 失效缓存）。解析成 int 列表交给
    db.parse_node_id_list，本函数只负责读原始配置值。
    """
    try:
        c = load_config().get("services", {}).get(str(tag))
    except Exception:
        return ""
    return str((c or {}).get("complete_node") or "").strip()

def export_config() -> str:
    """导出为可直接下载的 JSON 文本（剔除 `_degraded` 等下划线元字段）。"""
    cur = load_config()
    body = {"schema_version": SCHEMA_VERSION}
    for s in SECTIONS:
        body[s] = cur[s]
    return json.dumps(body, ensure_ascii=False, indent=2)

def import_config(text: str, operator: str = "", ip: str = "") -> tuple:
    """导入 JSON：schema 与全部字段校验通过才落盘，任一非法整体拒绝；返回 (ok, 说明)。"""
    try:
        raw = json.loads(text or "")
    except (TypeError, ValueError):
        _audit("config_import", False, "", [], "JSON 解析失败", operator, ip)
        return False, "JSON 解析失败"
    if not isinstance(raw, dict):
        _audit("config_import", False, "", [], "顶层需为对象", operator, ip)
        return False, "顶层需为对象"
    errs = []
    if raw.get("schema_version") != SCHEMA_VERSION:
        errs.append(f"schema_version 必须为 {SCHEMA_VERSION}")
    for k in raw:
        if k not in ("schema_version",) + SECTIONS:
            errs.append(f"未知顶层字段 {k}")
    norm = {}
    checkers = (("patrol", _check_patrol), ("services", _check_services), ("templates", _check_templates))
    for name, fn in checkers:
        if name not in raw:
            errs.append(f"缺少分区 {name}")
            continue
        norm[name], es = fn(raw[name])
        errs.extend(es)
    if errs:
        msg = "；".join(errs)
        _audit("config_import", False, "", [], msg, operator, ip)
        return False, msg
    with _lock:
        try:
            _persist(norm)
        except Exception as e:
            logger.exception("导入配置写盘失败")
            _audit("config_import", False, "", [], f"写入失败：{type(e).__name__}", operator, ip)
            return False, "写入配置失败"
    _audit("config_import", True, "", sorted(raw.keys()), "导入成功", operator, ip)
    return True, "已导入"
