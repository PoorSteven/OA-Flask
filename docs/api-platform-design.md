# 统一 API 平台设计 —— 运维后台管理多种类型 API

> 状态：设计稿，未实施。版本：2026-12-18 v1.1（增补第 12 节「配置面治理」：可动态配置项统一进后台）。
> 定位修正：本系统不是"出门证生成服务 + 后台"，而是 **OA-Flask 协同微服务 + 运维后台（API 治理平台）**。
> 出门证（719/720/724/726）只是平台里 `kind=doc_page` 的一个业务实例，作为毕设案例贯穿设计章节；
> 平台本身要能承载数据抓取、AI 调用、图像生成、外部系统协同等多种 API，新增类型不影响已上线 API。

关联：`docs/api-designer-design.md`（`doc_page` 单据类的详细设计，第 1~12 节继续有效）。

---

## 1. 平台分层

```
┌──────────────────────────── 管理面（console_admin）────────────────────────────┐
│ 大盘 · API 管理（目录/新建/配置/启停/试跑）· 日志审计 · 巡检配置 · 告警中心 · 系统设置 │
└───────────────────────────────────┬────────────────────────────────────────────┘
                                    │ 读写注册表 / 配置（原子写 + 审计 + mtime 缓存）
┌──────────────────────────── 控制面（API 资产注册表）──────────────────────────┐
│ APIAsset 统一模型：tag · kind · group · route · scopes · 限流/超时/缓存 · 启停   │
│ all_apis() = 代码内静态 asset（import 收集） + 动态 JSON（仅可配置 kind）         │
└───────────────────────────────────┬────────────────────────────────────────────┘
                                    │
┌──────────────────────────── 网关层（请求统一管线，所有 kind 共用）────────────────┐
│ trace_id → CORS → 限流(按 tag/ip) → 鉴权(scope token) → 入参校验(schema)        │
│ → 幂等/缓存 → 执行(adapter) → 统一错误体 → api_access.jsonl + metrics + 探针      │
└───────────────────────────────────┬────────────────────────────────────────────┘
                                    │ ctx 受控能力
┌──────────────────────────── 执行面（kind 适配器）──────────────────────────────┐
│ doc_page(单据单页) · json_query(数据抓取/查询) · ai_task(AI 推理/抽取)           │
│ media_job(图像生成,异步) · connector(外部系统协同/回调)                          │
│ 能力：ctx.db(只读) · ctx.http(域名白名单) · ctx.llm · ctx.artifacts · ctx.notify   │
└────────────────────────────────────────────────────────────────────────────────┘
```

三条原则：

1. **资产统一登记，执行按 kind 分派**。管理面只认 `APIAsset`，不认具体业务；业务差异收在 adapter。
2. **网关能力做一次，所有 API 白得**。鉴权、限流、日志、指标、探针、告警、试跑、缓存复用同一管线，新 API 不重复实现。
3. **兼容优先**。现有 4 条单据路由、日志 schema、后台入口不动，只补登记与标注，随后新类型走新命名空间。

---

## 2. 统一资产模型 `APIAsset`

```python
@dataclass(frozen=True)
class APIAsset:
    tag: str              # 全局唯一标识：719 / "ai-extract-oa" / "img-badge"
    name: str             # 显示名
    kind: str             # doc_page | json_query | ai_task | media_job | connector
    group: str            # 业务域分组：出门凭证 / 数据服务 / AI 能力 / 系统协同
    route: str            # 接口路径
    method: str = "POST"  # POST | GET
    scopes: tuple = ()       # 允许调用该 API 的 token scope
    input_schema: dict = {}  # 入参声明（校验 + 后台生成试跑表单）
    configurable: bool = False  # 是否允许后台表单新建/编辑（仅部分 kind）
    probe: str = ""          # 探针函数引用，空 = 不探
    enabled: bool = True
    module: str = ""         # adapter 模块，如 "services.kinds.doc_page"
    spec: dict = field(default_factory=dict)  # kind 专属配置（动态类来自 JSON）
```

- 静态 asset：每个 API 模块顶部 `API = APIAsset(...)`，`all_apis()` 导入清单后收集，启动自检校验 tag/route 唯一。
- 动态 asset：`logs/apis_custom.json`（可配置 kind：`doc_page`、`json_query`），读侧 `(mtime,size)` 缓存，坏条跳过并黄条提示。
- `kind` 决定三件事：用哪个 adapter、走同步还是异步、后台给不给表单。

