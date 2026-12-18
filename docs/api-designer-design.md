# 后台可视化 API 创建/编辑 —— 详细设计（方案 A：配置驱动动态 API）

> 状态：设计稿，未实施。版本：2026-12-18 v1。
> 目标：在运维后台「API 管理」页签中，通过表单新建 / 编辑 / 启停 / 删除一条单据流程 API，保存后**无需改代码、无需 reload** 即生效，并获得与 719/720/724/726 同等的路由、鉴权、限流、缓存、日志、探针、告警与后台卡片能力。

## 1. 目标与边界

### 1.1 覆盖范围（配置可生成）

典型「标准单据流程」：

| 要素 | 说明 |
|---|---|
| 主表 | `formtable_main_<数字>`，按 `requestId = %s` 取一行（`SELECT TOP 1 *`） |
| 明细表 | 可选，`formtable_main_<数字>_dt<数字>`，按 `mainid = %s ORDER BY id ASC` |
| 字段映射 | 主表字段 → `fields[{k: 中文标签, v: 值}]`，按管理员配置顺序输出 |
| 解析类型 | `text`（原样）/ `company`（`resolve_org_name(kind="company")`）/ `dept`（`kind="dept"`）/ `user`（`resolve_user_name`）/ `date`（文本化） |
| 明细列映射 | `name/spec/unit/qty/price/amount/remark/note` 八个标准键，可留空 |
| 流程数据 | 固定复用 `query_flow_logs`、`query_flow_status`、`snapshotAt` |
| 顶部摘要键 | `no`（流程编号列）、`plateNo`（车牌列，可选）、`applyDate`（申请日期列，可选） |
| 模板 | ① 内置中性模板 `generic_doc`；② 从现有模板选一个（719/720/726 同结构时）；③ 粘贴新 HTML（必须含数据岛占位符） |

生成的数据岛契约与现有服务完全一致：

```json
{
  "requestid": "728001", "type": "OUT", "typeName": "自定义名称",
  "no": "", "plateNo": "", "applyDate": "",
  "status": "", "statusLevel": "",
  "fields": [{"k": "客户名称", "v": "..."}],
  "items": [{"no": 1, "name": "", "spec": "", "unit": "", "qty": "", "price": "", "amount": "", "remark": ""}],
  "flowLogs": [], "snapshotAt": "2026-12-18 16:00:00"
}
```

### 1.2 明确不覆盖（仍走手写 `services/*.py` + `flows.py` 静态注册）

- 724 那类同一逻辑字段按控件类型查不同表（`jsdw/jsbm/jsr` 走 `hrmsubcompany/hrmdepartment/hrmresource`）或字段命名完全不同的特殊解析。
- 需要服务端计算字段、聚合、跨表业务逻辑的流程。
- 自动生成页面模板：模板只能选 / 贴，HTML/CSS/JS 由人提供（只要求保留数据岛占位符）。
- 通过后台上传/执行任意服务端代码、SQL 片段、多表 JOIN 配置。

一句话：**配置描述"查哪张表、每列贴什么中文标签、用哪份模板"，不描述计算逻辑。**

## 2. 总体架构

```
后台「API 管理」页签
    │  POST /admin/api-designer/save|delete|toggle
    ▼
console_config 风格存储  logs/flows_custom.json   （原子写 + .bak + mtime 缓存 + 审计）
    │
    ▼
flows.py:  load_custom_flows()  ──合并──►  all_flows() = FLOWS + 动态流程
    │                                         │
    │                                         ├─ routes/permit_api.py
    │                                         │    /api/dyn/<tag>/build-by-req  → handle_build_route(flow)
    │                                         │    /spa/<path> 目录白名单实时查 all_flows()
    │                                         ├─ probe.py / metrics.py / notify.py / console_admin.py
    │                                         │    列表、下拉、告警服务名、统计全部改读 all_flows()
    │                                         ▼
    │                               services/generic_flow.py
    │                                 query_doc_bundle(requestid, cfg) / render(html, data_hash, cfg)
    ▼
保存即生效：gunicorn 4 worker 每次请求按 (mtime,size) 判断是否重读，无需 reload、无需 add_url_rule
```

