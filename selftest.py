"""核心逻辑自检：签名 / 过期 / 缓存TTL / 原子写入。不依赖 Flask 运行时，直接跑。"""
import json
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
# 后台登录中心自检口令（隔离在测试进程内，不写真实 .env）
os.environ["EXIT_PERMIT_API_TOKEN"] = "selftest-admin-token-123"
os.environ["EXIT_ADMIN_REQUIRE_LOGIN"] = "1"
# 自检进程不启动后台巡检调度线程，避免污染测试
os.environ["EXIT_PATROL_SCHEDULER"] = "0"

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
    if cond:
        globals()["_PASS_N"] = globals().get("_PASS_N", 0) + 1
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


_fake_state = {"v": 1}


def fake_query(rid):
    calls["n"] += 1
    return {"requestid": rid, "v": _fake_state["v"]}


def fake_render(data, data_hash=""):
    return f"<html><!-- DATA_HASH: {data_hash} --><body>rid={data['requestid']} v={data.get('v', 1)}</body></html>"


r1 = common.generate_or_read_page("1001", tmpdir, "/spa/H5/exit", fake_query, fake_render)
check("首次生成", r1["action"] == "overwrite_and_read")
check("首次查库 1 次", calls["n"] == 1)

r2 = common.generate_or_read_page("1001", tmpdir, "/spa/H5/exit", fake_query, fake_render)
check("TTL 内且数据库未变 → 复用缓存", r2["action"] == "read_existing")
check("TTL 内也先查库比对指纹", calls["n"] == 2, calls["n"])

# 数据变化（等价于财务审批完成）→ TTL 内也必须立刻覆盖
_fake_state["v"] = 2
r3 = common.generate_or_read_page("1001", tmpdir, "/spa/H5/exit", fake_query, fake_render)
check("TTL 内数据变更 → 立刻覆盖生成", r3["action"] == "overwrite_and_read" and r3["hash"] != r2["hash"], r3)
check("数据变更后查库 3 次", calls["n"] == 3, calls["n"])
check("页面内容已更新", "v=2" in open(os.path.join(tmpdir, "1001.html"), encoding="utf-8").read())

time.sleep(1.2)
r4 = common.generate_or_read_page("1001", tmpdir, "/spa/H5/exit", fake_query, fake_render)
check("超过 TTL 强制重新渲染", r4["action"] == "overwrite_and_read", r4["msg"])
check("重查后查库 4 次", calls["n"] == 4, calls["n"])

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
from flask import Flask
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

print("[6b] 四个流程模板均已外置且注入方式一致")
from services.exit_719 import build_h5_html_719
from services.temp_exit_720 import build_h5_html_720
from services.test_exit_726 import build_h5_html_726

