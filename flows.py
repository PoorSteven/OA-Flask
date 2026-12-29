"""流程注册表：一种单据类型 = 本文件里一行 FlowDefinition。

以前新增一个流程要改 4 处地方：config（目录/前缀两个常量）、permit_api（一条路由）、
probe.FLOWS（一个元组）、logger_admin（后台筛选下拉一个 option），漏一处就线上缺一块。
现在这四处全部从 FLOWS 注册表生成，加流程只在本文件加一行 + 一个 service 文件。

config 里的六个常量（EXIT_OUTPUT_DIR 等）保持不变、继续当目录/前缀的单一来源——
注册表只是引用它们，selftest 和运维脚本不用跟着改。

延迟导入：build/query 函数在 _lazy() 里才 import 对应 service 模块，
避免 import flows 时把 pymssql 等重依赖的模块初始化顺序绑死。
"""
from dataclasses import dataclass, field

from config import (
    EXIT_OUTPUT_DIR,
    EXIT_PUBLIC_URL_PREFIX,
    TEMP_EXIT_OUTPUT_DIR,
    TEMP_EXIT_PUBLIC_URL_PREFIX,
    INTERNAL_EXIT_OUTPUT_DIR,
    INTERNAL_EXIT_PUBLIC_URL_PREFIX,
    TEST_EXIT_OUTPUT_DIR,
    TEST_EXIT_PUBLIC_URL_PREFIX,
)


@dataclass(frozen=True)
class FlowDefinition:
    """一个单据流程的全部声明：标识、表、路径、函数位置。函数用字符串晚绑定。"""

    tag: str             # 流程号，如 "719"（日志/探针里的标识）
    name: str            # 中文显示名，如 "出门证"
    table: str           # 泛微主表名，如 "formtable_main_719"
    output_dir: str      # 缓存页落盘目录（来自 config）
    url_prefix: str      # 缓存页 URL 前缀（来自 config）
    route: str           # build 接口路径，如 "/api/exit-permit/build-by-req"
    query_ref: str       # "模块.函数名"，延迟导入
    render_ref: str      # "模块.函数名"，延迟导入
    _cache: dict = field(default_factory=dict, repr=False, compare=False)

    @property
    def dir_name(self) -> str:
        """缓存页目录名（url_prefix 最后一段），SPA 白名单正则按它生成。"""
        return self.url_prefix.rstrip("/").rsplit("/", 1)[-1]

    def _resolve(self, ref: str):
        """按 "模块.函数名" 延迟导入并缓存解析结果（模块级函数不会变，缓存安全）。"""
        if ref not in self._cache:
            import importlib

            mod_name, _, fn_name = ref.rpartition(".")
            self._cache[ref] = getattr(importlib.import_module(mod_name), fn_name)
        return self._cache[ref]

    @property
    def query_fn(self):
        return self._resolve(self.query_ref)

    @property
    def render_fn(self):
        return self._resolve(self.render_ref)


# 注册表顺序 = 论文/后台/探针里展示流程的顺序，新增流程往后加一行即可。
FLOWS: tuple = (
    FlowDefinition(
        tag="719", name="出门证", table="formtable_main_719",
        output_dir=EXIT_OUTPUT_DIR, url_prefix=EXIT_PUBLIC_URL_PREFIX,
        route="/api/exit-permit/build-by-req",
        query_ref="services.exit_719.query_doc_bundle_719",
        render_ref="services.exit_719.build_h5_html_719",
    ),
    FlowDefinition(
        tag="720", name="物资临时出厂凭单", table="formtable_main_720",
        output_dir=TEMP_EXIT_OUTPUT_DIR, url_prefix=TEMP_EXIT_PUBLIC_URL_PREFIX,
        route="/api/temp-exit-permit/build-by-req",
        query_ref="services.temp_exit_720.query_doc_bundle_720",
        render_ref="services.temp_exit_720.build_h5_html_720",
    ),
    FlowDefinition(
        tag="724", name="内部物资出门证", table="formtable_main_724",
        output_dir=INTERNAL_EXIT_OUTPUT_DIR, url_prefix=INTERNAL_EXIT_PUBLIC_URL_PREFIX,
        route="/api/internal-exit-permit/build-by-req",
        query_ref="services.internal_exit_724.query_doc_bundle_724",
        render_ref="services.internal_exit_724.build_h5_html_724",
    ),
    FlowDefinition(
        tag="726", name="物资出门线上审批(测试)", table="formtable_main_726",
        output_dir=TEST_EXIT_OUTPUT_DIR, url_prefix=TEST_EXIT_PUBLIC_URL_PREFIX,
        route="/api/test-exit-permit/build-by-req",
        query_ref="services.test_exit_726.query_doc_bundle_726",
        render_ref="services.test_exit_726.build_h5_html_726",
    ),
)

_BY_TAG = {f.tag: f for f in FLOWS}
_BY_ROUTE = {f.route: f for f in FLOWS}
_BY_DIR = {f.dir_name: f for f in FLOWS}


def get_flow(tag: str):
    """按流程号取定义，找不到返回 None。"""
    return _BY_TAG.get(tag)


def flow_by_route(path: str):
    """按 build 接口路径反查流程定义（指标打标签、限流分流用）。"""
    return _BY_ROUTE.get(path)


def flow_by_dir(dir_name: str):
    """按 SPA 缓存目录名反查流程定义（缺页自愈用：/spa/H5/<dir>/<id>.html → flow）。"""
    return _BY_DIR.get(dir_name)


def validate_registry() -> list:
    """启动自检：注册表内部一致性。返回问题清单（空 = 健康）。

    检查项：tag/route/dir_name 不重复、目录名与 url_prefix 尾段一致、
    函数引用能正常 import、输出目录存在可写（不存在则创建）。
    故意做成纯函数返回清单而不是抛异常，方便 selftest 和启动日志共用。
    """
    import os

    problems = []
    seen_tags, seen_routes, seen_dirs = set(), set(), set()
    for f in FLOWS:
        for label, seen, val in (
            ("tag", seen_tags, f.tag),
            ("route", seen_routes, f.route),
            ("dir_name", seen_dirs, f.dir_name),
        ):
            if val in seen:
                problems.append(f"流程 {f.tag} 的 {label} 重复: {val}")
            seen.add(val)
        if f.url_prefix.rstrip("/").rsplit("/", 1)[-1] != f.dir_name:
            problems.append(f"流程 {f.tag} 的 url_prefix 尾段与 dir_name 不一致")
        for ref_label, ref in (("query", f.query_ref), ("render", f.render_ref)):
            try:
                f._resolve(ref)
            except Exception as e:  # noqa: BLE001 - 自检要收全所有导入问题
                problems.append(f"流程 {f.tag} 的 {ref_label} 函数引用 {ref} 无法导入: {e}")
        try:
            os.makedirs(f.output_dir, exist_ok=True)
        except OSError as e:
            problems.append(f"流程 {f.tag} 的输出目录不可写 {f.output_dir}: {e}")
    return problems