**为什么不用 `permit_bp.add_url_rule`**：蓝图路由表是进程内的。后台进程加一条路由，其余 3 个 worker 仍是 404；gunicorn 多 worker 下不可用。固定一条通用路由 `/api/dyn/<tag>/build-by-req` 按 tag 查配置，所有 worker 天然一致。

## 3. 配置文件模型

文件：`logs/flows_custom.json`（沿用 `console_config.py` 的写策略：白名单校验、`tmp + os.replace`、写前留 `.bak`、`threading.Lock`、读侧 `(mtime,size)` 缓存、坏文件降级为空并标注 `_degraded`）。

```json
{
  "schema_version": 1,
  "flows": {
    "728": {
      "tag": "728",
      "name": "物资出厂申请(自定义)",
      "type": "OUT",
      "type_name": "物资出厂申请",
      "table": "formtable_main_728",
      "detail_table": "formtable_main_728_dt1",
      "dir_name": "custom-728",
      "header": {"no": "lcbh", "plate_no": "cphm", "apply_date": "sqrq"},
      "fields": [
        {"label": "流程编号", "column": "lcbh", "kind": "text"},
        {"label": "申请单位", "column": "sqdw", "kind": "company"},
        {"label": "申请部门", "column": "sqbm", "kind": "dept"},
        {"label": "申请人",   "column": "sqr",  "kind": "user"},
        {"label": "备注",     "column": "bz",   "kind": "text"}
      ],
      "detail": [
        {"key": "name",   "column": "wzmc"},
        {"key": "spec",   "column": "ggxh"},
        {"key": "unit",   "column": "dw"},
        {"key": "qty",    "column": "sl"},
        {"key": "price",  "column": "djy"},
        {"key": "amount", "column": "jey"},
        {"key": "remark", "column": "bz"}
      ],
      "template": {"mode": "builtin", "id": "generic_doc", "body": ""},
      "enabled": true,
      "created_at": "2026-12-18 16:00:00",
      "updated_at": "2026-12-18 16:00:00",
      "updated_by": "admin"
    }
  }
}
```

派生字段（不落盘、不可配置）：

| 字段 | 计算方式 |
|---|---|
| `route` | `/api/dyn/<tag>/build-by-req` |
| `url_prefix` | `/spa/H5/<dir_name>` |
| `output_dir` | `os.path.join(SPA_ROOT_DIR, "H5", dir_name)` |

`dir_name` 由管理员填 slug 而不是建目录，避免路径注入；目录在保存时 `os.makedirs(..., exist_ok=True)`。

## 4. 字段校验规则（保存时硬拒 + 加载时复验）

保存与读取都走同一份 `validate_custom_flow(cfg)`（纯函数，selftest 直接测）。

| 项 | 规则 |
|---|---|
| `tag` | `^\d{3,6}$`，不与静态 `FLOWS` 的 tag 重复，区间内唯一 |
| `name` / `type_name` | 1~30 字，去首尾空白 |
| `dir_name` | `^[a-z][a-z0-9-]{2,29}$`，不与任何流程（静态 + 动态）的 `dir_name` 重复，且不得为 `exit/internal-exit/temp-exit/test-exit` |
| `table` | `^formtable_main_\d{1,6}$`，且 `INFORMATION_SCHEMA.TABLES` 中存在 |
| `detail_table` | 空或 `^formtable_main_\d{1,6}_dt\d{1,2}$`，存在则必须存在；留空 = 无明细 |
| `header.*` | 空或 `^[A-Za-z_][A-Za-z0-9_]{0,63}$` 且列存在于主表 |
| `fields[].label` | 1~20 字，配置内唯一 |
| `fields[].column` | `^[A-Za-z_][A-Za-z0-9_]{0,63}$`，存在于主表；`fields` 长度 1~40 |
| `fields[].kind` | 枚举 `text/company/dept/user/date` |
| `detail[].key` | 枚举 `name/spec/unit/qty/price/amount/remark/note`，不重复 |
| `detail[].column` | 同上列正则，存在于明细表；配了 `detail` 就必须配 `detail_table` |
| `template.mode` | `builtin`（`id` ∈ 白名单）/ `existing`（`id` ∈ 静态模板文件名）/ `custom`（`body` 必填） |
| `template.body` | ≤ 65536 字符；必须包含 `DATA_ISLAND_PLACEHOLDER` 原文；不得含 `\x00` |