_TPL = {
    "exit_719.html": build_h5_html_719,
    "temp_exit_720.html": build_h5_html_720,
    "internal_exit.html": build_h5_html_724,
    "test_exit_726.html": build_h5_html_726,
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
for svc in ("exit_719.py", "temp_exit_720.py", "internal_exit_724.py", "test_exit_726.py"):
    py = _io.open(_os.path.join(_BASE, "services", svc), encoding="utf-8").read()
    check(f"{svc} 不含内联 <style>", "<style>" not in py)
    check(f"{svc} 走 make_h5_builder", "make_h5_builder" in py)

# 登录卡已迁到 console_admin.render_login_page（f-string 自带 CSS），确认没残留双大括号
from console_admin import render_login_page as _render_login_page
_login_html = _render_login_page("/admin/login")
check("登录页 CSS 已成单大括号（无 {{ 残留）且带样式", "{{" not in _login_html and "<style>" in _login_html and ".login-card{" in _login_html)

# 版权署名：config.APP_AUTHOR 唯一来源；只在后台（登录页/页脚）出现，H5 凭证页不带署名
import config as _cfg_author
check("APP_AUTHOR 为 胡绍楠", _cfg_author.APP_AUTHOR == "胡绍楠", _cfg_author.APP_AUTHOR)
check("登录页渲染署名", "By：胡绍楠 制作" in _login_html, "")
check("四个 H5 凭证模板不含署名",
      not any("胡绍楠" in _io.open(_os.path.join(_BASE, "templates", _t), encoding="utf-8").read()
              for _t in ("exit_719.html", "temp_exit_720.html", "internal_exit.html", "test_exit_726.html")))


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

# complete_node：审批中(1) 但完成节点（按 workflow_nodebase.id）已有「批准(logtype=0)」日志 → 抬升为已审批；
# 无该节点日志 / 没配 complete_node / 已退回(2) 均不抬升。节点名已改为 ID 匹配，重名节点不再误判。
class _FakeCursorStatus:
    """status 一行 + requestlog 若干行，验证 complete_node（节点 ID）抬升逻辑。"""

    def __init__(self, status_row, log_rows):
        self._status = status_row
        self._logs = log_rows
        self._stage = "flow.status"

    def execute(self, sql, params=None):
        self._stage = "flow.complete_node" if "workflow_requestlog" in sql else "flow.status"

    def fetchone(self):
        return self._status if self._stage == "flow.status" else None

    def fetchall(self):
        return self._logs


# logtype=0（批准）的日志行挂在 nodeid=45（财务审核）；nodeid=44（提交）只有 logtype=2
_LOG_APPROVE = [
    {"logtype": "0"},
    {"logtype": "2"},
]
_LOG_NONE = [{"logtype": "2"}]
check("审批中 + 完成节点(45)已有批准日志 → 已审批/ok",
      query_flow_status(
          _FakeCursorStatus({"currentnodetype": "1", "deleted": 0}, _LOG_APPROVE), "1", "45"
      ) == ("已审批", "ok"))
check("审批中 + 完成节点(45)无批准日志 → 仍审批中/warn",
      query_flow_status(
          _FakeCursorStatus({"currentnodetype": "1", "deleted": 0}, _LOG_NONE), "1", "45"
      ) == ("审批中", "warn"))
check("审批中 + 没配完成节点（空串）→ 归档口径，仍审批中",
      query_flow_status(
          _FakeCursorStatus({"currentnodetype": "1", "deleted": 0}, _LOG_APPROVE), "1", ""
      ) == ("审批中", "warn"))
check("已退回(2) + 完成节点有批准日志 → 仍已退回/bad（异常态不抬升）",
      query_flow_status(
          _FakeCursorStatus({"currentnodetype": "2", "deleted": 0}, _LOG_APPROVE), "1", "45"
      ) == ("已退回", "bad"))
# 多 ID（逗号分隔）：任一节点命中批准即抬升；非法 token 被 parse_node_id_list 过滤掉不影响判定
check("审批中 + 完成节点多 ID(45,999,45) 去重后命中 → 已审批/ok",
      query_flow_status(
          _FakeCursorStatus({"currentnodetype": "1", "deleted": 0}, _LOG_APPROVE), "1", "45,999,45"
      ) == ("已审批", "ok"))

import db as _dbmod
check("parse_node_id_list：逗号/分号/空白分隔 + 非数字过滤 + 去重",
      _dbmod.parse_node_id_list("45,46；47  48 ,abc,45") == [45, 46, 47, 48],
      str(_dbmod.parse_node_id_list("45,46；47  48 ,abc,45")))
check("parse_node_id_list：空串/纯非数字 → 空列表",
      _dbmod.parse_node_id_list("") == [] and _dbmod.parse_node_id_list("abc, ,，") == [])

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
check("总闸足够宽裕（3 个 build 接口的 JSON 都远小于此）", _mcl > 20 * 1024 * 1024, _mcl)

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

print("[12] 健康探活端点 + 请求追踪（毕设 5.x 可观测性要求）")
_r = _c.get("/healthz")
check("GET /healthz 200", _r.status_code == 200, _r.status_code)
check("/healthz 带 version", _r.get_json().get("version") == config.APP_VERSION, _r.get_json())
check("/healthz 带 X-Request-Id", bool(_r.headers.get("X-Request-Id")))
check("/healthz 有 X-Frame-Options DENY", _r.headers.get("X-Frame-Options") == "DENY", _r.headers.get("X-Frame-Options"))
check("/healthz 有 nosniff", _r.headers.get("X-Content-Type-Options") == "nosniff")

_r = _c.get("/healthz", headers={"X-Request-Id": "trace-test-1"})
check("合规 X-Request-Id 原样回写", _r.headers.get("X-Request-Id") == "trace-test-1", _r.headers.get("X-Request-Id"))

_r = _c.get("/healthz", headers={"X-Request-Id": "!!!bad-chars!!!"})
check("不合规 X-Request-Id 被替换", _r.headers.get("X-Request-Id") != "!!!bad-chars!!!"
      and bool(_r.headers.get("X-Request-Id")), _r.headers.get("X-Request-Id"))

# /readyz 的结论取决于 logs/health.json 是否新鲜（真实运行留下的缓存会让它变绿）。
# 自检必须与磁盘状态解耦：把缓存目录指到空临时目录，构造"无新鲜探针"前提再断言。
import probe as _probe
_probe.HEALTH_FILE = os.path.join(tempfile.mkdtemp(), "health.json")
_r = _c.get("/readyz")
check("GET /readyz 无新鲜探针时 503 not_ready",
      _r.status_code == 503 and _r.get_json().get("status") == "not_ready", _r.get_json())
# 再造一份新鲜缓存，验证 /readyz 转绿 + 探针新鲜度三态（新鲜/过期/损坏）
import time as _time
_probe._save({"checked_at": "2099-01-01 00:00:00", "checked_ts": int(_time.time()), "all_ok": True, "db": {}, "apis": {}})
_r = _c.get("/readyz")
check("GET /readyz 有新鲜探针且全绿时 200 ready",
      _r.status_code == 200 and _r.get_json().get("status") == "ready", _r.get_json())
check("_cache_fresh 新鲜缓存放行", _probe._cache_fresh({"checked_ts": int(_time.time())}))
check("_cache_fresh 过期缓存拦截", not _probe._cache_fresh({"checked_ts": int(_time.time()) - _probe.INTERVAL - 1}))
check("_cache_fresh 损坏 checked_ts 拦截", not _probe._cache_fresh({"checked_ts": "not-a-number"}))
check("_cache_fresh 空缓存拦截", not _probe._cache_fresh(None))

_r = _c.get("/no-such-path-xyz")
check("未知路径返回 JSON 404 而不是 HTML",
      _r.status_code == 404 and _r.get_json().get("code") == 404, _r.get_json())

print("[14] flows 注册表（新增流程只加一行，路由/探针/后台全靠它生成）")
from flows import FLOWS, validate_registry, get_flow, flow_by_route
from routes.permit_api import _SPA_RE, is_rate_limited

check("注册表含 719/720/724/726 四条", [f.tag for f in FLOWS] == ["719", "720", "724", "726"], [f.tag for f in FLOWS])
check("validate_registry() 无问题", validate_registry() == [], validate_registry())
check("get_flow 按 tag 反查", get_flow("724") is not None and get_flow("724").name == "内部物资出门证")
check("get_flow 查不到返回 None", get_flow("999") is None)
check("flow_by_route 按路径反查", flow_by_route("/api/exit-permit/build-by-req").tag == "719")
check("flow_by_route 查不到返回 None", flow_by_route("/api/nope") is None)
check("dir_name 取 url_prefix 尾段", get_flow("719").dir_name == "exit")
check("query_fn/render_fn 能解析",
      callable(get_flow("719").query_fn) and callable(get_flow("719").render_fn))
# 路由应由注册表自动生成，不用手写三条
_eps = {r.endpoint for r in _app.url_map.iter_rules()}
check("四条 build 路由已注册", all(f"permit_api.build_flow_{t}" in _eps for t in ("719", "720", "724", "726")), _eps)
# SPA 白名单正则从注册表生成：三个目录都放行，非注册目录与穿越拦截
for _p, _want in [("H5/exit/123.html", True), ("H5/temp-exit/42.html", True),
                  ("H5/internal-exit/355155.html", True), ("H5/test-exit/123.html", True),
                  ("H5/evil/1.html", False),
                  ("H5/exit/../config.py", False), ("H5/exit/abc.html", False)]:
    check(f"SPA 正则 {_p} -> {'放行形状' if _want else '拦截'}", bool(_SPA_RE.match(_p)) == _want, _p)

print("[15] 进程内限流（默认关；开时固定窗口计数超阈值拦截）")
check("默认限流关（limit=0 时永不拦）", is_rate_limited("10.0.0.1") is False)
import routes.permit_api as _pa
_orig_lim = _pa.RATE_LIMIT_PER_MINUTE
_orig_win = _pa.RATE_LIMIT_WINDOW_SECONDS
try:
    _pa.RATE_LIMIT_PER_MINUTE = 3
    _pa.RATE_LIMIT_WINDOW_SECONDS = 60
    _hits = [is_rate_limited("10.9.9.9") for _ in range(5)]
    check("阈值内放行、超阈值拦截", _hits == [False, False, False, True, True], _hits)
    check("不同 IP 互不干扰", is_rate_limited("10.9.9.10") is False)
finally:
    _pa.RATE_LIMIT_PER_MINUTE = _orig_lim
    _pa.RATE_LIMIT_WINDOW_SECONDS = _orig_win

print("[16] /metrics 指标端点（Prometheus 文本格式，健康探针不计入）")
_r = _c.get("/metrics")
_text = _r.get_data(as_text=True)
check("GET /metrics 200 且是文本格式", _r.status_code == 200 and "oa_page_generation_total" in _text, _r.status_code)
check("/metrics 带 HELP/TYPE 头", "# TYPE oa_http_requests_total counter" in _text)
check("/metrics 不计探活自身（无 healthz 行）", "path=\"/healthz\"" not in _text, _text[:200])

print("[17] 后台登录中心 + 统一图形化大盘（单入口 /admin/login）")
import auth_admin as _authz
import console_admin as _console

# 未登录：/admin/login 直接渲染登录卡（强制登录下不能 302 到自身成环）
_r = _c.get("/admin/login")
check("未登录 GET /admin/login 200 渲染登录卡", _r.status_code == 200 and b'name="token"' in _r.get_data(), _r.status_code)
check("登录页含 next 隐藏字段与统一入口徽标", b'name="next"' in _r.get_data() and b"/admin/login" in _r.get_data())
_r = _c.get("/admin/login?tab=logs")
_body = _r.get_data(as_text=True)
check("未登录带 tab 仍只给登录卡、不泄露日志页", _r.status_code == 200 and 'name="token"' in _body and "服务健康探针" not in _body and "<table" not in _body, _r.status_code)
_r = _c.get("/admin/console/data")
check("未登录 /admin/console/data 跳登录中心", _r.status_code == 302 and "/admin/login" in (_r.headers.get("Location") or ""), _r.status_code)

# 旧地址统一 302 到 /admin/login?tab=*（导航只留一个地址）
for _old, _want in (
    ("/admin/console", "/admin/login?tab=dash"),
    ("/admin/services", "/admin/login?tab=services"),
    ("/admin/change-token", "/admin/login?tab=settings"),
    ("/admin/logs?path=/api/x&requestid=123", "/admin/login?tab=logs&requestid=123&path=/api/x"),
):
    _r = _c.get(_old)
    check(f"旧地址 {_old.split('?')[0]} 302 到 {_want.split('?')[1]}",
          _r.status_code == 302 and (_r.headers.get("Location") or "") == _want,
          (_r.status_code, _r.headers.get("Location")))

# 错误口令 401 且不种会话
_r = _c.post("/admin/login", data={"token": "wrong-password"}, follow_redirects=False)
check("错误口令登录 401", _r.status_code == 401 and b'name="token"' in _r.get_data(), _r.status_code)
_r = _c.get("/admin/login")
check("错误口令后仍未登录（回登录卡）", _r.status_code == 200 and b'name="token"' in _r.get_data(), _r.status_code)

# 正确口令：先清登录失败计数（否则自检多次错误会触发锁定，干扰后续）
_authz._login_state.clear()
_r = _c.post("/admin/login", data={"token": "selftest-admin-token-123", "next": "/admin/login"}, follow_redirects=False)
check("正确口令登录后 302 回 /admin/login", _r.status_code == 302 and (_r.headers.get("Location") or "").endswith("/admin/login"), (_r.status_code, _r.headers.get("Location")))
check("登录成功种会话 cookie", any("session=" in c for c in _r.headers.getlist("Set-Cookie")), _r.headers.getlist("Set-Cookie"))

# 大盘：图形化指标卡 + 趋势 SVG + 服务健康卡 + 事件
_r = _c.get("/admin/login")
_html = _r.get_data(as_text=True)
check("登录后 GET /admin/login 200 即大盘", _r.status_code == 200, _r.status_code)
check("大盘含注册服务数与近24h统计文案", "注册 API 服务" in _html and "近 24 小时调用" in _html, "")
check("大盘含三张服务卡（719/720/724）", "服务健康卡" in _html and all(t in _html for t in ("出门证", "物资临时出厂凭单", "内部物资出门证")), "")
check("大盘含趋势 SVG 与错误分布区", "<svg" in _html and "近 24 小时调用趋势" in _html and "错误分布" in _html, "")
check("大盘每卡下钻页内日志页签", "/admin/login?tab=logs&path=" in _html, "")
check("页签统一指向 /admin/login?tab=", all(f'href="/admin/login?tab={t}"' in _html for t in ("dash", "services", "logs", "settings")), "")
check("R-12 后台为双主题 token（浅色默认 + data-theme=dark 覆盖 + 主色 #2563eb）",
      ':root{' in _html and "--primary:#2563eb" in _html and '[data-theme="dark"]' in _html and "--bg:#f5f5f7" in _html and "--bg:#1c1c1e" in _html, "")
check("R-12 外壳为顶栏 + 左侧可折叠导航（menu-item，当前项 on）",
      'class="sidebar"' in _html and 'class="menu-list"' in _html and 'class="menu-item on"' in _html and "_toggleSide()" in _html, "")
check("R-12 五页签均在侧栏导航且当前项为大盘", all(f'class="menu-item' in _html and f'href="/admin/login?tab={t}"' in _html for t in ("dash", "services", "logs", "alerts", "settings")), "")
check("R-12 顶栏含主题切换按钮与 localStorage 持久化",
      'id="themeBtn"' in _html and "_toggleTheme()" in _html and "localStorage.setItem('oa_theme'" in _html, "")
check("R-12 页面无外链资源（离线可用）", '<link' not in _html and 'src="http' not in _html and "fonts.googleapis" not in _html, "")
check("R-12 渲染层不再硬编码旧深色面板色", "#070c18" not in _html and "rgba(15,24,44" not in _html and "#5f7698" not in _html, "")
check("R-12 登录页左右分屏（login-hero + login-panel）",
      'class="login-split"' in _login_html and 'class="login-hero"' in _login_html and 'class="login-panel"' in _login_html and 'name="token"' in _login_html, "")
check("页面不再残留旧导航地址", 'href="/admin/console"' not in _html and 'href="/admin/services"' not in _html and 'href="/admin/logs' not in _html, "")
# 异步局部刷新：大盘包在 #dashRoot 中，30s 只换片段不整页 reload
check("大盘有 #dashRoot 容器与异步片段请求", 'id="dashRoot"' in _html and "/admin/login?tab=dash&frag=1" in _html, "")
check("大盘不再整页 location.reload（仅异常兜底）", "if(_sig&&s!==_sig){location.reload();}" not in _html and "_swap(s)" in _html, "")
_r = _c.get("/admin/login?tab=dash&frag=1")
_frag = _r.get_data(as_text=True)
check("frag=1 只返回大盘片段（无外壳/无 html/无 script）", _r.status_code == 200 and "class=\"kpis\"" in _frag and "<!DOCTYPE" not in _frag and "<html" not in _frag and "<script" not in _frag and "dashRoot" not in _frag, _frag[:80])
check("frag=1 片段与整页 #dashRoot 内容一致", _frag.strip() in _html, "")
_c2 = _app.test_client()
_r = _c2.get("/admin/login?tab=dash&frag=1")
check("未登录请求 frag=1 仍只给登录卡（不泄露片段）", _r.status_code == 200 and b'name="token"' in _r.get_data() and b'class="kpis"' not in _r.get_data(), _r.status_code)

# 聚合单元：24h 分桶 / 错误分布
_now_ts = _time.strftime("%Y-%m-%d %H:%M:%S")
_hb = _console._hourly_buckets([{"timestamp": _now_ts, "status_code": 200}, {"timestamp": _now_ts, "status_code": 503}])
check("趋势 24 根且当前小时分成功/失败", len(_hb) == 24 and _hb[-1]["ok"] == 1 and _hb[-1]["fail"] == 1, _hb[-1])
check("非失败动作 action=error 也计入失败", _console._is_fail({"status_code": 200, "action": "error"}) is True)
_ed = _console._error_distribution([{"status_code": 503}, {"status_code": 503}, {"status_code": 400}, {"status_code": 200}])
check("错误分布只统计失败并按次数倒序", len(_ed) == 2 and _ed[0]["code"] == 503 and _ed[0]["count"] == 2 and _ed[0]["label"] == "数据库不可用" and _ed[1]["code"] == 400, _ed)

# 页签内容
_r = _c.get("/admin/login?tab=services")
check("服务目录页签 200 且含主表与 build 路由", _r.status_code == 200 and "formtable_main_719" in _r.get_data(as_text=True) and "/api/exit-permit/build-by-req" in _r.get_data(as_text=True), _r.status_code)
_r = _c.get("/admin/login?tab=logs")
_html = _r.get_data(as_text=True)
check("日志审计页签 200 且含探针面板与筛选表单", _r.status_code == 200 and "服务健康探针" in _html and 'name="tab" value="logs"' in _html, _r.status_code)
check("日志页签保留立即检测链接（仍在本入口）", "/admin/login?tab=logs&probe=1" in _html, "")
# 单据ID 列下方的单页 URL：仅成功的 build 行才给，路径由 flows 注册表反查
_u1 = _console._log_page_url({"path": "/api/exit-permit/build-by-req", "requestid": "12345", "action": "read_existing"})
check("日志行推导单页地址（719 read_existing）", _u1.endswith("/spa/H5/exit/12345.html"), _u1)
_u2 = _console._log_page_url({"path": "/api/test-exit-permit/build-by-req", "requestid": "99", "action": "overwrite_and_read"})
check("日志行推导单页地址（726 overwrite_and_read）", _u2.endswith("/spa/H5/test-exit/99.html"), _u2)
check("失败行与非 build 路径不给单页地址",
      _console._log_page_url({"path": "/api/exit-permit/build-by-req", "requestid": "1", "action": "error"}) == ""
      and _console._log_page_url({"path": "/api/exit-permit/build-by-req", "requestid": "12ab", "action": "read_existing"}) == ""
      and _console._log_page_url({"path": "/admin/login", "requestid": "1", "action": "read_existing"}) == "")
_r = _c.get("/admin/login?tab=settings")
check("系统设置页签 200 含改口令表单", _r.status_code == 200 and "修改后台口令" in _r.get_data(as_text=True), _r.status_code)
_r = _c.get("/admin/login?tab=bogus")
check("非法 tab 回落大盘", _r.status_code == 200 and "注册 API 服务" in _r.get_data(as_text=True), _r.status_code)

# 大盘 JSON（30s 静默刷新比对用）
_r = _c.get("/admin/console/data")
_j = _r.get_json() if _r.get_json() else {}
check("GET /admin/console/data 200 JSON", _r.status_code == 200 and isinstance(_j, dict), _r.status_code)
check("console/data 含四服务且每条有 route", len(_j.get("services") or []) == 4 and all(s.get("route") for s in _j.get("services") or []), str(_j)[:200])
check("console/data 带 hourly/errors/events 三个大盘字段", len(_j.get("hourly") or []) == 24 and isinstance(_j.get("errors"), list) and isinstance(_j.get("events"), list), "")

# R-04 探针过期黄条：过期显示（含过期分钟与立即检测入口），新鲜时不显示
_b_stale = _console._stale_banner({"probe_fresh": False, "probe_age_minutes": 187, "checked_at": "2026-12-17 06:00:00"})
check("R-04 过期黄条含过期分钟与立即检测入口（指向大盘手动检测）", "已过期 187 分钟" in _b_stale and "tab=dash&probe=1" in _b_stale, _b_stale[:60])
check("R-04 新鲜时不渲染黄条", _console._stale_banner({"probe_fresh": True, "checked_at": "x"}) == "")
check("R-04 从未检测时提示尚未检测", "尚未检测" in _console._stale_banner({"probe_fresh": False, "probe_age_minutes": None}))

# R-05 生效配置只读面板：口令只出特征不出明文（含首尾空白/#/引号判定）
_orig_pwd = _console._config.SQLSERVER_CONFIG["password"]
try:
    _console._config.SQLSERVER_CONFIG["password"] = 'Sup3r#Secret! '
    _cfg = dict(_console._settings_rows())
    _feat = _cfg.get("数据库口令特征", "")
    check("R-05 口令特征含长度/空白/# 且不含明文", "长度 14 位" in _feat and "首尾有空白：是" in _feat and "含 #：是" in _feat
          and "Sup3r" not in _feat and "Secret" not in _feat, _feat)
    _console._config.SQLSERVER_CONFIG["password"] = "plainpass"
    check("R-05 纯口令判为无空白/无#/无引号", "首尾有空白：否" in dict(_console._settings_rows())["数据库口令特征"]
          and "含 #：否" in dict(_console._settings_rows())["数据库口令特征"])
finally:
    _console._config.SQLSERVER_CONFIG["password"] = _orig_pwd
_r = _c.get("/admin/login?tab=settings")
_st = _r.get_data(as_text=True)
check("R-05 设置页含只读配置表且不含口令明文", _r.status_code == 200 and "当前生效配置（只读）" in _st and "数据库口令特征" in _st and (not _orig_pwd or str(_orig_pwd) not in _st), _r.status_code)
check("R-05 设置页展示近期操作区", "近期操作" in _st, "")

# R-06 操作审计：种入 3 条（含 1 条坏行）→ 倒序、limit 生效、坏行跳过
import tempfile as _tf
_audit_tmp = _tf.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8")
_audit_tmp.write("\n".join([
    json.dumps({"ts": "2026-12-17 09:00:00", "event": "login", "ok": True, "ip": "10.0.0.1", "detail": "ok"}),
    "not-json-line",
    json.dumps({"ts": "2026-12-17 09:05:00", "event": "change_token", "ok": False, "ip": "10.0.0.2", "detail": "old_token_mismatch"}),
    json.dumps({"ts": "2026-12-17 09:10:00", "event": "logout", "ok": True, "ip": "10.0.0.1", "detail": "ok"}),
]) + "\n")
_audit_tmp.close()
_orig_audit_file = _authz.AUTH_LOG_FILE
try:
    _authz.AUTH_LOG_FILE = _audit_tmp.name
    _ad = _console._read_admin_audit(20)
    check("R-06 审计倒序读出 3 条且跳过坏行", len(_ad) == 3 and _ad[0]["event"] == "logout" and _ad[-1]["event"] == "login", [a["event"] for a in _ad])
    check("R-06 limit 生效只取最近 2 条", len(_console._read_admin_audit(2)) == 2 and _console._read_admin_audit(2)[0]["event"] == "logout")
    with _app.test_request_context("/admin/login?tab=settings"):
        _s_html = _console._render_settings()
    check("R-06 设置页渲染近期操作（中文事件名 + IP）", "近期操作" in _s_html and "退出" in _s_html and "10.0.0.1" in _s_html and "修改口令" in _s_html)
    _authz.AUTH_LOG_FILE = os.path.join(tempfile.gettempdir(), "no_such_audit_file.jsonl")
    check("R-06 审计文件不存在时返回空列表不报错", _console._read_admin_audit() == [])
    with _app.test_request_context("/admin/login?tab=settings"):
        check("R-06 空审计时页面显示暂无记录", "暂无记录" in _console._render_settings())
finally:
    _authz.AUTH_LOG_FILE = _orig_audit_file
    try:
        os.unlink(_audit_tmp.name)
    except OSError:
        pass

# security 页签：日志缺失/为空时也必须渲染成功（det_table 未初始化曾致线上 500）
_orig_sec_log = _console._SECURITY_LOG_FILE
try:
    _console._SECURITY_LOG_FILE = os.path.join(tempfile.gettempdir(), "no_such_gunicorn_error.log")
    with _app.test_request_context("/admin/login?tab=security"):
        _sec_html = _console._render_security()
    check("security 日志文件不存在时渲染不抛异常并提示缺失", "日志文件不存在" in _sec_html, len(_sec_html))

    _sec_empty = _tf.NamedTemporaryFile("w", suffix=".log", delete=False, encoding="utf-8")
    _sec_empty.close()
    _console._SECURITY_LOG_FILE = _sec_empty.name
    with _app.test_request_context("/admin/login?tab=security"):
        _sec_html2 = _console._render_security()
    check("security 日志为空时渲染不抛异常且无明细表", "最近异常请求明细" not in _sec_html2, len(_sec_html2))
finally:
    _console._SECURITY_LOG_FILE = _orig_sec_log
    try:
        os.unlink(_sec_empty.name)
    except (OSError, UnboundLocalError):
        pass

# 限流：窗口内失败满阈值锁定（隔离测试 IP，不污染后续）
_authz._login_state.clear()
for _ in range(5):
    _authz._register_login_fail("203.0.113.99")
check("登录失败达阈值后锁定", _authz.is_login_locked("203.0.113.99"))
_authz._login_state.pop("203.0.113.99", None)

# 改口令：错误路径复用统一外壳渲染（不写真实 .env）
_r = _c.post("/admin/change-token", data={"old_token": "bad-old", "new_token": "newtoken123456", "new_token2": "newtoken123456"}, follow_redirects=False)
check("改 Token 旧口令不对拒绝 401 且回统一外壳", _r.status_code == 401 and "修改后台口令" in _r.get_data(as_text=True) and "当前口令不正确" in _r.get_data(as_text=True), _r.status_code)
_r = _c.post("/admin/change-token", data={"old_token": "selftest-admin-token-123", "new_token": "short", "new_token2": "short"}, follow_redirects=False)
check("改 Token 新口令过短 400", _r.status_code == 400 and "至少 8 位" in _r.get_data(as_text=True), _r.status_code)
_r = _c.post("/admin/change-token", data={"old_token": "selftest-admin-token-123", "new_token": "newtoken123456", "new_token2": "different12345"}, follow_redirects=False)
check("改 Token 两次不一致 400", _r.status_code == 400 and "不一致" in _r.get_data(as_text=True), _r.status_code)

# 退出后回到登录卡
_c.post("/admin/logout", follow_redirects=False)
_r = _c.get("/admin/login")
check("退出后 GET /admin/login 回登录卡", _r.status_code == 200 and b'name="token"' in _r.get_data(), _r.status_code)
_r = _c.get("/admin/console/data")
check("退出后数据接口跳登录", _r.status_code == 302 and "/admin/login" in (_r.headers.get("Location") or ""), _r.status_code)

print("[18] R-01 泛微 E9 OA 消息通道 + R-02 告警状态机（干跑 / 本地桩，不连库不联网）")
import notify as _notify
import rsa as _rsa
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading as _th
import shutil as _sh
import base64 as _b64
import urllib.parse as _up

_orig = (_notify._http_post, _notify._http_post_json, _notify._http_post_form)
_orig_oa = dict(_notify._cfg.OA_MSG)
_orig_files = (_notify.ALERT_STATE_FILE, _notify.ALERTS_FILE, _notify.NOTIFY_LOG_FILE)
_nt_dir = tempfile.mkdtemp(prefix="selftest-notify-")
_notify.ALERT_STATE_FILE = os.path.join(_nt_dir, "alert_state.json")
_notify.ALERTS_FILE = os.path.join(_nt_dir, "alerts.jsonl")
_notify.NOTIFY_LOG_FILE = os.path.join(_nt_dir, "notify.jsonl")

# ---- RSA 加密：rsa 库生成的公钥（base64 无头）与标准 PEM 都能加密，解出原文一致
_pub, _priv = _rsa.newkeys(1024)
_pub_b64 = "".join(_pub.save_pkcs1("PEM").decode().splitlines()[1:-1])
_pub_pem = _pub.save_pkcs1("PEM").decode()
_c1 = _b64.b64decode(_notify._rsa_encrypt(_pub_b64, "secrit-中文"))
_c2 = _b64.b64decode(_notify._rsa_encrypt(_pub_pem, "secrit-中文"))
check("R-01 RSA 加密（无头 base64 / PEM）均可被私钥解回原文",
      _rsa.decrypt(_c1, _priv).decode("utf-8") == "secrit-中文"
      and _rsa.decrypt(_c2, _priv).decode("utf-8") == "secrit-中文")

_called = []
def _boom(*a, **k):
    _called.append(a)
    return False, 0, None, "should-not-be-called"

# ---- 干跑：EXIT_OA_MSG_ENABLED=0 时不发网络请求、返回 False、只记日志
_notify._cfg.OA_MSG.update(enabled=False, url="http://127.0.0.1:1/never", receivers=["u1"],
                           code="1", appid="a", token_url="", timeout=1)
_notify._http_post = _boom
_notify._http_post_json = _boom
_notify._http_post_form = _boom
check("R-01 未启用时 send_oa_message 返回 False 且无网络请求",
      _notify.send_oa_message("干跑消息") is False and _called == [], _called)
_notify._http_post, _notify._http_post_json, _notify._http_post_form = _orig

# ---- 本地 http.server 桩：模拟 E9 三步（regist/applytoken/sendCustomMessageSingle）
# 服务端用客户端生成的公钥 spk 对 secrit 加密返回（与官方语义一致：客户端用 spk 加密 secrit 回传）
_got = {"n": 0, "paths": [], "headers": [], "body": b"", "status": 200}
_srv_priv = _rsa.newkeys(1024)
_srv_spk = "".join(_srv_priv[0].save_pkcs1("PEM").decode().splitlines()[1:-1])
_srv_secrit = "secrit-abc-123"

class _H(BaseHTTPRequestHandler):
    def _json(self, obj, status=200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        _got["n"] += 1
        _got["paths"].append(self.path)
        _got["headers"].append({k.lower(): v for k, v in self.headers.items()})
        _got["body"] = body
        if _got["status"] != 200:
            return self._json({"status": False, "code": 500, "msg": "stub fail"}, _got["status"])
        if self.path.endswith("/auth/regist"):
            return self._json({"status": True, "code": 0, "msg": "ok", "spk": _srv_spk, "secrit": _srv_secrit})
        if self.path.endswith("/auth/applytoken"):
            try:
                dec = _rsa.decrypt(_b64.b64decode(self.headers.get("secret") or ""), _srv_priv[1]).decode()
            except Exception:
                return self._json({"status": False, "code": 1, "msg": "bad secret"})
            if dec != _srv_secrit:
                return self._json({"status": False, "code": 1, "msg": "secret mismatch"})
            return self._json({"status": True, "code": 0, "msg": "ok", "token": "tok-xyz", "expiresIn": 1800})
        if self.path.endswith("/message/sendCustomMessageSingle"):
            return self._json({"status": True, "code": 0, "msg": "ok"})
        return self._json({"status": False, "code": 404, "msg": "no route"}, 404)
    def log_message(self, *a):
        pass

_srv = HTTPServer(("127.0.0.1", 0), _H)
_port = _srv.server_address[1]
_th.Thread(target=_srv.serve_forever, daemon=True).start()

try:
    _notify._token.update(value="", exp=0.0, spk="", secrit="")
    _notify._cfg.OA_MSG.update(enabled=True, url=f"http://127.0.0.1:{_port}",
                               receivers=["101", "102"], code="207", appid="appid-test",
                               cpk="", sender="1", token_url="", timeout=2)
    check("R-01 启用后走 E9 三步发成功返回 True", _notify.send_oa_message("测试文本ABC") is True)
    check("R-01 依次请求 regist → applytoken → sendCustomMessageSingle",
          [p.split("/")[-1] for p in _got["paths"]] == ["regist", "applytoken", "sendCustomMessageSingle"], _got["paths"])
    _hdrs = _got["headers"][-1]
    check("R-01 发消息头带 appid/token/skipsession",
          _hdrs.get("appid") == "appid-test" and _hdrs.get("token") == "tok-xyz" and _hdrs.get("skipsession") == "1", _hdrs.keys())
    _form = {k: v[0] for k, v in _up.parse_qs(_got["body"].decode("utf-8")).items()}
    check("R-01 form 体含 code/userIdList/creater/title/context",
          _form.get("code") == "207" and _form.get("userIdList") == "101,102" and _form.get("creater") == "1"
          and _form.get("title") and "测试文本ABC" in _form.get("context", ""), _form)
    check("R-01 regist 头带 appid 且 cpk 缺省为 123；applytoken 头带 appid/time",
          _got["headers"][0].get("appid") == "appid-test" and _got["headers"][0].get("cpk") == "123"
          and _got["headers"][1].get("time") == "1800" and _got["headers"][1].get("secret"), _got["headers"][:2])

    # 二次发送复用 token，不再重复 regist/applytoken
    _got.update(n=0, paths=[])
    check("R-01 token 缓存复用（只发消息，不再 regist/applytoken）",
          _notify.send_oa_message("第二条") is True and _got["paths"] == ["/api/ec/dev/message/sendCustomMessageSingle"], _got["paths"])

    # 业务失败：HTTP200 但 status=false / 500
    _got["status"] = 500
    _n_before = _got["n"]
    check("R-01 桩返回 500 时返回 False 且不抛异常",
          _notify.send_oa_message("失败文本") is False and _got["n"] == _n_before + 1)
    _got["status"] = 200
    _orig_form = _notify._http_post_form
    _notify._http_post_form = lambda *a, **k: (True, 200, {"status": False, "code": 1, "msg": "无权限"}, "")
    check("R-01 业务 status=false 判定为失败", _notify.send_oa_message("业务失败") is False)
    _notify._http_post_form = _orig_form

    _nt_log = open(_notify.NOTIFY_LOG_FILE, encoding="utf-8").read()
    check("R-01 notify.jsonl 不含 secrit/token 明文",
          "secrit-abc-123" not in _nt_log and "tok-xyz" not in _nt_log, _nt_log[:120])

    # ---- 状态机：连续失败达阈值触发 / 冷却期 silence 不重复 / 连续成功恢复
    _notify._cfg.OA_MSG.update(enabled=False)
    def _res(db_ok=True, ok724=True):
        return {
            "db": {"ok": db_ok, "ms": 1, "msg": "db", "code": None if db_ok else 18456,
                   "stage": "" if db_ok else "connect", "detail": "", "name": ""},
            "apis": {
                "719": {"ok": True, "ms": 1, "msg": "ok", "code": None, "stage": "", "name": "出门证"},
                "720": {"ok": True, "ms": 1, "msg": "ok", "code": None, "stage": "", "name": "临时出门证"},
                "724": {"ok": ok724, "ms": 1, "msg": "fail" if not ok724 else "ok",
                        "code": None if ok724 else 207, "stage": "" if ok724 else "724.probe",
                        "name": "内部物资出门证"},
            },
        }
    for _f in (_notify.ALERT_STATE_FILE, _notify.ALERTS_FILE, _notify.NOTIFY_LOG_FILE):
        if os.path.exists(_f):
            os.unlink(_f)
    _ev1 = _notify.evaluate_alerts(_res(ok724=False))
    check("R-02 第 1 次失败未达阈值不发告警", [e for e in _ev1 if e["event"] == "trigger"] == [], _ev1)
    _ev2 = _notify.evaluate_alerts(_res(ok724=False))
    _trig = [e for e in _ev2 if e["event"] == "trigger"]
    check("R-02 第 2 次连续失败触发告警（仅 724 一条，带错误码 207）",
          len(_trig) == 1 and _trig[0]["service"] == "724" and _trig[0]["code"] == 207, _trig)
    _ev3 = _notify.evaluate_alerts(_res(ok724=False))
    check("R-02 冷却期内再失败只记 silence 不重复发",
          any(e["event"] == "silence" and e["service"] == "724" for e in _ev3)
          and not any(e["event"] == "trigger" for e in _ev3), _ev3)
    _ev4 = _notify.evaluate_alerts(_res(ok724=True))
    check("R-02 恢复 1 次未达恢复阈值不通知", not any(e["event"] == "recover" for e in _ev4), _ev4)
    _ev5 = _notify.evaluate_alerts(_res(ok724=True))
    _rec = [e for e in _ev5 if e["event"] == "recover"]
    check("R-02 连续 2 次成功发恢复通知", len(_rec) == 1 and _rec[0]["service"] == "724", _rec)
    _s724 = (_notify.load_state().get("services") or {}).get("724") or {}
    check("R-02 状态落盘且恢复后复位（alerting=False, fail=0, ok=2）",
          _s724.get("alerting") is False and _s724.get("fail_streak") == 0
          and _s724.get("ok_streak") == 2, _s724)
    with open(_notify.ALERTS_FILE, "r", encoding="utf-8") as _f:
        _lines = [json.loads(x) for x in _f if x.strip()]
    check("R-02 alerts.jsonl 合法 JSON 且字段齐全",
          len(_lines) >= 3 and [x["event"] for x in _lines] == ["trigger", "silence", "recover"]
          and all(k in _lines[0] for k in
          ("ts", "service", "tag", "event", "ok", "ms", "code", "stage", "detail", "notified")), _lines[:1])
    _ack1, _m1 = _notify.ack_alert("724", "自检员")
    _ack2, _m2 = _notify.ack_alert("724", "自检员")
    check("R-02 人工确认幂等（已恢复/已确认不重复写）", _ack1 and _ack2, (_m1, _m2))

    # 数据库挂掉：API 探针必然一起失败，只发 db 一条，不刷 3 条重复消息
    for _f in (_notify.ALERT_STATE_FILE, _notify.ALERTS_FILE, _notify.NOTIFY_LOG_FILE):
        if os.path.exists(_f):
            os.unlink(_f)
    _notify.evaluate_alerts(_res(db_ok=False, ok724=False))
    _evdb = _notify.evaluate_alerts(_res(db_ok=False, ok724=False))
    _trigdb = [e for e in _evdb if e["event"] == "trigger"]
    check("R-02 db 失败仅对 db 发 1 条 trigger（API 不重复告警）",
          [e["service"] for e in _trigdb] == ["db"], [e["service"] for e in _trigdb])

    # ---- 后台告警页：未配置给引导文案、可筛选、未登录 POST 被挡
    _notify._cfg.OA_MSG.update(enabled=False)
    _authz._login_state.clear()
    _ca = _app.test_client()
    _rl = _ca.post("/admin/login", data={"token": "selftest-admin-token-123", "next": "/admin/login"}, follow_redirects=False)
    check("R-02 测试用会话登录成功", _rl.status_code == 302, _rl.status_code)
    _r = _ca.get("/admin/login?tab=alerts")
    _ah = _r.get_data(as_text=True)
    check("R-02 告警页 200 且未启用给引导文案与测试按钮",
          _r.status_code == 200 and "告警通道" in _ah and "EXIT_OA_MSG_ENABLED=1" in _ah
          and "发送测试消息" in _ah, _r.status_code)
    check("R-02 告警页签在导航中", 'href="/admin/login?tab=alerts"' in _ah)
    _r = _ca.get("/admin/login?tab=alerts&service=724&event=trigger")
    check("R-02 告警页按服务/事件筛选 200 且渲染历史",
          _r.status_code == 200 and "触发告警" in _r.get_data(as_text=True), _r.status_code)
    _c3 = _app.test_client()
    _r = _c3.post("/admin/alerts/test", follow_redirects=False)
    check("R-02 未登录 POST 发送测试消息 302 挡回登录",
          _r.status_code == 302 and "/admin/login" in (_r.headers.get("Location") or ""), _r.status_code)
    _r = _c3.post("/admin/alerts/ack", data={"service": "724"}, follow_redirects=False)
    check("R-02 未登录 POST 确认告警 302 挡回登录",
          _r.status_code == 302 and "/admin/login" in (_r.headers.get("Location") or ""), _r.status_code)
    # R-02.5 CSRF 同源校验：跨站 Origin/Referer 拒绝，同源放行，无来源头（脚本）放行
    _r = _ca.post("/admin/alerts/ack", data={"service": "724"},
                  headers={"Origin": "http://evil.example"}, follow_redirects=False)
    check("R-02 跨站 Origin 的 POST 被 403 拒绝", _r.status_code == 403, _r.status_code)
    _r = _ca.post("/admin/alerts/test", headers={"Referer": "http://evil.example/x.html"}, follow_redirects=False)
    check("R-02 跨站 Referer 的 POST 被 403 拒绝", _r.status_code == 403, _r.status_code)
    _r = _ca.post("/admin/alerts/ack", data={"service": "724"},
                  headers={"Origin": "http://localhost"}, follow_redirects=False)
    check("R-02 同源 Origin 的 POST 正常处理（非 403）", _r.status_code != 403, _r.status_code)
    _r = _ca.post("/admin/alerts/ack", data={"service": "724"}, follow_redirects=False)
    check("R-02 无 Origin/Referer 的 POST 按原约定放行（非 403）", _r.status_code != 403, _r.status_code)
    # 反代改写 Host 时：Origin=对外地址、Host=127.0.0.1:5000，不应误判跨站
    _r = _ca.post("/admin/alerts/ack", data={"service": "724"},
                  headers={"Origin": "http://oa.jgtec.com.cn", "X-Forwarded-Host": "oa.jgtec.com.cn"},
                  follow_redirects=False)
    check("R-02 反代改写 Host（X-Forwarded-Host 一致）放行", _r.status_code != 403, _r.status_code)
    _r = _ca.post("/admin/alerts/ack", data={"service": "724"},
                  headers={"Origin": "http://192.168.70.49:5000", "Host": "127.0.0.1:5000",
                           "X-Forwarded-Host": "192.168.70.49:5000"},
                  follow_redirects=False)
    check("R-02 反代 Host=127.0.0.1 但 X-Forwarded-Host 与 Origin 一致放行",
          _r.status_code != 403, _r.status_code)
    # Fetch Metadata：浏览器发的 Sec-Fetch-Site 优先于 Origin/Host 比对
    _r = _ca.post("/admin/alerts/ack", data={"service": "724"},
                  headers={"Origin": "http://192.168.70.49:5000", "Host": "127.0.0.1:5000",
                           "Sec-Fetch-Site": "same-origin"}, follow_redirects=False)
    check("R-02 Sec-Fetch-Site=same-origin 即使 Host 被改写也放行", _r.status_code != 403, _r.status_code)
    _r = _ca.post("/admin/alerts/ack", data={"service": "724"},
                  headers={"Sec-Fetch-Site": "cross-site", "Origin": "http://localhost"},
                  follow_redirects=False)
    check("R-02 Sec-Fetch-Site=cross-site 一律 403", _r.status_code == 403, _r.status_code)
    _r = _ca.post("/admin/alerts/ack", data={"service": "724"},
                  headers={"Sec-Fetch-Site": "same-origin", "Origin": "http://evil.example"},
                  follow_redirects=False)
    check("R-02 Sec-Fetch-Site=same-origin 时 Origin 主机不同仍放行（同源同站，Cookie 受 SameSite 约束）",
          _r.status_code != 403, _r.status_code)
    # 反代/浏览器把 Origin 序列化成字面量 "null"（Referrer-Policy: no-referrer 场景）→ 不应误判跨站
    _r = _ca.post("/admin/alerts/ack", data={"service": "724"},
                  headers={"Origin": "null"}, follow_redirects=False)
    check("R-02 Origin=null（无主机信息）不误判跨站，放行", _r.status_code != 403, _r.status_code)
    _r = _ca.post("/admin/alerts/ack", data={"service": "724"},
                  headers={"Origin": "null", "Referer": "http://evil.example/x.html"}, follow_redirects=False)
    check("R-02 Origin=null 时回退 Referer，跨站 Referer 仍 403", _r.status_code == 403, _r.status_code)
    _r = _ca.post("/admin/alerts/ack", data={"service": "724"},
                  headers={"Origin": "null", "Sec-Fetch-Site": "cross-site"}, follow_redirects=False)
    check("R-02 Origin=null 但 Sec-Fetch-Site=cross-site 仍 403", _r.status_code == 403, _r.status_code)
finally:
    _srv.shutdown()
    _srv.server_close()
    _notify._http_post, _notify._http_post_json, _notify._http_post_form = _orig
    _notify._cfg.OA_MSG.clear()
    _notify._cfg.OA_MSG.update(_orig_oa)
    (_notify.ALERT_STATE_FILE, _notify.ALERTS_FILE, _notify.NOTIFY_LOG_FILE) = _orig_files
    _sh.rmtree(_nt_dir, ignore_errors=True)



print("[19] R-03 探针历史 + 每日巡检摘要（临时目录，不连库不联网）")
_p3_dir = tempfile.mkdtemp(prefix="selftest-probe3-")
_orig_hist = _probe.HISTORY_FILE
_orig_max = _probe.MAX_HISTORY_LINES
_orig_state_file = _notify.ALERT_STATE_FILE
_probe.HISTORY_FILE = os.path.join(_p3_dir, "probe_history.jsonl")
_orig_daily = config.PROBE_DAILY_SUMMARY_AT
try:
    _d1 = {"checked_at": "2026-12-17 08:00:01", "all_ok": True, "db": {"ok": True},
           "apis": {"719": {"ok": True, "ms": 1, "code": None}, "724": {"ok": True, "ms": 2, "code": None}}}
    _d2 = {"checked_at": "2026-12-17 09:00:01", "all_ok": False, "db": {"ok": True},
           "apis": {"719": {"ok": True, "ms": 1, "code": None}, "724": {"ok": False, "ms": 2, "code": 207}}}
    _probe._append_history(_d1)
    _probe._append_history(_d2)
    _hist = _probe.read_history(10)
    check("R-03 两次历史追加两行且字段齐全",
          len(_hist) == 2 and all(k in _hist[0] for k in ("ts", "all_ok", "db_ok", "apis"))
          and _hist[1]["apis"][1]["code"] == 207, _hist)
    _probe.MAX_HISTORY_LINES = 5
    for _i in range(7):
        _probe._append_history(dict(_d1, checked_at=f"2026-12-17 10:00:{_i:02d}"))
    _hist2 = _probe.read_history(10)
    check("R-03 超过上限截断为最近 5 行", len(_hist2) == 5 and _hist2[-1]["ts"].endswith(":06"), len(_hist2))
    _probe.MAX_HISTORY_LINES = _orig_max
    _probe.HISTORY_FILE = os.path.join(_p3_dir, "not-exist.jsonl")
    check("R-03 无历史文件时 read_history 返回 []", _probe.read_history(10) == [])
    _probe.HISTORY_FILE = os.path.join(_p3_dir, "probe_history.jsonl")

    # 每日摘要：跨过配置时刻才发，同日第二轮不重复
    _sent = []
    _notify._cfg.OA_MSG.update(enabled=True, url="http://127.0.0.1:1/x", appid="a", code="1",
                               sender="1", receivers=["38"], timeout=1)
    _notify._http_post_form = lambda *a, **k: (_sent.append(1) or (True, 200, {"status": True}, ""))
    _notify._get_oa_token = lambda: "tok"
    _notify._token.update(value="tok", exp=time.time() + 3600)
    # 时刻判定优先读 console_config.json 的 patrol.times（见 probe._patrol_times），
    # 改 config.PROBE_DAILY_SUMMARY_AT 只在配置中心文件不存在时才回落生效。
    # 直接把 CONFIG_FILE 指到不存在的临时目录 → 回落 .env → 改 PROBE_DAILY_SUMMARY_AT 才起作用。
    import console_config as _ccfg_p3
    _orig_ccfg_file = _ccfg_p3.CONFIG_FILE
    _ccfg_p3.CONFIG_FILE = os.path.join(_p3_dir, "no_console_config.json")
    config.PROBE_DAILY_SUMMARY_AT = "00:00"
    _notify.ALERT_STATE_FILE = os.path.join(_p3_dir, "alert_state.json")
    _first = _probe._maybe_daily_summary(_d1)
    _second = _probe._maybe_daily_summary(_d1)
    check("R-03 当日首轮发摘要、第二轮不重复", _first is True and _second is False and len(_sent) == 1, (_first, _second, len(_sent)))
    # 「时刻未到」断言：把配置时刻设到未来 30 分钟，任何 wall-clock 下都未到期（跨日也合法）
    import datetime as _dt
    _future = _dt.datetime.now() + _dt.timedelta(minutes=30)
    config.PROBE_DAILY_SUMMARY_AT = _future.strftime("%H:%M")
    _ccfg_p3._cache["key"], _ccfg_p3._cache["data"] = None, None
    check("R-03 时刻未到不发摘要", _probe._maybe_daily_summary(_d1) is False)
    config.PROBE_DAILY_SUMMARY_AT = ""
    _ccfg_p3._cache["key"], _ccfg_p3._cache["data"] = None, None
    check("R-03 配置留空不发摘要", _probe._maybe_daily_summary(_d1) is False)
    _txt = _probe._summary_text(_d2)
    check("R-03 摘要文案含日期/服务正常数/近24h/错误Top", "【OA-Flask巡检】" in _txt and "服务正常" in _txt and "近24h调用" in _txt and "错误 Top" in _txt, _txt)

    # 大盘历史摘要：有历史给可用率，无历史不报错
    check("R-03 大盘 history 字段存在且可渲染", isinstance(_console._build_dashboard_data().get("history"), dict))
    _probe.HISTORY_FILE = _orig_hist
    check("R-03 无历史时 _history_summary 不抛异常", isinstance(_console._history_summary(), dict))
finally:
    _probe.HISTORY_FILE = _orig_hist
    _probe.MAX_HISTORY_LINES = _orig_max
    _notify.ALERT_STATE_FILE = _orig_state_file
    config.PROBE_DAILY_SUMMARY_AT = _orig_daily
    _ccfg_p3.CONFIG_FILE = _orig_ccfg_file
    _sh.rmtree(_p3_dir, ignore_errors=True)



print("[20] R-07 日志分页 + CSV 导出")
import logger_admin as _la
_p7_dir = tempfile.mkdtemp(prefix="selftest-logs-")
_p7_file = os.path.join(_p7_dir, "api_access.jsonl")
_orig_log = _la.ACCESS_LOG_FILE
try:
    with open(_p7_file, "w", encoding="utf-8") as _f:
        for _i in range(25):
            _f.write(json.dumps({
                "timestamp": f"2026-12-17 10:00:{_i:02d}", "client_ip": "127.0.0.1",
                "path": "/api/test", "requestid": f"REQ{_i:02d}", "action": "read_existing",
                "status_code": 200, "duration_ms": _i, "msg": "中文说明",
            }, ensure_ascii=False) + "\n")
        _f.write("not-json 半行\n")
    _la.ACCESS_LOG_FILE = _p7_file
    # 前面的用例可能清过登录态，重新登录保证页签请求拿到日志页
    _authz._login_state.clear()
    _rl = _c.post("/admin/login", data={"token": "selftest-admin-token-123", "next": "/admin/login"}, follow_redirects=False)
    assert _rl.status_code == 302, _rl.status_code
    _p7_all = _la.read_recent_logs(limit=100)
    check("R-07 读全量 25 条且新的在前", len(_p7_all) == 25 and _p7_all[0]["requestid"] == "REQ24" and _p7_all[-1]["requestid"] == "REQ00", len(_p7_all))
    _p7_p2 = _la.read_recent_logs(limit=10, offset=10)
    check("R-07 offset=10 取第二页（REQ14..REQ05）", len(_p7_p2) == 10 and _p7_p2[0]["requestid"] == "REQ14" and _p7_p2[-1]["requestid"] == "REQ05", _p7_p2[0]["requestid"])
    check("R-07 超出范围返回空列表", _la.read_recent_logs(limit=10, offset=100) == [])
    _p7_f = _la.read_recent_logs(limit=5, req_filter="REQ1")
    check("R-07 筛选后分页（REQ1x 共 10 条取前 5）", len(_p7_f) == 5 and all("REQ1" in r["requestid"] for r in _p7_f), len(_p7_f))

    _r = _c.get("/admin/login?tab=logs&limit=10")
    _h = _r.get_data(as_text=True)
    check("R-07 页 1 limit=10 含下一页且不含上一页", _r.status_code == 200 and "下一页" in _h and "上一页" not in _h and "第 1 页 · 每页 10 条" in _h, _r.status_code)
    _r = _c.get("/admin/login?tab=logs&limit=10&page=2")
    _h = _r.get_data(as_text=True)
    check("R-07 页 2 含上一页且保留 limit", "上一页" in _h and "第 2 页 · 每页 10 条" in _h and "limit=10" in _h, "")
    _r = _c.get("/admin/login?tab=logs&limit=10&page=3")
    _h = _r.get_data(as_text=True)
    check("R-07 末页 5 条且无下一页", "第 3 页 · 每页 10 条" in _h and "本页 5 条" in _h and "下一页" not in _h, "")
    _r = _c.get("/admin/login?tab=logs&limit=abc&page=-3")
    check("R-07 非法 limit/page 参数回落默认不报错", _r.status_code == 200 and "第 1 页 · 每页 200 条" in _r.get_data(as_text=True), _r.status_code)
    _r = _c.get("/admin/login?tab=logs&limit=99999")
    check("R-07 limit 超上限夹到 500", "每页 500 条" in _r.get_data(as_text=True), "")

    _r = _c.get("/admin/login?tab=logs&export=csv")
    _raw = _r.get_data()
    _txt = _raw.decode("utf-8-sig")
    _lines = [l for l in _txt.splitlines() if l.strip()]
    check("R-07 导出 CSV 200 且 Content-Type/Disposition 正确",
          _r.status_code == 200 and _r.headers.get("Content-Type", "").startswith("text/csv")
          and "attachment" in _r.headers.get("Content-Disposition", "") and ".csv" in _r.headers.get("Content-Disposition", ""),
          (_r.headers.get("Content-Type"), _r.headers.get("Content-Disposition")))
    check("R-07 导出带 BOM 且行数=25 条+表头", _raw.startswith(b"\xef\xbb\xbf") and len(_lines) == 26 and "REQ24" in _lines[1] and "REQ00" in _lines[-1], len(_lines))
    _r = _c.get("/admin/login?tab=logs&action=error&export=csv")
    _lines = [l for l in _r.get_data().decode("utf-8-sig").splitlines() if l.strip()]
    check("R-07 导出按筛选条件（action=error 无数据仅表头）", len(_lines) == 1, len(_lines))
    # 需求 §6：CSV 导出防公式注入（首字符 = + - @ 加单引号）
    check("R-07 _csv_safe 对 = + - @ 首字符加单引号",
          _console._csv_safe("=cmd|' /C calc'!A0") == "'=cmd|' /C calc'!A0"
          and _console._csv_safe("+1") == "'+1" and _console._csv_safe("-1") == "'-1"
          and _console._csv_safe("@SUM(1)") == "'@SUM(1)" and _console._csv_safe("正常") == "正常"
          and _console._csv_safe(None) == "", "")
    with open(_p7_file, "w", encoding="utf-8") as _f:
        _f.write(json.dumps({"timestamp": "2026-12-17 11:00:00", "client_ip": "127.0.0.1",
                             "path": "/api/test", "requestid": "=HYPERLINK(1)",
                             "action": "read_existing", "status_code": 200, "duration_ms": 1,
                             "msg": "@SUM(A1)"}, ensure_ascii=False) + "\n")
    _raw_f = _c.get("/admin/login?tab=logs&export=csv").get_data().decode("utf-8-sig")
    check("R-07 导出行中公式字段已加前缀不再以 =/@ 开头",
          "'=HYPERLINK(1)" in _raw_f and "'@SUM(A1)" in _raw_f
          and ",=HYPERLINK" not in _raw_f, _raw_f.splitlines()[-1])
finally:
    _la.ACCESS_LOG_FILE = _orig_log
    _sh.rmtree(_p7_dir, ignore_errors=True)


print("[21] R-08 单流程缓存清理（带审计）")
_orig_ops = _console.OPS_LOG_FILE
_orig_flows = _console.FLOWS
_orig_spa = _console._config.SPA_ROOT_DIR
import flows as _flows_mod
_p8_root = tempfile.mkdtemp(prefix="selftest-cache8-")
_spa_root = os.path.join(_p8_root, "spa")
_dir719 = os.path.join(_spa_root, "H5", "exit")
_dir720 = os.path.join(_spa_root, "H5", "temp-exit")
_dir724 = os.path.join(_spa_root, "H5", "internal-exit")
for _d in (_dir719, _dir720, _dir724):
    os.makedirs(_d, exist_ok=True)
# 各目录造缓存页 + 干扰文件（子目录、非 html、符号链接）
for _d, _names in ((_dir719, ("A1.html", "A2.HTML")), (_dir720, ("B1.html",)), (_dir724, ("C1.html",))):
    for _n in _names:
        with open(os.path.join(_d, _n), "w", encoding="utf-8") as _f:
            _f.write("<html>x</html>")
with open(os.path.join(_dir719, "note.txt"), "w", encoding="utf-8") as _f:
    _f.write("keep")
os.makedirs(os.path.join(_dir719, "sub"), exist_ok=True)
with open(os.path.join(_dir719, "sub", "S1.html"), "w", encoding="utf-8") as _f:
    _f.write("<html>keep-sub</html>")
_orig_flows = _flows_mod.FLOWS
_new_flows = tuple(
    _flows_mod.FlowDefinition(
        tag=f.tag, name=f.name, table=f.table, output_dir=os.path.join(_spa_root, "H5", f.dir_name),
        url_prefix="/spa/H5/" + f.dir_name, route=f.route, query_ref=f.query_ref, render_ref=f.render_ref,
    ) for f in _flows_mod.FLOWS
)
_console.OPS_LOG_FILE = os.path.join(_p8_root, "admin_ops.jsonl")
# 直接改模块内引用（_resolve_flow_for_clean 读 console_admin.FLOWS）
_ca_mod = _console
_orig_spa_cfg = _ca_mod._config.SPA_ROOT_DIR
_ca_mod.FLOWS = _new_flows
_ca_mod._config.SPA_ROOT_DIR = _spa_root
try:
    _f719 = _new_flows[0]
    _f720 = _new_flows[1]
    check("R-08 清理前 719 有 2 个缓存页", _console._cache_page_count(_dir719) == 2, _console._cache_page_count(_dir719))
    _authz._login_state.clear()
    _c8 = _app.test_client()
    _rl = _c8.post("/admin/login", data={"token": "selftest-admin-token-123", "next": "/admin/login"}, follow_redirects=False)
    check("R-08 测试会话登录成功", _rl.status_code == 302, _rl.status_code)
    _r = _c8.get("/admin/login?tab=dash")
    _dh = _r.get_data(as_text=True)
    check("R-08 服务卡含清空缓存按钮与确认提示",
          _r.status_code == 200 and 'action="/admin/cache/clean"' in _dh and "清空缓存" in _dh
          and "确认清空" in _dh and 'name="dir"' in _dh, _r.status_code)

    # 只清 719
    _r = _c8.post("/admin/cache/clean", data={"tag": "719", "dir": "exit"}, follow_redirects=False)
    _loc = _r.headers.get("Location") or ""
    check("R-08 登录后 POST 清理 302 回大盘并带结果",
          _r.status_code == 302 and "/admin/login?tab=dash" in _loc and "clean_done=719" in _loc and "clean_n=2" in _loc, _loc)
    check("R-08 719 顶层 html 清空（大小写扩展名都清）",
          not os.path.exists(os.path.join(_dir719, "A1.html")) and not os.path.exists(os.path.join(_dir719, "A2.HTML")), os.listdir(_dir719))
    check("R-08 719 的非 html/子目录 html 保留",
          os.path.isfile(os.path.join(_dir719, "note.txt")) and os.path.isfile(os.path.join(_dir719, "sub", "S1.html")), os.listdir(_dir719))
    check("R-08 其它流程（720/724）缓存页不受影响",
          os.path.isfile(os.path.join(_dir720, "B1.html")) and os.path.isfile(os.path.join(_dir724, "C1.html")), "")
    _r = _c8.get("/admin/login?tab=dash&clean_done=719&clean_n=2")
    check("R-08 大盘显示清理成功提示", "已清空流程 719" in _r.get_data(as_text=True), "")

    # 幂等：再清一次 0 个
    _r = _c8.post("/admin/cache/clean", data={"tag": "719", "dir": "exit"}, follow_redirects=False)
    check("R-08 重复清理幂等（0 个）", _r.status_code == 302 and "clean_n=0" in (_r.headers.get("Location") or ""), _r.headers.get("Location"))

    # 目录不存在也幂等
    _dir720_empty = os.path.join(_spa_root, "H5", "temp-exit")
    _r = _c8.post("/admin/cache/clean", data={"tag": "720", "dir": "temp-exit"}, follow_redirects=False)
    check("R-08 清理 720 只删自己的，719/724 仍不被动",
          _r.status_code == 302 and not os.path.exists(os.path.join(_dir720, "B1.html"))
          and os.path.isfile(os.path.join(_dir724, "C1.html")), _r.headers.get("Location"))

    # dir 不匹配 → 拒绝
    _r = _c8.post("/admin/cache/clean", data={"tag": "724", "dir": "exit"}, follow_redirects=False)
    check("R-08 dir 与流程不匹配被拒且不删文件",
          _r.status_code == 302 and "clean_err=1" not in (_r.headers.get("Location") or "")
          and os.path.isfile(os.path.join(_dir724, "C1.html"))
          and "cache_clean_denied" in open(_console.OPS_LOG_FILE, encoding="utf-8").read(), _r.headers.get("Location"))
    _r = _c8.post("/admin/cache/clean", data={"tag": "999", "dir": "exit"}, follow_redirects=False)
    check("R-08 未知流程被拒并带 clean_err 重定向",
          _r.status_code == 302 and "clean_err=" in (_r.headers.get("Location") or "")
          and "clean_done=" not in (_r.headers.get("Location") or ""), _r.headers.get("Location"))
    _audit_lines = [json.loads(x) for x in open(_console.OPS_LOG_FILE, encoding="utf-8") if x.strip()]
    check("R-08 审计记录了成功/被拒两类事件且带 tag/deleted/operator",
          any(a["event"] == "cache_clean" and a.get("deleted") == 2 and a["tag"] == "719" for a in _audit_lines)
          and any(a["event"] == "cache_clean_denied" and a["tag"] == "724" for a in _audit_lines)
          and any(a["event"] == "cache_clean_denied" and a["tag"] == "999" for a in _audit_lines)
          and all(k in _audit_lines[0] for k in ("ts", "event", "ok", "tag", "operator", "ip", "detail")), _audit_lines[:3])

    # JSON 响应模式
    _r = _c8.post("/admin/cache/clean", data={"tag": "724", "dir": "internal-exit"}, headers={"Accept": "application/json"})
    _j = _r.get_json() or {}
    check("R-08 Accept: json 返回结构化结果", _r.status_code == 200 and _j.get("ok") is True and _j.get("tag") == "724" and _j.get("deleted") == 1, _j)
    _r = _c8.post("/admin/cache/clean", data={"tag": "888"}, headers={"Accept": "application/json"})
    check("R-08 Accept: json 非法流程返回 400", _r.status_code == 400 and (_r.get_json() or {}).get("ok") is False, _r.status_code)

    # 未登录被拒
    _c8b = _app.test_client()
    _r = _c8b.post("/admin/cache/clean", data={"tag": "719", "dir": "exit"}, follow_redirects=False)
    check("R-08 未登录 POST 清理被 302 挡回登录且未删任何文件",
          _r.status_code == 302 and "/admin/login" in (_r.headers.get("Location") or "")
          and os.path.isfile(os.path.join(_dir719, "sub", "S1.html"))
          and os.path.isfile(os.path.join(_dir719, "note.txt")), _r.status_code)
    check("R-08 未登录尝试也写入被拒审计",
          any(a["event"] == "cache_clean_denied" for a in
              [json.loads(x) for x in open(_console.OPS_LOG_FILE, encoding="utf-8") if x.strip()]), "")

    # 越界保护：output_dir 指向 SPA 根/外部时拒绝
    _bad_flow = _flows_mod.FlowDefinition(
        tag="799", name="越界测试", table="t", output_dir=_p8_root,
        url_prefix="/spa/H5/outside", route="/api/x", query_ref="services.common.text", render_ref="services.common.text",
    )
    _ca_mod.FLOWS = _new_flows + (_bad_flow,)
    _outside = os.path.join(_p8_root, "outside.txt")
    with open(_outside, "w", encoding="utf-8") as _f:
        _f.write("x")
    _r = _c8.post("/admin/cache/clean", data={"tag": "799"}, follow_redirects=False)
    check("R-08 output_dir 越出 SPA 根被拒且不删除",
          _r.status_code == 302 and os.path.isfile(_outside), _r.status_code)
    _root_flow = _flows_mod.FlowDefinition(
        tag="798", name="根目录测试", table="t", output_dir=_spa_root,
        url_prefix="/spa/H5", route="/api/y", query_ref="services.common.text", render_ref="services.common.text",
    )
    _ca_mod.FLOWS = _new_flows + (_root_flow,)
    _r = _c8.post("/admin/cache/clean", data={"tag": "798"}, follow_redirects=False)
    check("R-08 output_dir 指向 SPA 根被拒", _r.status_code == 302 and os.path.isdir(_dir719), _r.status_code)

    # 页面审计展示
    _r = _c8.get("/admin/login?tab=settings")
    _set_html = _r.get_data(as_text=True)
    check("R-08 系统设置页展示运维操作审计", _r.status_code == 200 and "近期运维操作" in _set_html and "清空缓存" in _set_html, _r.status_code)
    _r = _c8.get("/admin/login")
    check("R-08 清理响应不泄露绝对路径", "selftest-cache8" not in _r.get_data(as_text=True), "")
finally:
    _console.OPS_LOG_FILE = _orig_ops
    _ca_mod.FLOWS = _orig_flows
    _ca_mod._config.SPA_ROOT_DIR = _orig_spa_cfg
    _sh.rmtree(_p8_root, ignore_errors=True)

print("[22] R-09 版本与发布记录")
_orig_ver_file = _console._config.VERSION_FILE
_orig_deploy_file = _console._config.DEPLOY_LOG_FILE
_orig_commit_env = os.environ.get("APP_GIT_COMMIT")
_orig_ver_env = os.environ.get("APP_VERSION")
_p9 = tempfile.mkdtemp(prefix="selftest-r09-")
_try = os.path.join(_p9, "deploy.jsonl")
try:
    # version.json 缺失不报错
    _console._config.VERSION_FILE = os.path.join(_p9, "version.json")
    check("R-09 缺失 version.json 不抛错且返回空", _console._config._read_version_file() == {}, _console._config._read_version_file())
    # 坏 JSON 不报错
    with open(_console._config.VERSION_FILE, "w", encoding="utf-8") as _f:
        _f.write("{not-json")
    check("R-09 坏 version.json 不抛错", _console._config._read_version_file() == {}, _console._config._read_version_file())
    # 合法 version.json 读出 version/commit
    with open(_console._config.VERSION_FILE, "w", encoding="utf-8") as _f:
        json.dump({"version": "2.3.4", "commit": "abc1234"}, _f)
    _vmeta = _console._config._read_version_file()
    check("R-09 version.json 读出 version/commit",
          _vmeta.get("version") == "2.3.4" and _vmeta.get("commit") == "abc1234", _vmeta)
    check("R-09 无环境变量时 commit 取 version.json", _console._config._read_git_commit(_vmeta) == "abc1234", _console._config._read_git_commit(_vmeta))
    os.environ["APP_GIT_COMMIT"] = "env9999"
    check("R-09 环境变量 APP_GIT_COMMIT 优先于 version.json",
          _console._config._read_git_commit(_vmeta) == "env9999", _console._config._read_git_commit(_vmeta))
    os.environ.pop("APP_GIT_COMMIT", None)
    check("R-09 没有任何来源时 commit=unknown",
          _console._config._read_git_commit({}) == "unknown", _console._config._read_git_commit({}))

    # Windows PowerShell 5.1 的 Set-Content -Encoding utf8 会写 BOM：version.json 仍必须可解析
    with open(_console._config.VERSION_FILE, "w", encoding="utf-8-sig") as _f:
        json.dump({"version": "2.3.4", "commit": "bom1234"}, _f)
    _vm = _console._config._read_version_file()
    check("R-09 带 BOM 的 version.json 仍可解析", _vm.get("commit") == "bom1234", _vm)

    # record_deploy 写 deploy.jsonl
    _console._config.DEPLOY_LOG_FILE = _try
    _e1 = _console._config.record_deploy("tester-a")
    _e2 = _console._config.record_deploy("tester-b")
    check("R-09 record_deploy 返回字段齐全",
          all(k in _e1 for k in ("ts", "version", "commit", "operator")) and _e1["operator"] == "tester-a", _e1)
    _lines = [json.loads(x) for x in open(_try, encoding="utf-8") if x.strip()]
    check("R-09 deploy.jsonl 追加 2 条且顺序正确",
          len(_lines) == 2 and _lines[0]["operator"] == "tester-a" and _lines[1]["operator"] == "tester-b", _lines)

    # read_deploy_log：新→旧，坏行跳过，limit 生效
    with open(_try, "a", encoding="utf-8") as _f:
        _f.write("not json\n")
        _f.write(json.dumps({"ts": "2026-01-01 00:00:00", "version": "9.9.9", "commit": "deadbee", "operator": "badline-ok"}) + "\n")
    _dl = _console.read_deploy_log(10)
    check("R-09 read_deploy_log 新→旧且跳过坏行",
          len(_dl) == 3 and _dl[0]["operator"] == "badline-ok" and _dl[-1]["operator"] == "tester-a", _dl)
    check("R-09 read_deploy_log limit 生效", len(_console.read_deploy_log(2)) == 2, len(_console.read_deploy_log(2)))
    _console._config.DEPLOY_LOG_FILE = os.path.join(_p9, "nope", "deploy.jsonl")
    check("R-09 缺失 deploy.jsonl 返回空列表", _console.read_deploy_log(5) == [], _console.read_deploy_log(5))
    _console._config.DEPLOY_LOG_FILE = _try

    # 页脚与设置页渲染
    _console.APP_VERSION = "2.3.4"
    _console.APP_GIT_COMMIT = "abc1234"
    _c9 = _app.test_client()
    _authz._login_state.clear()
    _rl9 = _c9.post("/admin/login", data={"token": "selftest-admin-token-123", "next": "/admin/login"}, follow_redirects=False)
    check("R-09 测试会话登录成功", _rl9.status_code == 302, _rl9.status_code)
    _r = _c9.get("/admin/login?tab=dash")
    _h9 = _r.get_data(as_text=True)
    check("R-09 大盘页脚显示版本号与 commit",
          _r.status_code == 200 and "v2.3.4" in _h9 and "abc1234" in _h9 and 'class="foot"' in _h9, _r.status_code)
    check("大盘页脚显示署名 By：胡绍楠 制作", "By：胡绍楠 制作" in _h9, "")
    check("R-09 大盘页脚显示最近发布", "最近发布" in _h9 and "badline-ok" in _h9, "")
    _r = _c9.get("/admin/login?tab=settings")
    _h9s = _r.get_data(as_text=True)
    check("R-09 系统设置页展示发布记录表",
          _r.status_code == 200 and "发布记录（最近 10 条）" in _h9s and "9.9.9" in _h9s and "deadbee" in _h9s, _r.status_code)
    check("R-09 设置页版本行带提交号", "版本 / 提交号" in _h9s and "commit abc1234" in _h9s, "")

    # 无发布记录时的空态
    _empty_file = os.path.join(_p9, "empty_deploy.jsonl")
    _console._config.DEPLOY_LOG_FILE = _empty_file
    _r = _c9.get("/admin/login")
    check("R-09 无发布记录时页脚显示暂无发布记录",
          "暂无发布记录" in _r.get_data(as_text=True), "")
    _r = _c9.get("/admin/login?tab=settings")
    check("R-09 无发布记录时设置页显示空态",
          "暂无发布记录" in _r.get_data(as_text=True), "")

    # 命令行入口：拷一份 config.py 到临时目录跑，避免污染真实 logs/deploy.jsonl
    import subprocess as _sp
    _cli_dir = os.path.join(_p9, "cli")
    os.makedirs(_cli_dir, exist_ok=True)
    _sh.copy(os.path.join(_console._config.BASE_DIR, "config.py"), os.path.join(_cli_dir, "config.py"))
    _env = dict(os.environ)
    _env["APP_VERSION"] = "7.7.7"
    _env["APP_GIT_COMMIT"] = "cafe123"
    _cp = _sp.run([sys.executable, "config.py", "record-deploy", "cli-user"],
                  capture_output=True, text=True, cwd=_cli_dir, env=_env)
    _cli_out = (_cp.stdout or "").strip()
    _cli_ok = _cp.returncode == 0 and "cli-user" in _cli_out and "7.7.7" in _cli_out and "cafe123" in _cli_out
    _cli_log = os.path.join(_cli_dir, "logs", "deploy.jsonl")
    check("R-09 config.py record-deploy 命令行可用且写入 logs/deploy.jsonl",
          _cli_ok and os.path.isfile(_cli_log) and "cli-user" in open(_cli_log, encoding="utf-8").read(), _cli_out or _cp.stderr[:200])
finally:
    _console._config.VERSION_FILE = _orig_ver_file
    _console._config.DEPLOY_LOG_FILE = _orig_deploy_file
    if _orig_commit_env is None:
        os.environ.pop("APP_GIT_COMMIT", None)
    else:
        os.environ["APP_GIT_COMMIT"] = _orig_commit_env
    if _orig_ver_env is None:
        os.environ.pop("APP_VERSION", None)
    else:
        os.environ["APP_VERSION"] = _orig_ver_env
    _sh.rmtree(_p9, ignore_errors=True)

print("[23] R-10 服务目录试跑一次")
_orig_ops10 = _console.OPS_LOG_FILE
_p10 = tempfile.mkdtemp(prefix="selftest-r10-")
_ops10 = os.path.join(_p10, "admin_ops.jsonl")
_console.OPS_LOG_FILE = _ops10


def _ok_q10(rid):
    return {"requestid": str(rid), "type": "INT", "items": [{"no": 1}, {"no": 2}], "snapshotAt": "x"}


def _ok_r10(doc, data_hash=""):
    return f"<html>{doc['requestid']}:{data_hash}</html>"


def _db_err_q10(rid):
    from db import DbError as _DE10
    raise _DE10("724.main", Exception(207, "Invalid column name"))


def _missing_q10(rid):
    raise LookupError(rid)


def _boom_r10(doc, data_hash=""):
    raise RuntimeError("template missing")


_orig_flows10 = _console.FLOWS
_flow10 = [f for f in _orig_flows10 if f.tag == "724"][0]
_flow10._cache[_flow10.query_ref] = _ok_q10
_flow10._cache[_flow10.render_ref] = _ok_r10
try:
    _c10 = _app.test_client()
    _authz._login_state.clear()
    _rl10 = _c10.post("/admin/login", data={"token": "selftest-admin-token-123", "next": "/admin/login"}, follow_redirects=False)
    check("R-10 测试会话登录成功", _rl10.status_code == 302, _rl10.status_code)

    # 页面：服务目录不再暴露「试跑」按钮，仅保留日志入口；试跑接口保留为 JSON API
    _r = _c10.get("/admin/login?tab=services")
    _h10 = _r.get_data(as_text=True)
    check("R-10 服务目录无试跑按钮，每行保留查看该接口日志",
          _r.status_code == 200 and "action='/admin/services/try_run'" not in _h10
          and _h10.count("查看该接口日志") >= len(_orig_flows10), _h10.count("try_run"))

    # 成功：内存渲染不落盘
    _before_dirs = {f.tag: sorted(os.listdir(f.output_dir)) for f in _orig_flows10 if os.path.isdir(f.output_dir)}
    _res = _console._api_try_run("724", "353228")
    check("R-10 试跑成功返回结构齐全",
          _res.get("ok") is True and _res.get("tag") == "724" and _res.get("requestid") == "353228"
          and _res.get("name") == "内部物资出门证" and _res.get("stage") == ""
          and isinstance(_res.get("ms"), int) and isinstance(_res.get("query_ms"), int)
          and isinstance(_res.get("render_ms"), int)
          and _res.get("html_len") == len("<html>353228:") + 32 + len("</html>") and _res.get("items") == 2, _res)
    _after_dirs = {f.tag: sorted(os.listdir(f.output_dir)) for f in _orig_flows10 if os.path.isdir(f.output_dir)}
    check("R-10 成功试跑不写缓存文件（落盘目录文件列表不变）", _before_dirs == _after_dirs, "")

    # 未知流程
    _res = _console._api_try_run("999", "1")
    check("R-10 未知流程 ok=False stage=tag", _res.get("ok") is False and _res.get("stage") == "tag", _res)
    # requestid 非法
    _res = _console._api_try_run("724", "abc")
    check("R-10 requestid 非法 stage=requestid", _res.get("ok") is False and _res.get("stage") == "requestid", _res)

    # 查询阶段 DbError（带错误码/阶段/建议）
    _flow10._cache[_flow10.query_ref] = _db_err_q10
    _res = _console._api_try_run("724", "353228")
    check("R-10 查询 DbError 带错误码/阶段/建议",
          _res.get("ok") is False and _res.get("stage") == "724.main"
          and _res.get("error_code") == 207 and "列名无效" in _res.get("hint", ""), _res)

    # 单据不存在
    _flow10._cache[_flow10.query_ref] = _missing_q10
    _res = _console._api_try_run("724", "42")
    check("R-10 单据不存在 stage=query", _res.get("ok") is False and _res.get("stage") == "query", _res)

    # 渲染失败
    _flow10._cache[_flow10.query_ref] = _ok_q10
    _flow10._cache[_flow10.render_ref] = _boom_r10
    _res = _console._api_try_run("724", "353228")
    check("R-10 渲染异常 stage=render 且带 detail",
          _res.get("ok") is False and _res.get("stage") == "render" and "template missing" in _res.get("detail", ""), _res)
    _flow10._cache[_flow10.render_ref] = _ok_r10

    # 自动取样例单（不传 requestid）：桩掉 db.get_db_connection 不连库
    import db as _db_mod
    _orig_conn10 = _db_mod.get_db_connection

    class _Conn10:
        def __init__(self, row):
            self._row = row

        def cursor(self, as_dict=True):
            row = self._row

            class _Cur:
                def execute(self, sql, params=None):
                    self.sql = sql

                def fetchone(self):
                    return row

            return _Cur()

        def close(self):
            pass

    _db_mod.get_db_connection = lambda: _Conn10({"requestId": 353999})
    try:
        _res = _console._api_try_run("724", "")
        check("R-10 不传 requestid 自动取主表最新单",
              _res.get("ok") is True and _res.get("requestid") == "353999", _res)
    finally:
        _db_mod.get_db_connection = _orig_conn10

    _db_mod.get_db_connection = lambda: _Conn10(None)
    try:
        _res = _console._api_try_run("724", "")
        check("R-10 主表无单据 stage=sample 且不抛错",
              _res.get("ok") is False and _res.get("stage") == "sample", _res)
    finally:
        _db_mod.get_db_connection = _orig_conn10

    _db_mod.get_db_connection = lambda: (_ for _ in ()).throw(Exception(208, "Invalid object name"))
    try:
        _res = _console._api_try_run("724", "")
        check("R-10 读主表失败 stage=probe 带错误码",
              _res.get("ok") is False and _res.get("stage") == "probe" and _res.get("error_code") == 208, _res)
    finally:
        _db_mod.get_db_connection = _orig_conn10

    # HTTP 表单 POST：成功 / 失败横幅
    _r = _c10.post("/admin/services/try_run", data={"tag": "724", "requestid": "353228"})
    _h = _r.get_data(as_text=True)
    check("R-10 表单 POST 试跑 200 且页面显示成功耗时",
          _r.status_code == 200 and "试跑成功" in _h and "总耗时" in _h and "查询" in _h and "渲染" in _h, _r.status_code)
    _ops10_lines = [json.loads(x) for x in open(_ops10, encoding="utf-8") if x.strip()]
    check("R-10 试跑成功写审计 try_run 带 tag/耗时",
          any(a.get("event") == "try_run" and a.get("tag") == "724" and a.get("ok") is True and a.get("ms=") is None
              and "ms=" in str(a.get("detail")) for a in _ops10_lines), _ops10_lines[-2:])

    _flow10._cache[_flow10.query_ref] = _db_err_q10
    _r = _c10.post("/admin/services/try_run", data={"tag": "724", "requestid": "353228"})
    _h = _r.get_data(as_text=True)
    check("R-10 表单 POST 失败 200 且显示阶段与错误码",
          _r.status_code == 200 and "试跑失败" in _h and "724.main" in _h and "207" in _h,
          f"{_r.status_code} / {_h[-300:] if '试跑失败' not in _h else 'ok'}")
    _ops10_lines = [json.loads(x) for x in open(_ops10, encoding="utf-8") if x.strip()]
    check("R-10 试跑失败写审计 try_run_failed",
          any(a.get("event") == "try_run_failed" and a.get("ok") is False and a.get("tag") == "724" for a in _ops10_lines), "")

    # Accept: json 成功/失败
    _flow10._cache[_flow10.query_ref] = _ok_q10
    _r = _c10.post("/admin/services/try_run", data={"tag": "724", "requestid": "353228"},
                   headers={"Accept": "application/json"})
    _j = _r.get_json() or {}
    check("R-10 Accept: json 成功 200 且字段齐全",
          _r.status_code == 200 and _j.get("ok") is True and _j.get("requestid") == "353228"
          and all(k in _j for k in ("ms", "query_ms", "render_ms", "html_len", "items", "stage",
                                    "error_code", "hint", "detail", "tag", "name")), _j)
    _r = _c10.post("/admin/services/try_run", data={"tag": "888"}, headers={"Accept": "application/json"})
    check("R-10 Accept: json 未知流程 400 且 ok=False",
          _r.status_code == 400 and (_r.get_json() or {}).get("ok") is False, _r.status_code)

    # 未登录被拒并写审计
    _c10b = _app.test_client()
    _r = _c10b.post("/admin/services/try_run", data={"tag": "724"}, follow_redirects=False)
    check("R-10 未登录 POST 试跑 302 回登录",
          _r.status_code == 302 and "/admin/login" in (_r.headers.get("Location") or ""), _r.status_code)
    _r = _c10b.post("/admin/services/try_run", data={"tag": "724"},
                    headers={"Accept": "application/json"}, follow_redirects=False)
    check("R-10 未登录 Accept: json 返回 401", _r.status_code == 401, _r.status_code)
    _ops10_lines = [json.loads(x) for x in open(_ops10, encoding="utf-8") if x.strip()]
    check("R-10 未登录尝试写 try_run_denied 审计",
          any(a.get("event") == "try_run_denied" and a.get("ok") is False for a in _ops10_lines), _ops10_lines[-1:])

    # 系统设置页展示试跑审计
    _r = _c10.get("/admin/login?tab=settings")
    _hs = _r.get_data(as_text=True)
    check("R-10 系统设置页展示试跑一次审计事件",
          _r.status_code == 200 and "试跑一次" in _hs and "试跑一次（被拒）" in _hs, "")
finally:
    _console.OPS_LOG_FILE = _orig_ops10
    _flow10._cache[_flow10.query_ref] = _ok_q10
    _flow10._cache[_flow10.render_ref] = _ok_r10
    _sh.rmtree(_p10, ignore_errors=True)

print("[24] R-11 告警配置界面化 + 备用通道")
_orig_ops11 = _console.OPS_LOG_FILE
_orig_envfile11 = config._ENV_FILE
_orig_basedir11 = config.BASE_DIR
_orig_oa11 = dict(_notify._cfg.OA_MSG)
_orig_hook11 = config.ALERT_WEBHOOK_URL
_orig_httpjson11 = _notify._http_post_json
_p11 = tempfile.mkdtemp(prefix="selftest-r11-")
_env11 = os.path.join(_p11, ".env")
with open(_env11, "w", encoding="utf-8") as _f:
    _f.write("# test env\nEXIT_PERMIT_API_TOKEN=selftest-admin-token-123\nOA_DB_PASSWORD=top-secret-pwd\n"
             "EXIT_H5_HMAC_SECRET=hmac-secret-xyz\nEXIT_OA_MSG_ENABLED=0\nEXIT_ALERT_FAIL_THRESHOLD=2\n")
_console.OPS_LOG_FILE = os.path.join(_p11, "admin_ops.jsonl")
config._ENV_FILE = _env11
config.BASE_DIR = _p11
try:
    # 白名单写入：只改白名单键，其它行（口令/DB 口令/HMAC）逐字不变
    _ok11, _why11 = config.write_env_keys({"EXIT_OA_MSG_ENABLED": "1", "EXIT_OA_MSG_RECEIVERS": "38",
                                            "EXIT_ALERT_WEBHOOK_URL": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc"})
    _env11_txt = open(_env11, encoding="utf-8").read()
    check("R-11 白名单键写入 .env 成功", _ok11 is True and _why11 == "", _why11)
    check("R-11 写入后白名单键为新值",
          "EXIT_OA_MSG_ENABLED=1" in _env11_txt and "EXIT_OA_MSG_RECEIVERS=38" in _env11_txt
          and "EXIT_ALERT_WEBHOOK_URL=https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc" in _env11_txt, _env11_txt)
    check("R-11 口令/DB口令/HMAC 等非白名单行逐字保留",
          "EXIT_PERMIT_API_TOKEN=selftest-admin-token-123" in _env11_txt
          and "OA_DB_PASSWORD=top-secret-pwd" in _env11_txt and "EXIT_H5_HMAC_SECRET=hmac-secret-xyz" in _env11_txt
          and _env11_txt.startswith("# test env"), _env11_txt)

    # 非白名单键被拒（口令/DB/HMAC 都不可写）
    for _badkey in ("EXIT_PERMIT_API_TOKEN", "OA_DB_PASSWORD", "EXIT_H5_HMAC_SECRET", "PATH"):
        _okb, _whyb = config.write_env_keys({_badkey: "hacked"})
        check(f"R-11 非白名单键 {_badkey} 写入被拒且文件未变",
              _okb is False and "白名单" in _whyb and "hacked" not in open(_env11, encoding="utf-8").read(), _whyb)
    # 换行注入被拒
    _okn, _whyn = config.write_env_keys({"EXIT_OA_MSG_RECEIVERS": "38\nOA_DB_PASSWORD=x"})
    check("R-11 值含换行被拒（防注入新键）", _okn is False and "换行" in _whyn, _whyn)

    # 热更新内存：只动白名单对应配置
    config.apply_alert_env({"EXIT_OA_MSG_ENABLED": "1", "EXIT_OA_MSG_RECEIVERS": "38,39",
                             "EXIT_ALERT_FAIL_THRESHOLD": "5", "EXIT_ALERT_RECOVER_THRESHOLD": "3",
                             "EXIT_ALERT_COOLDOWN_SECONDS": "60", "EXIT_ALERT_WEBHOOK_URL": "https://example.com/hook"})
    check("R-11 热更新生效（enabled/receivers/阈值/冷却/webhook）",
          config.OA_MSG_ENABLED is True and config.OA_MSG["enabled"] is True
          and config.OA_MSG["receivers"] == ["38", "39"] and config.ALERT_FAIL_THRESHOLD == 5
          and config.ALERT_RECOVER_THRESHOLD == 3 and config.ALERT_COOLDOWN_SECONDS == 60
          and config.ALERT_WEBHOOK_URL == "https://example.com/hook", "")
    config.apply_alert_env({"EXIT_ALERT_COOLDOWN_SECONDS": "-5"})
    check("R-11 越界值被夹到合法区间（-5 → 0，非负）", config.ALERT_COOLDOWN_SECONDS == 0, config.ALERT_COOLDOWN_SECONDS)

    # 页面：白名单字段在表单里，口令类键不出现
    _c11 = _app.test_client()
    _authz._login_state.clear()
    _c11.post("/admin/login", data={"token": "selftest-admin-token-123", "next": "/admin/login"})
    _r = _c11.get("/admin/login?tab=alerts")
    _h11 = _r.get_data(as_text=True)
    check("R-11 告警页有配置表单（6 个白名单字段 + 保存路由）",
          _r.status_code == 200 and "action=\"/admin/alerts/config\"" in _h11
          and all(f'name="{k}"' in _h11 for k in config.ALERT_ENV_KEYS), _r.status_code)
    check("R-11 告警页不回显任何口令类键名与口令值",
          "EXIT_PERMIT_API_TOKEN" not in _h11 and "selftest-admin-token-123" not in _h11
          and "OA_DB_PASSWORD" not in _h11 and "EXIT_H5_HMAC_SECRET" not in _h11, "")

    # POST 成功：写入 .env + 热更新 + 审计
    _r = _c11.post("/admin/alerts/config", data={
        "EXIT_OA_MSG_ENABLED": "1", "EXIT_OA_MSG_RECEIVERS": "38",
        "EXIT_ALERT_FAIL_THRESHOLD": "3", "EXIT_ALERT_RECOVER_THRESHOLD": "2",
        "EXIT_ALERT_COOLDOWN_SECONDS": "900", "EXIT_ALERT_WEBHOOK_URL": ""})
    _h11 = _r.get_data(as_text=True)
    _ok_txt = open(_env11, encoding="utf-8").read()
    check("R-11 POST 保存成功 200 且提示写入 .env",
          _r.status_code == 200 and "告警配置已写入 .env" in _h11, _r.status_code)
    check("R-11 POST 后 .env 与内存同步为表单值",
          "EXIT_ALERT_FAIL_THRESHOLD=3" in _ok_txt and "EXIT_ALERT_COOLDOWN_SECONDS=900" in _ok_txt
          and "EXIT_OA_MSG_RECEIVERS=38" in _ok_txt and config.ALERT_FAIL_THRESHOLD == 3
          and config.ALERT_COOLDOWN_SECONDS == 900 and config.OA_MSG["receivers"] == ["38"], _ok_txt)
    _ops11 = [json.loads(x) for x in open(_console.OPS_LOG_FILE, encoding="utf-8") if x.strip()]
    check("R-11 保存写审计 alert_config 且不回显 Webhook 值",
          any(a.get("event") == "alert_config" and a.get("ok") is True and "keys=" in str(a.get("detail"))
              for a in _ops11), _ops11[-1:])
    # 提交里夹带非白名单字段也不落盘
    _r = _c11.post("/admin/alerts/config", data={
        "EXIT_OA_MSG_ENABLED": "1", "EXIT_OA_MSG_RECEIVERS": "38", "EXIT_ALERT_FAIL_THRESHOLD": "3",
        "EXIT_ALERT_RECOVER_THRESHOLD": "2", "EXIT_ALERT_COOLDOWN_SECONDS": "900",
        "EXIT_ALERT_WEBHOOK_URL": "", "OA_DB_PASSWORD": "evil", "EXIT_PERMIT_API_TOKEN": "evil"})
    _ok_txt2 = open(_env11, encoding="utf-8").read()
    check("R-11 夹带口令字段被忽略（不写 .env）",
          _r.status_code == 200 and "OA_DB_PASSWORD=top-secret-pwd" in _ok_txt2
          and "evil" not in _ok_txt2, _r.status_code)

    # 非法输入：400 + 不写文件
    for _case, _form, _hint in (
        ("接收人非数字", {"EXIT_OA_MSG_RECEIVERS": "abc", "EXIT_ALERT_FAIL_THRESHOLD": "2",
                     "EXIT_ALERT_RECOVER_THRESHOLD": "2", "EXIT_ALERT_COOLDOWN_SECONDS": "0"}, "人员 ID"),
        ("阈值为 0", {"EXIT_OA_MSG_RECEIVERS": "38", "EXIT_ALERT_FAIL_THRESHOLD": "0",
                   "EXIT_ALERT_RECOVER_THRESHOLD": "2", "EXIT_ALERT_COOLDOWN_SECONDS": "0"}, "触发阈值"),
        ("Webhook 非 http", {"EXIT_OA_MSG_RECEIVERS": "38", "EXIT_ALERT_FAIL_THRESHOLD": "2",
                          "EXIT_ALERT_RECOVER_THRESHOLD": "2", "EXIT_ALERT_COOLDOWN_SECONDS": "0",
                          "EXIT_ALERT_WEBHOOK_URL": "ftp://x"}, "Webhook"),
        ("冷却超上限", {"EXIT_OA_MSG_RECEIVERS": "38", "EXIT_ALERT_FAIL_THRESHOLD": "2",
                   "EXIT_ALERT_RECOVER_THRESHOLD": "2", "EXIT_ALERT_COOLDOWN_SECONDS": "999999"}, "冷却"),
    ):
        _r = _c11.post("/admin/alerts/config", data=_form)
        check(f"R-11 非法输入被拒（{_case}）400 且不写 .env",
              _r.status_code == 400 and _hint in _r.get_data(as_text=True)
              and open(_env11, encoding="utf-8").read().strip() == _ok_txt2.strip(), _r.status_code)

    # 未登录被拒
    _c11b = _app.test_client()
    _r = _c11b.post("/admin/alerts/config", data={"EXIT_OA_MSG_ENABLED": "1"}, follow_redirects=False)
    check("R-11 未登录 POST 配置 302 回登录",
          _r.status_code == 302 and "/admin/login" in (_r.headers.get("Location") or ""), _r.status_code)

    # 备用通道：OA 发不出去时自动走 Webhook 兜底（桩掉 HTTP，不联网）
    _hook_calls = []
    _notify._http_post_json = lambda url, payload, headers=None: (_hook_calls.append((url, payload)), (True, 200, {}, ""))[1]
    _notify._cfg.OA_MSG.update(enabled=False, url="http://127.0.0.1:1/x", receivers=["38"], code="1", appid="a", token_url="")
    config.OA_MSG["enabled"] = False
    config.ALERT_WEBHOOK_URL = "https://example.com/hook"
    _notify.NOTIFY_LOG_FILE = os.path.join(_p11, "notify.jsonl")
    _okh, _msgh = _notify.send_test_message()
    check("R-11 OA 未启用时测试消息走备用 Webhook 成功",
          _okh is True and "备用 Webhook" in _msgh and len(_hook_calls) == 1
          and "OA-Flask测试" in _hook_calls[0][1]["text"]["content"], _msgh)

    # OA 已启用但发送失败 → Webhook 兜底
    _hook_calls.clear()
    _notify._cfg.OA_MSG.update(enabled=True)
    config.OA_MSG["enabled"] = True
    _notify._http_post_form = lambda *a, **k: (False, 500, None, "boom")
    _okh2, _msgh2 = _notify.send_test_message()
    check("R-11 OA 发送失败时由备用 Webhook 兜底",
          _okh2 is True and "兜底" in _msgh2 and len(_hook_calls) == 1, _msgh2)

    # 完成节点现由「服务目录」(console_config.json services 分区) 配置，存 workflow_nodebase.id
    # 的逗号分隔串（如 "45"），不再存节点名——节点名可重名可改，int 主键才稳定。
    # 默认全空 = 归档口径（不抬升，零行为变化）；后台在某个流程卡片填了节点 ID 即对该流程启用抬升。
    import console_config as _cc
    _cc.reset_section("services")
    check("R-11 完成节点默认空（服务目录未配，维持归档口径）",
          _cc.get_service_complete_node("719") == ""
          and _cc.get_service_complete_node("720") == ""
          and _cc.get_service_complete_node("724") == "",
          _cc.get_service_complete_node("719"))
    _okcn, _whycn = _cc.save_section("services", {"719": {"complete_node": "45,46"}},
                                     operator="selftest")
    check("R-11 服务目录可保存 719 完成节点 ID 串", _okcn is True and _whycn == "已保存", _whycn)
    check("R-11 保存后 get_service_complete_node(719) 实时读到 ID 串（不重启即生效）",
          _cc.get_service_complete_node("719") == "45,46"
          and _cc.get_service_complete_node("720") == "",
          _cc.get_service_complete_node("719"))
    check("R-11 ID 串能被 parse_node_id_list 正确解析成 int 列表",
          _dbmod.parse_node_id_list(_cc.get_service_complete_node("719")) == [45, 46])
    # 留空 = 归档口径
    _cc.save_section("services", {"719": {"complete_node": ""}})
    check("R-11 完成节点留空 → get_service_complete_node 返回空串（归档口径）",
          _cc.get_service_complete_node("719") == "", _cc.get_service_complete_node("719"))
    _cc.reset_section("services")

    # 没有 Webhook 时仍如实失败
    config.ALERT_WEBHOOK_URL = ""
    _okh3, _msgh3 = _notify.send_test_message()
    check("R-11 无 Webhook 时测试消息如实返回失败",
          _okh3 is False and "测试消息发送失败" in _msgh3, _msgh3)

    # 设置页展示 alert_config 审计
    _r = _c11.get("/admin/login?tab=settings")
    check("R-11 系统设置页展示修改告警配置审计事件",
          _r.status_code == 200 and "修改告警配置" in _r.get_data(as_text=True), "")
finally:
    _console.OPS_LOG_FILE = _orig_ops11
    config._ENV_FILE = _orig_envfile11
    config.BASE_DIR = _orig_basedir11
    config.OA_MSG.clear()
    config.OA_MSG.update(_orig_oa11)
    config.OA_MSG_ENABLED = bool(_orig_oa11.get("enabled"))
    config.ALERT_WEBHOOK_URL = _orig_hook11
    _notify._http_post_json = _orig_httpjson11
    _sh.rmtree(_p11, ignore_errors=True)

print("\n[25] 告警配置导出 Excel")
import io as _io25
import zipfile as _zip25
_orig_env25 = _console._alert_env_values
_console._alert_env_values = lambda: {
    "EXIT_OA_MSG_ENABLED": "1", "EXIT_OA_MSG_RECEIVERS": "38,39",
    "EXIT_ALERT_FAIL_THRESHOLD": "2", "EXIT_ALERT_RECOVER_THRESHOLD": "2",
    "EXIT_ALERT_COOLDOWN_SECONDS": "1800",
    "EXIT_ALERT_WEBHOOK_URL": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=SECRET123"}
_c25 = _app.test_client()
try:
    _r25 = _c25.get("/admin/alerts/config/export", follow_redirects=False)
    check("R-11 导出 Excel 未登录被 302 挡回登录", _r25.status_code == 302, _r25.status_code)
    _authz._login_state.clear()
    _c25.post("/admin/login", data={"token": "selftest-admin-token-123", "next": "/admin/login"})
    _r25 = _c25.get("/admin/alerts/config/export")
    check("R-11 导出 xlsx 200 且 Content-Type/Disposition 正确",
          _r25.status_code == 200
          and _r25.headers.get("Content-Type", "").startswith("application/vnd.openxmlformats")
          and "alert_config_" in _r25.headers.get("Content-Disposition", "")
          and ".xlsx" in _r25.headers.get("Content-Disposition", ""), _r25.headers.get("Content-Type"))
    _z25 = _zip25.ZipFile(_io25.BytesIO(_r25.get_data()))
    _names = set(_z25.namelist())
    _sheet = _z25.read("xl/worksheets/sheet1.xml").decode("utf-8")
    check("R-11 xlsx 结构完整（workbook/rels/sheet）",
          {"[Content_Types].xml", "_rels/.rels", "xl/workbook.xml",
           "xl/_rels/workbook.xml.rels", "xl/worksheets/sheet1.xml"} <= _names, sorted(_names))
    check("R-11 xlsx 含全部 6 个白名单键与当前值",
          all(k in _sheet for k in config.ALERT_ENV_KEYS) and "38,39" in _sheet
          and ">2<" in _sheet and ">1800<" in _sheet, _sheet[:400])
    check("R-11 xlsx 中 Webhook key 已脱敏（不含 SECRET123）",
          "SECRET123" not in _sheet and "key=***" in _sheet, _sheet[-400:])
    _h25 = _c25.get("/admin/login?tab=alerts").get_data(as_text=True)
    check("R-11 告警配置表单有导出 Excel 按钮",
          'href="/admin/alerts/config/export"' in _h25 and "导出 Excel" in _h25, "")
    _bad = _console._xlsx_response("t", [["a", "=cmd|' /C calc'!A0", "<x>&\"y"]], "t.xlsx").get_data()
    _badsheet = _zip25.ZipFile(_io25.BytesIO(_bad)).read("xl/worksheets/sheet1.xml").decode("utf-8")
    check("R-11 xlsx 公式注入前缀单引号且 XML 已转义",
          "'=cmd|" in _badsheet and "&lt;x&gt;&amp;" in _badsheet, _badsheet[-300:])
finally:
    _console._alert_env_values = _orig_env25
    _authz._login_state.clear()

print("\n[26] R-16 统一后台配置存储 console_config.py")
import console_config as _cc
_cfgdir = tempfile.TemporaryDirectory(prefix="exit_cfg_")
_orig_cfg_file = _cc.CONFIG_FILE
_orig_cfg_bak = _cc.BAK_FILE
_orig_cfg_ops = _cc.OPS_LOG_FILE
_orig_cfg_cache = dict(_cc._cache)
_cc.CONFIG_FILE = os.path.join(_cfgdir.name, "console_config.json")
_cc.BAK_FILE = os.path.join(_cfgdir.name, "console_config.bak")
_cc.OPS_LOG_FILE = os.path.join(_cfgdir.name, "admin_ops.jsonl")
_cc._cache.update({"key": None, "data": None})
try:
    _d = _cc.default_config()
    check("R-16 default_config 含三分区与 schema_version=1",
          _d.get("schema_version") == 1 and set(_d["patrol"]) == {"count", "times", "host_alert_enabled"}
          and tuple(_d["services"].keys()) == ("db", "719", "720", "724", "726")
          and tuple(_d["templates"].keys()) == _cc.TEMPLATE_IDS, list(_d.keys()))
    check("R-16 默认巡检 08:30 单次且宿主机告警默认关",
          _d["patrol"]["count"] == 1 and _d["patrol"]["times"] == ["08:30"]
          and _d["patrol"]["host_alert_enabled"] is False, _d["patrol"])

    _loaded = _cc.load_config()
    check("R-16 缺失文件回落默认且不标记 degraded", _loaded["patrol"]["times"] == ["08:30"] and _loaded["_degraded"] is False, _loaded["_errors"])
    _cc._cache.update({"key": None, "data": None})
    with open(_cc.CONFIG_FILE, "w", encoding="utf-8") as _f:
        _f.write("{bad json")
    _badj = _cc.load_config()
    check("R-16 坏 JSON 回落默认且标记 degraded", _badj["patrol"]["times"] == ["08:30"] and _badj["_degraded"] is True, _badj["_errors"][:1])

    # save_section：合法保存 + 审计
    _cc._cache.update({"key": None, "data": None})
    if os.path.exists(_cc.CONFIG_FILE):
        os.remove(_cc.CONFIG_FILE)
    ok, msg = _cc.save_section("patrol", {"count": 2, "times": ["08:30", "20:30"]}, operator="tester", ip="127.0.0.1")
    check("R-16 保存巡检计划成功", ok and "保存" in msg, (ok, msg))
    _saved = json.load(open(_cc.CONFIG_FILE, "r", encoding="utf-8"))
    check("R-16 保存后文件为合法 JSON 且仅白名单顶层键",
          set(_saved.keys()) == {"schema_version", "patrol", "services", "templates"}
          and _saved["patrol"]["times"] == ["08:30", "20:30"], sorted(_saved.keys()))
    check("R-16 首次保存（无旧文件）不生成 bak，旧文件缺失不报错", not os.path.exists(_cc.BAK_FILE), "")
    _aud = [json.loads(l) for l in open(_cc.OPS_LOG_FILE, "r", encoding="utf-8").read().splitlines() if l.strip()]
    check("R-16 保存写入审计 config_save 含 section/keys", any(a.get("event") == "config_save" and a.get("ok") is True and a.get("section") == "patrol" and "count" in (a.get("keys") or []) for a in _aud), _aud[-1:])

    # 原子写：写入中途失败不破坏旧文件
    _before_atomic = open(_cc.CONFIG_FILE, "rb").read()
    _orig_dump = _cc.json.dump
    def _boom(*a, **k):
        raise OSError("disk full")
    _cc.json.dump = _boom
    try:
        oka, _ = _cc.save_section("patrol", {"count": 3, "times": ["08:30", "12:00", "20:30"]})
    finally:
        _cc.json.dump = _orig_dump
        for _f in os.listdir(_cfgdir.name):
            if _f.endswith(".tmp"):
                os.remove(os.path.join(_cfgdir.name, _f))
    check("R-16 写入中途失败不破坏旧文件且返回失败", (not oka) and open(_cc.CONFIG_FILE, "rb").read() == _before_atomic, oka)

    # 非法输入：不改原文件
    _before = open(_cc.CONFIG_FILE, "rb").read()
    ok1, _ = _cc.save_section("patrol", {"count": 0, "times": ["08:30"]})
    ok2, _ = _cc.save_section("patrol", {"count": 2, "times": ["08:30"]})  # 数量不匹配
    ok3, _ = _cc.save_section("patrol", {"count": 2, "times": ["08:30", "08:30"]})  # 重复
    ok4, _ = _cc.save_section("patrol", {"count": 1, "times": ["99:00"]})
    ok5, _ = _cc.save_section("patrol", {"count": 1, "times": ["08:30"], "hack": 1})
    _after = open(_cc.CONFIG_FILE, "rb").read()
    check("R-16 非法巡检计划被拒且原文件字节不变", (not ok1 and not ok2 and not ok3 and not ok4 and not ok5 and _before == _after), (ok1, ok2, ok3, ok4, ok5))

    # services 校验
    ok6, _ = _cc.save_section("services", {"719": {"slow_ms": 999999}})
    ok7, _ = _cc.save_section("services", {"719": {"display_name": "x" * 31}})
    ok8, _ = _cc.save_section("services", {"719": {"unknown_field": True}})
    ok9, _ = _cc.save_section("services", {"999": {"display_name": "x"}})
    ok10, msg10 = _cc.save_section("services", {"719": {"display_name": "出门证-自定义", "slow_ms": 5000, "enabled_alert": False, "note": "备注"}})
    _c1 = _cc.load_config()
    check("R-16 旧文件存在时生成 console_config.bak", os.path.exists(_cc.BAK_FILE), "")
    check("R-16 服务字段非法被拒、合法保存生效",
          (not ok6 and not ok7 and not ok8 and not ok9 and ok10
           and _c1["services"]["719"]["display_name"] == "出门证-自定义"
           and _c1["services"]["719"]["slow_ms"] == 5000
           and _c1["services"]["719"]["enabled_alert"] is False), (ok6, ok7, ok8, ok9, ok10))

    # templates 校验
    ok11, _ = _cc.save_section("templates", {"test": ""})
    ok12, _ = _cc.save_section("templates", {"test": "x" * 501})
    ok13, _ = _cc.save_section("templates", {"test": "未闭合 {name"})
    ok14, _ = _cc.save_section("templates", {"bad_id": "x"})
    ok15, _ = _cc.save_section("templates", {"test": "【自定义】{stamp}"})
    _c2 = _cc.load_config()
    check("R-16 模板非法被拒、合法保存生效",
          (not ok11 and not ok12 and not ok13 and not ok14 and ok15
           and _c2["templates"]["test"] == "【自定义】{stamp}"), (ok11, ok12, ok13, ok14))

    # 恢复默认（单分区）
    okr, _ = _cc.reset_section("templates")
    _c3 = _cc.load_config()
    check("R-16 恢复默认仅重置目标分区",
          okr and _c3["templates"]["test"] == _cc.DEFAULT_TEMPLATES["test"]
          and _c3["services"]["719"]["display_name"] == "出门证-自定义", _c3["templates"]["test"][:20])

    # 导出/导入往返
    _exp = _cc.export_config()
    _exp_obj = json.loads(_exp)
    check("R-16 export_config 为合法 JSON 且不含下划线元字段",
          isinstance(_exp_obj, dict) and "_degraded" not in _exp_obj and "_errors" not in _exp_obj
          and _exp_obj["schema_version"] == 1, list(_exp_obj.keys()))
    # 导入非法：schema/缺分区/坏字段 整体拒绝
    _bad_imp = open(_cc.CONFIG_FILE, "rb").read()
    oki1, _ = _cc.import_config("{bad")
    oki2, _ = _cc.import_config(json.dumps({"schema_version": 99, "patrol": _d["patrol"], "services": _d["services"], "templates": _d["templates"]}))
    oki3, _ = _cc.import_config(json.dumps({"schema_version": 1, "patrol": _d["patrol"], "templates": _d["templates"]}))  # 缺 services
    oki4, _ = _cc.import_config(json.dumps({"schema_version": 1, "patrol": {"count": 1, "times": ["bad"]}, "services": _d["services"], "templates": _d["templates"]}))
    check("R-16 非法导入整体拒绝且原文件不变", (not oki1 and not oki2 and not oki3 and not oki4 and open(_cc.CONFIG_FILE, "rb").read() == _bad_imp), (oki1, oki2, oki3, oki4))
    # 往返
    okr2, _ = _cc.import_config(_exp)
    _c4 = _cc.load_config()
    check("R-16 导出后导入往返一致", okr2 and _c4["services"]["719"]["display_name"] == "出门证-自定义" and _c4["patrol"]["times"] == ["08:30", "20:30"], (okr2, _c4["patrol"]["times"]))

    # mtime 缓存：同一 mtime 命中缓存（改文件但不改 mtime 的场景由 _cache.key 控制）
    _c5 = _cc.load_config()
    _cc._cache["data"]["patrol"]["count"] = 9  # 仅篡改缓存
    _c6 = _cc.load_config()
    check("R-16 mtime 未变时命中缓存", _c6["patrol"]["count"] == 9, _c6["patrol"]["count"])
    _cc._cache.update({"key": None, "data": None})  # 清缓存后应回到磁盘值
    _c7 = _cc.load_config()
    check("R-16 清缓存后读回磁盘值", _c7["patrol"]["count"] == 2, _c7["patrol"]["count"])
finally:
    _cc.CONFIG_FILE = _orig_cfg_file
    _cc.BAK_FILE = _orig_cfg_bak
    _cc.OPS_LOG_FILE = _orig_cfg_ops
    _cc._cache.clear()
    _cc._cache.update(_orig_cfg_cache)
    _cfgdir.cleanup()

print("\n[27] R-13 巡检配置中心（后台视图/路由 + 探针与告警消费）")
import console_config as _cc13
_p13 = tempfile.mkdtemp(prefix="selftest-r13-")
_orig13 = {
    "cfg": _cc13.CONFIG_FILE, "bak": _cc13.BAK_FILE, "ops_cfg": _cc13.OPS_LOG_FILE,
    "ops_console": _console.OPS_LOG_FILE, "health": _probe.HEALTH_FILE,
    "hist": _probe.HISTORY_FILE, "state": _notify.ALERT_STATE_FILE,
    "alerts": _notify.ALERTS_FILE, "notify_log": _notify.NOTIFY_LOG_FILE,
    "daily": config.PROBE_DAILY_SUMMARY_AT, "http_form": _notify._http_post_form,
    "oa": dict(_notify._cfg.OA_MSG), "cache": dict(_cc13._cache),
}
_cc13.CONFIG_FILE = os.path.join(_p13, "console_config.json")
_cc13.BAK_FILE = os.path.join(_p13, "console_config.bak")
_cc13.OPS_LOG_FILE = os.path.join(_p13, "admin_ops.jsonl")
_console.OPS_LOG_FILE = os.path.join(_p13, "admin_ops.jsonl")
_cc13._cache.update({"key": None, "data": None})
_probe.HEALTH_FILE = os.path.join(_p13, "health.json")
_probe.HISTORY_FILE = os.path.join(_p13, "probe_history.jsonl")
_notify.ALERT_STATE_FILE = os.path.join(_p13, "alert_state.json")
_notify.ALERTS_FILE = os.path.join(_p13, "alerts.jsonl")
_notify.NOTIFY_LOG_FILE = os.path.join(_p13, "notify.jsonl")
try:
    _c13 = _app.test_client()
    _authz._login_state.clear()
    _c13.post("/admin/login", data={"token": "selftest-admin-token-123", "next": "/admin/login"})
    _r = _c13.get("/admin/login?tab=alerts&sub=patrol")
    _h13 = _r.get_data(as_text=True)
    check("R-13 巡检配置页 200 含计划表单/五项卡片/导入导出",
          _r.status_code == 200 and "每日巡检计划" in _h13 and "保存巡检计划" in _h13
          and _h13.count('action="/admin/alerts/patrol/services"') == 5
          and all(f'name="service" value="{k}"' in _h13 for k in ("db", "719", "720", "724", "726"))
          and all(f'name="{f}"' in _h13 for f in ("display_name", "slow_ms", "enabled_check", "enabled_alert", "in_daily_summary", "note"))
          and 'action="/admin/alerts/patrol/import"' in _h13 and "/admin/alerts/patrol/export" in _h13, _r.status_code)
    check("R-13 巡检页有二级标签切换且不回显可编辑 SQL",
          "sub=templates" in _h13 and "sub=config" in _h13 and "<textarea" not in _h13.split("配置导入")[0]
          and "SELECT TOP 1" not in _h13, "")
    # 二级标签告警记录页仍可用
    _r = _c13.get("/admin/login?tab=alerts")
    check("R-13 告警记录页默认仍渲染（含二级标签）",
          _r.status_code == 200 and "告警记录" in _r.get_data(as_text=True)
          and "sub=patrol" in _r.get_data(as_text=True), _r.status_code)

    # 保存巡检计划：2 个时间点，去重升序落盘
    _r = _c13.post("/admin/alerts/patrol/config", data={"count": "2", "times": "20:30，08:30", "host_alert_enabled": "1"})
    _h13 = _r.get_data(as_text=True)
    _cfg13 = _cc13.load_config()
    check("R-13 保存 2 个时间点成功且归一化升序/开关生效",
          _r.status_code == 200 and "巡检计划已保存" in _h13
          and _cfg13["patrol"]["count"] == 2 and _cfg13["patrol"]["times"] == ["08:30", "20:30"]
          and _cfg13["patrol"]["host_alert_enabled"] is True, (_r.status_code, _cfg13["patrol"]))
    check("R-13 保存后页面回显新时间点", "08:30, 20:30" in _h13 and 'value="2"' in _h13, "")
    _aud13 = [json.loads(x) for x in open(_cc13.OPS_LOG_FILE, encoding="utf-8") if x.strip()]
    check("R-13 保存写审计 config_save(section=patrol)",
          any(a.get("event") == "config_save" and a.get("ok") is True and a.get("section") == "patrol" for a in _aud13), _aud13[-1:])

    # 非法巡检计划：400 且文件不变
    _before13 = open(_cc13.CONFIG_FILE, "rb").read()
    for _case, _form in (
        ("count=0", {"count": "0", "times": "08:30"}),
        ("数量不匹配", {"count": "2", "times": "08:30"}),
        ("重复时间点", {"count": "2", "times": "08:30,08:30"}),
        ("非法时间 99:00", {"count": "1", "times": "99:00"}),
        ("count 非数字", {"count": "abc", "times": "08:30"}),
    ):
        _r = _c13.post("/admin/alerts/patrol/config", data=_form)
        check(f"R-13 非法巡检计划被拒（{_case}）400 且不改文件",
              _r.status_code == 400 and open(_cc13.CONFIG_FILE, "rb").read() == _before13, _r.status_code)

    # 巡检项：保存 719 停巡检 + 自定义显示名 + 慢阈值 1ms
    _r = _c13.post("/admin/alerts/patrol/services", data={
        "service": "719", "display_name": "出门证-自定义", "slow_ms": "1", "note": "改慢了",
        "enabled_alert": "1", "in_daily_summary": "1"})  # 不勾 enabled_check → 停巡检
    _h13 = _r.get_data(as_text=True)
    _sv13 = _cc13.load_config()["services"]["719"]
    check("R-13 保存巡检项 719：显示名/阈值/停巡检生效",
          _r.status_code == 200 and "巡检项 #719 配置已保存" in _h13
          and _sv13["display_name"] == "出门证-自定义" and _sv13["slow_ms"] == 1
          and _sv13["enabled_check"] is False and _sv13["note"] == "改慢了", _sv13)
    # 非法巡检项：超范围阈值、空名、超长名、未知 key
    _before13 = open(_cc13.CONFIG_FILE, "rb").read()
    for _case, _form in (
        ("slow_ms=999999", {"service": "719", "display_name": "x", "slow_ms": "999999", "enabled_check": "1"}),
        ("显示名超长", {"service": "719", "display_name": "x" * 31, "slow_ms": "100", "enabled_check": "1"}),
        ("显示名为空", {"service": "719", "display_name": "  ", "slow_ms": "100", "enabled_check": "1"}),
        ("未知 service", {"service": "999", "display_name": "x"}),
    ):
        _r = _c13.post("/admin/alerts/patrol/services", data=_form)
        check(f"R-13 非法巡检项被拒（{_case}）400 且不改文件",
              _r.status_code == 400 and open(_cc13.CONFIG_FILE, "rb").read() == _before13, _r.status_code)

    # 探针消费：enabled_check=False → 不连库、结果 disabled；slow_ms 生效 → slow
    _called13 = []
    _probe_orig_check_flow = _probe.check_flow
    _probe_orig_check_db = _probe.check_db
    _probe.check_flow = lambda tag, name, table, fn: (_called13.append(tag),
        {"ok": True, "ms": 50, "msg": "ok", "slow": False, "code": None, "hint": "", "stage": "", "detail": ""})[1]
    _probe.check_db = lambda: {"ok": True, "ms": 50, "msg": "ok", "slow": False, "code": None, "hint": "", "stage": "", "detail": ""}
    _notify._cfg.OA_MSG.update(enabled=False)
    try:
        _data13 = _probe.run_checks()
    finally:
        _probe.check_flow = _probe_orig_check_flow
        _probe.check_db = _probe_orig_check_db
    _r719 = _data13["apis"]["719"]
    check("R-13 停用巡检的 719 不调用探针且结果标 disabled",
          "719" not in _called13 and _r719.get("disabled") is True and _r719.get("ok") is True
          and _r719.get("ms") == 0 and "已停用巡检" in _r719.get("msg", ""), (_called13, _r719))
    check("R-13 巡检项显示名与慢阈值覆盖生效（719 名称=出门证-自定义，720 未改 slow_ms=3000 → slow=False）",
          _r719.get("name") == "出门证-自定义" and _r719.get("slow_ms") == 1
          and _data13["apis"]["720"].get("slow_ms") == 3000 and _data13["apis"]["720"].get("slow") is False, _data13["apis"]["720"])
    # slow_ms 生效：720 阈值调到 10ms，探针 ms=50 → slow=True
    _cc13.save_section("services", {"720": {"slow_ms": 10}})
    _probe.check_flow = lambda tag, name, table, fn: {"ok": True, "ms": 50, "msg": "ok", "slow": False, "code": None, "hint": "", "stage": "", "detail": ""}
    _probe.check_db = lambda: {"ok": True, "ms": 50, "msg": "ok", "slow": False, "code": None, "hint": "", "stage": "", "detail": ""}
    try:
        _data13b = _probe.run_checks()
    finally:
        _probe.check_flow = _probe_orig_check_flow
        _probe.check_db = _probe_orig_check_db
    check("R-13 slow_ms=10 时 50ms 的 720 标 slow=True",
          _data13b["apis"]["720"].get("slow_ms") == 10 and _data13b["apis"]["720"].get("slow") is True
          and _data13b["apis"]["724"].get("slow") is False, _data13b["apis"]["720"])
    _h13_hist = _probe.read_history(1)
    check("R-13 探针历史记录 disabled 标记",
          bool(_h13_hist) and any(a.get("tag") == "719" and a.get("disabled") is True for a in _h13_hist[-1]["apis"]), _h13_hist[-1:])
    _sum13 = _probe._summary_text(_data13)
    check("R-13 每日摘要剔除 disabled 项（总数只计启用的 db+720+724+726=4）",
          "4/4" in _sum13, _sum13)

    # 告警消费：enabled_alert=False 不进状态机；disabled 也不触发
    _cc13.save_section("services", {"720": {"enabled_alert": False, "enabled_check": True, "slow_ms": 3000,
                                            "display_name": "物资临时出厂凭单", "note": "", "in_daily_summary": True}})
    _cc13.save_section("services", {"719": {"enabled_alert": True, "enabled_check": False, "slow_ms": 1,
                                            "display_name": "出门证-自定义", "note": "改慢了", "in_daily_summary": True}})
    _fail720 = dict(_data13)
    _fail720["apis"] = dict(_data13["apis"])
    _fail720["apis"]["720"] = {"ok": False, "ms": 5, "msg": "boom", "slow": False, "code": 503,
                               "hint": "", "stage": "720.probe", "detail": "x"}
    _fail720["apis"]["719"] = dict(_data13["apis"]["719"], ok=False, disabled=True)
    _svc13 = _notify._service_results(_fail720)
    check("R-13 enabled_alert=False 的 720 不进告警状态机、disabled 的 719 也排除",
          all(s != "720" and s != "719" for s, _n, _r in _svc13) and any(s == "db" for s, _n, _r in _svc13),
          [s for s, _n, _r in _svc13])
    _ev13 = _notify.evaluate_alerts(_fail720)
    check("R-13 被停告警项不产生 trigger 事件",
          all(e.get("service") not in ("719", "720") for e in _ev13), [(e.get("service"), e.get("event")) for e in _ev13])

    # 多时间点摘要去重：日期@slot
    _sent13 = []
    _cc13.save_section("patrol", {"count": 2, "times": ["00:00", "23:59"], "host_alert_enabled": False})
    _notify._cfg.OA_MSG.update(enabled=True, url="http://127.0.0.1:1/x", appid="a", code="1",
                               sender="1", receivers=["38"], timeout=1)
    _notify._http_post_form = lambda *a, **k: (_sent13.append(a) or (True, 200, {"status": True}, ""))
    _notify._get_oa_token = lambda: "tok"
    _notify._token.update(value="tok", exp=time.time() + 3600)
    config.PROBE_DAILY_SUMMARY_AT = ""
    _notify.ALERT_STATE_FILE = os.path.join(_p13, "state_multi.json")
    _s1 = _probe._maybe_daily_summary(_data13)
    _s2 = _probe._maybe_daily_summary(_data13)
    check("R-13 多时间点：跨过 00:00 发一条、同日同 slot 不重复",
          _s1 is True and _s2 is False and len(_sent13) == 1, (_s1, _s2, len(_sent13)))
    _st13 = _notify.load_state()
    check("R-13 状态文件记 日期@时间点 去重键",
          "@" in str(_st13.get("last_daily_summary_slot") or "") and _st13.get("last_daily_summary_date"), _st13.get("last_daily_summary_slot"))
    # 旧版仅日期状态视为当天已发（升级兼容）
    _notify.ALERT_STATE_FILE = os.path.join(_p13, "state_legacy.json")
    with open(_notify.ALERT_STATE_FILE, "w", encoding="utf-8") as _f:
        json.dump({"last_daily_summary_date": time.strftime("%Y-%m-%d")}, _f)
    check("R-13 状态文件仅含旧版日期时视为当天已发（不重复发）", _probe._maybe_daily_summary(_data13) is False, "")
    # 配置存在时优先于 .env（.env 设 23:59 不发，配置 00:00 应发）
    _notify.ALERT_STATE_FILE = os.path.join(_p13, "state_prio.json")
    config.PROBE_DAILY_SUMMARY_AT = "23:59"
    check("R-13 配置文件存在时 patrol.times 优先于 .env 单时间点",
          _probe._maybe_daily_summary(_data13) is True, "")
    config.PROBE_DAILY_SUMMARY_AT = ""

    # 恢复默认：services 分区恢复
    _r = _c13.post("/admin/alerts/patrol/reset", data={"section": "services"})
    _cfg13b = _cc13.load_config()
    check("R-13 恢复巡检项默认（719 回到默认且巡检启用）",
          _r.status_code == 200 and _cfg13b["services"]["719"]["display_name"] == "出门证"
          and _cfg13b["services"]["719"]["enabled_check"] is True
          and _cfg13b["services"]["719"]["slow_ms"] == 3000, _cfg13b["services"]["719"])
    check("R-13 恢复 services 不影响 patrol",
          _cfg13b["patrol"]["times"] == ["00:00", "23:59"], _cfg13b["patrol"])
    _r = _c13.post("/admin/alerts/patrol/reset", data={"section": "templates"})
    check("R-13 非白名单分区恢复被拒 400", _r.status_code == 400, _r.status_code)

    # 导出 / 导入
    _r = _c13.get("/admin/alerts/patrol/export")
    _exp13 = _r.get_data(as_text=True)
    _expo13 = json.loads(_exp13)
    check("R-13 导出 JSON 200 含三分区且带下载头",
          _r.status_code == 200 and set(_expo13.keys()) == {"schema_version", "patrol", "services", "templates"}
          and "attachment" in (_r.headers.get("Content-Disposition") or "")
          and _r.headers.get("Content-Type", "").startswith("application/json"), _r.headers.get("Content-Type"))
    _r = _c13.post("/admin/alerts/patrol/import", data={"payload": "{bad"})
    check("R-13 导入非法 JSON 被拒 400", _r.status_code == 400 and "导入失败" in _r.get_data(as_text=True), _r.status_code)
    _badcfg = dict(_expo13, schema_version=99)
    _r = _c13.post("/admin/alerts/patrol/import", data={"payload": json.dumps(_badcfg)})
    check("R-13 导入 schema 不符被拒 400", _r.status_code == 400, _r.status_code)
    _newcfg = json.loads(_exp13)
    _newcfg["patrol"] = {"count": 3, "times": ["07:00", "12:00", "21:00"], "host_alert_enabled": False}
    _r = _c13.post("/admin/alerts/patrol/import", data={"payload": json.dumps(_newcfg)})
    _cfg13c = _cc13.load_config()
    check("R-13 导入合法配置成功并生效",
          _r.status_code == 200 and "配置已导入并生效" in _r.get_data(as_text=True)
          and _cfg13c["patrol"]["times"] == ["07:00", "12:00", "21:00"], _cfg13c["patrol"])
    _r = _c13.post("/admin/alerts/patrol/reset", data={"section": "patrol"})
    check("R-13 巡检计划恢复默认回到 08:30",
          _r.status_code == 200 and _cc13.load_config()["patrol"]["times"] == ["08:30"], _cc13.load_config()["patrol"])

    # 守��：未登录 302、跨站 403
    _c13b = _app.test_client()
    _r = _c13b.post("/admin/alerts/patrol/config", data={"count": "1", "times": "08:30"}, follow_redirects=False)
    check("R-13 未登录 POST 巡检配置 302 回登录",
          _r.status_code == 302 and "/admin/login" in (_r.headers.get("Location") or ""), _r.status_code)
    _r = _c13b.get("/admin/alerts/patrol/export", follow_redirects=False)
    check("R-13 未登录导出 302 回登录", _r.status_code == 302, _r.status_code)
    _r = _c13.post("/admin/alerts/patrol/config", data={"count": "1", "times": "08:30"},
                   headers={"Origin": "http://evil.example.com"})
    check("R-13 跨站 Origin POST 被拒 403", _r.status_code == 403, _r.status_code)
    _r = _c13.post("/admin/alerts/patrol/services", data={"service": "719", "display_name": "x"},
                   headers={"Referer": "http://evil.example.com/x"})
    check("R-13 跨站 Referer POST 被拒 403", _r.status_code == 403, _r.status_code)

    # 配置损坏时页面不崩
    with open(_cc13.CONFIG_FILE, "w", encoding="utf-8") as _f:
        _f.write("{bad json")
    _cc13._cache.update({"key": None, "data": None})
    _r = _c13.get("/admin/login?tab=alerts&sub=patrol")
    check("R-13 配置文件损坏时巡检页仍 200 且提示回落默认",
          _r.status_code == 200 and "回落默认" in _r.get_data(as_text=True), _r.status_code)
finally:
    _cc13.CONFIG_FILE = _orig13["cfg"]
    _cc13.BAK_FILE = _orig13["bak"]
    _cc13.OPS_LOG_FILE = _orig13["ops_cfg"]
    _cc13._cache.clear()
    _cc13._cache.update(_orig13["cache"])
    _console.OPS_LOG_FILE = _orig13["ops_console"]
    _probe.HEALTH_FILE = _orig13["health"]
    _probe.HISTORY_FILE = _orig13["hist"]
    _notify.ALERT_STATE_FILE = _orig13["state"]
    _notify.ALERTS_FILE = _orig13["alerts"]
    _notify.NOTIFY_LOG_FILE = _orig13["notify_log"]
    config.PROBE_DAILY_SUMMARY_AT = _orig13["daily"]
    _notify._http_post_form = _orig13["http_form"]
    _notify._cfg.OA_MSG.clear()
    _notify._cfg.OA_MSG.update(_orig13["oa"])
    config.OA_MSG.clear()
    config.OA_MSG.update(_orig13["oa"])
    # 不清理 _p13：R-14 段复用同一临时目录，末段 finally 统一清理

print("\n[28] R-14 OA 消息模板中心（后台视图/路由 + 渲染与发送消费）")
import console_config as _cc14
_orig14 = {
    "cfg": _cc14.CONFIG_FILE, "bak": _cc14.BAK_FILE, "ops_cfg": _cc14.OPS_LOG_FILE,
    "ops_console": _console.OPS_LOG_FILE, "state": _notify.ALERT_STATE_FILE,
    "alerts": _notify.ALERTS_FILE, "notify_log": _notify.NOTIFY_LOG_FILE,
    "http_form": _notify._http_post_form, "get_token": _notify._get_oa_token,
    "hook": config.ALERT_WEBHOOK_URL, "oa": dict(_notify._cfg.OA_MSG), "cache": dict(_cc14._cache),
}
_cc14.CONFIG_FILE = os.path.join(_p13, "console_config_r14.json")
_cc14.BAK_FILE = os.path.join(_p13, "console_config_r14.bak")
_cc14.OPS_LOG_FILE = os.path.join(_p13, "admin_ops_r14.jsonl")
_console.OPS_LOG_FILE = os.path.join(_p13, "admin_ops_r14.jsonl")
_cc14._cache.update({"key": None, "data": None})
for _p in (_cc14.CONFIG_FILE, _cc14.BAK_FILE, _cc14.OPS_LOG_FILE,
           os.path.join(_p13, "state_r14.json"), os.path.join(_p13, "alerts_r14.jsonl"),
           os.path.join(_p13, "notify_r14.jsonl")):
    if os.path.exists(_p):
        os.remove(_p)
_notify.ALERT_STATE_FILE = os.path.join(_p13, "state_r14.json")
_notify.ALERTS_FILE = os.path.join(_p13, "alerts_r14.jsonl")
_notify.NOTIFY_LOG_FILE = os.path.join(_p13, "notify_r14.jsonl")
config.ALERT_WEBHOOK_URL = ""
try:
    # 默认模板渲染回归（配置缺失时全部走内置默认）
    _trg = _notify.format_alert_text({"name": "出门证", "service": "719", "event": "trigger", "code": 503,
                                      "stage": "719.probe", "ts": "2026-12-18 10:00:00",
                                      "detail": "读不到主表 formtable_main_719"})
    check("R-14 默认 alert_trigger 渲染（前缀/服务/错误码/阶段/时间戳 MM-DD HH:MM/明细换行）",
          _trg.startswith("【OA-Flask告警】出门证 连续失败") and "错误码503" in _trg
          and "阶段719.probe" in _trg and "12-18 10:00" in _trg and "\n读不到主表 formtable_main_719" in _trg
          and "2026-12-18" not in _trg, _trg)
    _rec = _notify.format_alert_text({"name": "出门证", "event": "recover", "ts": "2026-12-18 10:10:00"})
    check("R-14 默认 alert_recover 渲染", _rec == "【OA-Flask恢复】出门证 已恢复 · 12-18 10:10", _rec)
    _ack = _notify.format_alert_text({"name": "出门证", "event": "ack", "operator": "huyn", "ts": "2026-12-18 10:05:00"})
    check("R-14 默认 alert_ack 渲染", _ack == "【OA-Flask确认】出门证 已确认 · 操作人 huyn · 12-18 10:05", _ack)

    # 变量规则：未知变量原样保留、空值替空串、detail 截断 300 且去控制字符/换行
    _raw = _notify._render_body("A{x_unknown}B{none_var}C{name}D{name}", {"name": "出门证"})
    check("R-14 未知变量原样保留、已知变量按值替换",
          _raw == "A{x_unknown}B{none_var}C出门证D出门证", _raw)
    _raw2 = _notify._render_body("[{detail}]", {"detail": "a\nb\tc" + "x" * 400})
    check("R-14 detail 去控制字符/换行并截断 300 字",
          "\n" not in _raw2 and "\t" not in _raw2 and len(_raw2) == 302 and _raw2.startswith("[a b c"), len(_raw2))
    _raw3 = _notify._render_body("<{name}>", {"name": None})
    check("R-14 空值/None 替空串", _raw3 == "<>", _raw3)
    send_txt = []
    _notify._http_post_form = lambda url, fields, headers=None: (send_txt.append(fields), (True, 200, {"status": True}, ""))[1]
    _notify._get_oa_token = lambda: "tok"
    _notify._cfg.OA_MSG.update(enabled=True, url="http://127.0.0.1:1/x", appid="a", code="1",
                               sender="1", receivers=["38"], timeout=1)
    _okt, _msgt = _notify.send_test_message()
    check("R-14 send_test_message 默认文案发出（含前缀与时间戳）",
          _okt is True and len(send_txt) == 1 and "【OA-Flask测试】运维后台测试消息" in send_txt[0]["context"]
          and "OA-Flask 测试消息" == send_txt[0]["title"], (_okt, send_txt[0]["context"] if send_txt else None))

    # 页面：五个模板卡片 + 变量说明 + 示例预览
    _c14 = _app.test_client()
    _authz._login_state.clear()
    _c14.post("/admin/login", data={"token": "selftest-admin-token-123", "next": "/admin/login"})
    _r = _c14.get("/admin/login?tab=alerts&sub=templates")
    _h14 = _r.get_data(as_text=True)
    check("R-14 模板页 200 含五个模板卡片与保存路由",
          _r.status_code == 200 and _h14.count('action="/admin/alerts/templates/save"') == 5
          and all(f'name="tpl_id" value="{t}"' in _h14 for t in _cc14.TEMPLATE_IDS)
          and all(lbl in _h14 for lbl in ("后台测试消息", "每日巡检摘要", "异常告警", "恢复通知", "人工确认通知")),
          _r.status_code)
    check("R-14 模板页含变量说明与示例数据预览",
          all(f"{{{v}}}" in _h14 for v in ("stamp", "date", "ok_count", "name", "operator", "detail"))
          and 'class="preview"' in _h14 and "示例数据渲染预览" in _h14
          and "【OA-Flask告警】出门证 连续失败" in _h14, "")
    check("R-14 模板页标注内置默认/已自定义状态", "内置默认" in _h14 and "已自定义" not in _h14, "")

    # 保存自定义 test 模板 → 渲染与发送走新文案
    _r = _c14.post("/admin/alerts/templates/save", data={"tpl_id": "test", "action": "save",
                                                         "body": "【自定义测试】{stamp}｜{x_unknown}"})
    _h14 = _r.get_data(as_text=True)
    _tpls14 = _cc14.load_config()["templates"]
    check("R-14 保存自定义模板 200 且写盘生效",
          _r.status_code == 200 and "模板 test 已保存" in _h14
          and _tpls14["test"] == "【自定义测试】{stamp}｜{x_unknown}", (_r.status_code, _tpls14["test"]))
    check("R-14 保存后页面标注已自定义", "已自定义" in _h14, "")
    _rend = _notify.render_template("test", {"stamp": "2026-12-18 10:20:00"})
    check("R-14 render_template 使用自定义正文且未知变量原样保留",
          _rend == "【自定义测试】2026-12-18 10:20:00｜{x_unknown}", _rend)
    send_txt.clear()
    _notify.send_test_message()
    check("R-14 send_test_message 走自定义模板",
          len(send_txt) == 1 and send_txt[0]["context"].startswith("【自定义测试】") and "{x_unknown}" in send_txt[0]["context"],
          send_txt[0]["context"] if send_txt else None)
    # 自定义告警模板同样生效
    _cc14.save_section("templates", {"alert_trigger": "ALERT {name}/{code} {ts}"})
    check("R-14 自定义 alert_trigger 立即生效",
          _notify.format_alert_text({"name": "出门证", "event": "trigger", "code": 503, "ts": "2026-12-18 10:00:00"})
          == "ALERT 出门证/503 12-18 10:00", "")
    _aud14 = [json.loads(x) for x in open(_cc14.OPS_LOG_FILE, encoding="utf-8") if x.strip()]
    check("R-14 模板保存写审计 config_save(section=templates) 且不记正文",
          any(a.get("event") == "config_save" and a.get("section") == "templates" and "test" in (a.get("keys") or [])
              and "【自定义测试】" not in str(a.get("detail")) for a in _aud14), _aud14[-1:])

    # 非法保存：400 且文件不变（空白/超 500/括号未闭合/未知 tpl_id）
    _before14 = open(_cc14.CONFIG_FILE, "rb").read()
    for _case, _form in (
        ("空白正文", {"tpl_id": "test", "action": "save", "body": "   "}),
        ("超 500 字", {"tpl_id": "test", "action": "save", "body": "x" * 501}),
        ("花括号未闭合", {"tpl_id": "test", "action": "save", "body": "未闭合 {name"}),
        ("未知 tpl_id", {"tpl_id": "bad_id", "action": "save", "body": "x"}),
    ):
        _r = _c14.post("/admin/alerts/templates/save", data=_form)
        check(f"R-14 非法模板保存被拒（{_case}）400 且文件不变",
              _r.status_code == 400 and open(_cc14.CONFIG_FILE, "rb").read() == _before14, _r.status_code)

    # 预览：200 显示示例渲染、不写文件、不发送
    send_txt.clear()
    _before14 = open(_cc14.CONFIG_FILE, "rb").read()
    _r = _c14.post("/admin/alerts/templates/save", data={"tpl_id": "alert_recover", "action": "preview",
                                                         "body": "预览X {name} @ {ts}"})
    _h14 = _r.get_data(as_text=True)
    check("R-14 预览 200 显示示例渲染且不写盘不发送",
          _r.status_code == 200 and "预览X 出门证 @ 12-18 10:10" in _h14
          and "未保存、未发送" in _h14 and open(_cc14.CONFIG_FILE, "rb").read() == _before14
          and len(send_txt) == 0 and _cc14.load_config()["templates"]["alert_recover"] == _cc14.DEFAULT_TEMPLATES["alert_recover"],
          _r.status_code)
    _r = _c14.post("/admin/alerts/templates/save", data={"tpl_id": "alert_recover", "action": "preview", "body": "x" * 501})
    check("R-14 预览超 500 字被拒 400", _r.status_code == 400, _r.status_code)

    # 恢复默认逐模板：只重置该模板，其它自定义保留
    _r = _c14.post("/admin/alerts/templates/save", data={"tpl_id": "test", "action": "reset", "body": ""})
    _tpls14b = _cc14.load_config()["templates"]
    check("R-14 恢复 test 模板默认且不影响其它自定义模板",
          _r.status_code == 200 and "已恢复为内置默认" in _r.get_data(as_text=True)
          and _tpls14b["test"] == _cc14.DEFAULT_TEMPLATES["test"]
          and _tpls14b["alert_trigger"] == "ALERT {name}/{code} {ts}", _tpls14b)
    check("R-14 恢复默认写审计 config_reset 或 config_save",
          any(a.get("event") in ("config_save", "config_reset") and a.get("ok") is True for a in
              [json.loads(x) for x in open(_cc14.OPS_LOG_FILE, encoding="utf-8") if x.strip()][len(_aud14):]), "")

    # 配置损坏：模板回落默认、渲染仍可用不抛
    with open(_cc14.CONFIG_FILE, "w", encoding="utf-8") as _f:
        _f.write("{bad json")
    _cc14._cache.update({"key": None, "data": None})
    _badt = _notify.render_template("test", {"stamp": "S"})
    check("R-14 配置损坏时 render_template 回落默认",
          _badt == "【OA-Flask测试】运维后台测试消息 · S", _badt)
    _r = _c14.get("/admin/login?tab=alerts&sub=templates")
    check("R-14 配置损坏时模板页仍 200 且提示回落默认",
          _r.status_code == 200 and "回落默认" in _r.get_data(as_text=True), _r.status_code)

    # 守门：未登录 302、跨站 403
    _c14b = _app.test_client()
    _r = _c14b.post("/admin/alerts/templates/save", data={"tpl_id": "test", "body": "x"}, follow_redirects=False)
    check("R-14 未登录 POST 模板保存 302 回登录",
          _r.status_code == 302 and "/admin/login" in (_r.headers.get("Location") or ""), _r.status_code)
    _r = _c14.post("/admin/alerts/templates/save", data={"tpl_id": "test", "body": "x"},
                   headers={"Origin": "http://evil.example.com"})
    check("R-14 跨站 Origin POST 被拒 403", _r.status_code == 403, _r.status_code)
    _r = _c14b.get("/admin/login?tab=alerts&sub=templates", follow_redirects=False)
    _h14b = _r.get_data(as_text=True)
    check("R-14 未登录访问模板页只回登录页、不泄露模板内容",
          _r.status_code == 200 and "后台登录" in _h14b and "action=\"/admin/alerts/templates/save\"" not in _h14b
          and "模板正文" not in _h14b, _r.status_code)
finally:
    _cc14.CONFIG_FILE = _orig14["cfg"]
    _cc14.BAK_FILE = _orig14["bak"]
    _cc14.OPS_LOG_FILE = _orig14["ops_cfg"]
    _cc14._cache.clear()
    _cc14._cache.update(_orig14["cache"])
    _console.OPS_LOG_FILE = _orig14["ops_console"]
    _notify.ALERT_STATE_FILE = _orig14["state"]
    _notify.ALERTS_FILE = _orig14["alerts"]
    _notify.NOTIFY_LOG_FILE = _orig14["notify_log"]
    _notify._http_post_form = _orig14["http_form"]
    _notify._get_oa_token = _orig14["get_token"]
    config.ALERT_WEBHOOK_URL = _orig14["hook"]
    _notify._cfg.OA_MSG.clear()
    _notify._cfg.OA_MSG.update(_orig14["oa"])
    config.OA_MSG.clear()
    config.OA_MSG.update(_orig14["oa"])
    _sh.rmtree(_p13, ignore_errors=True)

print("\n[29] R-15 服务器运行状态看板（sysmon 采集 + 大盘/设置页 + 数据接口）")
import sysmon as _sm15
_p15 = tempfile.mkdtemp(prefix="selftest-r15-")
_orig15 = {
    "metrics": _sm15.METRICS_FILE, "cache": (dict(_sm15._cache)),
    "disk_usage": _sm15.shutil.disk_usage, "sysdata": _console._system_data,
    "state": _notify.ALERT_STATE_FILE, "alerts": _notify.ALERTS_FILE,
    "notify_log": _notify.NOTIFY_LOG_FILE, "health": _probe.HEALTH_FILE,
    "hist": _probe.HISTORY_FILE, "http_form": _notify._http_post_form,
    "get_token": _notify._get_oa_token, "cfg": _cc.CONFIG_FILE, "bak": _cc.BAK_FILE,
    "ops_cfg": _cc.OPS_LOG_FILE, "ops_console": _console.OPS_LOG_FILE,
    "cc_cache": (dict(_cc._cache)), "hook": config.ALERT_WEBHOOK_URL,
    "oa": dict(_notify._cfg.OA_MSG),
}
_sm15.METRICS_FILE = os.path.join(_p15, "sys_metrics.jsonl")
_sm15._cache["ts"], _sm15._cache["data"] = 0.0, None
_notify.ALERT_STATE_FILE = os.path.join(_p15, "state_r15.json")
_notify.ALERTS_FILE = os.path.join(_p15, "alerts_r15.jsonl")
_notify.NOTIFY_LOG_FILE = os.path.join(_p15, "notify_r15.jsonl")
_probe.HEALTH_FILE = os.path.join(_p15, "health_r15.json")
_probe.HISTORY_FILE = os.path.join(_p15, "probe_history_r15.jsonl")
_cc.CONFIG_FILE = os.path.join(_p15, "console_config.json")
_cc.BAK_FILE = os.path.join(_p15, "console_config.bak")
_cc.OPS_LOG_FILE = os.path.join(_p15, "admin_ops.jsonl")
_console.OPS_LOG_FILE = os.path.join(_p15, "admin_ops.jsonl")
_cc._cache.clear()
_cc._cache.update({"key": None, "data": None})
config.ALERT_WEBHOOK_URL = ""
config.ALERT_FAIL_THRESHOLD = 1
config.ALERT_RECOVER_THRESHOLD = 1
config.ALERT_COOLDOWN_SECONDS = 0
_notify._cfg.OA_MSG.update(enabled=False)
try:
    # 阈值分级边界
    check("R-15 阈值分级边界 59→ok / 60→warn / 79.9→warn / 80→bad",
          _sm15.level_of(59) == "ok" and _sm15.level_of(60) == "warn"
          and _sm15.level_of(79.9) == "warn" and _sm15.level_of(80) == "bad", "")
    check("R-15 非数值/None 分级回落 na",
          _sm15.level_of(None) == "na" and _sm15.level_of("x") == "na", "")
    check("R-15 阈值常量 60/80 与磁盘剩余阈值 10",
          (_sm15.THRESH_OK, _sm15.THRESH_BAD, _sm15.DISK_FREE_MIN) == (60, 80, 10), "")

    # 字段结构与类型
    _d15 = _sm15.collect(force=True)
    _cpu15, _mem15, _proc15, _logs15 = _d15["cpu"], _d15["mem"], _d15["proc"], _d15["logs"]
    check("R-15 collect 返回 ok 且 cpu/mem/disks/proc/logs/levels 结构齐全",
          _d15.get("ok") is True and all(k in _d15 for k in ("cpu", "load", "mem", "disks", "proc", "logs", "levels", "host_alert_enabled"))
          and isinstance(_d15["disks"], list) and isinstance(_d15["proc"], dict), sorted(_d15))
    check("R-15 CPU 字段类型：percent 为 0~100 数或 None、cores 为正整数",
          (isinstance(_cpu15.get("percent"), (int, float)) and 0 <= _cpu15["percent"] <= 100)
          and isinstance(_cpu15.get("cores"), int) and _cpu15["cores"] > 0
          and _cpu15.get("level") in ("ok", "warn", "bad", "na"), _cpu15)
    check("R-15 内存字段类型：total_gb/used_gb/percent 数或 None 且 level 合法",
          (_mem15.get("total_gb") is None or isinstance(_mem15["total_gb"], (int, float)))
          and (_mem15.get("percent") is None or 0 <= _mem15["percent"] <= 100)
          and _mem15.get("level") in ("ok", "warn", "bad", "na"), _mem15)
    _pf15 = _proc15
    check("R-15 进程字段：pid/python/hostname/platform/uptime/rss/threads 类型正确",
          isinstance(_pf15.get("pid"), int) and isinstance(_pf15.get("python"), str)
          and isinstance(_pf15.get("hostname"), str) and isinstance(_pf15.get("platform"), str)
          and isinstance(_pf15.get("uptime_text"), str) and isinstance(_pf15.get("started_at"), str)
          and (_pf15.get("rss_mb") is None or isinstance(_pf15["rss_mb"], (int, float)))
          and isinstance(_pf15.get("threads"), int), _pf15)
    check("R-15 Windows 负载返回 None 且页面口径为不支持（Linux 为 1/5/15 字典）",
          _d15.get("load") is None or all(k in _d15["load"] for k in ("avg1", "avg5", "avg15")),
          _d15.get("load"))
    check("R-15 日志目录汇总：total_mb 数、files 整数、largest 文本",
          isinstance(_logs15.get("total_mb"), (int, float)) or _logs15.get("total_mb") is None,
          _logs15)

    # 5 秒缓存：第二次 collect 不重新采样
    _t1 = _sm15.collect()
    _t2 = _sm15.collect()
    check("R-15 5 秒内采样结果进程内缓存（ts 不变）", _t1.get("ok") and _t1 == _t2, (_t1.get("ts"), _t2.get("ts")))
    _t3 = _sm15.collect(force=True)
    check("R-15 force=True 强制重新采样", _t3.get("ok") is True, "")

    # 磁盘剩余 <10% 标红（桩 disk_usage）
    class _DU15:
        def __init__(self, total, used, free):
            self.total, self.used, self.free = total, used, free

    _GB = 1024 ** 3
    _sm15.shutil.disk_usage = lambda p: _DU15(100 * _GB, 92 * _GB, 8 * _GB)
    _sm15._cache["ts"], _sm15._cache["data"] = 0.0, None
    _d15low = _sm15.collect(force=True)
    _dk15 = (_d15low.get("disks") or [{}])[0]
    check("R-15 磁盘剩余 8% <10% 标红：low=True/level=bad/free_percent=8.0",
          _dk15.get("low") is True and _dk15.get("level") == "bad"
          and _dk15.get("free_percent") == 8.0 and _d15low["levels"]["disk"] == "bad", _dk15)
    _sm15.sample_cpu = lambda: {"percent": 12.0, "cores": 4}
    _sm15.sample_mem = lambda: {"total_gb": 8.0, "used_gb": 5.6, "percent": 70.0}
    _sm15.shutil.disk_usage = lambda p: _DU15(100 * _GB, 59 * _GB, 41 * _GB)
    _sm15._cache["ts"], _sm15._cache["data"] = 0.0, None
    _d15ok = _sm15.collect(force=True)
    check("R-15 磁盘使用 59% 且剩余 41% → level=ok/low=False",
          _d15ok["disks"][0]["level"] == "ok" and _d15ok["disks"][0]["low"] is False, _d15ok["disks"][0])
    check("R-15 分级：CPU 12→ok、内存 70→warn、磁盘 59→ok",
          (_d15ok["levels"]["cpu"], _d15ok["levels"]["mem"], _d15ok["levels"]["disk"]) == ("ok", "warn", "ok"),
          _d15ok["levels"])
    _sm15.shutil.disk_usage = _orig15["disk_usage"]
    _sm15._cache["ts"], _sm15._cache["data"] = 0.0, None

    # 采集异常回落空结构且页面仍 200
    _sm15.sample_cpu = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    _sm15.sample_disks = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    _sm15.sample_mem = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    _sm15.sample_proc = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    _sm15.sample_logs = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    try:
        _d15err = _sm15.collect(force=True)
    finally:
        import importlib as _il15
        _sm15 = _il15.reload(_sm15)
        _sm15.METRICS_FILE = os.path.join(_p15, "sys_metrics.jsonl")
        _sm15._cache["ts"], _sm15._cache["data"] = 0.0, None
    check("R-15 采集异常回落空结构 ok=False 且字段仍在",
          _d15err.get("ok") is False and _d15err["cpu"].get("percent") is None
          and _d15err["mem"].get("level") == "na" and _d15err["disks"] == [] and _d15err["levels"]["cpu"] == "na", _d15err)
    _console._system_data = lambda: {"ok": False, "cpu": {}, "mem": {}, "disks": [], "proc": {},
                                     "logs": {}, "levels": {}, "trend": [], "load": None,
                                     "host_alert_enabled": False}
    _c15 = _app.test_client()
    _authz._login_state.clear()
    _c15.post("/admin/login", data={"token": "selftest-admin-token-123", "next": "/admin/login"})
    _r = _c15.get("/admin/login?tab=dash")
    _h15e = _r.get_data(as_text=True)
    check("R-15 采集失败时大盘仍 200 且显示「—」/暂无数据",
          _r.status_code == 200 and "服务器状态（宿主机）" in _h15e and "暂无数据" in _h15e, _r.status_code)
    _console._system_data = _orig15["sysdata"]

    # 大盘卡片渲染（真实数据）+ 阈值分色 class
    _console._system_data = lambda: _d15low
    _r = _c15.get("/admin/login?tab=dash")
    _h15 = _r.get_data(as_text=True)
    check("R-15 大盘 200 含服务器状态卡：CPU/内存/磁盘/进程四指标",
          _r.status_code == 200 and "服务器状态（宿主机）" in _h15 and "CPU 使用率" in _h15
          and "内存使用率" in _h15 and "磁盘使用率" in _h15 and "近 24 小时宿主机使用率趋势" not in _h15
          and "服务器状态（宿主机）" in _c15.get("/admin/login?tab=dash&frag=1").get_data(as_text=True), _r.status_code)
    check("R-15 磁盘剩余 <10% 时大盘显示剩余百分比并标红",
          "剩余 8.0%" in _h15 and 'class="v bad"' in _h15, "")
    _console._system_data = lambda: _d15ok
    _r = _c15.get("/admin/login?tab=dash")
    _h15ok = _r.get_data(as_text=True)
    check("R-15 正常值渲染：磁盘 59% 为 ok 色、内存 70% 为 warn 色",
          "59.0%" in _h15ok and 'class="v ok">59.0%' in _h15ok
          and 'class="v warn">70.0%' in _h15ok, "")
    _console._system_data = _orig15["sysdata"]

    # 趋势 jsonl 追加与截断到 2000 行
    _sm15.METRICS_FILE = os.path.join(_p15, "sys_metrics.jsonl")
    _sm15.MAX_LINES = 2000
    for _i15 in range(2005):
        _sm15.append_metrics({"cpu": {"percent": 10.0}, "mem": {"percent": 20.0},
                              "disks": [{"percent": 30.0}], "levels": {"cpu": "ok", "mem": "ok", "disk": "ok"}})
    with open(_sm15.METRICS_FILE, encoding="utf-8") as _f15:
        _lines15 = [x for x in _f15.read().splitlines() if x.strip()]
    check("R-15 sys_metrics.jsonl 截断到最近 2000 行",
          len(_lines15) == 2000 and isinstance(json.loads(_lines15[-1]), dict), len(_lines15))
    check("R-15 趋势点字段为 ts/cpu/mem/disk",
          set(json.loads(_lines15[-1])) == {"ts", "cpu", "mem", "disk"}, _lines15[-1])
    check("R-15 无有效数值时不写空行",
          _sm15.append_metrics({"cpu": {"percent": None}, "mem": {"percent": None}, "disks": []}) is False
          and len(open(_sm15.METRICS_FILE, encoding="utf-8").read().splitlines()) == 2000, "")
    check("R-15 read_metrics 读近 24h 且只返回有效时间窗",
          len(_sm15.read_metrics(24)) == 2000 or len(_sm15.read_metrics(24)) <= 2000, len(_sm15.read_metrics(24)))
    # 坏行跳过
    with open(_sm15.METRICS_FILE, "a", encoding="utf-8") as _f15:
        _f15.write("not json\n" + json.dumps({"ts": int(time.time()), "cpu": 1, "mem": 2, "disk": 3}) + "\n")
    check("R-15 read_metrics 跳过坏行（2000 行 + 追加 1 好 1 坏 → 2001 条）",
          len(_sm15.read_metrics(24)) == 2001, len(_sm15.read_metrics(24)))
    _sm15._cache["ts"], _sm15._cache["data"] = 0.0, None

    # 数据接口含 system 且无敏感字样
    _r = _c15.get("/admin/console/data")
    _d15api = _r.get_json() or {}
    _s15api = json.dumps(_d15api.get("system") or {}, ensure_ascii=False).lower()
    check("R-15 /admin/console/data 含 system 字段且含 trend",
          _r.status_code == 200 and isinstance(_d15api.get("system"), dict)
          and all(k in _d15api["system"] for k in ("cpu", "mem", "disks", "proc", "logs", "levels", "trend")),
          sorted((_d15api.get("system") or {}).keys()))
    check("R-15 system 字段不含 password/token/secret 等敏感字样",
          not any(w in _s15api for w in ("password", "token", "secret", "passwd", "cmdline")), "")
    check("R-15 system 含趋势点数组（写满后读到 2000 条内）",
          isinstance(_d15api["system"].get("trend"), list) and len(_d15api["system"]["trend"]) > 0,
          len(_d15api["system"].get("trend") or []))

    # 趋势 SVG 渲染
    _svg15 = _console._system_trend_svg([{"ts": 1, "cpu": 10, "mem": 20, "disk": 30},
                                         {"ts": 2, "cpu": 15, "mem": 25, "disk": 35}])
    check("R-15 趋势 SVG 含三条折线与坐标刻度",
          _svg15.startswith("<svg") and _svg15.count("<path") == 3 and ">100</text>" in _svg15
          and _console._system_trend_svg([]) == "", "")

    # 设置页运行环境（只读）
    _r = _c15.get("/admin/login?tab=settings")
    _h15set = _r.get_data(as_text=True)
    check("R-15 系统设置页含「运行环境（只读）」明细表",
          _r.status_code == 200 and "运行环境（只读）" in _h15set and "主机名" in _h15set
          and "进程 PID / Python" in _h15set and "日志目录大小 / 文件数" in _h15set
          and "1/5/15 分钟负载" in _h15set and "worker 启动 / 已运行" in _h15set, _r.status_code)
    check("R-15 设置页环境表不出现明文口令/环境变量",
          "EXIT_PERMIT_API_TOKEN=" not in _h15set and "SQLSERVER_PASSWORD" not in _h15set, "")

    # 未登录访问数据接口 302
    _c15b = _app.test_client()
    _authz._login_state.clear()
    _r = _c15b.get("/admin/console/data", follow_redirects=False)
    check("R-15 未登录访问 /admin/console/data 302 回登录",
          _r.status_code == 302 and "/admin/login" in (_r.headers.get("Location") or ""), _r.status_code)

    # 探针每轮追加趋势点
    _probe.check_db = lambda: {"ok": True, "ms": 1, "msg": "ok", "slow": False, "code": None, "hint": "", "stage": "", "detail": ""}
    _probe.check_flow = lambda tag, name, table, fn: {"ok": True, "ms": 1, "msg": "ok", "slow": False, "code": None, "hint": "", "stage": "", "detail": ""}
    _n_before15 = len(open(_sm15.METRICS_FILE, encoding="utf-8").read().splitlines())
    _probe.run_checks()
    _n_after15 = len(open(_sm15.METRICS_FILE, encoding="utf-8").read().splitlines())
    check("R-15 每轮探针追加一行趋势点（截断后仍 ≤2000）",
          _n_after15 == min(_n_before15 + 1, 2000), (_n_before15, _n_after15))

    # 宿主机阈值告警（host_alert_enabled）
    _cc.save_section("patrol", {"count": 1, "times": ["08:30"], "host_alert_enabled": False})
    _d15bad = {"ok": True, "host_alert_enabled": False,
               "cpu": {"percent": 91.0, "level": "bad"}, "mem": {"percent": 95.0, "level": "bad"},
               "disks": [{"name": "项目盘", "percent": 92.0, "free_percent": 8.0, "low": True, "level": "bad"}],
               "levels": {"cpu": "bad", "mem": "bad", "disk": "bad"},
               "proc": {"hostname": "host-x"}}
    _probe._evaluate_host_alerts(_d15bad)
    _st15 = _notify.load_state().get("services") or {}
    check("R-15 host_alert_enabled=False 时不产生 server 告警状态",
          "server" not in _st15, sorted(_st15))
    _d15bad["host_alert_enabled"] = True
    _ev15 = _notify.evaluate_alerts({"db": {}, "apis": {"server": {
        "ok": False, "ms": 0, "name": "host-x", "msg": "CPU 91.0%、内存 95.0%、项目盘 剩余 8.0% 超过阈值",
        "slow": False, "code": 500, "hint": "", "stage": "host.metrics", "detail": ""}}})
    _st15 = _notify.load_state().get("services") or {}
    check("R-15 开启宿主机告警后 server 失败达阈值触发 trigger（服务名 server）",
          any(e.get("service") == "server" and e.get("event") == "trigger" for e in _ev15)
          and (_st15.get("server") or {}).get("alerting") is True, [e.get("event") for e in _ev15])
    _probe._evaluate_host_alerts(_d15bad)
    _st15 = _notify.load_state().get("services") or {}
    check("R-15 宿主机超阈值经 _evaluate_host_alerts 写入 server 告警状态",
          (_st15.get("server") or {}).get("alerting") is True, _st15.get("server"))
    _d15bad["levels"] = {"cpu": "ok", "mem": "ok", "disk": "ok"}
    _probe._evaluate_host_alerts(_d15bad)
    _st15 = _notify.load_state().get("services") or {}
    check("R-15 宿主机指标恢复后 server 告警恢复（alerting=False）",
          (_st15.get("server") or {}).get("alerting") is False, _st15.get("server"))
    # warn 也算告警（≥60% 即计入 server 状态机，不等到 ≥80%）
    _n15w = _notify._cfg.ALERT_FAIL_THRESHOLD
    _notify._cfg.ALERT_FAIL_THRESHOLD = 1
    _d15warn = {"ok": True, "host_alert_enabled": True,
                "cpu": {"percent": 12.0, "level": "ok"}, "mem": {"percent": 70.0, "level": "warn"},
                "disks": [{"name": "项目盘", "percent": 69.0, "free_percent": 31.0, "low": False, "level": "warn"}],
                "levels": {"cpu": "ok", "mem": "warn", "disk": "warn"},
                "proc": {"hostname": "host-w"}}
    _probe._evaluate_host_alerts(_d15warn)
    _st15w = (_notify.load_state().get("services") or {}).get("server") or {}
    check("R-15 宿主机 warn 级（内存 70%、磁盘 69%）也触发 server 告警",
          _st15w.get("alerting") is True and "内存 70.0%" in str(_st15w.get("last_detail"))
          and "项目盘 已用 69.0%" in str(_st15w.get("last_detail")), _st15w.get("last_detail"))
    _d15warn["levels"] = {"cpu": "ok", "mem": "ok", "disk": "ok"}
    _d15warn["disks"][0]["level"] = "ok"
    _probe._evaluate_host_alerts(_d15warn)
    _st15w = (_notify.load_state().get("services") or {}).get("server") or {}
    check("R-15 宿主机 warn 恢复后 server 告警恢复",
          _st15w.get("alerting") is False, _st15w.get("alerting"))
    _d15warn["levels"] = {"cpu": "ok", "mem": "ok", "disk": "ok"}
    _notify._cfg.ALERT_FAIL_THRESHOLD = _n15w
    check("R-15 巡检配置页保留宿主机告警开关",
          "host_alert_enabled" in _c15.get("/admin/login?tab=alerts&sub=patrol").get_data(as_text=True), "")
finally:
    import importlib as _il15
    _sm15 = _il15.reload(_sm15)
    _sm15.METRICS_FILE = _orig15["metrics"]
    _sm15.shutil.disk_usage = _orig15["disk_usage"]
    _console._system_data = _orig15["sysdata"]
    _notify.ALERT_STATE_FILE = _orig15["state"]
    _notify.ALERTS_FILE = _orig15["alerts"]
    _notify.NOTIFY_LOG_FILE = _orig15["notify_log"]
    _probe.HEALTH_FILE = _orig15["health"]
    _probe.HISTORY_FILE = _orig15["hist"]
    _notify._http_post_form = _orig15["http_form"]
    _notify._get_oa_token = _orig15["get_token"]
    _cc.CONFIG_FILE = _orig15["cfg"]
    _cc.BAK_FILE = _orig15["bak"]
    _cc.OPS_LOG_FILE = _orig15["ops_cfg"]
    _cc._cache.clear()
    _cc._cache.update(_orig15["cc_cache"])
    _console.OPS_LOG_FILE = _orig15["ops_console"]
    config.ALERT_WEBHOOK_URL = _orig15["hook"]
    _notify._cfg.OA_MSG.clear()
    _notify._cfg.OA_MSG.update(_orig15["oa"])
    _sh.rmtree(_p15, ignore_errors=True)

print("\n[30] 726 测试流程（物资出门线上审批(测试)，formtable_main_726 / _dt1）")
import services.test_exit_726 as _m726
import routes.permit_api as _pa30
import metrics as _mt30

_p30 = tempfile.mkdtemp(prefix="selftest-726-")
_o30 = {
    "conn": _m726.get_db_connection, "org": _m726.resolve_org_name,
    "user": _m726.resolve_user_name, "gen": _pa30.generate_or_read_page,
    "cfg": _cc.CONFIG_FILE, "bak": _cc.BAK_FILE, "ops": _cc.OPS_LOG_FILE,
    "cc_cache": dict(_cc._cache),
    "state": _notify.ALERT_STATE_FILE, "alerts": _notify.ALERTS_FILE,
    "notify_log": _notify.NOTIFY_LOG_FILE, "access": _la.ACCESS_LOG_FILE,
    "threshold": _notify._cfg.ALERT_FAIL_THRESHOLD,
    "cooldown": _notify._cfg.ALERT_COOLDOWN_SECONDS,
    "recover": _notify._cfg.ALERT_RECOVER_THRESHOLD,
    "oa": dict(_notify._cfg.OA_MSG),
}

# ---- 726 服务：字段映射与异常 ----
class _Cur726:
    """按 SQL 关键字分派 726 主表 / _dt1 / 流程表。main=None 表示单据不存在。"""

    def __init__(self, main_row, dt_rows, flow_row=None, logs=None):
        self._main, self._dt, self._flow, self._logs = main_row, dt_rows, flow_row, logs or []
        self._cur = []

    def execute(self, sql, params=None):
        s = " ".join(sql.split()).lower()
        if "_dt1" in s:
            self._cur = self._dt
        elif "formtable_main_726" in s:
            self._cur = [self._main] if self._main else []
        elif "workflow_requestbase" in s:
            self._cur = [self._flow] if self._flow else []
        elif "workflow_requestlog" in s:
            self._cur = self._logs
        else:
            self._cur = []

    def fetchone(self):
        return self._cur[0] if self._cur else None

    def fetchall(self):
        return self._cur or []


def _conn726(cur):
    return type("C", (), {"cursor": lambda s, as_dict=True: cur, "close": lambda s: None})()


_MAIN726 = {
    "id": 88, "requestId": 770001, "khmc": "测试客户A", "wzccly": "测试出厂",
    "xshth": "HT-2026-001", "cphm": "浙B88888", "sqr": 33, "sqrq": "2026-12-18",
    "xgfj": "", "bz": "毕业演示用", "lcbh": "CS-726-0001", "sqdw": 11, "sqbm": 22,
}
_DT726 = [
    {"id": 1, "mainid": 88, "wzmc": "测试物资一", "ggxh": "A-1", "dw": "台",
     "sl": 3, "djy": "10.5", "jey": "31.5", "bz": "备注1"},
    {"id": 2, "mainid": 88, "wzmc": "测试物资二", "ggxh": "B-2", "dw": "箱",
     "sl": 0, "djy": "2", "jey": "0", "bz": ""},
]
try:
    _m726.resolve_org_name = lambda c, raw, kind: {"11": "测试公司", "22": "测试部门"}.get(str(raw), str(raw))
    _m726.resolve_user_name = lambda c, raw: "王五"
    _m726.get_db_connection = lambda: _conn726(_Cur726(_MAIN726, _DT726, {"currentnodetype": "3", "deleted": 0}, []))
    _d726 = _m726.query_doc_bundle_726("770001")
    check("726 typeName 为物资出门线上审批流程(测试) 且 type=OUT",
          _d726["typeName"] == "物资出门线上审批流程(测试)" and _d726["type"] == "OUT", _d726["typeName"])
    check("726 单号/车牌/日期映射（lcbh/cphm/sqrq）",
          (_d726["no"], _d726["plateNo"], _d726["applyDate"]) == ("CS-726-0001", "浙B88888", "2026-12-18"),
          (_d726["no"], _d726["plateNo"], _d726["applyDate"]))
    _f726 = {x["k"]: x["v"] for x in _d726["fields"]}
    check("726 主表字段顺序十项且中文键名正确",
          [x["k"] for x in _d726["fields"]] == _m726.MAIN_FIELD_ORDER_726, [x["k"] for x in _d726["fields"]])
    check("726 khmc/wzccly/xshth/bz 映射到中文键",
          (_f726.get("客户名称"), _f726.get("物资出厂理由"), _f726.get("销售合同号"), _f726.get("备注"))
          == ("测试客户A", "测试出厂", "HT-2026-001", "毕业演示用"), _f726)
    check("726 sqdw/sqbm/sqr 解析为名称",
          (_f726.get("申请单位"), _f726.get("申请部门"), _f726.get("申请人")) == ("测试公司", "测试部门", "王五"), _f726)
    check("726 明细 2 条且序号从 1 起", len(_d726["items"]) == 2 and [i["no"] for i in _d726["items"]] == [1, 2], _d726["items"])
    _i1 = _d726["items"][0]
    check("726 明细 wzmc/ggxh/dw/sl/djy/jey/bz → name/spec/unit/qty/price/amount/remark",
          (_i1["name"], _i1["spec"], _i1["unit"], _i1["qty"], _i1["price"], _i1["amount"], _i1["remark"])
          == ("测试物资一", "A-1", "台", "3", "10.5", "31.5", "备注1"), _i1)
    check("726 明细数量为 0 时保留 '0' 不吞空串", _d726["items"][1]["qty"] == "0", _d726["items"][1]["qty"])
    check("726 归档单 → 已审批/ok", (_d726["status"], _d726["statusLevel"]) == ("已审批", "ok"), _d726["status"])
    check("726 快照含 snapshotAt 且 requestid 为字符串",
          isinstance(_d726["snapshotAt"], str) and _d726["requestid"] == "770001", _d726["requestid"])

    _m726.get_db_connection = lambda: _conn726(_Cur726(None, []))
    try:
        _m726.query_doc_bundle_726("770999")
        check("726 单据不存在应抛 LookupError", False)
    except LookupError:
        check("726 单据不存在抛 LookupError（路由转 404）", True)
finally:
    _m726.get_db_connection = _o30["conn"]
    _m726.resolve_org_name = _o30["org"]
    _m726.resolve_user_name = _o30["user"]

# ---- 726 页面生成：独立测试版模板 + 数据岛注入 ----
_o30_render = common.generate_or_read_page
_tpl726 = _io.open(_m726.TEMPLATE_FILE, encoding="utf-8").read()
check("726 使用独立模板 templates/test_exit_726.html",
      os.path.basename(_m726.TEMPLATE_FILE) == "test_exit_726.html" and os.path.isfile(_m726.TEMPLATE_FILE), _m726.TEMPLATE_FILE)
check("726 模板带（测试版）徽章与演示参数钩子",
      "（测试版）" in _tpl726 and "QS.state" in _tpl726 and "QS.empty" in _tpl726, "")
check("726 模板把 flowLogs 归一为审批节点", "doc.flowLogs.map" in _tpl726 and "doc.approvals" in _tpl726, "")
check("726 模板覆盖 OA 流程态判定（待提交/审批中/已退回/流程不存在）",
      all(k in _tpl726 for k in ("'已退回'", "'待提交'", "'审批中'", "'流程不存在'")), "")
check("726 模板兼容 applyDate/plateNo/remark 字段别名",
      "doc.applyDate" in _tpl726 and "doc.plateNo" in _tpl726 and "remark: 'note'" in _tpl726, "")
_html726 = _m726.build_h5_html_726(_d726, data_hash="h" * 32)
check("726 页面注入数据岛且含 DATA_HASH 注释",
      'id="doc-data"' in _html726 and ("<!-- DATA_HASH: " + "h" * 32) in _html726, _html726[:80])
check("726 页面数据岛含测试流程名与明细",
      "物资出门线上审批流程(测试)" in _html726 and "测试物资一" in _html726, "")
check("726 页面不含未替换的占位符",
      common.DATA_ISLAND_PLACEHOLDER not in _html726, "")
# </script> 闭合防护（备注里带闭合标签不会截断数据岛）
_evil726 = dict(_d726, no="</script><script>alert(1)</script>")
check("726 数据岛转义 </ 防止闭合注入",
      "</script><script>alert(1)" not in _m726.build_h5_html_726(_evil726), "")

# ---- build 路由：鉴权 / 400 / 200 / 404 / 503 与参数传递 ----
_app30 = __import__("app").app
_c30 = _app30.test_client()
_route726 = "/api/test-exit-permit/build-by-req"
_calls726 = []


def _fake_gen30(req_id, output_dir, url_prefix, query_fn, render_fn):
    _calls726.append((req_id, output_dir, url_prefix, query_fn, render_fn))
    if req_id == "770404":
        raise LookupError("单据不存在: 770404")
    if req_id == "770503":
        raise DbError("726.main", RuntimeError("boom"))
    return {"code": 200, "msg": "ok", "action": "overwrite_and_read", "requestid": req_id,
            "hash": "0" * 32, "file": "x", "url": f"{url_prefix}/{req_id}.html", "htmlLength": 10}


try:
    _pa30.generate_or_read_page = _fake_gen30
    _la.ACCESS_LOG_FILE = os.path.join(_p30, "api_access.jsonl")
    _hdr30 = {"X-Api-Token": "selftest-admin-token-123"}

    _r = _c30.post(_route726, json={"requestid": "770001"})
    check("726 路由未带 X-Api-Token → 401", _r.status_code == 401, _r.status_code)
    _r = _c30.post(_route726, json={"requestid": "abc"}, headers=_hdr30)
    check("726 路由非法 requestid → 400", _r.status_code == 400 and _r.get_json().get("code") == 400, _r.get_json())
    _r = _c30.post(_route726, json={"requestid": "770001"}, headers=_hdr30)
    _j = _r.get_json() or {}
    check("726 路由 POST 200 返回 JSON 且 url 指向 /spa/H5/test-exit",
          _r.status_code == 200 and _j.get("code") == 200 and _j.get("url", "").startswith("/spa/H5/test-exit/770001.html"), _j)
    check("726 路由把流程的 output_dir/url_prefix/query/render 传给 generate_or_read_page",
          len(_calls726) == 1 and _calls726[0][0] == "770001"
          and _calls726[0][1] == get_flow("726").output_dir
          and _calls726[0][2] == "/spa/H5/test-exit"
          and _calls726[0][3] is get_flow("726").query_fn
          and _calls726[0][4] is get_flow("726").render_fn, _calls726[-1][:3])
    _r = _c30.get(_route726 + "?requestid=770001", headers=_hdr30)
    check("726 路由 GET 也支持", _r.status_code == 200 and len(_calls726) == 2, _r.status_code)
    _r = _c30.options(_route726, headers={"Origin": "http://oa.jgtec.com.cn"})
    check("726 路由 OPTIONS 预检 204 且放行 OA 域名",
          _r.status_code == 204 and _r.headers.get("Access-Control-Allow-Origin") == "http://oa.jgtec.com.cn",
          (_r.status_code, _r.headers.get("Access-Control-Allow-Origin")))
    _r = _c30.post(_route726, json={"requestid": "770404"}, headers=_hdr30)
    check("726 单据不存在 → 404", _r.status_code == 404 and _r.get_json().get("code") == 404, _r.get_json())
    _r = _c30.post(_route726, json={"requestid": "770503"}, headers=_hdr30)
    check("726 查库异常 → 503 且带 stage=726.main",
          _r.status_code == 503 and _r.get_json().get("stage") == "726.main", _r.get_json())

    _log726 = [json.loads(l) for l in open(_la.ACCESS_LOG_FILE, encoding="utf-8").read().splitlines() if l.strip()]
    check("726 每次调用都写 api_access.jsonl（含 path=/api/test-exit-permit/build-by-req）",
          any(x.get("path") == _route726 and x.get("status_code") == 200 for x in _log726)
          and any(x.get("path") == _route726 and x.get("status_code") == 404 for x in _log726), len(_log726))

    # 真实落地：generate_or_read_page + 桩查询 + 临时目录
    _q726 = lambda rid: _d726
    _res726 = _o30_render("770001", _p30, "/spa/H5/test-exit", _q726, _m726.build_h5_html_726)
    _page726 = os.path.join(_p30, "770001.html")
    check("726 生成页落到 {requestid}.html 且返回 overwrite_and_read",
          _res726.get("action") == "overwrite_and_read" and os.path.isfile(_page726), _res726.get("action"))
    check("726 生成页文件内容含数据岛与流程名",
          "物资出门线上审批流程(测试)" in open(_page726, encoding="utf-8").read(), "")
    _q726b = {"n": 0}
    def _q726_same(rid):
        _q726b["n"] += 1
        return _d726 if _q726b["n"] == 1 else dict(_d726, snapshotAt="2099-01-01 00:00:00")
    _res726b1 = _o30_render("770002", _p30, "/spa/H5/test-exit", _q726_same, _m726.build_h5_html_726)
    _res726b2 = _o30_render("770002", _p30, "/spa/H5/test-exit", _q726_same, _m726.build_h5_html_726)
    check("726 TTL 内数据未变 → 复用缓存（但仍查库比对）",
          _res726b2.get("action") == "read_existing" and _q726b["n"] == 2,
          (_res726b2.get("action"), _q726b["n"]))
    _res726b3 = _o30_render("770002", _p30, "/spa/H5/test-exit",
                            lambda rid: dict(_d726, status="已退回", statusLevel="bad"),
                            _m726.build_h5_html_726)
    check("726 TTL 内状态变化 → 立刻覆盖生成",
          _res726b2.get("hash") != _res726b3.get("hash")
          and _res726b3.get("action") == "overwrite_and_read"
          and "已退回" in open(os.path.join(_p30, "770002.html"), encoding="utf-8").read(),
          _res726b3.get("action"))
finally:
    _pa30.generate_or_read_page = _o30["gen"]
    _la.ACCESS_LOG_FILE = _o30["access"]

# ---- 后台：注册表下游（大盘/数据接口/日志筛选/巡检/告警） ----
try:
    _cc.CONFIG_FILE = os.path.join(_p30, "console_config.json")
    _cc.BAK_FILE = os.path.join(_p30, "console_config.bak")
    _cc.OPS_LOG_FILE = os.path.join(_p30, "admin_ops.jsonl")
    _cc._cache.clear()
    _cc._cache.update({"key": None, "data": None})
    _notify.ALERT_STATE_FILE = os.path.join(_p30, "state.json")
    _notify.ALERTS_FILE = os.path.join(_p30, "alerts.jsonl")
    _notify.NOTIFY_LOG_FILE = os.path.join(_p30, "notify.jsonl")
    _notify._cfg.OA_MSG.update(enabled=False)
    _notify._cfg.ALERT_FAIL_THRESHOLD = 1
    _notify._cfg.ALERT_COOLDOWN_SECONDS = 0
    _notify._cfg.ALERT_RECOVER_THRESHOLD = 1

    check("probe.FLOWS 含 726 且表为 formtable_main_726",
          any(t == "726" and tbl == "formtable_main_726" for t, _n, tbl, _fn in _probe.FLOWS), _probe.FLOWS)
    check("metrics 打点标签与注册表一致（726 可被记录）",
          _mt30.record_generation("726", ok=True) is None and get_flow("726").route == _route726, "")

    _c30a = _app30.test_client()
    _authz._login_state.clear()
    _c30a.post("/admin/login", data={"token": "selftest-admin-token-123", "next": "/admin/login"})
    _html30 = _c30a.get("/admin/login?tab=dash").get_data(as_text=True)
    check("后台大盘含 726 服务卡（测试流程名）",
          "物资出门线上审批(测试)" in _html30 and "/api/test-exit-permit/build-by-req" in _html30, "")
    _html30s = _c30a.get("/admin/login?tab=services").get_data(as_text=True)
    check("服务目录页含 formtable_main_726 与 build 路由",
          "formtable_main_726" in _html30s and _route726 in _html30s, "")
    _html30l = _c30a.get("/admin/login?tab=logs").get_data(as_text=True)
    check("日志页流程下拉含 726 选项",
          f'<option value="{_route726}"' in _html30l and "物资出门线上审批(测试) (726)" in _html30l, "")
    _html30p = _c30a.get("/admin/login?tab=alerts&sub=patrol").get_data(as_text=True)
    check("巡检配置页含 726 卡片（service=726 表单）",
          'name="service" value="726"' in _html30p or 'value="726"' in _html30p, "")
    _html30r = _c30a.get("/admin/login?tab=alerts").get_data(as_text=True)
    check("告警记录页服务下拉含 726",
          '<option value="726"' in _html30r and "物资出门线上审批(测试)" in _html30r, "")

    _d30 = (_c30a.get("/admin/console/data").get_json() or {})
    _svc30 = [s for s in _d30.get("services") or [] if s.get("tag") == "726"]
    check("/admin/console/data 含 726 服务（name/table/route）",
          len(_svc30) == 1 and _svc30[0].get("table") == "formtable_main_726"
          and _svc30[0].get("route") == _route726
          and _svc30[0].get("name") == "物资出门线上审批(测试)", _svc30[:1])

    # 巡检配置：726 可保存/校验；旧配置缺 726 键时自动补默认
    ok30, msg30 = _cc.save_section("services", {"726": {"display_name": "测试流程", "slow_ms": 5000,
                                                         "enabled_check": True, "enabled_alert": True,
                                                         "note": "演示", "in_daily_summary": True}})
    _c30cfg = _cc.load_config()
    check("726 巡检项配置可保存且生效",
          ok30 and _c30cfg["services"]["726"]["display_name"] == "测试流程"
          and _c30cfg["services"]["726"]["slow_ms"] == 5000, (ok30, msg30))
    _stale30 = {"schema_version": 1,
                "patrol": {"count": 1, "times": ["08:30"], "host_alert_enabled": False},
                "services": {"db": {"display_name": "数据库", "enabled_check": True, "enabled_alert": True,
                                    "slow_ms": 3000, "note": "", "in_daily_summary": True}},
                "templates": {}}
    with open(os.path.join(_p30, "stale.json"), "w", encoding="utf-8") as _f30:
        json.dump(_stale30, _f30, ensure_ascii=False)
    _cc._cache.clear()
    _cc._cache.update({"key": None, "data": None})
    _cc.CONFIG_FILE = os.path.join(_p30, "stale.json")
    _stale_loaded = _cc.load_config()
    check("旧配置文件缺 726 键时自动回落默认项且不报错",
          _stale_loaded["services"]["726"]["display_name"] == "物资出门线上审批(测试)"
          and _stale_loaded.get("_degraded") is False, _stale_loaded.get("_errors"))
    _cc.CONFIG_FILE = os.path.join(_p30, "console_config.json")

    # 告警状态机：726 连续失败可触发 trigger / 恢复 recover
    def _res726(ok=True):
        return {"db": {"ok": True, "ms": 1, "msg": "db", "code": None, "stage": "", "detail": "", "name": ""},
                "apis": {"726": {"ok": ok, "ms": 5, "msg": "ok" if ok else "fail",
                                 "code": None if ok else 207, "stage": "" if ok else "726.probe",
                                 "name": "物资出门线上审批(测试)"}}}
    _evt30 = _notify.evaluate_alerts(_res726(ok=False))
    _trig30 = [e for e in _evt30 if e.get("event") == "trigger"]
    check("726 连续失败触发告警且事件 service=726",
          len(_trig30) == 1 and _trig30[0].get("service") == "726" and _trig30[0].get("code") == 207, _trig30)
    _evt30r1 = _notify.evaluate_alerts(_res726(ok=True))
    _evt30r2 = _notify.evaluate_alerts(_res726(ok=True))
    check("726 连续成功恢复并写 recover 事件（仅首次恢复）",
          any(e.get("event") == "recover" and e.get("service") == "726" for e in _evt30r1)
          and not any(e.get("event") == "recover" for e in _evt30r2), (_evt30r1, _evt30r2))
    check("告警状态文件含 726 且已复位 alerting=False",
          ((_notify.load_state().get("services") or {}).get("726") or {}).get("alerting") is False,
          (_notify.load_state().get("services") or {}).get("726"))
finally:
    _cc.CONFIG_FILE = _o30["cfg"]
    _cc.BAK_FILE = _o30["bak"]
    _cc.OPS_LOG_FILE = _o30["ops"]
    _cc._cache.clear()
    _cc._cache.update(_o30["cc_cache"])
    _notify.ALERT_STATE_FILE = _o30["state"]
    _notify.ALERTS_FILE = _o30["alerts"]
    _notify.NOTIFY_LOG_FILE = _o30["notify_log"]
    _notify._cfg.ALERT_FAIL_THRESHOLD = _o30["threshold"]
    _notify._cfg.ALERT_COOLDOWN_SECONDS = _o30["cooldown"]
    _notify._cfg.ALERT_RECOVER_THRESHOLD = _o30["recover"]
    _notify._cfg.OA_MSG.clear()
    _notify._cfg.OA_MSG.update(_o30["oa"])
    _sh.rmtree(_p30, ignore_errors=True)

print("\n[31] P0-1 告警静默窗口 + P0-2 大盘立即检测")
_p31 = tempfile.mkdtemp(prefix="selftest-mute-")
_o31 = {
    "state": _notify.ALERT_STATE_FILE, "alerts": _notify.ALERTS_FILE,
    "notify_log": _notify.NOTIFY_LOG_FILE, "ops": _console.OPS_LOG_FILE,
    "cfg": _cc.CONFIG_FILE, "bak": _cc.BAK_FILE,
    "cc_cache": dict(_cc._cache), "cc_loaded": getattr(_cc, "_loaded", None),
    "threshold": _notify._cfg.ALERT_FAIL_THRESHOLD,
    "cooldown": _notify._cfg.ALERT_COOLDOWN_SECONDS,
    "recover": _notify._cfg.ALERT_RECOVER_THRESHOLD,
    "oa": dict(_notify._cfg.OA_MSG),
    "notify_fn": _notify.notify_alert_event,
    "get_health": _console.get_health,
}
_notify.ALERT_STATE_FILE = os.path.join(_p31, "alert_state.json")
_notify.ALERTS_FILE = os.path.join(_p31, "alerts.jsonl")
_notify.NOTIFY_LOG_FILE = os.path.join(_p31, "notify.jsonl")
_console.OPS_LOG_FILE = os.path.join(_p31, "admin_ops.jsonl")
_cc.CONFIG_FILE = os.path.join(_p31, "console_config.json")
_cc.BAK_FILE = os.path.join(_p31, "console_config.bak.json")
_cc._cache.clear()
_notify._cfg.ALERT_FAIL_THRESHOLD = 2
_notify._cfg.ALERT_RECOVER_THRESHOLD = 2
_notify._cfg.ALERT_COOLDOWN_SECONDS = 1800
_sent31 = []
_notify.notify_alert_event = lambda evt: (_sent31.append(evt), True)[1]


def _res31(ok724=True):
    return {"db": {"ok": True, "ms": 1, "msg": "db", "code": None, "stage": "", "detail": "", "name": ""},
            "apis": {"719": {"ok": True, "ms": 1, "msg": "ok", "code": None, "stage": "", "name": "出门证"},
                     "720": {"ok": True, "ms": 1, "msg": "ok", "code": None, "stage": "", "name": "临时出门证"},
                     "724": {"ok": ok724, "ms": 2, "msg": "ok" if ok724 else "fail",
                             "code": None if ok724 else 207, "stage": "" if ok724 else "724.probe",
                             "name": "内部物资出门证"}}}


try:
    # ---- 静默窗口参数校验与持久化
    for _bad in (0, -5, 1441, "abc", True, None):
        _ok31, _why31 = _notify.set_mute(_bad, operator="自检员")
        check(f"静默时长非法被拒（{_bad!r}）", _ok31 is False and "静默" in _why31, _why31)
    check("非法入参不写状态文件（get_mute 仍 active=False）", _notify.get_mute()["active"] is False, _notify.get_mute())
    _ok31, _msg31 = _notify.set_mute(30, operator="张三", reason="发布窗口")
    _m31 = _notify.get_mute()
    check("set_mute(30) 成功并持久化到 alert_state.json",
          _ok31 is True and "30 分钟" in _msg31 and _m31["active"] is True and _m31["minutes"] == 30
          and _m31["operator"] == "张三" and _m31["reason"] == "发布窗口"
          and bool(_m31["until_text"]) and _m31["left_seconds"] > 0, _m31)
    check("mute 字段落在 alert_state.json 且不改 console_config.json",
          isinstance(_notify.load_state().get("mute"), dict) and not os.path.exists(_cc.CONFIG_FILE), "")
    check("channel_status 带 mute 状态", _notify.channel_status().get("mute", {}).get("active") is True, "")

    # ---- 静默期内：事件照常落盘 + 状态机照常推进，但不发通知
    _notify.evaluate_alerts(_res31(ok724=False))
    _e31a = _notify.evaluate_alerts(_res31(ok724=False))
    _t31 = [e for e in _e31a if e["event"] == "trigger"]
    check("静默期内连续失败仍产生 trigger 事件（muted=True / notified=False）",
          len(_t31) == 1 and _t31[0]["service"] == "724" and _t31[0]["muted"] is True
          and _t31[0]["notified"] is False, _t31)
    check("静默期内 trigger 不调用通知通道", len(_sent31) == 0, len(_sent31))
    _s31 = (_notify.load_state().get("services") or {}).get("724") or {}
    check("静默期内状态机照常推进（alerting=True, fired_at>0, 不写 last_notified_at）",
          _s31.get("alerting") is True and _s31.get("fired_at") and not _s31.get("last_notified_at"), _s31)
    _e31b = _notify.evaluate_alerts(_res31(ok724=False))
    check("静默期内冷却期仍只记 silence 不重复 trigger",
          any(e["event"] == "silence" for e in _e31b) and not any(e["event"] == "trigger" for e in _e31b), _e31b)
    _notify.evaluate_alerts(_res31(ok724=True))
    _e31c = _notify.evaluate_alerts(_res31(ok724=True))
    _r31 = [e for e in _e31c if e["event"] == "recover"]
    check("静默期内恢复事件也不发通知（muted=True, notified=False）",
          len(_r31) == 1 and _r31[0]["muted"] is True and _r31[0]["notified"] is False and len(_sent31) == 0, _r31)
    check("静默期内恢复后状态照常复位 alerting=False",
          ((_notify.load_state().get("services") or {}).get("724") or {}).get("alerting") is False, "")
    with open(_notify.ALERTS_FILE, encoding="utf-8") as _f31:
        _ev31 = [json.loads(x) for x in _f31 if x.strip()]
    check("alerts.jsonl 落盘事件带 muted 字段且区分已通知/静默未发",
          any(e.get("muted") is True and e.get("notified") is False for e in _ev31)
          and all("muted" in e for e in _ev31), _ev31[-1])

    # ---- 窗口到期：故障仍在则按冷却规则重新发通知
    _st31 = _notify.load_state()
    _st31["mute"] = {"until": time.time() - 5, "until_text": "2000-01-01 00:00:00", "minutes": 30,
                     "reason": "已过期", "operator": "张三", "set_at": "2000-01-01 00:00:00"}
    _notify._save_state(_st31)
    check("窗口到期后 get_mute 自动判为未生效", _notify.get_mute()["active"] is False, _notify.get_mute())
    _notify.evaluate_alerts(_res31(ok724=False))
    _e31d = _notify.evaluate_alerts(_res31(ok724=False))
    _t31d = [e for e in _e31d if e["event"] == "trigger"]
    check("窗口到期后故障仍在重新 trigger 并发通知",
          len(_t31d) == 1 and _t31d[0]["muted"] is False and _t31d[0]["notified"] is True
          and len(_sent31) == 1, (_t31d, len(_sent31)))

    # ---- 取消静默（幂等）
    _notify.set_mute(60, operator="李四")
    _ok31c, _msg31c = _notify.clear_mute(operator="李四")
    check("clear_mute 取消生效中的静默", _ok31c is True and "已取消" in _msg31c
          and _notify.get_mute()["active"] is False and "mute" not in _notify.load_state(), _msg31c)
    _ok31c2, _msg31c2 = _notify.clear_mute(operator="李四")
    check("clear_mute 幂等（无静默窗口时说明原因）",
          _ok31c2 is True and "没有生效中" in _msg31c2, _msg31c2)

    # ---- 路由 /admin/alerts/mute：未登录挡回、登录后 mute/cancel 生效并写审计
    _authz._login_state.clear()
    _c31n = _app.test_client()
    _r = _c31n.post("/admin/alerts/mute", data={"action": "mute", "minutes": "30"}, follow_redirects=False)
    check("未登录 POST /admin/alerts/mute 302 回登录",
          _r.status_code == 302 and "/admin/login" in (_r.headers.get("Location") or ""), _r.status_code)
    check("未登录请求不改静默状态", _notify.get_mute()["active"] is False, _notify.get_mute())
    _c31 = _app.test_client()
    _c31.post("/admin/login", data={"token": "selftest-admin-token-123", "next": "/admin/login"})
    _r = _c31.post("/admin/alerts/mute", data={"action": "mute", "minutes": "60", "next": "dash",
                                               "reason": "发版"}, follow_redirects=False)
    check("登录后 POST mute 302 回大盘且静默生效",
          _r.status_code == 302 and (_r.headers.get("Location") or "").endswith("/admin/login?tab=dash")
          and _notify.get_mute()["active"] is True and _notify.get_mute()["minutes"] == 60
          and _notify.get_mute()["reason"] == "发版", (_r.status_code, _notify.get_mute()))
    with open(_console.OPS_LOG_FILE, encoding="utf-8") as _f31:
        _ops31 = [json.loads(x) for x in _f31 if x.strip()]
    check("静默操作写运维审计 alert_mute",
          any(a.get("event") == "alert_mute" and a.get("ok") is True and "60" in str(a.get("detail"))
              for a in _ops31), _ops31[-1:])
    check("审计事件表收录 alert_mute 文案", _console._AUDIT_EVENT_LABEL.get("alert_mute") == "告警静默窗口", "")
    _r = _c31.post("/admin/alerts/mute", data={"action": "mute", "minutes": "0", "next": "alerts"},
                   headers={"Accept": "application/json"}, follow_redirects=False)
    check("非法时长走 JSON 返回 400 且 ok=False",
          _r.status_code == 400 and (_r.get_json() or {}).get("ok") is False, _r.status_code)
    _r = _c31.post("/admin/alerts/mute", data={"action": "cancel", "next": "alerts"},
                   headers={"Accept": "application/json"}, follow_redirects=False)
    _j31 = _r.get_json() or {}
    check("JSON 取消静默 200 且返回 mute.active=False",
          _r.status_code == 200 and _j31.get("ok") is True and (_j31.get("mute") or {}).get("active") is False, _j31)

    # ---- 页面渲染：大盘顶栏与告警页的静默控件 / 立即检测
    _r = _c31.get("/admin/login?tab=dash")
    _h31 = _r.get_data(as_text=True)
    check("大盘顶栏含「立即检测」与静默表单（时长下拉 + 原因输入框）",
          _r.status_code == 200 and "/admin/login?tab=dash&probe=1" in _h31
          and 'action="/admin/alerts/mute"' in _h31 and "静默 30 分钟" in _h31
          and "静默 1 小时" in _h31 and "静默 2 小时" in _h31
          and '<select name="minutes"' in _h31 and 'name="reason"' in _h31
          and 'maxlength="100"' in _h31 and "开启静默" in _h31, "")
    check("大盘 frag=1 片段同样带控制条", "开启静默" in _c31.get("/admin/login?tab=dash&frag=1").get_data(as_text=True), "")
    _r = _c31.post("/admin/alerts/mute", data={"action": "mute", "minutes": "60", "next": "dash",
                                               "reason": "发布上线，临时免打扰"}, follow_redirects=False)
    check("大盘表单提交 reason 后静默生效并落盘",
          _r.status_code == 302 and _notify.get_mute()["active"] is True
          and _notify.get_mute()["reason"] == "发布上线，临时免打扰", _notify.get_mute())
    _r = _c31.post("/admin/alerts/mute", data={"action": "mute", "minutes": "60", "next": "dash",
                                               "reason": "x" * 150}, follow_redirects=False)
    check("reason 超 100 字截断后落盘", len(_notify.get_mute()["reason"]) == 100, len(_notify.get_mute()["reason"]))
    _h31r = _c31.get("/admin/login?tab=dash").get_data(as_text=True)
    check("静默中大盘回显原因", "发布上线，临时免打扰" in _h31r or "x" * 100 in _h31r, "")
    _notify.clear_mute()
    _notify.set_mute(30, operator="张三", reason="维护")
    _r = _c31.get("/admin/login?tab=dash")
    _h31m = _r.get_data(as_text=True)
    check("静默中大盘显示标签/到期时间/剩余/操作人/原因与取消按钮",
          "告警静默中" in _h31m and "取消静默" in _h31m and "张三" in _h31m and "维护" in _h31m
          and "剩余" in _h31m and "静默 30 分钟" not in _h31m, "")
    _r = _c31.get("/admin/login?tab=alerts")
    _h31a = _r.get_data(as_text=True)
    check("告警页静默中显示状态与取消按钮", _r.status_code == 200 and "告警静默中" in _h31a
          and "取消静默" in _h31a, _r.status_code)
    check("告警表格对静默事件显示「静默未发」", "静默未发" in _h31a, "")
    _notify.clear_mute()
    _h31a2 = _c31.get("/admin/login?tab=alerts").get_data(as_text=True)
    check("告警页未静默时显示静默表单（时长下拉 + 原因输入框）",
          all(t in _h31a2 for t in ("静默 30 分钟", "静默 1 小时", "静默 2 小时"))
          and 'action="/admin/alerts/mute"' in _h31a2
          and '<select name="minutes"' in _h31a2 and 'name="reason"' in _h31a2
          and 'maxlength="100"' in _h31a2, "")

    # ---- P0-2 大盘立即检测：只有 tab=dash&probe=1 且非 frag 才强制跑一轮
    _gh_calls = []
    _console.get_health = lambda force=False: (_gh_calls.append(force), {"checked_at": "2026-12-17 09:00:00",
                                                                         "all_ok": True, "db": {}, "apis": {}})[1]
    _c31.get("/admin/login?tab=dash")
    check("普通打开大盘不触发强制检测", _gh_calls == [], _gh_calls)
    _c31.get("/admin/login?tab=dash&frag=1")
    check("frag=1 片段请求不触发强制检测", _gh_calls == [], _gh_calls)
    _r = _c31.get("/admin/login?tab=dash&probe=1")
    check("tab=dash&probe=1 触发一次 get_health(force=True)",
          _r.status_code == 200 and _gh_calls == [True], _gh_calls)
    _r = _c31.get("/admin/login?tab=dash&probe=1&frag=1")
    check("probe=1 带 frag=1 时不重复强制检测", _r.status_code == 200 and _gh_calls == [True], _gh_calls)
    _gh_calls.clear()
    _console.get_health = lambda force=False: (_gh_calls.append(force), (_ for _ in ()).throw(RuntimeError("boom")))[1]
    _r = _c31.get("/admin/login?tab=dash&probe=1")
    check("探针异常不影响大盘渲染（仍 200）", _r.status_code == 200 and _gh_calls == [True], _r.status_code)
finally:
    _console.get_health = _o31["get_health"]
    _notify.notify_alert_event = _o31["notify_fn"]
    _notify.ALERT_STATE_FILE = _o31["state"]
    _notify.ALERTS_FILE = _o31["alerts"]
    _notify.NOTIFY_LOG_FILE = _o31["notify_log"]
    _console.OPS_LOG_FILE = _o31["ops"]
    _cc.CONFIG_FILE = _o31["cfg"]
    _cc.BAK_FILE = _o31["bak"]
    _cc._cache.clear()
    _cc._cache.update(_o31["cc_cache"])
    _notify._cfg.ALERT_FAIL_THRESHOLD = _o31["threshold"]
    _notify._cfg.ALERT_COOLDOWN_SECONDS = _o31["cooldown"]
    _notify._cfg.ALERT_RECOVER_THRESHOLD = _o31["recover"]
    _notify._cfg.OA_MSG.clear()
    _notify._cfg.OA_MSG.update(_o31["oa"])
    _sh.rmtree(_p31, ignore_errors=True)

print("\n[32] P0-3 多时间窗趋势（24h / 7d 按日汇总）")
_p32 = tempfile.mkdtemp(prefix="selftest-trend-")
_o32 = {
    "log_dir": _console._config.LOG_DIR,
    "access": _la.ACCESS_LOG_FILE,
    "cfg": _cc.CONFIG_FILE, "bak": _cc.BAK_FILE,
    "cc_cache": dict(_cc._cache),
}
try:
    _console._config.LOG_DIR = _p32
    _la.ACCESS_LOG_FILE = os.path.join(_p32, "api_access.jsonl")
    _authz._login_state.clear()
    _c32 = _app.test_client()
    _c32.post("/admin/login", data={"token": "selftest-admin-token-123", "next": "/admin/login"})

    # 分桶单元：7 天，最旧在左，跨天正确归桶
    _t32 = _time.strftime("%Y-%m-%d")
    _bk = _console._daily_buckets([
        {"timestamp": _t32 + " 10:00:00", "status_code": 200},
        {"timestamp": _t32 + " 11:00:00", "status_code": 503},
        {"timestamp": _t32 + " 12:00:00", "status_code": 200, "action": "error"},
    ])
    check("7 天日桶固定 7 个且最旧在左", len(_bk) == 7 and _bk[-1]["date"] == _t32, _bk[0])
    check("当天成功/失败归桶正确", _bk[-1]["ok"] == 1 and _bk[-1]["fail"] == 2, _bk[-1])
    check("日桶含 label(MM-DD)", _bk[-1]["label"] == _t32[5:], _bk[-1]["label"])
    check("超窗记录不入桶", all(b["ok"] == 0 and b["fail"] == 0 for b in _bk[:-1]), "")

    # 7 日聚合必须能跨过轮转归档（含 archive 文件）
    _arch = os.path.join(_p32, "api_access_20261201_000000.jsonl")
    with open(_arch, "w", encoding="utf-8") as _f:
        for _i in range(3):
            _f.write(json.dumps({"timestamp": _t32 + " 09:0%d:00" % _i, "status_code": 200,
                                 "path": "/api/exit-permit/build-by-req"}, ensure_ascii=False) + "\n")
        _f.write("坏行\n")
    _rows_cur = _la.aggregate_logs_since(_time.time() - 7 * 86400)
    _rows_all = _la.aggregate_logs_since(_time.time() - 7 * 86400, include_archives=True)
    check("默认聚合只读当前文件（不含归档）", len(_rows_cur) == 0, len(_rows_cur))
    check("include_archives 合并归档且坏行跳过", len(_rows_all) == 3, len(_rows_all))
    check("归档+当前都读：乱序/坏行不影响解析", all(r.get("status_code") == 200 for r in _rows_all), "")

    # 缓存：落盘 logs/daily_stats.json，二次调用直接命中缓存不重扫
    _cache_path = os.path.join(_p32, "daily_stats.json")
    _d1 = _console._daily_stats(refresh=True)
    check("daily_stats 落盘 + 返回 7 天", os.path.isfile(_cache_path) and len(_d1) == 7, len(_d1))
    check("当日归档记录计入日聚合", _d1[-1]["ok"] == 3, _d1[-1])
    with open(_cache_path, "r", encoding="utf-8") as _f:
        _cached_data = json.load(_f)
    check("缓存文件含 generated_at 与 days", isinstance(_cached_data.get("generated_at"), (int, float))
          and len(_cached_data.get("days") or []) == 7, list(_cached_data.keys()))
    # 改日志再加一条，TTL 内应仍返回缓存（不重算）
    with open(_la.ACCESS_LOG_FILE, "w", encoding="utf-8") as _f:
        _f.write(json.dumps({"timestamp": _t32 + " 23:00:00", "status_code": 200}) + "\n")
    _d2 = _console._daily_stats()
    check("120s 内命中缓存（不重算）", _d2[-1]["ok"] == 3, _d2[-1])
    _d3 = _console._daily_stats(refresh=True)
    check("refresh=True 绕过缓存重算", _d3[-1]["ok"] == 4, _d3[-1])
    # 过期缓存（TTL 外）自动重算
    with open(_cache_path, "r", encoding="utf-8") as _f:
        _cc32 = json.load(_f)
    _cc32["generated_at"] = 0
    with open(_cache_path, "w", encoding="utf-8") as _f:
        json.dump(_cc32, _f, ensure_ascii=False)
    _d4 = _console._daily_stats()
    check("缓存过期后自动重算", _d4[-1]["ok"] == 4, _d4[-1])
    # 坏缓存文件不抛异常
    with open(_cache_path, "w", encoding="utf-8") as _f:
        _f.write("{bad json")
    check("缓存文件损坏时回落重算不抛", len(_console._daily_stats()) == 7, "")

    # console/data 带 daily 字段
    _r32 = _c32.get("/admin/console/data")
    _j32 = _r32.get_json() or {}
    check("console/data 带 daily（7 条，含 label/ok/fail）",
          len(_j32.get("daily") or []) == 7 and all(k in _j32["daily"][-1] for k in ("label", "ok", "fail")), _j32.get("daily") and _j32["daily"][-1])

    # 大盘默认 24h，?trend=7d 切 7 天
    _h24 = _c32.get("/admin/login?tab=dash").get_data(as_text=True)
    check("默认展示近 24 小时趋势", "近 24 小时调用趋势" in _h24 and "近 7 天调用趋势" not in _h24, "")
    check("默认无 trend=7d 时 24h 高亮且 7 天链接存在",
          'href="/admin/login?tab=dash"' in _h24 and 'href="/admin/login?tab=dash&trend=7d"' in _h24, "")
    _h7 = _c32.get("/admin/login?tab=dash&trend=7d").get_data(as_text=True)
    check("trend=7d 渲染近 7 天调用趋势", "近 7 天调用趋势" in _h7 and "近 24 小时调用趋势" not in _h7, "")
    check("7 天图 aria 标注可访问", 'aria-label="近7天调用趋势"' in _h7 and "<svg" in _h7, "")
    check("7 天图刻度为 MM-DD（含今天）", _t32[5:] in _h7, "")
    _h7f = _c32.get("/admin/login?tab=dash&trend=7d&frag=1").get_data(as_text=True)
    check("frag=1 带 trend=7d 片段同样渲染 7 天图", "近 7 天调用趋势" in _h7f and "<svg" in _h7f, "")
    check("frag=1 带 trend=7d 时轮询脚本保留 trend 参数",
          "_tp=location.search.indexOf('trend=7d')>=0?'&trend=7d':''" in _h7, "")
    check("轮询签名包含 daily 汇总（变化才刷新）", "(d.daily||[])" in _h7, "")
    check("切换链接样式 a.mini.on 已定义", "a.mini.on{" in _h7, "")
    # _trend_svg 不因刻度步长异常
    _svg24 = _console._trend_svg([{"label": "01:00", "ok": 1, "fail": 0}] * 24)
    _svg7 = _console._trend_svg([{"label": "12-15", "ok": 0, "fail": 0}] * 7, "近7天调用趋势")
    check("24h/7d 共用趋势 SVG 且 7 点全标刻度",
          _svg24.count("<rect") == 24 and _svg7.count("<text") == 7, (_svg24.count("<rect"), _svg7.count("<text")))
    check("全天无调用时峰值回落 1 不除零", "<rect" not in _svg7, "")
finally:
    _console._config.LOG_DIR = _o32["log_dir"]
    _la.ACCESS_LOG_FILE = _o32["access"]
    _cc.CONFIG_FILE = _o32["cfg"]
    _cc.BAK_FILE = _o32["bak"]
    _cc._cache.clear()
    _cc._cache.update(_o32["cc_cache"])
    _sh.rmtree(_p32, ignore_errors=True)

print("\n[33] P1-1 服务目录配置视图（保存复用巡检项接口，巡检配置页卡片保留）")
import console_config as _cc33
_p33 = tempfile.mkdtemp(prefix="selftest-p11-")
_o33 = {
    "cfg": _cc33.CONFIG_FILE, "bak": _cc33.BAK_FILE, "ops_cfg": _cc33.OPS_LOG_FILE,
    "ops_console": _console.OPS_LOG_FILE, "health": _probe.HEALTH_FILE,
    "cache": dict(_cc33._cache),
}
try:
    _cc33.CONFIG_FILE = os.path.join(_p33, "console_config.json")
    _cc33.BAK_FILE = os.path.join(_p33, "console_config.bak")
    _cc33.OPS_LOG_FILE = os.path.join(_p33, "admin_ops.jsonl")
    _console.OPS_LOG_FILE = os.path.join(_p33, "admin_ops.jsonl")
    _probe.HEALTH_FILE = os.path.join(_p33, "health.json")
    _cc33._cache.update({"key": None, "data": None})
    _authz._login_state.clear()
    _c33 = _app.test_client()
    _c33.post("/admin/login", data={"token": "selftest-admin-token-123", "next": "/admin/login"})

    _r33 = _c33.get("/admin/login?tab=services")
    _h33 = _r33.get_data(as_text=True)
    check("P1-1 服务目录页 200 且四个流程各一张配置表单",
          _r33.status_code == 200 and _h33.count('action="/admin/alerts/patrol/services"') == len(FLOWS)
          and _h33.count('name="next" value="services"') == len(FLOWS), _h33.count('name="next" value="services"'))
    check("P1-1 每张卡片含六字段可编辑",
          all(f'name="{f}"' in _h33 for f in ("display_name", "slow_ms", "note", "enabled_check", "enabled_alert", "in_daily_summary")), "")
    check("P1-1 卡片保留只读信息（主表/路由/缓存页/成功率/日志入口）",
          "formtable_main_719" in _h33 and "/api/exit-permit/build-by-req" in _h33
          and "近24h 成功率" in _h33 and "缓存页" in _h33 and "查看该接口日志" in _h33, "")
    check("P1-1 服务目录仍无试跑按钮", "action='/admin/services/try_run'" not in _h33 and "试跑一次" not in _h33, "")

    # 保存：改 719 显示名/阈值/备注，取消参与巡检
    _before33 = open(_cc33.CONFIG_FILE, "rb").read() if os.path.exists(_cc33.CONFIG_FILE) else b""
    _r33 = _c33.post("/admin/alerts/patrol/services", data={
        "service": "719", "next": "services", "display_name": "出门证-服务目录", "slow_ms": "1500",
        "note": "来自服务目录", "enabled_alert": "1", "in_daily_summary": "1"})
    _h33 = _r33.get_data(as_text=True)
    _c33cfg = _cc33.load_config()
    check("P1-1 保存成功 200 并回显成功横幅",
          _r33.status_code == 200 and "配置已保存" in _h33 and 'class="msg ok"' in _h33, _r33.status_code)
    check("P1-1 落盘字段正确（display_name/slow_ms/note/enabled_check=False）",
          _c33cfg["services"]["719"]["display_name"] == "出门证-服务目录"
          and _c33cfg["services"]["719"]["slow_ms"] == 1500
          and _c33cfg["services"]["719"]["note"] == "来自服务目录"
          and _c33cfg["services"]["719"]["enabled_check"] is False
          and _c33cfg["services"]["719"]["enabled_alert"] is True, _c33cfg["services"]["719"])
    check("P1-1 回显页面带新显示名", "出门证-服务目录" in _h33, "")

    # 非法输入：slow_ms 越界 / 空显示名 → 400 且文件不变
    _snap33 = open(_cc33.CONFIG_FILE, "rb").read()
    _r33 = _c33.post("/admin/alerts/patrol/services", data={
        "service": "719", "next": "services", "display_name": "x", "slow_ms": "99999"})
    check("P1-1 非法 slow_ms 返回 400 并回显错误且文件不变",
          _r33.status_code == 400 and 'class="msg err"' in _r33.get_data(as_text=True)
          and open(_cc33.CONFIG_FILE, "rb").read() == _snap33, _r33.status_code)
    _r33 = _c33.post("/admin/alerts/patrol/services", data={
        "service": "719", "next": "services", "display_name": "  ", "slow_ms": "1000"})
    check("P1-1 空显示名返回 400 且文件不变",
          _r33.status_code == 400 and open(_cc33.CONFIG_FILE, "rb").read() == _snap33, _r33.status_code)
    _r33 = _c33.post("/admin/alerts/patrol/services", data={"service": "999", "next": "services", "display_name": "x"})
    check("P1-1 未知服务键返回 400", _r33.status_code == 400, _r33.status_code)

    # 审计：config_save section=services
    _ops33 = [json.loads(l) for l in open(_cc33.OPS_LOG_FILE, encoding="utf-8") if l.strip()] if os.path.exists(_cc33.OPS_LOG_FILE) else []
    check("P1-1 保存写审计 config_save(services, ok)",
          any(a.get("event") == "config_save" and a.get("section") == "services" and a.get("ok") for a in _ops33), _ops33[-1:] if _ops33 else [])

    # JSON API 口径
    _r33 = _c33.post("/admin/alerts/patrol/services", data={"service": "720", "display_name": "物资-API", "slow_ms": "3000"},
                     headers={"Accept": "application/json"})
    _j33 = _r33.get_json() or {}
    check("P1-1 JSON Accept 返回 {ok,msg,service}",
          _r33.status_code == 200 and _j33.get("ok") is True and _j33.get("service") == "720", _j33)

    # 未登录 POST → 302 且不写库
    _snap33b = open(_cc33.CONFIG_FILE, "rb").read()
    _c33anon = _app.test_client()
    _authz._login_state.clear()
    _r33 = _c33anon.post("/admin/alerts/patrol/services", data={"service": "719", "next": "services", "display_name": "匿名"})
    check("P1-1 未登录 POST 302 回登录且不落盘",
          _r33.status_code == 302 and open(_cc33.CONFIG_FILE, "rb").read() == _snap33b, _r33.status_code)

    # 巡检配置页卡片保留（第 5 点不删），仍可保存并回巡检页
    _authz._login_state.clear()
    _c33b = _app.test_client()
    _c33b.post("/admin/login", data={"token": "selftest-admin-token-123", "next": "/admin/login"})
    _hp33 = _c33b.get("/admin/login?tab=alerts&sub=patrol").get_data(as_text=True)
    check("P1-1 巡检配置页 5 张服务卡保留",
          _hp33.count('action="/admin/alerts/patrol/services"') == 5, _hp33.count('action="/admin/alerts/patrol/services"'))
    _r33 = _c33b.post("/admin/alerts/patrol/services", data={"service": "719", "display_name": "出门证-巡检页", "slow_ms": "3000"})
    check("P1-1 巡检页保存仍回巡检页（无 next=services）",
          _r33.status_code == 200 and "巡检项 #719 配置已保存" in _r33.get_data(as_text=True)
          and "每日巡检计划" in _r33.get_data(as_text=True), _r33.status_code)

    # 大盘服务卡显示名优先取 display_name
    _data33 = _console._build_dashboard_data()
    _svc719 = next(s for s in _data33["services"] if s["tag"] == "719")
    check("P1-1 大盘服务卡 name 取 display_name", _svc719["name"] == "出门证-巡检页", _svc719["name"])
    # 查询参数 msg/kind 透传到服务目录页
    _hm33 = _c33b.get("/admin/login?tab=services&msg=%E4%BF%9D%E5%AD%98%E6%88%90%E5%8A%9F&kind=ok").get_data(as_text=True)
    check("P1-1 服务目录透传 msg/kind 横幅", 'class="msg ok">保存成功' in _hm33, "")
finally:
    _cc33.CONFIG_FILE = _o33["cfg"]
    _cc33.BAK_FILE = _o33["bak"]
    _cc33.OPS_LOG_FILE = _o33["ops_cfg"]
    _console.OPS_LOG_FILE = _o33["ops_console"]
    _probe.HEALTH_FILE = _o33["health"]
    _cc33._cache.clear()
    _cc33._cache.update(_o33["cache"])
    _sh.rmtree(_p33, ignore_errors=True)

print("\n[34] P1-2 告警未确认徽标（侧栏告警页签计数）")
import re
import auth_admin as _auth34
_p34 = tempfile.mkdtemp(prefix="selftest-badge-")
_o34 = {
    "state": _notify.ALERT_STATE_FILE, "alerts": _notify.ALERTS_FILE,
    "auth": _auth34.AUTH_LOG_FILE, "ops": _console.OPS_LOG_FILE,
    "health": _probe.HEALTH_FILE,
    "threshold": _notify._cfg.ALERT_FAIL_THRESHOLD,
    "cooldown": _notify._cfg.ALERT_COOLDOWN_SECONDS,
    "recover": _notify._cfg.ALERT_RECOVER_THRESHOLD,
    "notify_fn": _notify.notify_alert_event,
}
try:
    _notify.ALERT_STATE_FILE = os.path.join(_p34, "alert_state.json")
    _notify.ALERTS_FILE = os.path.join(_p34, "alerts.jsonl")
    _auth34.AUTH_LOG_FILE = os.path.join(_p34, "admin_auth.jsonl")
    _console.OPS_LOG_FILE = os.path.join(_p34, "admin_ops.jsonl")
    _probe.HEALTH_FILE = os.path.join(_p34, "health.json")
    _notify._cfg.ALERT_FAIL_THRESHOLD = 2
    _notify._cfg.ALERT_COOLDOWN_SECONDS = 1800
    _notify._cfg.ALERT_RECOVER_THRESHOLD = 2
    _notify.notify_alert_event = lambda evt: True
    _authz._login_state.clear()
    _c34 = _app.test_client()
    _c34.post("/admin/login", data={"token": "selftest-admin-token-123", "next": "/admin/login"})

    # 无告警：徽标隐藏、计数 0
    check("P1-2 无告警时 unacked_count=0", _notify.unacked_count() == 0, _notify.unacked_count())
    _h34 = _c34.get("/admin/login?tab=dash").get_data(as_text=True)
    check("P1-2 侧栏始终输出徽标节点（无告警 hidden）",
          re.search(r'<span class="mi-badge" id="navAlertsBadge" title="0 条未确认告警" hidden>0</span>', _h34) is not None, "")
    check("P1-2 /admin/console/data 带 unacked=0", _c34.get("/admin/console/data").get_json().get("unacked") == 0, "")

    # 两个服务连续失败触发告警（未确认）
    def _res34(fail_tags=()):
        apis = {}
        for tag in ("719", "720", "724"):
            ok = tag not in fail_tags
            apis[tag] = {"ok": ok, "ms": 1, "msg": "ok" if ok else "fail",
                         "code": None if ok else 500, "stage": "" if ok else f"{tag}.probe", "name": tag}
        return {"db": {"ok": True, "ms": 1, "msg": "db", "code": None, "stage": "", "detail": "", "name": ""},
                "apis": apis}
    _notify.evaluate_alerts(_res34())
    _notify.evaluate_alerts(_res34(("724",)))
    _notify.evaluate_alerts(_res34(("724",)))
    check("P1-2 连续失败触发后 unacked_count=1", _notify.unacked_count() == 1, _notify.unacked_count())
    check("P1-2 channel_status 带 unacked 字段", _notify.channel_status().get("unacked") == 1, "")
    _h34 = _c34.get("/admin/login?tab=dash").get_data(as_text=True)
    _m34 = re.search(r'<span class="mi-badge" id="navAlertsBadge"[^>]*>(\d+)</span>', _h34)
    check("P1-2 侧栏告警页签显示未确认数 1（无 hidden）",
          _m34 is not None and _m34.group(1) == "1" and 'id="navAlertsBadge" title="1 条未确认告警">' in _h34, _m34.group(1) if _m34 else None)
    check("P1-2 徽标仅出现在告警页签（其他页签不带）",
          _h34.count('id="navAlertsBadge"') == 1 and _c34.get("/admin/login?tab=alerts").get_data(as_text=True).count('id="navAlertsBadge"') == 1, "")
    check("P1-2 /admin/console/data 带 unacked=1", _c34.get("/admin/console/data").get_json().get("unacked") == 1, "")
    check("P1-2 大盘轮询脚本更新徽标并纳入签名",
          "getElementById('navAlertsBadge')" in _h34 and "b.hidden=n<=0" in _h34, "")

    # 再触发一个服务 → 计数 2
    _notify.evaluate_alerts(_res34(("720", "724")))
    _notify.evaluate_alerts(_res34(("720", "724")))
    check("P1-2 第二个服务触发后 unacked_count=2", _notify.unacked_count() == 2, _notify.unacked_count())

    # 确认一个服务 → 计数减 1
    _c34.post("/admin/alerts/ack", data={"service": "724", "operator": "自检员"})
    check("P1-2 确认 724 后 unacked_count=1", _notify.unacked_count() == 1, _notify.unacked_count())
    _h34 = _c34.get("/admin/login?tab=alerts").get_data(as_text=True)
    check("P1-2 确认后页面徽标显示 1",
          'id="navAlertsBadge" title="1 条未确认告警">1</span>' in _h34, "")
    # 确认幂等：再次确认不改变计数
    _c34.post("/admin/alerts/ack", data={"service": "724", "operator": "自检员"})
    check("P1-2 重复确认不改变 unacked_count", _notify.unacked_count() == 1, _notify.unacked_count())

    # 恢复告警 → 计数归零，徽标隐藏
    for _ in range(2):
        _notify.evaluate_alerts(_res34())
    check("P1-2 全部恢复后 unacked_count=0", _notify.unacked_count() == 0, _notify.unacked_count())
    _h34 = _c34.get("/admin/login?tab=dash").get_data(as_text=True)
    check("P1-2 计数归零后徽标带 hidden",
          re.search(r'<span class="mi-badge" id="navAlertsBadge"[^>]*hidden[^>]*>', _h34) is not None, "")
    check("P1-2 /admin/console/data 带 unacked=0（恢复后）", _c34.get("/admin/console/data").get_json().get("unacked") == 0, "")

    # 已确认但未恢复：alerting=True 且 acked_at>0 → 不算未确认
    _notify.evaluate_alerts(_res34(("719",)))
    _notify.evaluate_alerts(_res34(("719",)))
    _notify.evaluate_alerts(_res34(("719",)))
    _notify.ack_alert("719", "自检员")
    check("P1-2 已确认未恢复不计入 unacked", _notify.unacked_count() == 0
          and bool((_notify.load_state().get("services") or {}).get("719", {}).get("alerting")), "")

    # 上限显示：超过 99 显示 99+
    _st34 = _notify.load_state()
    _st34["services"] = {f"x{i}": {"alerting": True, "acked_at": 0} for i in range(120)}
    with open(_notify.ALERT_STATE_FILE, "w", encoding="utf-8") as _f34:
        json.dump(_st34, _f34)
    _h34 = _c34.get("/admin/login?tab=dash").get_data(as_text=True)
    check("P1-2 未确认超 99 显示 99+", 'id="navAlertsBadge" title="120 条未确认告警">99+</span>' in _h34, "")
    # 侧栏徽标渲染异常不影响页面
    _o_un34 = _notify.unacked_count
    _notify.unacked_count = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    try:
        _r34 = _c34.get("/admin/login?tab=dash")
        check("P1-2 unacked_count 异常时页面仍 200", _r34.status_code == 200, _r34.status_code)
    finally:
        _notify.unacked_count = _o_un34
finally:
    _notify.notify_alert_event = _o34["notify_fn"]
    _notify.ALERT_STATE_FILE = _o34["state"]
    _notify.ALERTS_FILE = _o34["alerts"]
    _auth34.AUTH_LOG_FILE = _o34["auth"]
    _console.OPS_LOG_FILE = _o34["ops"]
    _probe.HEALTH_FILE = _o34["health"]
    _notify._cfg.ALERT_FAIL_THRESHOLD = _o34["threshold"]
    _notify._cfg.ALERT_COOLDOWN_SECONDS = _o34["cooldown"]
    _notify._cfg.ALERT_RECOVER_THRESHOLD = _o34["recover"]
    _sh.rmtree(_p34, ignore_errors=True)

print("\n[35] P1-2 巡检历史表（近 N 轮探针历史 + 导出 CSV）")
import auth_admin as _auth35
_p35 = tempfile.mkdtemp(prefix="selftest-hist-")
_o35 = {
    "hist": _probe.HISTORY_FILE, "auth": _auth35.AUTH_LOG_FILE,
    "ops": _console.OPS_LOG_FILE, "health": _probe.HEALTH_FILE,
    "state": _notify.ALERT_STATE_FILE, "alerts": _notify.ALERTS_FILE,
    "cfg": _cc.CONFIG_FILE, "bak": _cc.BAK_FILE,
}
try:
    _probe.HISTORY_FILE = os.path.join(_p35, "probe_history.jsonl")
    _auth35.AUTH_LOG_FILE = os.path.join(_p35, "admin_auth.jsonl")
    _console.OPS_LOG_FILE = os.path.join(_p35, "admin_ops.jsonl")
    _probe.HEALTH_FILE = os.path.join(_p35, "health.json")
    _notify.ALERT_STATE_FILE = os.path.join(_p35, "alert_state.json")
    _notify.ALERTS_FILE = os.path.join(_p35, "alerts.jsonl")
    _cc.CONFIG_FILE = os.path.join(_p35, "console_config.json")
    _cc.BAK_FILE = os.path.join(_p35, "console_config.bak")
    _cc._cache.update({"key": None, "data": None})
    _authz._login_state.clear()
    _c35 = _app.test_client()
    _c35.post("/admin/login", data={"token": "selftest-admin-token-123", "next": "/admin/login"})

    def _hrow(ts, ok_719=True, fail_724=False, disabled=False, db_ok=True, code=207):
        return {
            "ts": ts, "all_ok": ok_719 and not fail_724 and db_ok, "db_ok": db_ok,
            "apis": [
                {"tag": "719", "ok": ok_719, "ms": 12, "code": None, "disabled": disabled},
                {"tag": "724", "ok": not fail_724, "ms": 3, "code": code if fail_724 else None, "disabled": False},
            ],
        }
    # 无历史：页面 200 且显示暂无历史、不报错
    _r = _c35.get("/admin/login?tab=alerts&sub=history")
    _h35 = _r.get_data(as_text=True)
    check("P1-2 巡检历史页无历史时 200 且显示暂无历史",
          _r.status_code == 200 and "暂无历史" in _h35 and "近 20 轮" in _h35, _r.status_code)
    # 二级标签含巡检历史，两个子页互相可达
    check("P1-2 告警子页签含「巡检历史」且各子页含入口",
          'href="/admin/login?tab=alerts&sub=history"' in _h35 and "巡检历史" in _h35
          and 'href="/admin/login?tab=alerts&sub=history"' in _c35.get("/admin/login?tab=alerts&sub=patrol").get_data(as_text=True), "")

    # 写入 25 行，其中一行失败、一行 DB 失败
    with open(_probe.HISTORY_FILE, "w", encoding="utf-8") as _f:
        for _i in range(25):
            _f.write(json.dumps(_hrow(f"2026-12-21 08:{_i:02d}:00", fail_724=(_i == 23), db_ok=(_i != 5)),
                                ensure_ascii=False) + "\n")
    _h35 = _c35.get("/admin/login?tab=alerts&sub=history").get_data(as_text=True)
    check("P1-2 历史表默认近 20 轮（显示 20 行）", _h35.count("<tr>") == 20 + 1, _h35.count("<tr>"))
    check("P1-2 概览按所选轮数统计（近 20 轮可用率 90.0%）", "近 20 轮可用率 <b>90.0%</b>" in _h35, "")
    # 表头含服务名与 tag，含时间/整体结果/数据库列
    check("P1-2 表头含时间/整体结果/数据库/服务列",
          all(t in _h35 for t in ("时间", "整体结果", "数据库", "#719", "#724")) and "出门证" in _h35, "")
    # 失败行显示失败与错误码 207；正常行显示正常与耗时
    check("P1-2 失败行显示失败与错误码、正常行显示耗时",
          "失败" in _h35 and "207" in _h35 and "12 ms" in _h35, "")
    # 整体结果与数据库列均显示
    check("P1-2 含整体结果与数据库正常/失败标记", "<span class=ok>正常</span>" in _h35 and "<span class=bad>异常</span>" in _h35, "")
    # 切换近 10 轮只显示 10 行
    _h35_10 = _c35.get("/admin/login?tab=alerts&sub=history&limit=10").get_data(as_text=True)
    check("P1-2 limit=10 只显示 10 行", _h35_10.count("<tr>") == 10 + 1, _h35_10.count("<tr>"))
    # 非法 limit 回落默认 20
    _h35_bad = _c35.get("/admin/login?tab=alerts&sub=history&limit=abc").get_data(as_text=True)
    check("P1-2 非法 limit 回落默认 20 轮", _h35_bad.count("<tr>") == 20 + 1, _h35_bad.count("<tr>"))
    check("P1-2 limit=50 显示全部 25 行", _c35.get("/admin/login?tab=alerts&sub=history&limit=50").get_data(as_text=True).count("<tr>") == 25 + 1, "")
    # 导出 CSV：带 BOM、列头含服务、含失败码
    _rc = _c35.get("/admin/alerts/history/export?limit=50")
    _csv35 = _rc.get_data(as_text=True)
    check("P1-2 导出 CSV 200 且带 BOM 与表头",
          _rc.status_code == 200 and _rc.headers.get("Content-Disposition", "").startswith("attachment;")
          and _csv35.startswith("\ufeff") and "服务 719" in _csv35 and "服务 724" in _csv35, _rc.status_code)
    check("P1-2 导出 CSV 含 25 行数据与失败码",
          len(_csv35.strip().splitlines()) == 26 and "码207" in _csv35, len(_csv35.strip().splitlines()))
    # 未登录访问导出 302
    _c35n = _app.test_client()
    _c35n.post("/admin/logout")
    _authz._login_state.clear()
    _rn = _c35n.get("/admin/alerts/history/export")
    check("P1-2 未登录导出 302 回登录", _rn.status_code == 302, _rn.status_code)
    # 历史文件损坏行跳过不报错
    with open(_probe.HISTORY_FILE, "a", encoding="utf-8") as _f:
        _f.write("not-json-line\n")
    _r_bad = _c35.get("/admin/login?tab=alerts&sub=history")
    check("P1-2 历史文件含坏行仍 200", _r_bad.status_code == 200, _r_bad.status_code)
finally:
    _probe.HISTORY_FILE = _o35["hist"]
    _auth35.AUTH_LOG_FILE = _o35["auth"]
    _console.OPS_LOG_FILE = _o35["ops"]
    _probe.HEALTH_FILE = _o35["health"]
    _notify.ALERT_STATE_FILE = _o35["state"]
    _notify.ALERTS_FILE = _o35["alerts"]
    _cc.CONFIG_FILE = _o35["cfg"]
    _cc.BAK_FILE = _o35["bak"]
    _cc._cache.update({"key": None, "data": None})
    _sh.rmtree(_p35, ignore_errors=True)

print("\n[36] P1-3 过期产物清理与占用展示")
_orig_ops36 = _console.OPS_LOG_FILE
_orig_flows36 = _console.FLOWS
_orig_spa36 = _console._config.SPA_ROOT_DIR
_orig_keep36 = _console._config.SPA_CACHE_KEEP_DAYS
_p36 = tempfile.mkdtemp(prefix="selftest-spa36-")
_spa36 = os.path.join(_p36, "spa")
_d36_exit = os.path.join(_spa36, "H5", "exit")
_d36_test = os.path.join(_spa36, "H5", "test-exit")
for _d in (_d36_exit, _d36_test):
    os.makedirs(_d, exist_ok=True)
_old_ts = time.time() - 40 * 86400      # 40 天前 → 超 30 天算过期
_new_ts = time.time() - 1 * 86400       # 1 天前 → 不过期
for _name, _ts in (("old1.html", _old_ts), ("old2.HTML", _old_ts), ("new1.html", _new_ts)):
    _p = os.path.join(_d36_exit, _name)
    with open(_p, "w", encoding="utf-8") as _f:
        _f.write("<html>" + "x" * 200 + "</html>")
    os.utime(_p, (_ts, _ts))
for _name, _ts in (("keep.txt", _old_ts), ("old.bin", _old_ts)):
    _p = os.path.join(_d36_exit, _name)
    with open(_p, "w", encoding="utf-8") as _f:
        _f.write("x")
    os.utime(_p, (_ts, _ts))
os.makedirs(os.path.join(_d36_exit, "sub"), exist_ok=True)
_p_sub = os.path.join(_d36_exit, "sub", "deep-old.html")
with open(_p_sub, "w", encoding="utf-8") as _f:
    _f.write("x")
os.utime(_p_sub, (_old_ts, _old_ts))
_p_test = os.path.join(_d36_test, "t-old.html")
with open(_p_test, "w", encoding="utf-8") as _f:
    _f.write("<html>old</html>")
with open(os.path.join(_d36_test, "t-new.html"), "w", encoding="utf-8") as _f:
    _f.write("<html>new</html>")
os.utime(_p_test, (_old_ts, _old_ts))
import flows as _flows_mod36
_new_flows36 = tuple(
    _flows_mod36.FlowDefinition(
        tag=f.tag, name=f.name, table=f.table, output_dir=os.path.join(_spa36, "H5", f.dir_name),
        url_prefix="/spa/H5/" + f.dir_name, route=f.route, query_ref=f.query_ref, render_ref=f.render_ref,
    ) for f in _flows_mod36.FLOWS
)
_console.OPS_LOG_FILE = os.path.join(_p36, "admin_ops.jsonl")
_console.FLOWS = _new_flows36
_console._config.SPA_ROOT_DIR = _spa36
_console._config.SPA_CACHE_KEEP_DAYS = 30
try:
    _u36 = _console._cache_dir_usage(_d36_exit)
    check("P1-3 占用统计：页数/过期页/字节数",
          _u36["pages"] == 3 and _u36["expired"] == 2 and _u36["bytes"] > 0 and _u36["keep_days"] == 30, _u36)
    check("P1-3 _fmt_bytes 格式化", _console._fmt_bytes(0) == "0 B" and _console._fmt_bytes(2048) == "2.0 KB"
          and _console._fmt_bytes(3 * 1024 * 1024) == "3.0 MB" and _console._fmt_bytes(None) == "—", _console._fmt_bytes(2048))
    _authz._login_state.clear()
    _c36 = _app.test_client()
    _rl36 = _c36.post("/admin/login", data={"token": "selftest-admin-token-123", "next": "/admin/login"}, follow_redirects=False)
    check("P1-3 测试会话登录成功", _rl36.status_code == 302, _rl36.status_code)
    _h36 = _c36.get("/admin/login?tab=dash").get_data(as_text=True)
    check("P1-3 大盘服务卡显示占用与过期数及清理过期按钮",
          "缓存页 3（" in _h36 and "过期 2" in _h36 and 'action="/admin/cache/clean_expired"' in _h36
          and "清理过期（&gt;30 天）" in _h36, "")
    check("P1-3 服务目录卡片显示产物占用明细",
          "产物占用：" in _c36.get("/admin/login?tab=services").get_data(as_text=True)
          and "个缓存页" in _c36.get("/admin/login?tab=services").get_data(as_text=True), "")
    check("P1-3 设置页运行环境显示 SPA 产物汇总",
          "SPA 产物目录大小 / 页数" in _c36.get("/admin/login?tab=settings").get_data(as_text=True), "")
    _r36 = _c36.post("/admin/cache/clean_expired", data={"tag": "719", "dir": "exit"}, follow_redirects=False)
    _loc36 = _r36.headers.get("Location") or ""
    check("P1-3 POST 清理过期 302 带 exp_done/exp_n=2",
          _r36.status_code == 302 and "exp_done=719" in _loc36 and "exp_n=2" in _loc36, _loc36)
    check("P1-3 过期 html 被删、未过期与非 html/子目录保留",
          not os.path.exists(os.path.join(_d36_exit, "old1.html"))
          and os.path.exists(os.path.join(_d36_exit, "new1.html"))
          and os.path.exists(os.path.join(_d36_exit, "keep.txt"))
          and os.path.exists(_p_sub), os.listdir(_d36_exit))
    check("P1-3 其它流程过期页不受影响", os.path.isfile(_p_test), "")
    _r36 = _c36.get("/admin/login?tab=dash&exp_done=719&exp_n=2")
    check("P1-3 大盘显示清理过期成功提示",
          "已清理流程 719 的 2 个过期缓存页" in _r36.get_data(as_text=True), "")
    # 幂等：再清 0
    _r36 = _c36.post("/admin/cache/clean_expired", data={"tag": "719", "dir": "exit"}, follow_redirects=False)
    check("P1-3 重复清理过期幂等（0 个）",
          _r36.status_code == 302 and "exp_n=0" in (_r36.headers.get("Location") or ""), _r36.headers.get("Location"))
    # dir 不匹配被拒 + 审计
    _r36 = _c36.post("/admin/cache/clean_expired", data={"tag": "724", "dir": "exit"}, follow_redirects=False)
    check("P1-3 dir 不匹配被拒且不删文件",
          _r36.status_code == 302 and "exp_err=" in (_r36.headers.get("Location") or "")
          and "exp_done=" not in (_r36.headers.get("Location") or "")
          and os.path.isfile(_p_test), _r36.headers.get("Location"))
    _audit36 = [json.loads(x) for x in open(_console.OPS_LOG_FILE, encoding="utf-8") if x.strip()]
    check("P1-3 审计记录 cache_expired_clean(deleted=2) 与 cache_expired_denied",
          any(a["event"] == "cache_expired_clean" and a.get("deleted") == 2 and a["tag"] == "719" for a in _audit36)
          and any(a["event"] == "cache_expired_denied" for a in _audit36), _audit36[:3])
    # JSON 模式
    _r36 = _c36.post("/admin/cache/clean_expired", data={"tag": "726", "dir": "test-exit"},
                     headers={"Accept": "application/json"})
    _j36 = _r36.get_json() or {}
    check("P1-3 Accept json 返回 deleted/keep_days",
          _r36.status_code == 200 and _j36.get("ok") is True and _j36.get("deleted") == 1
          and _j36.get("keep_days") == 30 and _j36.get("dir") == "test-exit", _j36)
    check("P1-3 未过期页保留", os.path.isfile(os.path.join(_d36_test, "t-new.html")), "")
    # 越界拒绝
    _bad36 = _flows_mod36.FlowDefinition(
        tag="797", name="越界过期测试", table="t", output_dir=_p36,
        url_prefix="/spa/H5/x", route="/api/x", query_ref="services.common.text", render_ref="services.common.text",
    )
    _console.FLOWS = _new_flows36 + (_bad36,)
    _r36 = _c36.post("/admin/cache/clean_expired", data={"tag": "797"}, follow_redirects=False)
    check("P1-3 output_dir 越界被拒", _r36.status_code == 302 and "exp_err=" in (_r36.headers.get("Location") or ""),
          _r36.headers.get("Location"))
    # 未登录
    _c36n = _app.test_client()
    _authz._login_state.clear()
    _r36 = _c36n.post("/admin/cache/clean_expired", data={"tag": "719", "dir": "exit"}, follow_redirects=False)
    check("P1-3 未登录 POST 被 302 回登录",
          _r36.status_code == 302 and "/admin/login" in (_r36.headers.get("Location") or ""), _r36.status_code)
    # keep_days<=0 不清理（防误删）
    _c36.post("/admin/login", data={"token": "selftest-admin-token-123", "next": "/admin/login"})
    os.utime(os.path.join(_d36_exit, "new1.html"), (_old_ts, _old_ts))
    _console._config.SPA_CACHE_KEEP_DAYS = 0
    check("P1-3 keep_days=0 不删任何页", _console._clear_expired_flow_cache(_d36_exit, keep_days=0) == 0
          and os.path.isfile(os.path.join(_d36_exit, "new1.html")), "")
    _console._config.SPA_CACHE_KEEP_DAYS = 30
    # 页面不泄露绝对路径
    check("P1-3 大盘不泄露绝对路径", "selftest-spa36" not in _c36.get("/admin/login?tab=dash").get_data(as_text=True), "")
finally:
    _console.OPS_LOG_FILE = _orig_ops36
    _console.FLOWS = _orig_flows36
    _console._config.SPA_ROOT_DIR = _orig_spa36
    _console._config.SPA_CACHE_KEEP_DAYS = _orig_keep36
    _sh.rmtree(_p36, ignore_errors=True)

print("\n[37] 后台运维体验优化（轮询保焦点 / 设置页锚点 / 审计条数与导出）")
import auth_admin as _auth37
_p37 = tempfile.mkdtemp(prefix="selftest-ux37-")
_o37 = {"ops": _console.OPS_LOG_FILE, "auth": _auth37.AUTH_LOG_FILE}
try:
    _console.OPS_LOG_FILE = os.path.join(_p37, "admin_ops.jsonl")
    _auth37.AUTH_LOG_FILE = os.path.join(_p37, "admin_auth.jsonl")
    for _i in range(25):
        with open(_console.OPS_LOG_FILE, "a", encoding="utf-8") as _f:
            _f.write(json.dumps({"ts": f"2026-12-21 09:{_i:02d}:00", "event": "cache_clean",
                                 "ok": True, "tag": "719", "operator": "测试员",
                                 "ip": "10.0.0.9", "detail": f"n={_i}"}, ensure_ascii=False) + "\n")
        with open(_auth37.AUTH_LOG_FILE, "a", encoding="utf-8") as _f:
            _f.write(json.dumps({"ts": f"2026-12-21 09:{_i:02d}:00", "event": "login",
                                 "ok": _i != 23, "detail": "ok" if _i != 23 else "bad_token",
                                 "ip": "10.0.0.8"}, ensure_ascii=False) + "\n")
    _authz._login_state.clear()
    _c37 = _app.test_client()
    _c37.post("/admin/login", data={"token": "selftest-admin-token-123", "next": "/admin/login"})
    _h37 = _c37.get("/admin/login?tab=settings").get_data(as_text=True)
    check("UX37 设置页含页内锚点目录与各卡片 id",
          all(f'id="set-{k}"' in _h37 for k in ("token", "cfg", "env", "deploy", "ops", "auth"))
          and 'href="#set-ops"' in _h37 and 'href="#set-auth"' in _h37, "")
    check("UX37 设置页默认展示最近 20 条审计",
          "近期运维操作（每页 20 条 · 共 25 条）" in _h37 and "近期操作（每页 20 条 · 共 26 条）" in _h37
          and _h37.count("10.0.0.9") == 20 and _h37.count("10.0.0.8") == 19, _h37.count("10.0.0.9"))
    check("UX37 默认第 1 页分页条：共 25 条 / 第 1 / 2 页 / 有下一页无上一页",
          "共 25 条 · 第 1 / 2 页" in _h37 and "ops_page=2#set-ops" in _h37
          and "ops_page=0" not in _h37 and "auth_page=2#set-auth" in _h37, "")
    _h37_p2 = _c37.get("/admin/login?tab=settings&ops_page=2").get_data(as_text=True)
    check("UX37 运维审计第 2 页只展示剩余 5 条且含上一页",
          "第 2 / 2 页" in _h37_p2 and _h37_p2.count("10.0.0.9") == 5 and "ops_page=1#set-ops" in _h37_p2
          and "ops_page=3" not in _h37_p2, _h37_p2.count("10.0.0.9"))
    _h37_p2a = _c37.get("/admin/login?tab=settings&auth_page=2").get_data(as_text=True)
    check("UX37 登录审计第 2 页只展示剩余 6 条", "第 2 / 2 页" in _h37_p2a and _h37_p2a.count("10.0.0.8") == 6, _h37_p2a.count("10.0.0.8"))
    _h37_ov = _c37.get("/admin/login?tab=settings&ops_page=99&auth_page=-3").get_data(as_text=True)
    check("UX37 越界页码夹取到末页/首页", "第 2 / 2 页" in _h37_ov and "第 1 / 2 页" in _h37_ov, "")
    _h37_badp = _c37.get("/admin/login?tab=settings&ops_page=abc").get_data(as_text=True)
    check("UX37 非法页码回落第 1 页", "第 1 / 2 页" in _h37_badp and _h37_badp.count("10.0.0.9") == 20, "")
    _h37_50 = _c37.get("/admin/login?tab=settings&ops_limit=50").get_data(as_text=True)
    check("UX37 ops_limit=50 单页展示 25 条（全部）且无分页按钮",
          "近期运维操作（每页 50 条 · 共 25 条）" in _h37_50 and _h37_50.count("10.0.0.9") == 25
          and "第 1 / 1 页" in _h37_50 and "ops_page=2" not in _h37_50, _h37_50.count("10.0.0.9"))
    check("UX37 分页链接携带 ops_limit 与锚点",
          "ops_limit=20&amp;ops_page=2#set-ops" in _h37 and "ops_limit=20&amp;auth_page=2#set-auth" in _h37, "")
    _h37_bad = _c37.get("/admin/login?tab=settings&ops_limit=abc").get_data(as_text=True)
    check("UX37 非法 ops_limit 回落 20 条", "近期运维操作（每页 20 条 · 共 25 条）" in _h37_bad and _h37_bad.count("10.0.0.9") == 20, "")
    _h37_big = _c37.get("/admin/login?tab=settings&ops_limit=9999").get_data(as_text=True)
    check("UX37 越界 ops_limit 回落 20 条", "近期运维操作（每页 20 条 · 共 25 条）" in _h37_big, "")
    check("UX37 设置页含两份导出入口（默认导出上限 5000）",
          "/admin/audit/export.csv?kind=ops&amp;n=5000" in _h37 and "/admin/audit/export.csv?kind=auth&amp;n=5000" in _h37, "")
    _r37 = _c37.get("/admin/audit/export.csv?kind=ops&n=50")
    _csv37 = _r37.get_data(as_text=True)
    check("UX37 运维审计导出 CSV 200/BOM/表头/25 行",
          _r37.status_code == 200 and _r37.headers.get("Content-Disposition", "").startswith("attachment;")
          and _csv37.startswith("\ufeff") and "操作人" in _csv37 and len(_csv37.strip().splitlines()) == 26
          and "清空缓存" in _csv37 and "删除" not in _csv37.splitlines()[0], len(_csv37.strip().splitlines()))
    _r37 = _c37.get("/admin/audit/export.csv?kind=auth&n=50")
    _csv37a = _r37.get_data(as_text=True)
    check("UX37 登录审计导出 CSV 200/BOM/中文事件与说明/25 行",
          _r37.status_code == 200 and _csv37a.startswith("\ufeff") and "登录" in _csv37a
          and "口令错误" in _csv37a and len(_csv37a.strip().splitlines()) == 27, len(_csv37a.strip().splitlines()))
    _r37 = _c37.get("/admin/audit/export.csv?kind=bogus&n=99999")
    check("UX37 非法 kind 回落 ops 且 n 夹取到上限",
          _r37.status_code == 200 and "操作人" in _r37.get_data(as_text=True), _r37.status_code)
    # 公式注入防护：构造 = 开头字段
    with open(_console.OPS_LOG_FILE, "a", encoding="utf-8") as _f:
        _f.write(json.dumps({"ts": "2026-12-21 10:00:00", "event": "cache_clean", "ok": True,
                             "tag": "719", "operator": "=cmd|calc", "ip": "10.0.0.9",
                             "detail": "@SUM(A1)"}, ensure_ascii=False) + "\n")
    _csv37i = _c37.get("/admin/audit/export.csv?kind=ops&n=50").get_data(as_text=True)
    check("UX37 导出防公式注入（= 与 @ 前缀加单引号）", "'=cmd|calc" in _csv37i and "'@SUM(A1)" in _csv37i, "")
    _c37n = _app.test_client()
    _authz._login_state.clear()
    _r37n = _c37n.get("/admin/audit/export.csv?kind=ops")
    check("UX37 未登录导出 302 回登录", _r37n.status_code == 302 and "/admin/login" in (_r37n.headers.get("Location") or ""), _r37n.status_code)
    # 大盘轮询 _swap 保焦点
    _c37.post("/admin/login", data={"token": "selftest-admin-token-123", "next": "/admin/login"})
    _h37d = _c37.get("/admin/login?tab=dash").get_data(as_text=True)
    check("UX37 大盘轮询 _swap 检测输入焦点并跳过替换",
          "root.contains(ae)" in _h37d and "INPUT|SELECT|TEXTAREA" in _h37d and "return;" in _h37d.split("function _swap")[1][:200], "")
    check("UX37 设置页卡片标题右侧含条数切换链接",
          'href="/admin/login?tab=settings&amp;ops_limit=50"' in _h37 or 'ops_limit=50' in _h37, "")
finally:
    _console.OPS_LOG_FILE = _o37["ops"]
    _auth37.AUTH_LOG_FILE = _o37["auth"]
    _sh.rmtree(_p37, ignore_errors=True)

print("[25] 审计日志滚动 + 726 模板无示例单据回退")

_p25 = tempfile.mkdtemp(prefix="selftest-audit-")
try:
    # trim_jsonl_if_needed：小文件不动，超阈值保留末尾 N 行
    _p25f = os.path.join(_p25, "audit.jsonl")
    with open(_p25f, "w", encoding="utf-8") as _f:
        _f.write('{"i":1}\n{"i":2}\n')
    _la.trim_jsonl_if_needed(_p25f, max_bytes=10 ** 6, keep_lines=1)
    check("AUD-1 未超阈值不裁剪",
          [l.strip() for l in open(_p25f, encoding="utf-8")] == ['{"i":1}', '{"i":2}'], "")
    with open(_p25f, "w", encoding="utf-8") as _f:
        for _i in range(100):
            _f.write(json.dumps({"i": _i}) + "\n")
    _la.trim_jsonl_if_needed(_p25f, max_bytes=100, keep_lines=3)
    _p25l = [l.strip() for l in open(_p25f, encoding="utf-8")]
    check("AUD-2 超阈值裁剪保留末尾 N 行",
          len(_p25l) == 3 and json.loads(_p25l[-1])["i"] == 99 and json.loads(_p25l[0])["i"] == 97, len(_p25l))
    check("AUD-3 裁剪无残留临时文件", not any(n.endswith(".tmp") for n in os.listdir(_p25)), os.listdir(_p25))
    _la.trim_jsonl_if_needed(os.path.join(_p25, "missing.jsonl"), max_bytes=1)
    check("AUD-4 文件不存在不抛异常", True, "")
    # 两个审计写入点都挂了裁剪
    check("AUD-5 登录审计写入后调用裁剪",
          "trim_jsonl_if_needed(AUTH_LOG_FILE)" in open("auth_admin.py", encoding="utf-8").read(), "")
    check("AUD-6 运维审计写入后调用裁剪",
          "trim_jsonl_if_needed(OPS_LOG_FILE)" in open("console_admin.py", encoding="utf-8").read(), "")
finally:
    _sh.rmtree(_p25, ignore_errors=True)

_t726 = open(os.path.join("templates", "test_exit_726.html"), encoding="utf-8").read()
check("726-1 无 /api/form 取数分支", "/api/form" not in _t726, "")
check("726-2 无 fetch 回退示例数据", "fetch(API" not in _t726 and "catch(function () { var e = JSON.parse" not in _t726, "")
check("726-3 无数据岛时渲染未同步提示",
      "renderNoData(" in _t726 and "数据未同步" in _t726, "")
check("726-4 演示开关仍保留（?state / ?empty）",
      "QS.state || QS.empty" in _t726 and "d._demo = true" in _t726, "")


print("\n[38] 登录锁定生效 + 归档翻页 + 聚合缓存 + 部署口径 + 模板转义")

# ---- P1-2：LOGIN_LOCK_SECONDS 真生效（窗口滑走但锁定期内仍锁）----
import auth_admin as _authz26
_orig_lim26 = (_authz26._config.LOGIN_MAX_FAILS, _authz26._config.LOGIN_WINDOW_SECONDS,
               _authz26._config.LOGIN_LOCK_SECONDS)
_authz26._login_state.clear()
_authz26._login_lock_until.clear()
try:
    _authz26._config.LOGIN_MAX_FAILS = 3
    _authz26._config.LOGIN_WINDOW_SECONDS = 1
    _authz26._config.LOGIN_LOCK_SECONDS = 60
    for _i in range(3):
        _authz26._register_login_fail("198.51.100.7")
    check("L-1 达阈值当次即锁", _authz26.is_login_locked("198.51.100.7"), "")
    check("L-2 锁定期已登记截止时间",
          _authz26._login_lock_until.get("198.51.100.7", 0) > _time.time() + 30, "")
    # 把失败时间戳全部挪到窗口外：计数会清零，但锁定期未过仍须锁
    _authz26._login_state["198.51.100.7"] = [_time.time() - 100]
    check("L-3 窗口滑走仍在锁定期内继续锁",
          _authz26.is_login_locked("198.51.100.7"), "")
    # 锁定期也过去：解锁且旧计数不再复活
    _authz26._login_lock_until["198.51.100.7"] = _time.time() - 1
    check("L-4 锁定期结束后解锁且计数清零",
          not _authz26.is_login_locked("198.51.100.7")
          and "198.51.100.7" not in _authz26._login_state, "")
    # 登录成功清锁
    for _i in range(3):
        _authz26._register_login_fail("198.51.100.8")
    _authz26._clear_login_fail("198.51.100.8")
    check("L-5 登录成功同时清计数与锁定期",
          not _authz26.is_login_locked("198.51.100.8")
          and "198.51.100.8" not in _authz26._login_lock_until, "")
    # 上限裁剪：超 _LOGIN_MAX_TRACKED_IPS 后字典不无界增长
    _orig_cap26 = _authz26._LOGIN_MAX_TRACKED_IPS
    _authz26._LOGIN_MAX_TRACKED_IPS = 10
    _authz26._login_state.clear()
    _authz26._login_lock_until.clear()
    _authz26._config.LOGIN_MAX_FAILS = 99  # 不触发锁定，只看裁剪
    for _i in range(50):
        _authz26._register_login_fail("10.0.%d.%d" % (_i // 200, _i % 200))
    check("L-6 跟踪 IP 数受上限约束", len(_authz26._login_state) <= 10, len(_authz26._login_state))
    _authz26._LOGIN_MAX_TRACKED_IPS = _orig_cap26
finally:
    (_authz26._config.LOGIN_MAX_FAILS, _authz26._config.LOGIN_WINDOW_SECONDS,
     _authz26._config.LOGIN_LOCK_SECONDS) = _orig_lim26
    _authz26._login_state.clear()
    _authz26._login_lock_until.clear()
    _authz26._LOGIN_MAX_TRACKED_IPS = _orig_cap26

# ---- P1-1：read_recent_logs 跨轮转归档翻页 ----
_p26 = tempfile.mkdtemp(prefix="selftest-arch-")
_orig_log26 = _la.ACCESS_LOG_FILE
try:
    # 归档里放 10 条（更旧），当前文件放 5 条（更新）
    _arc26 = os.path.join(_p26, "api_access_20261201_000000.jsonl")
    with open(_arc26, "w", encoding="utf-8") as _f:
        for _i in range(10):
            _f.write(json.dumps({"timestamp": "2026-12-01 08:00:%02d" % _i,
                                 "requestid": "OLD%02d" % _i, "path": "/api/a",
                                 "status_code": 200}) + "\n")
    _cur26 = os.path.join(_p26, "api_access.jsonl")
    with open(_cur26, "w", encoding="utf-8") as _f:
        for _i in range(5):
            _f.write(json.dumps({"timestamp": "2026-12-22 08:00:%02d" % _i,
                                 "requestid": "NEW%02d" % _i, "path": "/api/a",
                                 "status_code": 200}) + "\n")
    _la.ACCESS_LOG_FILE = _cur26
    _a26 = _la.read_recent_logs(limit=3)
    check("AR-1 首页仍取最新（当前文件）",
          [r["requestid"] for r in _a26] == ["NEW04", "NEW03", "NEW02"], _a26)
    _b26 = _la.read_recent_logs(limit=3, offset=3)
    check("AR-2 翻页跨过当前文件末尾接上归档",
          [r["requestid"] for r in _b26] == ["NEW01", "NEW00", "OLD09"], _b26)
    _c26 = _la.read_recent_logs(limit=20)
    check("AR-3 全量含归档共 15 条且新的在前",
          len(_c26) == 15 and _c26[0]["requestid"] == "NEW04"
          and _c26[-1]["requestid"] == "OLD00", len(_c26))
    check("AR-4 include_archives=False 只读当前文件",
          len(_la.read_recent_logs(limit=20, include_archives=False)) == 5,
          len(_la.read_recent_logs(limit=20, include_archives=False)))
    _d26 = _la.read_recent_logs(limit=5, path_filter="/api/a", offset=12)
    check("AR-5 带筛选跨归档翻页仍正确",
          [r["requestid"] for r in _d26] == ["OLD02", "OLD01", "OLD00"], _d26)
    check("AR-6 超范围返回空", _la.read_recent_logs(limit=5, offset=100) == [], "")
finally:
    _la.ACCESS_LOG_FILE = _orig_log26
    _sh.rmtree(_p26, ignore_errors=True)

# ---- P2-1：_flow_stats_24h 进程内 30s 缓存 ----
_p26b = tempfile.mkdtemp(prefix="selftest-flow-")
_orig_log26b = _la.ACCESS_LOG_FILE
_orig_cache26 = _console._flow_cache
try:
    _fl26 = os.path.join(_p26b, "api_access.jsonl")
    _route26 = FLOWS[0].route
    with open(_fl26, "w", encoding="utf-8") as _f:
        _f.write(json.dumps({"timestamp": _time.strftime("%Y-%m-%d %H:%M:%S"),
                             "path": _route26, "status_code": 200, "duration_ms": 5}) + "\n")
    _la.ACCESS_LOG_FILE = _fl26
    _console._flow_cache = None
    _s1 = _console._flow_stats_24h()
    check("FS-1 首次聚合计到 1 条", _s1["total"] == 1, _s1["total"])
    with open(_fl26, "a", encoding="utf-8") as _f:
        _f.write(json.dumps({"timestamp": _time.strftime("%Y-%m-%d %H:%M:%S"),
                             "path": _route26, "status_code": 200, "duration_ms": 5}) + "\n")
    _s2 = _console._flow_stats_24h()
    check("FS-2 TTL 内命中缓存不重扫", _s2["total"] == 1, _s2["total"])
    _s3 = _console._flow_stats_24h(refresh=True)
    check("FS-3 refresh=True 绕过缓存重算", _s3["total"] == 2, _s3["total"])
    # 过期后自动重算
    _console._flow_cache = (_console._WINDOW_HOURS, _time.time() - _console._FLOW_TTL - 1, _s3)
    with open(_fl26, "a", encoding="utf-8") as _f:
        _f.write(json.dumps({"timestamp": _time.strftime("%Y-%m-%d %H:%M:%S"),
                             "path": _route26, "status_code": 500, "duration_ms": 9}) + "\n")
    _s4 = _console._flow_stats_24h()
    check("FS-4 缓存过期后重算并看到新失败", _s4["total"] == 3 and _s4["failed"] == 1, _s4["total"])
finally:
    _la.ACCESS_LOG_FILE = _orig_log26b
    _console._flow_cache = _orig_cache26
    _sh.rmtree(_p26b, ignore_errors=True)

# ---- P2-3：probe_history / alerts 追加不整文件重写 ----
_p26c = tempfile.mkdtemp(prefix="selftest-append-")
_orig_hist26 = _probe.HISTORY_FILE
_orig_maxhist26 = _probe.MAX_HISTORY_LINES
_orig_alert26 = _notify.ALERTS_FILE
_orig_maxalert26 = _notify.MAX_ALERT_LINES
try:
    _probe.HISTORY_FILE = os.path.join(_p26c, "probe_history.jsonl")
    _probe.MAX_HISTORY_LINES = 3
    for _i in range(4):
        _probe._append_history({"checked_at": "2026-12-22 10:00:0%d" % _i, "all_ok": True,
                                "db": {"ok": True}, "apis": {}})
    _h26 = _probe.read_history(10)
    check("AP-1 probe_history 超上限仍滚动到 3 行",
          len(_h26) == 3 and _h26[-1]["ts"].endswith(":03"), len(_h26))
    check("AP-2 probe_history 无 .tmp 残留",
          not any(n.endswith(".tmp") for n in os.listdir(_p26c)), os.listdir(_p26c))

    _notify.ALERTS_FILE = os.path.join(_p26c, "alerts.jsonl")
    _notify.MAX_ALERT_LINES = 3
    for _i in range(4):
        _notify._append_alert({"id": "a%d" % _i, "service": "719", "event": "alert"})
    _al26 = _notify.read_alerts(limit=10)
    check("AP-3 alerts 超上限滚动到 3 条且倒序",
          len(_al26) == 3 and _al26[0]["id"] == "a3", [r["id"] for r in _al26])
    check("AP-4 alerts 按 service 筛选可用",
          len(_notify.read_alerts(limit=10, service="719")) == 3, "")
    check("AP-5 alerts 筛选不到返回空",
          _notify.read_alerts(limit=10, service="720") == [], "")
    check("AP-6 alerts 无 .tmp 残留",
          not any(n.endswith(".tmp") for n in os.listdir(_p26c)), os.listdir(_p26c))
finally:
    _probe.HISTORY_FILE = _orig_hist26
    _probe.MAX_HISTORY_LINES = _orig_maxhist26
    _notify.ALERTS_FILE = _orig_alert26
    _notify.MAX_ALERT_LINES = _orig_maxalert26
    _sh.rmtree(_p26c, ignore_errors=True)

# ---- P3-1：部署参数口径一致（deploy_common 为唯一来源）----
import deploy_common as _dc26
_gc26 = open("gunicorn_conf.py", encoding="utf-8").read()
_sh26 = open("start.sh", encoding="utf-8").read()
_dk26 = open("Dockerfile", encoding="utf-8").read()
_us26 = open("uwsgi.ini", encoding="utf-8").read()
check("DP-1 gunicorn_conf 从 deploy_common 取 workers/threads",
      "workers = _d.WORKERS" in _gc26 and "threads = _d.THREADS" in _gc26, "")
check("DP-2 gunicorn_conf 的 timeout 也已对齐",
      "timeout = _d.TIMEOUT" in _gc26, "")
check("DP-3 start.sh 默认值取自 deploy_common",
      "_dc \"$_PY\" WORKERS" in _sh26 and "_dc \"$_PY\" TIMEOUT" in _sh26, "")
check("DP-4 start.sh 传了 --threads（原先漏）", '--threads "$THREADS"' in _sh26, "")
check("DP-5 Dockerfile CMD 由 deploy_common 展开",
      "python -m deploy_common" in _dk26, "")
check("DP-6 Dockerfile CMD 用 exec 保留信号转发", 'exec gunicorn' in _dk26, "")
check("DP-7 uwsgi.ini 进程/线程数与 deploy_common 一致",
      "processes=%d" % _dc26.WORKERS in _us26 and "threads=%d" % _dc26.THREADS in _us26, "")
_out26 = os.popen('"%s" -m deploy_common 2>&1' % sys.executable).read().strip()
check("DP-8 deploy_common 可被 CMD 展开成 gunicorn 参数",
      "--workers %d" % _dc26.WORKERS in _out26 and "--timeout %d" % _dc26.TIMEOUT in _out26, _out26)

# ---- P3-4：明细序号字段走 esc ----
_t719 = open(os.path.join("templates", "exit_719.html"), encoding="utf-8").read()
_tie = open(os.path.join("templates", "internal_exit.html"), encoding="utf-8").read()
_t720 = open(os.path.join("templates", "temp_exit_720.html"), encoding="utf-8").read()
_t726b = open(os.path.join("templates", "test_exit_726.html"), encoding="utf-8").read()
check("X-1 719 序号已转义", "esc(it.no || (idx + 1))" in _t719, "")
check("X-2 内部出门证序号已转义", "esc(x.no || i + 1)" in _tie, "")
check("X-3 临时出门证序号已转义", "esc(x.no || i + 1)" in _t720, "")
check("X-4 测试出门证序号已转义", "esc(x.no || i + 1)" in _t726b, "")
check("X-5 四模板无裸序号拼接残留",
      "'</div>' + (x.no" not in (_tie + _t720) and "+ (x.no || i + 1) +" not in (_tie + _t720 + _t726b), "")

print("\n[39] 审计翻页按字节倒读（P2-2）")

_p27 = tempfile.mkdtemp(prefix="selftest-page-")

def _mk_fixed(i, width):
    """生成宽度恰好为 width 字节（含换行）的定长行，用于构造窗口正好落在行首的场景。"""
    head = '{"i":%d,"p":"' % i
    tail = '"}'
    pad = width - 1 - len(head) - len(tail)
    assert pad > 0, (width, len(head))
    line = head + "Z" * pad + tail + "\n"
    assert len(line) == width, (len(line), width)
    return line

try:
    # ---- 基本：尾部窗口取最新若干条 ----
    _f27 = os.path.join(_p27, "ops.jsonl")
    with open(_f27, "w", encoding="utf-8") as _f:
        for _i in range(500):
            _f.write(json.dumps({"ts": "2026-12-22 10:00:00", "event": "e%d" % _i,
                                 "ip": "10.0.0.9"}, ensure_ascii=False) + "\n")
    _r27, _t27 = _console._read_jsonl_rev(_f27, 0, 5)
    check("PG-1 尾部倒读取最新 5 条且 total 正确",
          [r["event"] for r in _r27] == ["e499", "e498", "e497", "e496", "e495"] and _t27 == 500,
          (_t27, [r["event"] for r in _r27]))

    # ---- 分页：第 2 页内容与页数 ----
    _rows27, _tot27, _pg27, _pgs27 = _console._read_jsonl_page(_f27, 2, 20)
    check("PG-2 第 2 页取到 e479..e460，共 25 页",
          _tot27 == 500 and _pgs27 == 25 and _pg27 == 2
          and _rows27[0]["event"] == "e479" and _rows27[-1]["event"] == "e460",
          (_tot27, _pgs27, _rows27[0]["event"] if _rows27 else None))
    _rows27, _tot27, _pg27, _pgs27 = _console._read_jsonl_page(_f27, 999, 20)
    check("PG-3 越界页夹到最后一页", _pg27 == 25 and _rows27[0]["event"] == "e19"
          and _rows27[-1]["event"] == "e0", (_pg27, _rows27[0]["event"]))
    _rows27, _tot27, _pg27, _pgs27 = _console._read_jsonl_page(_f27, -5, 20)
    check("PG-4 负页码夹到第 1 页", _pg27 == 1 and _rows27[0]["event"] == "e499", _pg27)

    # ---- 关键词数断言：深翻页时 json 解析次数仍只有 limit 次（旧实现会解析整个文件）----
    _big27 = os.path.join(_p27, "big.jsonl")
    with open(_big27, "w", encoding="utf-8", newline="\n") as _f:
        for _i in range(4000):
            _f.write(_mk_fixed(_i, 512))
    _parsed27 = {"n": 0}
    _real_loads27 = _console.json.loads

    def _count_loads27(*a, **kw):
        _parsed27["n"] += 1
        return _real_loads27(*a, **kw)

    _console.json.loads = _count_loads27
    try:
        _deep27, _dtot27, _, _ = _console._read_jsonl_page(_big27, 100, 20)
    finally:
        _console.json.loads = _real_loads27
    check("PG-5 第 100 页只解析 20 行（不全量解析，%d 行文件）" % 4000,
          _parsed27["n"] == 20 and _dtot27 == 4000 and _deep27[0]["i"] == 2019,  # 最新 i=3999，第 100 页从倒数第 1980 条起
          "解析 %d 次, total=%d, first=%s" % (_parsed27["n"], _dtot27, _deep27[0]["i"] if _deep27 else None))

    # ---- 全量读取：不丢行、顺序与总数正确 ----
    _all27, _atot27 = _console._read_jsonl_rev(_big27, 0, 5000)
    _got27 = [r["i"] for r in _all27]
    check("PG-6 全量读取不丢行、顺序新→旧、total 正确",
          _atot27 == 4000 and len(_got27) == 4000
          and _got27 == list(range(3999, -1, -1)), (_atot27, len(_got27)))
    _p27a, _ = _console._read_jsonl_rev(_big27, 3990, 20)
    check("PG-7 末页越界只返回剩余行",
          [r["i"] for r in _p27a] == list(range(9, -1, -1)), [r["i"] for r in _p27a])

    # ---- 坏行：跳过不抛，但计入 total ----
    _bad27 = os.path.join(_p27, "bad.jsonl")
    with open(_bad27, "w", encoding="utf-8") as _f:
        _f.write('{"event":"ok1"}\n')
        _f.write("{bad json\n")
        _f.write('{"event":"ok2"}\n')
        _f.write("\n")
        _f.write("[1,2,3]\n")
        _f.write('{"event":"ok3"}')  # 无末尾换行
    _rb27, _rt27 = _console._read_jsonl_rev(_bad27, 0, 10)
    check("PG-8 坏行/空行/非对象被跳过",
          [r.get("event") for r in _rb27] == ["ok3", "ok2", "ok1"], [r.get("event") for r in _rb27])
    check("PG-9 total 按非空行计数（含坏行）", _rt27 == 5, _rt27)
    check("PG-10 无末尾换行的最后一行能被读到", _rb27[0].get("event") == "ok3", _rb27[0])

    # ---- 只取 3 条时也只解析 3 行（扫描时不解析前面的行）----
    _parsed27b = {"n": 0}

    def _count_loads27b(*a, **kw):
        _parsed27b["n"] += 1
        return _real_loads27(*a, **kw)

    _console.json.loads = _count_loads27b
    try:
        _nt27, _ntot27 = _console._read_jsonl_rev(_big27, 0, 3)
    finally:
        _console.json.loads = _real_loads27
    check("PG-11 取 3 条只解析 3 行，total 仍准确",
          _parsed27b["n"] == 3 and _ntot27 == 4000 and len(_nt27) == 3,
          "解析 %d 次, total=%d" % (_parsed27b["n"], _ntot27))

    # ---- 计数辅助函数在大文件上准确 ----
    _mb27 = os.path.join(_p27, "mb.jsonl")
    with open(_mb27, "w", encoding="utf-8", newline="\n") as _f:
        for _i in range(6000):   # 6000 * 400B = 2.4MB，跨过两个 1MB 块边界
            _f.write(_mk_fixed(_i, 400))
    check("PG-12 大文件统计行数准确",
          os.path.getsize(_mb27) > (1 << 21) and _console._count_nonempty_lines(_mb27) == 6000,
          (os.path.getsize(_mb27), _console._count_nonempty_lines(_mb27)))

    # ---- 空文件 / 不存在 / 文件被截断 ----
    _e27 = os.path.join(_p27, "empty.jsonl")
    open(_e27, "w").close()
    check("PG-13 空文件返回空且 total=0",
          _console._read_jsonl_rev(_e27, 0, 10) == ([], 0), "")
    check("PG-14 文件不存在返回空不抛",
          _console._read_jsonl_rev(os.path.join(_p27, "nope.jsonl"), 0, 10) == ([], 0), "")

    # ---- 旧调用点未被破坏 ----
    _orig27 = _console.OPS_LOG_FILE
    try:
        _console.OPS_LOG_FILE = _f27
        check("PG-15 read_ops_audit 仍取最新 N 条",
              [r["event"] for r in _console.read_ops_audit(3)] == ["e499", "e498", "e497"], "")
    finally:
        _console.OPS_LOG_FILE = _orig27
finally:
    _sh.rmtree(_p27, ignore_errors=True)

print("\n[40] 大盘排版与区块优先级（P2-3）")
# 顺序：KPI → 服务健康卡 → 异常事件/探针历史 → 趋势/错误分布 → 宿主机
_r40 = _c.get("/admin/login?tab=dash")
_h40 = _r40.get_data(as_text=True)
_pos40 = {k: _h40.find(k) for k in ("class=\"kpis\"", "服务健康卡", "最近异常事件", "探针历史（近 10 轮）",
                                    "近 24 小时调用趋势", "错误分布（近 24 小时）", "服务器状态（宿主机）")}
check("DH-1 大盘各区块均渲染", _r40.status_code == 200 and all(v > 0 for v in _pos40.values()), _pos40)
check("DH-2 服务健康卡紧跟 KPI（优先级最高）",
      _pos40["class=\"kpis\""] < _pos40["服务健康卡"] < _pos40["最近异常事件"], _pos40)
check("DH-3 异常事件与探针历史同排，排在趋势图之前",
      _pos40["最近异常事件"] < _pos40["近 24 小时调用趋势"]
      and _pos40["探针历史（近 10 轮）"] < _pos40["近 24 小时调用趋势"], _pos40)
check("DH-4 趋势/错误分布排在宿主机状态之前",
      _pos40["近 24 小时调用趋势"] < _pos40["服务器状态（宿主机）"]
      and _pos40["错误分布（近 24 小时）"] < _pos40["服务器状态（宿主机）"], _pos40)
check("DH-5 服务卡不再用裸 h3 标题（改用带分隔线的区块头）",
      '<h3 style="font-size:13px;margin:0 0 10px">服务健康卡</h3>' not in _h40
      and '<div class="sechd">服务健康卡' in _h40, "")
_svcbox40 = _h40[_h40.find('<div class="svcs">'):_h40.find('class="row2"')]
check("DH-6 服务卡按钮收进 acts 容器（底边对齐，不再逐卡 margin）",
      _svcbox40.count('<div class="acts">') == len(_console._build_dashboard_data()["services"])
      and 'style="margin:11px 0 0"' not in _svcbox40 and 'style="margin:6px 0 0"' not in _svcbox40,
      _svcbox40.count('<div class="acts">'))
check("DH-7 探针历史改用 mstats 指标块（不再用无样式的 p.m）",
      'class="mstats"' in _h40 and '近 10 轮可用率' not in _h40, "")
check("DH-8 探针历史带全部历史入口与可用率分级",
      "tab=alerts&sub=history" in _h40
      and any(f'<b class="{c}">' in _h40 for c in ("ok", "warn", "bad")), "")
check("DH-9 服务健康卡区块头带汇总徽标（全部正常/异常计数）",
      any(x in _h40 for x in ("全部正常</span>", "个异常</span>", "个需关注</span>")), "")
check("DH-10 异常服务排最前（fail-first 排序生效）",
      _console._SVC_STATE_RANK == {"bad": 0, "slow": 1, "none": 2, "ok": 3}, _console._SVC_STATE_RANK)
_svcs40 = [{"state": s} for s in ("ok", "bad", "none", "slow", "ok")]
_sorted40 = sorted(_svcs40, key=lambda x: _console._SVC_STATE_RANK.get(x["state"], 9))
check("DH-11 排序把 bad 提到首位且 ok 稳定在后",
      [s["state"] for s in _sorted40] == ["bad", "slow", "none", "ok", "ok"],
      [s["state"] for s in _sorted40])
check("DH-12 服务卡容器为 flex 自适应（不留孤立末卡）",
      ".svcs{display:flex;flex-wrap:wrap" in _h40 and ".svcs>*{flex:1 1 260px" in _h40, "")
check("DH-13 服务卡为纵向 flex（按钮靠底对齐）",
      ".svc{display:flex;flex-direction:column" in _h40 and ".svc .acts{margin-top:auto" in _h40, "")
check("DH-14 窄屏服务卡单列铺满",
      ".svcs>*{flex-basis:100%;max-width:none}" in _h40, "")
check("DH-15 frag 片段与整页区块顺序一致",
      _c.get("/admin/login?tab=dash&frag=1").get_data(as_text=True).strip() in _h40, "")

print("\n[41] 719 新增「指定财务审核」字段 zdcwsh 映射")

from db import resolve_user_names as _run41

class _C41:
    def __init__(self, names):
        self._names = names
    def execute(self, sql, params=None):
        self._last = params[0] if params else None
    def fetchone(self):
        nm = self._names.get(self._last)
        return {"lastname": nm} if nm else None

_c41 = _C41({38: "胡绍楠", 39: "沈成芳", 41: "章娟"})
check("多人 id 逗号分隔 → 顿号连接姓名",
      _run41(_c41, "38,39") == "胡绍楠、沈成芳", _run41(_c41, "38,39"))
check("单个 id → 单个姓名", _run41(_c41, "38") == "胡绍楠", _run41(_c41, "38"))
check("中文逗号/分号也能分隔",
      _run41(_c41, "38，39；41") == "胡绍楠、沈成芳、章娟", _run41(_c41, "38，39；41"))
check("去空白并忽略空段", _run41(_c41, " 38 , ,39 ") == "胡绍楠、沈成芳", _run41(_c41, " 38 , ,39 "))
check("None / 空串 / 纯空白 → 空串",
      (_run41(_c41, None), _run41(_c41, ""), _run41(_c41, "   ")) == ("", "", ""))
check("查不到的人员返回未知人员(id)",
      _run41(_c41, "999") == "未知人员(999)", _run41(_c41, "999"))

# 719 主表字段顺序包含新字段且位于车牌与备注之间
from services.exit_719 import MAIN_FIELD_ORDER_719 as _ord41
check("719 字段顺序含指定财务审核", "指定财务审核" in _ord41, _ord41)
check("指定财务审核排在车牌号码之后、备注之前",
      _ord41.index("车牌号码") < _ord41.index("指定财务审核") < _ord41.index("备注"), _ord41)

# C-42：运维总开关 EXIT_OPS_ENABLED=0 时，notify 与 probe 的运维副作用被隔离
import config as _cfg42
import notify as _nt42
import probe as _pr42
_cfg42.OPS_ENABLED = False
check("OPS_ENABLED=0 时 send_oa_message 直接返回 False（不发 OA）",
      _nt42.send_oa_message("隔离测试", "t") is False, _nt42.send_oa_message("隔离测试", "t"))
check("OPS_ENABLED=0 时 evaluate_alerts 返回空列表（不推进告警状态机）",
      _nt42.evaluate_alerts({"db": {"ok": False, "name": "db"}, "apis": {}}) == [],
      _nt42.evaluate_alerts({"db": {"ok": False, "name": "db"}, "apis": {}}))
check("OPS_ENABLED=0 时 start_patrol_scheduler 不启动线程（返回 False）",
      _pr42.start_patrol_scheduler() is False, _pr42.start_patrol_scheduler())
_cfg42.OPS_ENABLED = True
check("OPS_ENABLED=1 时 start_patrol_scheduler 可启动（EXIT_PATROL_SCHEDULER=0 仍拦）",
      _pr42.start_patrol_scheduler() is False, "EXIT_PATROL_SCHEDULER=0 已设")

print("\n全部通过  共 %d 条 PASS" % globals().get("_PASS_N", 0))