---

## 3. 路由命名空间

| 类型 | 路径 | 说明 |
|---|---|---|
| 现有单据 | `/api/exit-permit/build-by-req` 等 4 条 | 原样保留，登记为 `kind=doc_page` |
| 动态单据 | `/api/dyn/<tag>/build-by-req` | `doc_page` 配置生成（`api-designer-design.md`） |
| 数据/抓取 | `/api/data/<tag>` | `json_query` |
| AI 能力 | `/api/ai/<tag>` | `ai_task`，长耗时走异步 |
| 媒体生成 | `/api/media/<tag>` + `/<job_id>` | `media_job` 异步 submit/poll |
| 外部协同 | `/api/sync/<tag>` 与入站 `/hook/<tag>` | `connector` 出站调用 / 入站回调 |
| 产物文件 | `/spa/H5/<dir>/<id>.html`、`/files/<kind>/<dir>/<name>` | 两套白名单各自校验，不共用正则 |

所有新路由挂在独立蓝图 `api_hub_bp`，与 `permit_bp` 不共享模块级状态；但管线函数抽到 `services/gateway.py` 共用（限流桶按 `(tag, ip)` 隔离）。

---

## 4. kind 矩阵

| kind | 用途 | 输入 → 输出 | 执行 | 需外部依赖 | 后台可配置 | 论文中的角色 |
|---|---|---|---|---|---|---|
| `doc_page` | 读 OA 表单 → 生成单页 | `requestid` → HTML URL | 同步 | 只读 SQL Server | 是（现设计） | 案例主体（第 4~6 章） |
| `json_query` | 数据查询 / 抓取 | 白名单参数 → JSON | 同步 | 只读 DB、HTTP 白名单 | 是（限定模板） | 展示"不止于表单" |
| `ai_task` | AI 摘要/抽取/问答 | 文本或参数 → JSON | 同步/异步 | LLM 兼容接口（env 凭据） | 部分（提示词、模型、限额） | 展示 AI 接入 |
| `media_job` | 图像生成 | 提示词 → 任务 + 产物 URL | 异步 | 图像模型（optional） | 部分 | 展示异步任务模型 |
| `connector` | 外部系统协同 | 事件/参数 → 结果 | 同步/回调 | 出站 REST / OA 消息 | 部分（host、凭据引用） | 展示系统协同 |

抓取、AI、图像、协同都需要代码逻辑（解析、提示词组装、重试），**后台表单不是代码执行入口**；可配置的只是声明式部分（见第 7 节）。

---

## 5. 网关管线（所有 API 同一套）

```
请求 → trace_id → CORS 预检短路 → 按 tag 查 asset（不存在/停用 → 404）
     → 限流（桶键 = (tag, client_ip)）
     → 鉴权（Api-Token 表：token → scopes，校验 requested scope ∈ scopes；
             兼容旧 EXIT_PERMIT_API_TOKEN 映射为 scope "doc_page"）
     → 入参校验（asset.input_schema：类型/必填/正则/长度；失败 400 + 回显）
     → 幂等键 / 缓存（可选，按 asset.cache 配置）
     → 执行 adapter.run(ctx, spec, params)（同步返回，或落 job 返回 202）
     → 统一成功体 / 统一错误体 {code, msg, trace_id, requestid?}
     → record_api_log(含 kind 字段) + metrics.record_generation(f"{kind}:{tag}") + probe 状态
```

关键点：

- **鉴权分 scope**：单据 token 只能调单据类；抓取/图像/AI 各发各的 token（`EXIT_API_TOKENS` 环境变量，格式 `token:scope1,scope2`）。旧 token 行为不变。
- **错误规范统一**：`AdapterError(status, msg, hint)` → 现有 `{code,msg,trace_id}` 结构；保留 400/401/404/429/500/503 语义与日志字段。
- **日志兼容**：`api_access.jsonl` 原字段不删，新增 `kind`；后台日志筛选多一个 kind 下拉，旧记录 kind 为空按 `doc_page` 处理。
- **指标兼容**：老 tag 标签保留；新 API 用 `kind:tag`，`/metrics` 仍输出同一套 `oaflask_*` 指标名。

