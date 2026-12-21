# 备用方案：运维后台平台化与配置面治理（暂不实施）

> 状态：**备用方案（存档，不实施）**。整理日期：2026-12-18。
> 用途：记录本轮讨论过的改动与优化构想，供后续立项或论文「后续工作」章节引用。当前代码不动，562 断言基线不变。
> 关联详细设计：`docs/api-platform-design.md`（平台三层架构 + 第 12 节配置面治理）、`docs/api-designer-design.md`（`doc_page` 单据类后台可视化配置的详细设计）。
> 本文件只做汇总与取舍，字段级/接口级细节以两份设计稿为准。

---

## 1. 背景与定位修正

- 系统真实定位不是「出门证生成服务 + 后台」，而是 **OA-Flask 协同微服务 + 运维后台（统一 API 治理平台）**。
- 现有 719 / 720 / 724 / 726 四条流程只是平台中 `kind=doc_page` 的一个业务实例，用来贯穿设计章节；
- 平台应能承载数据抓取、AI 调用、图像生成、外部系统协同等其它类型 API，且新增类型不得影响已上线 API。

---

## 2. 方案总览（三条线 + 可选运维小项）

| 线 | 目标 | 详细设计 | 估算 |
|---|---|---|---|
| A 平台化 | `APIAsset` 统一资产模型 + `kind` 适配器 + 统一网关管线，支撑多类型 API | `api-platform-design.md` 第 1~11 节 | P0~P2 ≈ 1.4d，P3/P4 可选 |
| B 后台建 API | 「API 管理」页签：表单新建/编辑/启停/试跑 `doc_page`，保存即生效免 reload | `api-designer-design.md` 第 1~11 节 | ≈ 1.0~1.2d（含在 A 的 P1） |
| C 配置面治理 | 行为/策略类配置收进后台 JSON 分区热生效；凭据留 `.env` 只读展示 | `api-platform-design.md` 第 12 节 | C1~C5 ≈ 1.3d，最小 C1+C2 ≈ 0.7d |
| D 运维小项（可选） | 巡检计划与实际 cron 偏差提示、726 测试流程默认不进日报/告警、过期单页清理、CSP 头、文档数字口径统一 | 见第 5 节 | ≈ 0.8d |

---

## 3. 线 A/B：平台化与后台建 API（关键决策）

### 3.1 分层

```
管理面 console_admin（API 管理 / 日志 / 巡检 / 告警 / 设置）
控制面 APIAsset 注册表（tag · kind · group · route · scopes · 限流/超时/缓存 · 启停）
网关层 services/gateway.py（trace_id → CORS → 限流 → scope 鉴权 → 入参校验 → 幂等/缓存 → 执行 → 统一错误体 → 日志/指标/探针）
执行面 kind 适配器（受控 ctx：ctx.db 只读 / ctx.http 白名单 / ctx.artifacts 固定目录 / ctx.llm）
```

### 3.2 关键约束（做过取舍的结论）

- **不能 `add_url_rule` 动态加路由**：gunicorn 4 worker 各持进程内蓝图，动态加只对一个 worker 生效。改为固定路由 `/api/dyn/<tag>/build-by-req` 与 `/api/x/<kind>/<tag>`，请求时按 tag 查 JSON 配置（mtime 缓存），保存即对所有 worker 生效。
- **动态可生成的只有「标准单据型」**：单主表 + `_dt1` + 列映射 + 已有/粘贴模板。724 这类三控件分别查三张表的特殊解析、自定义计算与交互，以及所有非单据 kind 的逻辑，必须写适配器代码。后台只填该 kind 声明的配置项，不执行任意逻辑（防把代码执行/SSRF 权限暴露给后台）。
- **kind 矩阵**：

| kind | 输入 → 输出 | 执行 | 后台可配程度 |
|---|---|---|---|
| `doc_page` | `requestid` → HTML 单页 | 同步 | 可配（列映射、模板、缓存、限流） |
| `json_query` | 白名单参数 → JSON | 同步 | SQL/HTTP 声明式可配，复杂逻辑写小适配器 |
| `ai_task` | 文本/单据 → 结构化结果 | 同步/异步 | 提示词、模型、温度、上限可配；api_key 只引用环境变量名 |
| `media_job` | 任务参数 → 产物 URL | 异步 submit/poll | 部分可配 |
| `connector` | 出站 REST / 入站 hook | 同步/回调 | host 白名单、凭据引用、幂等 |

