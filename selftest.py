"""核心逻辑自检：签名 / 过期 / 缓存TTL / 原子写入。不依赖 Flask 运行时，直接跑。"""
import os
import sys
import tempfile
import time
from urllib.parse import urlsplit as _urlsplit

# 用独立密钥跑，避免读到 .env 里的空值
os.environ["EXIT_H5_HMAC_SECRET"] = "selftest-secret"
os.environ["EXIT_PAGE_TTL_SECONDS"] = "3600"
os.environ["EXIT_CACHE_TTL_SECONDS"] = "1"
os.environ["OA_DB_PASSWORD"] = "dummy-for-import"

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 屏蔽 .env：自检只认下面显式设置的环境变量，否则本机 .env 里的真实值会污染断言
import types
_stub = types.ModuleType("dotenv")
_stub.load_dotenv = lambda *a, **k: None
sys.modules["dotenv"] = _stub

import importlib
import config
importlib.reload(config)
from services import common
importlib.reload(common)


def check(name, cond, detail=""):
    print(("  PASS " if cond else "  FAIL ") + name + (f"  {detail}" if detail else ""))
    if not cond:
        raise AssertionError(name)


print("[1] 签名与校验")
url = common.make_page_url("/spa/H5/exit", "353228")
check("URL 带 e 与 s", "?e=" in url and "&s=" in url, url)
exp = int(url.split("?e=")[1].split("&")[0])
sig = url.split("&s=")[1]
ok, _ = common.verify_page_token("353228", str(exp), sig)
check("合法签名通过", ok)

bad, reason = common.verify_page_token("353229", str(exp), sig)
check("换单号后被拒", not bad, reason)

bad2, reason2 = common.verify_page_token("353228", str(exp), sig[:-1] + "x")
check("签名被篡改后拒", not bad2, reason2)

bad3, reason3 = common.verify_page_token("353228", str(int(time.time()) - 10), common.sign_page("353228", int(time.time()) - 10))
check("过期链接被拒", not bad3, reason3)

bad4, _ = common.verify_page_token("353228", "", "")
check("缺参数被拒", not bad4)

print("[1b] TTL=0 只签名不过期（二维码寿命跟纸质单走）")
os.environ["EXIT_PAGE_TTL_SECONDS"] = "0"
importlib.reload(config)
importlib.reload(common)
url_forever = common.make_page_url("/spa/H5/exit", "353228")
check("URL 无 e 只有 s", "?s=" in url_forever and "&e=" not in url_forever, url_forever)
sig_forever = url_forever.split("?s=")[1]
ok_f, _ = common.verify_page_token("353228", "", sig_forever)
check("无 e 时签名有效即放行", ok_f)
# 关键：带过期签名的网址，不能删掉 e 来绕过过期
old_exp = int(time.time()) - 10
old_sig = common.sign_page("353228", old_exp)
expired_ok, reason_expired = common.verify_page_token("353228", str(old_exp), old_sig)
check("过期签名仍被拒（TTL=0 不影响）", not expired_ok, reason_expired)
strip_ok, _ = common.verify_page_token("353228", "", old_sig)
check("去掉 e 不能绕过过期", not strip_ok)
moved_ok, _ = common.verify_page_token("353229", "", sig_forever)
check("永久签名不能挪用到别的单号", not moved_ok)
os.environ["EXIT_PAGE_TTL_SECONDS"] = "3600"
importlib.reload(config)
importlib.reload(common)

print("[2] 未配密钥时降级为旧行为")
os.environ["EXIT_H5_HMAC_SECRET"] = ""
importlib.reload(config)
importlib.reload(common)
check("裸 URL 无参数", common.make_page_url("/spa/H5/exit", "353228") == "/spa/H5/exit/353228.html")
ok5, _ = common.verify_page_token("353228", "", "")
check("未配密钥直接放行", ok5)

print("[3] 缓存 TTL + 原子写入")
os.environ["EXIT_H5_HMAC_SECRET"] = ""
os.environ["EXIT_CACHE_TTL_SECONDS"] = "1"
importlib.reload(config)
importlib.reload(common)

tmpdir = tempfile.mkdtemp()
calls = {"n": 0}


def fake_query(rid):
    calls["n"] += 1
    return {"requestid": rid, "v": 1}


def fake_render(data, data_hash=""):
    return f"<html><!-- DATA_HASH: {data_hash} --><body>rid={data['requestid']}</body></html>"