---

## 6. 适配器契约与受控能力

每个 kind 一个模块 `services/kinds/<kind>.py`（或每个 kind 下按 API 拆 `services/kinds/<kind>/<tag>.py`）：

```python
KIND = "ai_task"
CONFIG_FIELDS = (...)          # 后台渲染的可配置项声明
SUPPORT_PROBE = True

def validate(spec: dict) -> list[str]: ...
def run(ctx, spec: dict, params: dict) -> dict:
    # 同步：返回 {"status": 200, "body": {...}}（或 media_job 提交任务返回 202 + job_id）
```

`ctx` 是唯一能力来源，adapter 不能直接碰裸能力：

| 能力 | 边界 |
|---|---|
| `ctx.db.fetch_one / fetch_all` | 复用只读 `db.py`（只 SELECT） |
| `ctx.http.request` | 仅 `spec.allow_hosts` 域名；DNS 解析后拒内网/环回/链路本地；超时 + 响应体上限；重定向不出白名单；凭据按引用注入 |
| `ctx.llm.chat` | 从环境变量取 `base_url/api_key/model`；超时、重试、token 上限；未配置返回 `AdapterError(503)`，服务不崩 |
| `ctx.artifacts.write` | 只写 `data/artifacts/<kind>/<dir>/`，文件名内核生成 |
| `ctx.notify` | 复用 `notify.py`（OA 消息），不另起渠道 |
| `ctx.jobs` | 异步任务登记/更新（`media_job` 用） |
| `ctx.log / ctx.trace_id / ctx.deadline` | 与现有一致 |

禁止：直接 `requests`/`subprocess`/`open` 任意路径/写库/跨请求全局状态。违反边界由代码评审约束，框架不提供入口。

---

## 7. 各类 API 的配置形态

**7.1 `doc_page`（已详设）**：主表/明细表/字段映射/模板，见 `api-designer-design.md`。

**7.2 `json_query`（抓取/查询）**：两种来源二选一，均为声明式：

```json
{
  "source": "sql",                      // sql | http
  "sql": {"table": "formtable_main_719", "select": ["requestId", "khmc", "sqrq"],
          "where": [{"col": "requestId", "op": "=", "param": "requestid"}], "limit": 50},
  "params": [{"name": "requestid", "type": "int", "required": true}],
  "cache_seconds": 60
}
```

`source=http` 时配 `url / allow_hosts / 响应字段映射`，返回统一 JSON。`where` 只支持 `=/in/like/范围` 白名单运算符，列名与表名正则 + `INFORMATION_SCHEMA` 校验；不接受自由 SQL。需要复杂解析的抓取（页面抽取、分页、签名）→ 写 `services/kinds/json_query/<tag>.py` 适配器，不在后台配置。

**7.3 `ai_task`**：配置里放声明式参数，提示词等模板文本可后台编辑（审计留存）：
- `prompt_template`（含 `{{变量}}` 占位，由 `params` 填充）；
- `model / temperature / max_tokens / timeout_s`（模型名白名单）；
- `output_schema`（要求 JSON 时校验）；
- 敏感：输入输出记录默认关闭，开启时写审计；凭据只以环境变量名引用。
- 例：`POST /api/ai/ai-extract` 入参 `{"requestid":"770001"}` → 适配器读单据文本 → LLM 抽取关键字段 → 返回 JSON 并落 `api_access.jsonl`。

**7.4 `media_job`**：见 `api-designer-design.md` 12.6，任务文件 `data/jobs/<id>.json`，有界线程池 `max_workers` 由配置定，幂等键 + TTL 清理。

**7.5 `connector`**：出站 `POST /api/sync/<tag>` 调外部 REST（`allow_hosts` + 凭据引用 + 超时 + 重试上限 + 幂等键）；入站 `POST /hook/<tag>` 校验签名（HMAC）后触发动作（如写一条告警或转发到 OA 消息）。只做转发与轻量编排，不做任意脚本。

---

## 8. 隔离与兼容（新增 API 不影响已有）