标识符进入 SQL 前统一 `[col]` 方括号包裹，且只来自经正则复验的配置；`requestid` 仍走现有 `is_valid_request_id`。查询只读 SELECT，不写库。

## 5. 代码改动点清单

| 文件 | 改动 | 规模 |
|---|---|---|
| `flows.py` | `FlowDefinition` 增加 `cfg: dict \| None = None` 与 `dynamic: bool = False`；`query_fn/render_fn` 在 `cfg` 存在时返回 `functools.partial(fn, cfg=self.cfg)`。新增 `load_custom_flows()`（读 `logs/flows_custom.json`，mtime 缓存，逐条 validate，坏条跳过并记日志）、`all_flows()`、`get_any_flow(tag)`、`flow_by_any_route(path)`。`validate_registry()` 改为校验 `all_flows()`（动态条失败只 warn 不拦启动）。 | 约 +90 行 |
| `services/flows_store.py`（新） | `flows_custom.json` 读写：`load() / save(cfg) / delete(tag) / toggle(tag) / export() / import()`；原子写 + `.bak` + `Lock` + mtime 缓存 + 审计事件 `flow_config_save/delete/toggle` 写 `admin_ops.jsonl`。结构照抄 `console_config.py`。 | 约 180 行 |
| `services/generic_flow.py`（新） | `query_doc_bundle(requestid, cfg)`：主表/明细查询 + kind 解析 + flowLogs/status + 数据岛字段组装；`build_html(doc, data_hash, cfg)`：按 `template.mode` 取模板文本渲染（复用 `services/common` 的数据岛注入与 `</` 转义）。 | 约 130 行 |
| `services/common.py` | 抽出 `build_html_from_text(template_text, doc, data_hash)`，`make_h5_builder` 改为读文件后调它（行为不变，现有断言可回归）。 | 约 +15 行 |
| `routes/permit_api.py` | ① 新增通用路由 `POST/GET/OPTIONS /api/dyn/<tag>/build-by-req`：`get_any_flow(tag)` 找不到或 `enabled=False` → 404 JSON + 写一条 `api_access.jsonl`；找到 → `handle_build_route(flow)`。② `_SPA_RE` 由模块级常量改为函数 `spa_dir_allowed(norm)`：形状 `^H5/([a-z0-9-]+)/(\d+)\.html$` + 目录名 ∈ `all_flows()` 的 `dir_name` 集合。③ `_rate/routes` 无需改。 | 约 +35 行 |
| `console_admin.py` | 新增「API 管理」页签：`/admin/api-designer`（列表 + 表单）、`/admin/api-designer/meta?table=`（`INFORMATION_SCHEMA.COLUMNS` 只读取列）、`/admin/api-designer/save`、`/delete`、`/toggle`、`/test-build`（复用 `_api_try_run`，试跑不写缓存页）。写操作走 `_alerts_write_guard` + `_reject_cross_site_write`。另外把本文件 7 处 `for f in FLOWS` / `next(f for f in FLOWS …)` 改为 `all_flows()`（大盘卡片、统计 `name_by_route`、日志服务下拉、告警服务下拉、巡检项顺序、清缓存解析 `_resolve_flow_for_clean`、试跑查找）。 | 约 +260 行 / 改 7 处 |
| `probe.py` | 模块级 `FLOWS` 元组改为 `run_all_checks()` 内调用 `all_flows()` 现算；保留旧导出名做兼容。动态流程探针复用 `check_flow(tag, name, table, fn)`。 | 约 +8 行 |
| `console_config.py` | `SERVICE_KEYS` 保留（静态部分）；读 `services` 分区时对不在 `DEFAULT_SERVICES` 的动态 tag 用 `default_service(name)` 补齐默认值（`enabled_check=True, enabled_alert=False` 更稳妥）。 | 约 +15 行 |
| `notify.py` | `_alert_svc_cfg`、`flow_names` 改从 `all_flows()` 取。 | 约 3 行 |
| `templates/generic_doc.html`（新） | 内置中性详情页：纯展示 `fields/items/flowLogs/status`，不绑定任何项目字段名，沿用现有数据岛读取格式。 | 约 180 行 |
| `selftest.py` | 新增 `[31] 动态 API` 段（见第 9 节）。 | 约 +120 行 |
| 文档 | `README.md`、`MANUAL.md`（新增「后台创建 API」小节）、`docs/single-page-paths.md`（补 `/api/dyn` 与动态目录规则）、`DEPLOY_UBUNTU.md`（说明动态流程表授权由管理员在 SQL Server 侧提前 GRANT，后台不建号）。 | 小 |