r1 = common.generate_or_read_page("1001", tmpdir, "/spa/H5/exit", fake_query, fake_render)
check("首次生成", r1["action"] == "overwrite_and_read")
check("首次查库 1 次", calls["n"] == 1)

r2 = common.generate_or_read_page("1001", tmpdir, "/spa/H5/exit", fake_query, fake_render)
check("TTL 内命中缓存", r2["action"] == "read_existing")
check("缓存命中不查库", calls["n"] == 1)

time.sleep(1.2)
r3 = common.generate_or_read_page("1001", tmpdir, "/spa/H5/exit", fake_query, fake_render)
check("超过 TTL 强制重查", r3["action"] == "overwrite_and_read", r3["msg"])
check("重查后查库 2 次", calls["n"] == 2)

page = os.path.join(tmpdir, "1001.html")
check("无 tmp 残留", not [f for f in os.listdir(tmpdir) if f.endswith(".tmp")], str(os.listdir(tmpdir)))
check("内容完整", "rid=1001" in open(page, encoding="utf-8").read())

print("[4] EXIT_PUBLIC_BASE_URL 绝对地址")
os.environ["EXIT_PUBLIC_BASE_URL"] = "http://192.168.70.49:5000/"
importlib.reload(config)
importlib.reload(common)
abs_url = common.make_page_url("/spa/H5/exit", "353228")
check("返回绝对地址", abs_url == "http://192.168.70.49:5000/spa/H5/exit/353228.html", abs_url)

os.environ["EXIT_PUBLIC_BASE_URL"] = ""
importlib.reload(config)
importlib.reload(common)
rel_url = common.make_page_url("/spa/H5/exit", "353228")
check("留空时仍返回相对路径", rel_url == "/spa/H5/exit/353228.html", rel_url)

print("[5] extract_req_id 宽容取参")
from flask import Flask, request
from routes.permit_api import extract_req_id

_t = Flask(__name__)


def _rid(**kw):
    with _t.test_request_context(**kw):
        return extract_req_id()


cases = [
    ("JSON 小写", dict(method="POST", json={"requestid": 353228}), "353228"),
    ("JSON 驼峰", dict(method="POST", json={"requestId": "353228"}), "353228"),
    ("JSON 大写", dict(method="POST", json={"REQUESTID": "353228"}), "353228"),
    ("JSON 下划线", dict(method="POST", json={"request_id": "353228"}), "353228"),
    ("表单", dict(method="POST", data={"requestid": "353228"}), "353228"),
    ("查询串", dict(method="GET", query_string={"requestId": "353228"}), "353228"),
    ("纯文本", dict(method="POST", data="353228", content_type="text/plain"), "353228"),
    ("XML", dict(method="POST", data="<req><requestid>353228</requestid></req>", content_type="text/xml"), "353228"),
    ("空 body", dict(method="POST", data=""), ""),
    ("非法字符", dict(method="POST", data="abc"), ""),
]
for name, ctx, want in cases:
    got = _rid(**ctx)
    check(f"{name} → {want or '(空)'}", got == want, f"got={got!r}")

print("[6] 内部物资出门证模板注入")
from services.internal_exit_724 import build_h5_html_724

_demo = {
    "requestid": "740001", "typeName": "内部物资出门证", "no": "ZBCZ-2026-0001", "status": "已审批",
    "sqdw": "制造中心", "sqbm": "冲压车间", "sqr": "赵启明", "sqrq": "2026-12-03",
    "plate": "浙D2K68M", "recvUnit": "机加车间", "reason": "模具保养调拨", "bz": "点收后回签",
    "items": [{"no": 1, "name": "下模座", "qty": "2", "note": "待保养"}],
    "flowLogs": [{"node": "部门负责人", "actor": "孙磊", "action": "批准",
                  "time": "2026-12-03 09:20", "remark": "同意", "state": "done"}],
    "snapshotAt": "2026-12-03 10:12",
}
_h = build_h5_html_724(_demo, data_hash="a" * 32)
check("模板存在且已注入 JSON", _h.count('id="doc-data"') == 1 and "740001" in _h)
check("未残留 null 占位", 'id="doc-data">null' not in _h)
check("带 DATA_HASH 注释", _h.startswith("<!-- DATA_HASH: " + "a" * 32 + " -->"))
check("核验码注入 hash", '"token": "' + "a" * 32 + '"' in _h)
check("明细与签批已渲染", all(k in _h for k in ("下模座", "孙磊", "同意", "机加车间")))
check("明细带列标题（名称/数量/备注）",
      all(k in _h for k in ('class="ihead"', "物资名称及规格", ">数量<", ">备注<")))