| 维度 | 保证 |
|---|---|
| 路由 | 老 4 条原样；新 API 全在 `api_hub_bp` |
| 注册表 | `all_flows()` 保持不变给旧逻辑用（只含 `doc_page`）；新增 `all_apis()` 给平台层用 |
| 配置 | 按 kind 分文件：`flows_custom.json`（doc_page 动态）与 `apis_custom.json`（其它）；坏文件只降级自己那一类 |
| 限流 | 桶键 `(tag, ip)`，互不挤占；重活并发上限独立 |
| 鉴权 | 按 scope 隔离，旧 token 行为不变 |
| 探针/告警 | 新 API 的 `services.<tag>` 默认 `enabled_check=False / enabled_alert=False / in_daily_summary=False`，后台按需开；`SUPPORT_PROBE=False` 的不进探针 |
| 依赖 | 抓取用 stdlib `urllib.request`；LLM/图像客户端 optional import，缺凭据只 503 |
| 数据 | 只读承诺不变；新增出站能力统一走 `ctx.http` 白名单 |

---

## 9. 运维后台改造

左侧导航在「服务目录」旁新增 **「API 管理」**（一级菜单，按 `group` 分组）：

- **列表**：tag · 名称 · kind · group · 路由 · 状态（启用/停用/探针红黄绿）· 近 24h 调用/错误率/平均耗时 · 操作（编辑/试跑/清缓存/停启/删除）。顶部筛选 kind / group / 状态。
- **新建**：先选 kind：
  - `doc_page` / `json_query` → 表单填配置，保存即生效（无需 reload）；
  - `ai_task` / `media_job` / `connector` → 表单填声明项 + 「复制适配器骨架代码」（内含 `APIAsset`、`validate`、`run` 签名），仍需人工合入并 reload。缺失适配器的 asset 列表可见但禁用试跑/启用，提示模块名。
- **详情页**：配置（按 `CONFIG_FIELDS`）、调用统计与最近日志（复用日志查询，按 tag 过滤）、探针历史、告警开关、变更审计、试跑（`_api_try_run` 扩展支持 JSON/GET 入参，不落缓存页/产物）。
- **一致性**：`console_config.services` 的键来源由 `SERVICE_KEYS = ("db",) + tuple(a.tag for a in all_apis())` 派生；列表/下拉/告警服务名全部读 `all_apis()`，后续再加新 API 不用改后台四处硬编码。

---

## 10. 落地分期

| 阶段 | 内容 | 估算 | 说明 |
|---|---|---|---|
| P0 骨架 | `APIAsset` + `all_apis()` + 注册清单；现有 4 条单据登记为 `doc_page`（仅标注，不改行为）；网关公共逻辑从 `handle_build_route` 抽到 `services/gateway.py` | 0.4d | 562 断言须全绿 |
| P1 平台页签 | 「API 管理」列表 + 详情 + 统计/日志/试跑；`api_hub_bp` 与 `doc_page` 动态配置合并 | 0.6d | 对应 `api-designer-design.md` M1~M4 |
| P2 首个新 kind | `json_query` 一个样例（如按单号查询外部/本地数据返回 JSON）+ scope token + 自检 | 0.4d | 证明"不止于表单" |
| P3 AI 样例 | `ai_task` 样例（单据摘要/字段抽取）+ 凭据/超时/限额 + 审计 | 0.5d | 可选，视演示需要 |
| P4 扩展 | `media_job` 异步任务、`connector` 出站与入站回调 | 各 0.6d | 有真实对接需求再做 |

**更省事的替代**：毕业答辩前只做 P0 + P1 + P2 中任一，已足够支撑"平台化、可扩展"的论证；其余 kinds 在设计文档与路线图中作为扩展性说明即可，不必为演示为了凑 kind 写代码。

---

## 11. 对论文叙事的映射

| 论文章节 | 内容 |
|---|---|
| 需求分析 | 平台定位：OA 协同微服务 + 统一 API 治理；出门证是 `doc_page` 实例 |
| 总体设计 | 本文件第 1 节分层 + 第 2 节 `APIAsset` + 第 5 节网关管线 |
| 详细设计/实现 | `api-designer-design.md`（`doc_page` 字段映射、模板注入、缓存、签名）+ `ops-console-requirements.md`（运维后台 R-01~R-16） |
| 扩展性验证 | kind 矩阵 + `json_query`/`ai_task` 样例（有则写实测，无则写设计与可扩展点） |
| 部署与测试 | 562+ 断言、selftest 新段、探针/告警闭环 |