合计约 1.0~1.2 人日。

## 6. 后台「API 管理」页签交互

### 6.1 列表页 `/admin/api-designer`

列：流程号 `tag` · 名称 · 主表 · 路由 · 单页目录 · 已生成页数（复用 `_cache_page_count`）· 近 24h 调用/错误（复用 `api_access.jsonl` 聚合）· 探针状态 · 启停开关 · 操作（编辑 / 试跑 / 清缓存 / 删除）。

顶部按钮：「新建 API」。

### 6.2 编辑表单

1. **基础信息**：流程号（新建时可填，编辑只读）、名称、类型 `type`（OUT/INT/CUSTOM 下拉）、`typeName`、单页目录 slug（自动建议 `custom-<tag>`，实时校验唯一性）。
2. **数据源**：主表名输入框 + 「读取列」按钮（调 `/admin/api-designer/meta?table=...` 返回列名列表，供后续下拉）；明细表名（可空）+ 「读取列」。
3. **主表字段**：动态行编辑，每行 = 中文标签 + 列名下拉 + 解析类型下拉；上移/下移/删除；「添加一行」。
4. **摘要键**：流程编号列 / 车牌列 / 申请日期列 三个下拉（可空）。
5. **明细列映射**：八个标准键各一个列名下拉（可空）。未配 `detail_table` 时隐藏。
6. **模板**：三选一 radio —— 内置 `generic_doc` / 使用现有模板（下拉 `templates/*.html`）/ 粘贴 HTML（textarea + 「校验占位符」提示）。新建默认内置。
7. **启用**：复选框，默认勾选。
8. **按钮**：保存、保存并试跑（弹 requestid 输入，仅内存渲染返回标题/字段数/耗时，不落盘）、取消。

保存失败：逐字段错误提示（如「`fields[2].column` 不存在于 `formtable_main_728`」），整单拒绝不写半截配置。

### 6.3 删除与停用

- **停用**：`/api/dyn/<tag>/build-by-req` 返回 404（`msg: 流程已停用`），`/spa/H5/<dir>/` 不再放行；已生成文件保留（人工走 R-08 清缓存）。
- **删除**：移除配置；已有生成页保留在磁盘，但目录不再在白名单内无法访问；关联的 `services` 巡检配置与告警状态保留原样不自动删（避免误丢历史）。

## 7. 运行时行为与一致性