# 版式回归：调拨去向只放单位名，接收部门/接收人挪到「单据信息」与申请侧左右配对。
# 这两条防的是「又被塞回调拨去向变成三行堆叠」的老版式。
import io as _io
import os as _os
from config import BASE_DIR as _BASE
_src724 = _io.open(_os.path.join(_BASE, "templates", "internal_exit.html"), encoding="utf-8").read()
check("调拨去向不再有 v.sub 副行", "v.sub" not in _src724 and "v\\.sub" not in _src724)
check("单据信息按 申请|接收 成对渲染",
      "pair('申请部门'" in _src724 and "'接收部门'" in _src724
      and "pair('经办人'" in _src724 and "'接收人'" in _src724)

print("[6b] 三个流程模板均已外置且注入方式一致")
import io as _io
import os as _os
from config import BASE_DIR as _BASE
from services.exit_719 import build_h5_html_719
from services.temp_exit_720 import build_h5_html_720

_TPL = {
    "exit_719.html": build_h5_html_719,
    "temp_exit_720.html": build_h5_html_720,
    "internal_exit.html": build_h5_html_724,
}
for tpl, fn in _TPL.items():
    path = _os.path.join(_BASE, "templates", tpl)
    check(f"{tpl} 存在于 templates/", _os.path.isfile(path))
    src = _io.open(path, encoding="utf-8").read()
    check(f"{tpl} 无 f-string 双大括号残留", "{{" not in src and "}}" not in src)
    out = fn({"requestid": "1", "no": "N1", "items": [], "flowLogs": []}, data_hash="b" * 32)
    check(f"{tpl} 注入后无 null 占位", 'id="doc-data">null' not in out)
    check(f"{tpl} 带 DATA_HASH 注释", out.startswith("<!-- DATA_HASH: " + "b" * 32 + " -->"))

# 719/720 的 service 不得再内联 HTML（这是本次外置的核心目的）
for svc in ("exit_719.py", "temp_exit_720.py", "internal_exit_724.py"):
    py = _io.open(_os.path.join(_BASE, "services", svc), encoding="utf-8").read()
    check(f"{svc} 不含内联 <style>", "<style>" not in py)
    check(f"{svc} 走 make_h5_builder", "make_h5_builder" in py)

# 日志后台登录页是普通字符串，不是 f-string，里面出现 {{ }} 会让 CSS 全丢
from logger_admin import _LOGIN_HTML
check("登录页无 f-string 双大括号残留", "{{" not in _LOGIN_HTML and "}}" not in _LOGIN_HTML)


print("[7] 流程状态映射（未归档不得显示为已审批）")
from db import query_flow_status


class _FakeCursor:
    """只喂 workflow_requestbase 那一行，验证状态映射表。"""

    def __init__(self, row):
        self._row = row

    def execute(self, *a, **kw):
        pass

    def fetchone(self):
        return self._row


for _ntype, _want, _lv in [
    ("3", "已审批", "ok"),
    ("1", "审批中", "warn"),
    ("2", "已退回", "bad"),
    ("0", "待提交", "warn"),
    ("9", "状态未知", "bad"),
]:
    _got = query_flow_status(_FakeCursor({"currentnodetype": _ntype, "deleted": 0}), "1")
    check(f"currentnodetype={_ntype} → {_want}", _got == (_want, _lv), str(_got))

check("已删除单 → 已作废",
      query_flow_status(_FakeCursor({"currentnodetype": "3", "deleted": 1}), "1") == ("已作废", "bad"))
check("流程记录不存在 → 流程不存在",
      query_flow_status(_FakeCursor(None), "1") == ("流程不存在", "bad"))

print("[8] 724 主表/明细表字段映射（字段名写错会静默出空白页）")
import services.internal_exit_724 as _m724