- **隔离老 API**：新路由挂 `api_hub_bp`，与 `permit_bp` 不共享限流表/缓存/线程池；配置分文件 `flows_custom.json` vs `apis_custom.json`；`all_flows()` 保持仅 `doc_page`，新增 `all_apis()` 给平台层；token 按 scope 隔离；产物目录 `/files/<kind>/...` 独立白名单；新 kind 默认不进探针/告警/日报。
- **安全边界**：表名/列名正则白名单 + `[name]` + `INFORMATION_SCHEMA` 存在性校验，只 SELECT；`ctx.http` 白名单域名 + DNS 解析后拒内网/环回；`hook` 入站 HMAC；适配器拿不到裸 `requests`/`subprocess`；模板正文属受信任可写 JS 内容，写审计；后台写入口保留 `_reject_cross_site_write`。
- **图像/AI 异步**：`POST /api/x/media/<tag>` 返 202 + `poll`，进程内有界线程池（`max_workers=1`），任务文件 `tmp + os.replace` 原子写，`Idempotency-Key` 幂等，过期清理；单机多 worker 只由提交方执行可接受，要重启不丢再换外部队列。

### 3.3 分期（可裁剪）

| 阶段 | 内容 | 估算 |
|---|---|---|
| P0 | `APIAsset` + `all_apis()` + 抽 `services/gateway.py`；4 条单据仅标注 `kind=doc_page` 不改行为；562 断言全绿 | 0.4d |
| P1 | 后台「API 管理」列表/详情/统计/试跑 + `doc_page` 动态配置 | 0.6d |
| P2 | `json_query` 样例 + scope token + `selftest.py` 新增 `[31] 动态 API` 段 | 0.4d |
| P3 | `ai_task` 样例（单据摘要/字段抽取），可选 | 0.5d |
| P4 | `media_job` / `connector`，有真实对接再做 | 各 0.6d |

**最小可用切法**：只做 P0 + P1（约 1.0d），P2~P4 留在设计与路线图里作扩展性说明。

---

## 4. 线 C：配置面治理（关键决策）

原则：**行为/策略/文案类 → 后台表单写 JSON 分区，热生效；凭据/部署路径/进程参数 → 留在 `.env`，后台只读展示「已设置/未设置」，永不回显、永不提供写入口。**

| 层 | 存放 | 例 |
|---|---|---|
| L1 动态策略（后台可写） | `console_config.json` 分区 / `flows_custom.json` / `apis_custom.json` | API 资产、巡检时间点、服务开关、限流阈值、缓存 TTL、告警阈值、提示词模板 |
| L2 环境凭据（只读） | `.env` | DB 口令、各类 token、HMAC 密钥、LLM api_key、OA 消息凭据 |
| L3 部署常量（不入后台） | `config.py` / `.env` | `SPA_ROOT_DIR`、`PROXY_FIX_COUNT`、worker 数、DB 连接本身 |

- **新增配置分区**：`gateway`（默认/按 API 限流、缓存 TTL）、`runtime`（公网地址、H5 过期秒数、签名开关、后台会话、登录锁、日志级别）、`alerts`（原 `ALERT_ENV_KEYS` 六项迁移，迁移期 JSON 优先回退 `.env`）、`ai_providers`（模型参数，不含 api_key）、`apis_custom` / `flows_custom`。
- **热生效两条路径**：低频读点走 `load_config()` 的 `(mtime,size)` 缓存；限流/鉴权等每请求高频项用 `logs/.config_version` 版本号 tick，解决 4 worker 同步。
- **写入约定沿用现有**：白名单字段、整数/枚举校验、任一非法整体拒绝、`.bak`、原子 `os.replace`、`threading.Lock`、`admin_ops.jsonl` 审计（只记变更键名）；坏 JSON 逐项回落默认并 `_degraded=True` 顶部黄条提示。
- **后台落点**：「系统设置」改为可编辑分区 tab + 只读凭据区；「API 管理」详情页内联该 API 的限流/缓存/慢阈值/告警/日报覆盖项；告警阈值改存 `alerts` 分区；巡检配置不变。

| 步骤 | 内容 | 估算 |
|---|---|---|
| C1 | `gateway`/`runtime` 分区 + `cfg_get` 访问器 + 版本 tick | 0.4d |
| C2 | 「系统设置」可编辑表单 + L2 只读凭据区 | 0.3d |
| C3 | `alerts` 六项迁 JSON、读取兼容双源 | 0.2d |
| C4 | 「API 管理」详情页内联覆盖项（依赖 P1） | 0.2d |
| C5 | `ai_providers` 分区（依赖 P3） | 0.2d |