| 场景 | 行为 |
|---|---|
| 保存后首个请求 | 任意 worker 读 `flows_custom.json` 的 mtime/size 变化 → 重载；生效延迟 = 0（同一请求即用新配置） |
| 配置 JSON 损坏/半截 | 读侧降级：自定义流程整体视为空，后台页顶部黄条列出 `_errors`；静态四流程不受影响；启动不崩 |
| 单条配置非法 | 保存时拒绝；若被手工改坏，加载时跳过该条并记日志 + 黄条提示 |
| 并发保存 | 进程内 `Lock` 串行；跨 worker 靠 `tmp + os.replace` 原子替换 |
| 缓存页复用 | 完全走 `generate_or_read_page`，TTL 规则、签名过期、锁策略不变 |
| 日志/指标 | `record_api_log` 的 path 为 `/api/dyn/<tag>/build-by-req`；`metrics.record_generation(tag, ...)` 的 tag 为配置值；日志页按 `flow_by_any_route(path)` 反查标签 |
| 探针 | 下一轮 `probe.run_all_checks` 自动包含（`check_flow` 用 `all_flows()` 现算），无需改 cron |
| 告警 | 服务名取配置 `name`；`console_config` 的 `services.<tag>` 默认值 `enabled_check=True / enabled_alert=False`，管理员在巡检页按需打开 |
| OA 侧接入 | OA 流程 JS 请求地址改为 `http://<host>:5000/api/dyn/<tag>/build-by-req`，请求体仍 `{"requestid": <id>}`，鉴权头 `X-Api-Token` 不变 |

## 8. 安全与运维约束

1. **标识符白名单**：`table/detail_table/column` 只允许正则字符集且必须存在于 `INFORMATION_SCHEMA`，SQL 中 `[name]` 包裹；不接受表达式、别名、函数、WHERE 条件等任何自由片段。
2. **参数**：`requestid` 只经 `is_request_id` 校验后参数化传入，逻辑与现有路由共用 `handle_build_route`。
3. **权限**：读写都要管理员会话（`is_admin_allowed`），写操作加 `_reject_cross_site_write`；所有保存/删除/启停写 `admin_ops.jsonl`（含 operator、IP、变更键）。
4. **模板内容**：等价于可执行 JS 的受信内容，仅管理员可写；数据岛注入沿用 `</` → `<\/` 转义；若开启 CSP，可在此页签提示模板需内联。
5. **数据库权限**：后台不执行 GRANT；新建流程所用表仍需 DBA 提前给只读账号授 SELECT（与现有 `DEPLOY_UBUNTU.md` 一致）。保存时若 `INFORMATION_SCHEMA` 查询权限不足，仅跳过存在性校验并黄条提示，不假装通过。
6. **只读承诺不变**：后台对 OA 库只发 SELECT（`INFORMATION_SCHEMA` 也是元数据查询）。

## 9. 测试计划（`selftest.py` 新增 `[31] 动态 API` 段）

- `validate_custom_flow`：合法最小配置通过；tag 冲突/非法、`dir_name` 冲突/越界、表名非法、列名非法、label 重复、`fields` 空、`detail` 无明细表、模板缺占位符、模板超长 → 各自被拒。
- `flows_store.save/delete/toggle`：落盘后 `load_custom_flows()` 可读到；`.bak` 生成；删除后消失；审计事件写入。
- `flows.all_flows()`：静态 4 条 + 动态 1 条；动态 `FlowDefinition.query_fn/render_fn` 为可调用 partial 且指向 generic 服务。
- `generic_flow.query_doc_bundle`：桩游标下验证主表/明细查询、kind 解析（company/dept/user/text）、`fields` 顺序与 kind、`items` 映射、明细缺失落 `LookupError`、`DbError` 透传 stage。
- 路由：`/api/dyn/728/build-by-req` 401（无 token）/400（坏单号）/200（命中缓存/新生成）/404（不存在、tag 未注册、已停用）；`OPTIONS` 204；`api_access.jsonl` 与 `metrics` 有记录。
- SPA 白名单：`H5/custom-728/123.html` 放行；`H5/nonexist/123.html`、`H5/custom-728/../180.html` 仍 403；停用后 403。
- `probe.run_all_checks` 输出含动态 tag；`_build_dashboard_data` 服务卡片含动态项；日志/告警下拉含动态项。
- 写接口未登录 `302/401`；`_reject_cross_site_write` 拒绝跨站 POST；非法配置返回 400 且不落盘。
- 模板：`generic_doc.html` 含且仅含 1 处占位符、无 f-string 残留、无外链 http；粘贴模板无占位符时保存被拒。
- 现有 `[30]` 与旧断言全部回归通过（预计总数 562 → 约 660+）。