class _RowCursor:
    """按 SQL 关键字喂不同结果集，模拟主表/明细/流程日志。"""

    def __init__(self, main_row, dt_rows, flow_row, logs):
        self._q = []
        self._main, self._dt, self._flow, self._logs = main_row, dt_rows, flow_row, logs
        self._cur = None

    def execute(self, sql, params=None):
        s = " ".join(sql.split()).lower()
        if "from formtable_main_724 " in s or "from formtable_main_724 where" in s:
            self._cur = [self._main]
        elif "_dt1" in s:
            self._cur = self._dt
        elif "workflow_requestbase" in s:
            self._cur = [self._flow]
        elif "workflow_requestlog" in s:
            self._cur = self._logs
        else:
            self._cur = []

    def fetchone(self):
        return self._cur[0] if self._cur else None

    def fetchall(self):
        return self._cur or []


_main = {
    "id": 1, "requestId": 990001, "lcbh": "NBWZ-2026-0001", "sqdw": 11, "sqbm": 22,
    "sqr": 33, "sqrq": "2026-12-04", "cph": "浙A12345", "jsdw": 13,
    # 新增的三个接收方字段在库里存字符串（浏览按钮 text 列），故意用 str 断言解析分支
    "jsbm": "22", "jsr": "33",
    "ccly": "设备调拨至分厂", "bz": "夜间不得出门", "xgfj": "",
}
_dt = [{"id": 1, "wzmcjgg": "数控机床", "sl": 2, "bz": "含附件"},
       {"id": 2, "wzmcjgg": "配电柜", "sl": 1, "bz": ""}]
_orig_conn = _m724.get_db_connection
_m724.get_db_connection = lambda: type("C", (), {"cursor": lambda s, as_dict=True: _RowCursor(_main, _dt, {"currentnodetype": "3", "deleted": 0}, []), "close": lambda s: None})()
_orig_resolve = _m724.resolve_org_name
_m724.resolve_org_name = lambda c, raw, kind: (
    # id=13 两张表都有：部门表是风控法务部、单位表是精工复合材料。
    # 回归点：recvUnit 必须按 company 查，recvDept 必须按 dept 查，否则会互相串名。
    "风控法务部" if str(raw) == "13" and kind == "dept"
    else "精工复合材料有限公司" if str(raw) == "13"
    else {"11": "测试公司", "22": "测试部门"}.get(str(raw), str(raw))
)
_orig_u = _m724.resolve_user_name
_m724.resolve_user_name = lambda c, raw: "张三"
try:
    _d = _m724.query_doc_bundle_724("990001")
    check("724 主表 lcbh → no", _d["no"] == "NBWZ-2026-0001", _d["no"])
    check("724 主表 cph → plate", _d["plate"] == "浙A12345", _d["plate"])
    check("724 主表 jsdw → recvUnit（按单位表，非部门同名 id）",
          _d["recvUnit"] == "精工复合材料有限公司", _d["recvUnit"])
    check("724 主表 jsbm → recvDept（按部门表，字符串值也要解析）",
          _d["recvDept"] == "测试部门", _d["recvDept"])
    check("724 主表 jsr → recvPerson", _d["recvPerson"] == "张三", _d["recvPerson"])
    check("724 主表 ccly → reason", _d["reason"] == "设备调拨至分厂", _d["reason"])
    check("724 明细 2 条", len(_d["items"]) == 2, len(_d["items"]))
    check("724 明细 wzmcjgg → name", _d["items"][0]["name"] == "数控机床", _d["items"][0])
    check("724 明细 sl → qty", _d["items"][0]["qty"] == "2", _d["items"][0])
    check("724 明细 bz → note", _d["items"][0]["note"] == "含附件", _d["items"][0])
    check("724 归档单 → 已审批/ok", (_d["status"], _d["statusLevel"]) == ("已审批", "ok"), _d["status"])
    check("724 序号从 1 递增", [_i["no"] for _i in _d["items"]] == [1, 2], _d["items"])
finally:
    _m724.get_db_connection = _orig_conn
    _m724.resolve_org_name = _orig_resolve
    _m724.resolve_user_name = _orig_u

print("[8b] 720 是否返回厂区 → 预计返厂时间联动（选否必须抹掉时间）")
import services.temp_exit_720 as _m720

class _Cur720:
    """720 只用到 main / dt1 / 流程日志三类查询，按 SQL 关键字分派。"""

    def __init__(self, main_row, dt_rows):
        self._main, self._dt, self._cur = main_row, dt_rows, []

    def execute(self, sql, params=None):
        s = " ".join(sql.split()).lower()
        if "_dt1" in s:
            self._cur = self._dt
        elif "formtable_main_720" in s:
            self._cur = [self._main]
        else:
            self._cur = []

    def fetchone(self):
        return self._cur[0] if self._cur else None

    def fetchall(self):
        return self._cur or []