---

## 5. 线 D：可选运维小项（与平台化正交，可单独做）

| 项 | 内容 | 估算 |
|---|---|---|
| D1 巡检调度提示 | 仓库内无调度器，`probe.py` 靠 cron 触发；后台已能配多个时间点但实际频率由 cron 决定。改法零风险：巡检页显示「最近探针时间 vs 计划时间点」偏差并黄条提示，部署文档明确 cron 间隔 ≤ 最小时间点间隔 | 0.3d |
| D2 726 展示隔离 | `DEFAULT_SERVICES["726"]` 目前巡检/告警/日报全开；建议默认不进日报与告警，演示需要时后台手动开，或文案标「测试」 | 0.2d |
| D3 过期单页清理 ✅ 已完成（P1-3） | `data/www/spa/` 按 mtime 清理超过 N 天（`EXIT_SPA_CACHE_KEEP_DAYS`，默认 30）的历史页：大盘服务卡「清理过期（>N 天）」→ `POST /admin/cache/clean_expired`（同 R-08 的目录校验/锁/JSON 口径，审计 `cache_expired_clean`/`cache_expired_denied`）；占用展示见服务卡、服务目录、设置页运行环境 | 0.3d |
| D4 CSP 头 | H5 与后台全内联无外链，可直接加 `Content-Security-Policy: default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:` | 0.05d |
| D5 文档口径统一 | `expansion-roadmap.md` / `thesis-traceability.md` 残留 `377 项`、`ops-console-requirements.md` 残留 `510 PASS`，统一到 562 或标快照日期 | 0.1d |
| D6 726 模板残留 | 模板第 545 行 `fetch(API + '/api/form?...')` 指向不存在接口；`applyState` 对真实数据岛也生效（`?state=void`/`?empty=1` 可改真实单页）。写入「726 模板转正前清理清单」即可 | 0.1d |
| D7 无效残留 | `requirements.txt` 的 `waitress==2.1.2` 无人引用；`uwsgi.ini` 宝塔残留，可删 | 0.05d |

---

## 6. 明确不做（边界）

- 任何口令/密钥的后台写入或回显。
- 后台切换数据库/只读账号（只读硬约束）。
- 后台自由 SQL 片段或任意代码执行。
- 「配置驱动通用引擎」替代各 `services/*.py`：字段差异大于抽象收益，路线图已明确反对。
- pytest 迁移、`console_admin.py` 拆分：毕设阶段收益有限，不影响功能。

---

## 7. 风险与回滚

| 风险 | 缓解 |
|---|---|
| 动态配置写坏/漂移 | 白名单 + 类型校验 + `.bak` + 原子写 + 导入全量校验 + `_degraded` 提示；可一键恢复默认 |
| 表名/列名拼接注入 | 正则 `^[A-Za-z_][A-Za-z0-9_]*$` + `[name]` + `INFORMATION_SCHEMA` 校验；不接受自由 SQL |
| 外呼 SSRF | 白名单域名 + DNS 后拒内网/环回 + 超时 + 响应体上限 |
| 老 API 受影响 | 独立蓝图/配置文件/目录白名单；`all_flows()` 语义不变；每阶段以 562 断言全绿为准入门槛 |
| 适配器依赖缺失 | 抓取用 stdlib `urllib.request`；LLM/图像 SDK optional import，缺则仅该 API 返 503，服务照常启动 |
| 实施到一半中断 | 按阶段可独立交付：P0 只加标注不改行为，C1/C2 可单独上线，任一阶段回退只需还原对应文件与 JSON 分区 |

---

## 8. 恢复实施时的入口

1. 先读 `docs/api-platform-design.md` 第 1~11 节（线 A/B）与第 12 节（线 C）。
2. 按第 3.3 / 4 节选阶段；每阶段完成须跑 `python selftest.py` 确认 562+ 断言全绿，并按需新增 `[31] 动态 API` 段。
3. 新增配置分区写入 `logs/console_config.json`，后台保存后检查 `logs/admin_ops.jsonl` 审计记录。
4. 文档同步：`README.md` 流程/断言口径、`MANUAL.md` 目录树与章节、`docs/thesis-traceability.md` 矩阵。