## 10. 实施分期

| 阶段 | 内容 | 估算 |
|---|---|---|
| M1 核心链路 | `flows_store.py` + `flows.all_flows()` + `generic_flow.py` + `common.build_html_from_text` + `/api/dyn` 路由 + SPA 白名单动态化 + `templates/generic_doc.html` | 0.6 d |
| M2 后台页签 | API 管理列表/表单、`meta` 列读取、试跑、审计 | 0.5 d |
| M3 派生点统一 | `probe.py`、`notify.py`、`console_config.py`、`console_admin.py` 7 处改读 `all_flows()` | 0.2 d |
| M4 测试与文档 | selftest `[31]`、README/MANUAL/单页路径文档/DEPLOY 更新 | 0.2 d |

每阶段结束跑全量 `python selftest.py`，M1 结束即可用 curl 验证完整链路，M2 只补 UI。

## 11. 已知取舍与后续可加

- 模板正文内联在 JSON 中（上限 64KB），不拆独立文件；若后续要支持大模板再拆 `logs/custom_templates/<tag>.html`。
- 不做字段级公式/条件显隐/多明细表；真需要时回到写 `services/*.py`（路线图已说明：字段差异大于抽象收益）。
- 不做在线编辑静态流程（719/720/724/726 仍以代码为准，避免两套真相打架）；页签里只读展示静态四条。
- 动态流程「默认不进告警」：新建时 `services.<tag>` 默认 `enabled_alert=False`，避免误配引发告警风暴。

---

## 12. 扩展到非单据类 API（抓取 / 图像生成等）

> 状态：设计补充，未实施。对应问题：后续 API 不是「出门凭证生成」型，而是数据抓取、图像生成等，
> 如何在不影响现有 4 条单据 API 的前提下接入。

### 12.1 先划清边界：配置能做什么、不能做什么

| 内容 | 能否配置 | 说明 |
|---|---|---|
| 地址、入参字段与校验、出参形态、鉴权、限流、超时、缓存、启停、输出目录 | 能 | 填表即可 |
| 抓哪个站点、怎么解析、图像模型/提示词/后处理、任何分支与计算 | 不能 | 这是代码 |

后台表单**不能**成为代码执行入口（否则等于把 RCE / SSRF 暴露给后台）。所以引入 **kind（处理类型）**：
一类逻辑对应一份代码适配器（adapter），后台只填该 kind 的配置。
抓取、图像生成天然是「kind 适配器 + 配置」的组合，不是纯表单能生成的。

### 12.2 三层模型

```
API 条目 = { tag, kind, spec(配置JSON), adapter(代码, 由 kind 决定), enabled }
```

初始三种 kind：

| kind | 输入 | 输出 | 落盘 | 同步/异步 | 覆盖 |
|---|---|---|---|---|---|
| `doc_page` | `requestid`（纯数字） | HTML 页面 `/spa/H5/<dir>/<id>.html` | 缓存页目录 | 同步 | 现有 719/720/724/726 + 第 1~11 节的动态单据 |
| `json_api` | 白名单参数的 JSON | JSON 响应 | 无 / 可选缓存 | 同步 | 数据抓取、统计查询 |
| `media_job` | 任务参数 | 产物 URL（图片等） | 独立 artifacts 目录 | 异步 submit/poll | 图像生成 |