_orig720 = (_m720.get_db_connection, _m720.resolve_select_label,
            _m720.resolve_org_name, _m720.resolve_user_name)
_m720.resolve_select_label = lambda c, t, f, v: {"0": "是", "1": "否"}.get(str(v), "") if f == "sffhcq" else "临时发货"
_m720.resolve_org_name = lambda c, raw, kind: "某公司"
_m720.resolve_user_name = lambda c, raw: "李四"

def _bundle720(sffhcq, yjfcsj):
    row = {"id": 1, "requestId": 900001, "lcbh": "CW04-1", "sqrq": "2026-12-04",
           "sffhcq": sffhcq, "yjfcsj": yjfcsj, "cphm": "", "bz": "", "wzccly": "",
           "cclx": 1, "sqdw": 1, "sqbm": 1, "sqr": 1}
    cur = _Cur720(row, [])
    _m720.get_db_connection = lambda: type("C", (), {"cursor": lambda s, as_dict=True: cur, "close": lambda s: None})()
    return _m720.query_doc_bundle_720("900001")

try:
    _d = _bundle720(1, "2026-12-10 08:00")
    check("选否 → backCampus=否", _d["backCampus"] == "否", _d["backCampus"])
    check("选否 → yjfcsj 被抹空（历史残留不显示）", _d["yjfcsj"] == "", _d["yjfcsj"])
    _d = _bundle720(0, "2026-12-10 08:00")
    check("选是 → backCampus=是", _d["backCampus"] == "是", _d["backCampus"])
    check("选是 → yjfcsj 保留", _d["yjfcsj"] == "2026-12-10 08:00", _d["yjfcsj"])
    _d = _bundle720(None, "2026-12-10 08:00")
    check("历史单无该字段 → backCampus 空", _d["backCampus"] == "", _d["backCampus"])
    check("历史单无该字段 → yjfcsj 照旧保留", _d["yjfcsj"] == "2026-12-10 08:00", _d["yjfcsj"])
finally:
    (_m720.get_db_connection, _m720.resolve_select_label,
     _m720.resolve_org_name, _m720.resolve_user_name) = _orig720

print("[9] requestid 严格校验（挡在 SQL 之前）")
from routes.permit_api import is_valid_request_id as _valid

for _v, _want, _why in [
    ("354819", True, "正常单号"),
    ("000123", True, "带前导零但数值合法"),
    ("1", True, "最短合法"),
    ("2147483647", True, "int 上限"),
    ("", False, "空串"),
    ("   ", False, "全空格"),
    ("abc", False, "非数字"),
    ("12a4", False, "混字母"),
    ("-123", False, "负数"),
    ("1.5", False, "小数"),
    ("2147483648", False, "超 int 上限"),
    ("1234567890123456789", False, "超 18 位"),
    ("000", False, "全零"),
    (" 354819 ", True, "两侧空格应被容忍"),
]:
    _got = _valid(_v)
    check(f"requestid {(_v or '(空)')!r} → {_want}（{_why}）", _got == _want, f"got={_got}")

check("非字符串输入（None）被拒", _valid(None) is False)
check("非字符串输入（int）被拒", _valid(354819) is False)

print("[10] DbError 带出错阶段，便于日志定位")
from db import DbError, run_query


class _FailCursor:
    def __init__(self, err):
        self._err = err

    def execute(self, *a, **kw):
        raise self._err


try:
    run_query(_FailCursor(RuntimeError("boom")), "724.detail", "SELECT 1")
    check("run_query 应抛 DbError", False)
except DbError as _e:
    check("DbError 记录阶段", _e.stage == "724.detail", _e.stage)
    check("DbError 保留原因", isinstance(_e.cause, RuntimeError), str(_e.cause))
    check("DbError 消息含阶段与原因", "724.detail" in str(_e) and "boom" in str(_e), str(_e))

print("[11] 非 ASCII Token 不能抛异常（否则一个中文头就刷 500）")
from services.common import safe_compare

check("中文 vs 英文 → False 而非 TypeError", safe_compare("中文token", "realtoken") is False)
check("中文 vs 同串 → True（UTF-8 字节比较）", safe_compare("中文token", "中文token") is True)
check("空串 vs 空串 → True", safe_compare("", "") is True)
check("空串 vs 非空 → False", safe_compare("", "abc") is False)
try:
    safe_compare("emoji🔥", "abc")
    check("emoji 不抛异常", True)