---

## 12. 配置面治理：能动态配置的都收进运维后台

原则一句话：**凡是「行为/策略/文案」类配置，一律可在后台改、存 JSON、mtime 热生效；凡是「凭据/部署路径/进程级开关」类配置，只留在 `.env`，后台只读展示不落盘改写**。现有 `console_config.py` 已把巡检计划、服务明细、五个消息模板做成后台可编辑（R-16），本节把平台上其余散落在 `.env` / `config.py` 的可调项也纳入同一套机制。

### 12.1 配置分层与生效方式

| 层 | 存放 | 谁改 | 生效 | 例 |
|---|---|---|---|---|
| L1 动态策略（后台可写） | `console_config.json` 分区 / `apis_custom.json` / `flows_custom.json` | 后台表单 | `(mtime,size)` 缓存，下一次请求即生效，无需 reload，所有 worker 一致 | API 资产、巡检时间、限流阈值、缓存 TTL、告警阈值、提示词模板 |
| L2 环境凭据（后台只读展示） | `.env` | 运维 SSH | 重启 | DB 口令、`EXIT_PERMIT_API_TOKEN`、HMAC 密钥、LLM `api_key`、OA 消息 appid/secret |
| L3 部署常量（写死在代码） | `config.py` | 改代码发布 | 重启 | `SPA_ROOT_DIR`、路由前缀、日志轮转结构 |

后台「系统设置」页当前是只读展示（`_settings_rows()` 读 `config.XXX`）。改造：L1 项迁出 `.env` 改由 JSON 分区承载并给编辑表单；L2 项继续展示，标注「需改 `.env` 并重启」，不提供写入入口；L3 项不展示或折叠。

### 12.2 统一配置分区（扩展现有 `SECTIONS`）

`console_config.SECTIONS` 从 `("patrol","services","templates")` 扩为：

| 分区 | 内容 | 校验要点 |
|---|---|---|
| `patrol`（已有） | 巡检次数/时间点/宿主机告警 | 已有 |
| `services`（已有） | 各服务的巡检开关、告警开关、慢阈值、是否进日报 | 已有；键由 `all_apis()` 派生 |
| `templates`（已有） | 五个 OA 消息文案 | 已有 |
| `gateway`（新） | 默认限流 `rate_limit_per_minute` / `window_seconds`（0=关）、每 API 覆盖 `rate_limit.<tag>`、默认单页缓存 `cache_ttl_seconds`、每 API 覆盖、body 大小上限展示 | 整数区间 0~`上限`；每 API 覆盖只允许 `all_apis()` 里的 tag |
| `runtime`（新） | `public_base_url`、`h5_page_ttl_seconds`、`h5_hmac_enabled`（是否启用签名，密钥不在此）、后台会话时长、登录失败锁定阈值、日志级别 | URL 必须 `http(s)://`、TTL 0~2147483647、TTL=0 表示仅签名不过期（沿用现口径） |
| `alerts`（新） | 把现有 `ALERT_ENV_KEYS` 的六项从 `.env` 迁入：OA 消息总开关、接收人、失败/恢复阈值、冷却、webhook 地址 | 布尔/整数区间/接收人 ID 列表；与 `write_env_keys` 语义一致，迁移期两者取 `runtime 优先，缺省回退 .env` |
| `ai_providers`（新，可选） | LLM 的 `base_url / model / timeout / max_tokens / temperature`（**不含 api_key**，只存「凭据环境变量名」引用） | 模型名白名单或 ≤64 字；api_key 只引用 `env:AIFLASK_LLM_KEY` |
| `apis_custom` / `flows_custom` | 动态 API 资产（`doc_page` 与 `json_query` 声明式定义） | 见 `api-designer-design.md` 第 4 节；表名/列名正则白名单 + `INFORMATION_SCHEMA` 校验 |

所有分区沿用现有 `console_config` 的写入约定：白名单字段、类型校验、任一非法整体拒绝、`.bak` 备份、临时文件 `os.replace`、`threading.Lock`、`admin_ops.jsonl` 审计（只记变更键名，不记正文/密钥）。读取同理：文件缺失/坏 JSON 逐项回落默认并 `_degraded=True`，不抛出到请求链路。