`doc_page` 是现有代码原样归位（只标注 `kind="doc_page"`，行为零改动），新增 kind 只是并列的兄弟，不侵入。

### 12.3 适配器契约（唯一的代码接口）

每个 kind 一个模块 `services/kinds/<kind>.py`，固定结构：

```python
KIND = "json_api"
SUPPORT_PROBE = True
CONFIG_FIELDS = (...)   # 后台表单按它渲染可配置项

def validate(spec: dict) -> list[str]: ...        # 保存/加载共用，返回错误清单
def run(ctx, spec: dict, params: dict) -> dict: ...  # 返回 {"status":200,"body":dict|bytes,"content_type":str,"filename":str|None}
```

`ctx` 是**受控能力边界**，适配器拿不到裸能力：

| 能力 | 边界 |
|---|---|
| `ctx.db.fetch_all / fetch_one` | 复用只读 `db.py`，只 SELECT |
| `ctx.http.get(url, ...)` | 只允许 `spec.allow_hosts` 里的域名；解析 IP 后拒绝内网/环回/链路本地（防 SSRF）；连接/读取超时；响应体字节上限；重定向不跟出白名单 |
| `ctx.artifacts.write(name, data)` | 只能写 `data/artifacts/<kind>/<dir>/` 下，文件名由内核生成，配置不能填路径 |
| `ctx.log / ctx.trace_id / ctx.deadline` | 结构与现有一致 |
| 图像模型客户端 | 由 `media_job` 适配器内部从环境变量取凭据的 optional import；缺失则 `run` 抛 `AdapterError(503)`，不影响启动 |

不允许适配器做：直接 `requests`/`subprocess`/读文件系统、写库、访问其它流程的全局状态。错误统一抛 `AdapterError(status, msg)`，由内核转 `{"code":status,"msg":...,"trace_id":...}`。

### 12.4 路由与命名空间

| 类型 | 路由 | 说明 |
|---|---|---|
| 现有单据 | `/api/exit-permit/build-by-req` 等 4 条 | 原样保留，不迁移不改名 |
| 动态单据 | `/api/dyn/<tag>/build-by-req` | 第 1~11 节 |
| 非单据（新） | `/api/x/<kind>/<tag>`（同步）；`/api/x/media/<tag>` + `/api/x/media/<tag>/<job_id>`（异步） | 全部注册在**独立 blueprint `extra_bp`**，与 `permit_bp` 不共享限流表、缓存、线程池等任何模块级全局 |

静态产物分两套：单据页面 `/spa/H5/<dir>/<id>.html`；其它产物 `/files/<kind>/<dir>/<name>`，白名单正则按 kind 各自生成，父目录各自 `os.path.normpath` 后校验共同前缀，**绝不复用同一个白名单正则**。

### 12.5 隔离清单（保证不影响已有 API）

| 维度 | 做法 |
|---|---|
| 配置 | 分文件：`logs/flows_custom.json`（`doc_page`）与 `logs/apis_custom.json`（其它 kind）。坏文件只降级自己这一类，静态四条始终读代码常量 |
| 注册表读取 | `all_flows()` 只返回 `doc_page`，供现有探针/卡片/下拉——宽度不变；新开 `all_apis()` 返回全部 kind，只给新页面用 |
| 鉴权 | 新增按 tag 的 token 表（环境变量 `EXIT_API_TOKENS`：`token:scope` 或 JSON）。给抓取/图像签发的 token 只允许对应 tag/kind，调不了单据接口；单据的 `EXIT_PERMIT_API_TOKEN` 逻辑不变 |
| 限流 | 每 endpoint 独立桶（`(kind,tag,ip)` 维）+ 全局并发信号量；重活（图像）并发上限 1~2，不占满 gunicorn 4 worker |
| 超时 | 每 endpoint `timeout_s`，内核按截止时间取消；适配器内用 `ctx.deadline` 自查 |
| 探针/告警 | 只有 `SUPPORT_PROBE=True` 的 kind 进 `probe.py`；新 kind 的 `services.<tag>` 默认 `enabled_check=False / enabled_alert=False / in_daily_summary=False`，后台手动开 |
| 日志/指标 | 沿用同一 `api_access.jsonl` schema，多写 `kind` 字段；`metrics.record_generation` 的标签改用 `f"{kind}:{tag}"`，旧标签不变；后台日志筛选多一个 kind 下拉 |
| 线程/进程 | 图像生成不在 web worker 里长跑：异步任务模型见 12.6；短任务用有界线程池（`ponytail:` 上限 1，多进程/队列等并发需求上来再换） |
| 依赖 | 抓取用 stdlib `urllib.request`，不加依赖；图像 SDK 为 optional import，缺失只是该 API 503，服务照常起 |