except TypeError as _e:
    check("emoji 不抛异常", False, str(_e))

print("[12] 请求体上限已设置（挡住超大 POST 吃光 worker 内存）")
from config import MAX_CONTENT_LENGTH as _mcl

check("MAX_CONTENT_LENGTH 为正整数", isinstance(_mcl, int) and _mcl > 0, _mcl)
check("默认 32MB", _mcl == 32 * 1024 * 1024, _mcl)
check("大于 AI 接口的 20MB 单图上限", _mcl > 20 * 1024 * 1024, _mcl)

print("[13] CORS 白名单按主机名匹配（OA 域名/外网/内网三个入口都要放行）")
from app import app as _app, _CORS_HOSTS as _hosts
from config import _CORS_DEFAULT as _cors_default

# .env 里的 EXIT_CORS_ORIGINS 是"追加"不是"覆盖"：不论 .env 写了什么，
# 三入口都必须还在。以前用 `getenv(...) or default`，.env 填一条就废掉另外两条。
_default_hosts = {_urlsplit(o).hostname for o in _cors_default.split(",") if o.strip()}
check("默认三入口未被 .env 覆盖", _default_hosts <= _hosts, _hosts)

check("默认白名单含域名", "oa.jgtec.com.cn" in _hosts, _hosts)
check("默认白名单含外网", "60.190.213.101" in _hosts, _hosts)
check("默认白名单含内网", "192.168.70.66" in _hosts, _hosts)

_c = _app.test_client()
for _o, _want in [
    ("http://oa.jgtec.com.cn", True),
    ("https://oa.jgtec.com.cn", True),
    ("http://oa.jgtec.com.cn:8080", True),      # 换协议/端口不该失效
    ("https://60.190.213.101:8443", True),
    ("http://192.168.70.66", True),
    ("http://evil.com", False),
    ("http://192.168.70.49:5000", False),        # 服务自身地址不是 OA，不放行
]:
    _r = _c.options("/api/temp-exit-permit/build-by-req", headers={
        "Origin": _o,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type,x-api-token",
    })
    _acao = _r.headers.get("Access-Control-Allow-Origin")
    check("%s 预检 %s" % (_o, "放行" if _want else "拦截"),
          (_acao == _o) if _want else (_acao is None), _acao)
    if _want:
        check("%s 预检带 Allow-Headers" % _o, "x-api-token" in (_r.headers.get("Access-Control-Allow-Headers") or "").lower())

print("[10] SQL Server 错误码提取（探针与 503 响应共用）")
from db_check import extract_error_code, ERROR_HINTS

# pymssql 的 args 形态不统一，这 8 种都要认。少一种，运维就拿不到处置建议。
for _args, _want, _why in [
    ((20002, b"Adaptive Server is unavailable"), 20002, "args=(code,bytes)"),
    ("Login failed for user 'oaflask'. (18456)", 18456, "码只在正文"),
    ("Query timeout expired (-2)", -2, "正文负码"),
    ("DB-Lib error message 20009, severity 9", 20009, "DB-Lib 文本码"),
    (((4060, "Cannot open database"),), 4060, "嵌套 args"),
    ((20047, "Connection reset"), 20047, "普通 tuple"),
    ('(207, b"Invalid column name")', 207, "正文 (code, msg)"),
    ((1205, "deadlock"), 1205, "死锁"),
]:
    _exc = RuntimeError(*_args) if isinstance(_args, tuple) else RuntimeError(_args)
    _got = extract_error_code(_exc)
    check(f"错误码 {_want} 从 {_why} 提取", _got == _want, f"got={_got}")

check("无码时返回 None 而非编造", extract_error_code(ValueError("plain")) is None)
check("每个码都有处置建议", all(ERROR_HINTS.get(c) for c in (18456, 4060, 20009, 20002, -2, 1205, 207, 229)))

print("[11] 503 响应能说清是哪一步、哪个码")
from db import DbError, describe_db_error, describe_connect_error
_cause = RuntimeError("Login failed for user 'oaflask'. (18456)")
_e = DbError("connect", _cause)
_code, _hint = describe_db_error(_e.cause)
check("18456 被翻译", _code == 18456 and "登录被拒" in _hint, _hint[:30])
_conn = describe_connect_error(_cause)
check("连接提示带目标库与账号", "ecology" in _conn and "oaflask" in _conn, _conn[:60])

print("\n全部通过")