### 12.3 热生效的两条实现路径

1. **读路径每请求（或每次 mtime 变）`load_config()`**：后台保存只改 JSON，无需通知 worker。新增 `gateway`/`runtime`/`alerts` 的读点统一走一个小访问器 `cfg_get("gateway.rate_limit_per_minute")`，内部走 `console_config.load_config()` 的 mtime 缓存，读开销是 `os.stat` 一次。
2. **配置改动广播 tick**：`console_config._persist()` 成功后写一个 `logs/.config_version` 自增整数；各 worker 在请求入口比较本地已见版本号，变了就重载派生状态（如路由内的限流桶参数、缓存的模板文本）。比每个读点都 stat 文件更省，且天然解决 4 worker 同步问题。

路径 1 对低频读点够用；限流、鉴权这类每请求必读的高频项用路径 2。

### 12.4 后台界面落点

| 页面 | 新增/改造 |
|---|---|
| 「系统设置」 | 由只读列表改为「可编辑分区 tab + 只读环境信息」：`gateway`、`runtime` 给表单；`alerts` 迁入；L2 凭据（DB 口令、HMAC 密钥、各 token）仅显示「已设置/未设置」，不给值、不提供修改 |
| 「API 管理」 | 每个 API 详情页内联覆盖项：该 API 的 `rate_limit / cache_ttl / slow_ms / enabled_alert / in_daily_summary`、所属 `group`、显示名——都写入 `gateway`/`services` 覆盖；敏感无 |
| 「告警」 | 现有阈值表单不变，存储从调用 `write_env_keys` 改为写 `alerts` 分区；迁移期读取兼容旧 `.env` |
| 「巡检配置」 | 不变（已有） |

### 12.5 明确不进后台的项（安全边界）

- 任何口令/密钥：`OA_DB_PASSWORD`、`EXIT_PERMIT_API_TOKEN`、各类 `EXIT_API_TOKENS`、`EXIT_H5_HMAC_SECRET`、`EXIT_SECRET_KEY`、`EXIT_OA_MSG_*` 里的应用凭据、LLM api_key。后台只读展示「是否已设置」，永不回显值，永不提供写入口；要改必须 SSH 改 `.env` 并重启。
- 部署路径与进程参数：`SPA_ROOT_DIR`、`EXIT_PUBLIC_BASE_URL` 的机器名部分、`PROXY_FIX_COUNT`、`gunicorn` worker 数——改了需要重启进程或跨容器一致，留在 `.env`。
- DB 连接本身：用只读账号是硬约束，后台不提供切换库/账号功能。

### 12.6 一致性与回滚

- 所有动态配置写前 `.bak`，后台给「导出/导入/恢复默认」三处已有入口复用；`/admin/alerts/patrol/export|import|reset` 模式复制到每个新分区。
- 导入走全量校验，失败整体拒绝；保存单分区失败不污染其它分区（现有 `save_section` 语义）。
- 每次保存写 `admin_ops.jsonl`（event=`config_save`，含分区、变更键名、操作人、IP），日志页按 event 过滤。
- 配置降级（`_degraded=True`）时后台顶部黄条提示哪些字段回落了默认，避免「以为改了其实没生效」。

### 12.7 实施顺序（并入第 10 节分期）

| 步骤 | 内容 | 估算 |
|---|---|---|
| C1 | `gateway`/`runtime` 两分区 + `cfg_get` 访问器 + 每请求高频项版本 tick | 0.4d |
| C2 | 「系统设置」页改可编辑表单 + L2 凭据只读区 | 0.3d |
| C3 | `alerts` 六项从 `.env` 迁入 JSON、读取兼容双源 | 0.2d |
| C4 | 「API 管理」详情页内联覆盖项（依赖第 10 节 P1） | 0.2d |
| C5 | `ai_providers` 声明式分区（依赖 P3 是否有真实 AI 接入） | 0.2d |

**更省事的替代**：答辩前只做 C1 + C2（0.7d），把最常被问到的「限流/缓存/后台会话/公网地址」先做成后台可改；`alerts` 迁 JSON 与 `ai_providers` 视 AI 样例是否需要再做。