### 12.6 异步任务模型（`media_job` 用）

```
POST /api/x/media/<tag>            {"prompt":"...", ...},请求头 Idempotency-Key: <可选>
  → 202 {"code":202,"job_id":"<id>","poll": "/api/x/media/<tag>/<job_id>"}
GET  /api/x/media/<tag>/<job_id>   → {"code":200,"state":"queued|running|done|failed","url":"/files/media/<dir>/<file>","msg":""}
```

- 任务记录落盘 `data/jobs/<job_id>.json`（`tmp + os.replace` 原子写），状态机 `queued → running → done|failed`；
- 幂等：`Idempotency-Key` + 入参哈希 → 命中正在进行或已完成任务直接返回同一 `job_id`；
- 并发：进程内 `ThreadPoolExecutor(max_workers=1)` 提交后接口立即返回；gunicorn 多 worker 下同一 job 只由提交它的 worker 执行，其它 worker 只读任务文件返回状态，可接受；要重启不丢任务再换外部队列；
- 清理：任务文件与产物按 `CACHE_TTL_SECONDS`（默认 24h）过期，探针顺带清理。

### 12.7 后台「API 管理」页签的适配

- 列表改读 `all_apis()`，多一列 `kind`；`doc_page` 行仍是既有行为（表单/试跑/清缓存）。
- 新建先选 kind：
  - `doc_page` → 第 6.2 节表单（零代码上线）；
  - `json_api` / `media_job` → 只渲染 `CONFIG_FIELDS` 声明的项（tag、名称、入参白名单、超时、限流、缓存、启停、token scope、allow_hosts 等），另给「复制适配器骨架代码」按钮；保存后仍需把适配器放回 `services/kinds/` 并 reload。**这是有意边界**：非单据类不可能纯表单上线。
- 适配器不存在的 kind 条目：列表可见但「试跑/启用」禁用，并提示缺失模块名；后台删除/停用只影响配置，不删产物。

### 12.8 实施建议

| 阶段 | 内容 | 估算 |
|---|---|---|
| M0 | 现有四条流程标注 `kind="doc_page"`（纯标注，不改行为） | 0.1 d |
| M1 | 适配器框架：`services/kinds/` 契约 + `extra_bp` + 配置段 + 一个 `json_api` 样例（如抓取某页） | 0.5 d |
| M2 | `media_job` 任务模型 + 有界线程池 + 产物目录 + 清理（确有图像需求再做） | 0.8 d |
| M3 | 后台 kind 适配 + selftest 新段 + 文档 | 0.4 d |

**更省事的替代方案**（若短期只有 1~2 个杂项 API）：不起适配器框架，直接新建 `routes/extras.py` 自带 blueprint 写普通 Flask 路由，在新文件里的 `EXTRA_APIS` 元组登记（tag/name/route/enabled），只让后台列表、日志筛选、探针读它；等同类功能出现第三个再抽 `services/kinds/`。约 0.3 人日，无动态配置漂移。
