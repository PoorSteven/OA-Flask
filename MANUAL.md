# 出入厂单据核验 API · 架构与使用手册

> 适用版本：**v1.1.0**（2026-12 迭代后）。覆盖 719 / 720 / 724 / 726 四类单据（726 为毕业演示用测试流程）。
> 版权：By：胡绍楠 制作。
> 本文与代码同步维护 —— 改了架构就改这里，别让它变成传说。

**版本沿革**：`1.0.0` 首版上线（四流程 H5 核验 + 只读查库 + 运维后台）；**`1.1.0`**（当前）完成节点 ID 化（仅 719/720/724）、720 上级主管 `sjzg`、后台 security「异常请求」面板与宝塔日志路径、`_render_security()` 日志缺失 500 修复、selftest 838 条。版本号取值优先级 `APP_VERSION` > `version.json` > `1.1.0`。

**本迭代变更速览（相对上一版手册）：**

- **完成节点 ID 化**：流程「完成节点」配置从「填中文节点名」改为「填 `workflow_nodebase.id`」，判定走 `nodeid IN (...)` 精确匹配（不再依赖中文 LIKE，彻底避开 cp936 下中文 LIKE 恒 0 行的坑）。**仅 719 / 720 / 724 生效**；726 是毕业演示用测试流程，仍只按 `currentnodetype=3` 归档口径，不套用节点 ID 抬升逻辑，未来新增流程也不默认套用（接入时在 service 里显式传 `complete_node` 才生效）。
- **720 新增「上级主管」字段 `sjzg`**：主表取值后经 `resolve_user_name` 解析为姓名，模板 `temp_exit_720.html` 已展示。
- **后台新增 security「异常请求」面板**：解析 gunicorn error log 里的非法请求行，按 IP / 攻击类型聚合，标注云厂商来源线索，供管理员看谁在扫。日志路径按 `EXIT_GUNICORN_ERROR_LOG` → `/www/wwwlogs/python/OA-Flask/gunicorn_error.log` → `logs/gunicorn_error.log` 取第一个存在的；日志缺失/为空时页签照常渲染（不再 500）。
- **R-03 时钟相关自测修正**：修正了自测里依赖当前时钟的断言，避免跨天/跨时区抖动；随后补充 security 缺日志/空日志两条断言，自测现在 838 条全部通过。
- **版权署名**：只在后台运维页体现——每个页面页脚与登录页 hero 底部写「By：胡绍楠 制作」，唯一来源 `config.APP_AUTHOR`。四个 H5 凭证页（719/720/724/726）**不带署名**，保持单据本身的业务干净度。
- **数据库权限补充**：只读账号 GRANT SELECT 补充 `workflow_base`、`workflow_flownode`（后台列可选完成节点、节点 ID 解析都要用），完整表清单见 7.1。
- 后台页签现为 6 个：大盘 / 服务目录 / 日志审计 / 告警 / 系统设置 / 异常请求；统一后台入口、写操作守卫、告警巡检与消息模板、后台导出等详见第 6、10 章。

---

## 目录

1. [这个系统在做什么](#1-这个系统在做什么)
2. [目录结构与文件职责](#2-目录结构与文件职责)
3. [架构总览](#3-架构总览)
4. [一次 build 请求的完整生命周期](#4-一次-build-请求的完整生命周期)
5. [缓存与指纹：这里有个容易误解的点](#5-缓存与指纹这里有个容易误解的点)
6. [接口清单](#6-接口清单)
7. [配置项清单](#7-配置项清单) —— 含 [7.1 数据库账号必须是只读账号](#71-数据库账号必须是只读账号)
8. [数据契约](#8-数据契约)
9. [模板机制](#9-模板机制)
10. [安全边界](#10-安全边界)
11. [部署、运维与排障](#11-部署运维与排障) —— 含 [11.4 错误分级](#114-错误分级靠-dberrorstage-一步定位)
12. [已知限制与短板](#12-已知限制与短板)

---

## 1. 这个系统在做什么

泛微 OA（ecology）里走完审批的出入厂单据，在归档节点调用本服务。服务做三件事：

1. **查库** —— 按 `requestid`（流程实例 ID）从 SQL Server 拉出主表、物资明细、审批流转记录。
2. **渲染** —— 读 `templates/*.html`，把数据以 JSON 形式注入页面里的一个数据岛，输出自包含单文件 H5（内联 CSS + 内联 JS，零外部依赖，断网也能看）。
3. **落盘** —— 写到 `data/www/spa/H5/{exit|temp-exit|internal-exit|test-exit}/{requestid}.html`，返回单页地址。

**本服务不生成二维码。** 二维码是泛微 OA 自带的二维码控件画的，OA 只在归档节点调一次 build 接口、把返回的 `url` 存进表单字段，二维码控件引用那个字段。所以：

- 单页在校验通过、响应返回的那一刻**必然已经落盘**（`_atomic_write` 完成后才 `jsonify`），OA 不可能推到二维码而页面还没生成。
- 若 OA 侧扫码 404，问题一定在「存进字段的 url 不对」或「单页被清理」，不是时序竞争。
- `url` 给了 `EXIT_PUBLIC_BASE_URL` 才是绝对地址；不留则 OA 必须自己拼域名，这是 404 的第二大原因。

支持的单据：

| 单据 | 流程 ID | 主表 | 明细表 | 输出目录 | URL 前缀 |
|---|---|---|---|---|---|
| 出门证 | 719 | `formtable_main_719` | `formtable_main_719_dt1` | `H5/exit` | `/spa/H5/exit` |
| 物资临时出厂凭单 | 720 | `formtable_main_720` | `formtable_main_720_dt1` | `H5/temp-exit` | `/spa/H5/temp-exit` |
| 内部物资出门证 | 724 | `formtable_main_724` | `formtable_main_724_dt1` | `H5/internal-exit` | `/spa/H5/internal-exit` |
| 物资出门线上审批(测试) | 726 | `formtable_main_726` | `formtable_main_726_dt1` | `H5/test-exit` | `/spa/H5/test-exit` |

> 720 临时出厂凭单有「是否回厂 (`sffhcq`)」联动：选「否」时预计返厂时间 `yjfcsj` 在数据层直接置空，模板不用自己判空。720 另外展示「上级主管 (`sjzg`)」。
> 726 是毕业演示用测试流程，字段结构和 719 几乎一致（少一个「指定财务审核」），使用独立模板 `test_exit_726.html`，状态口径不读「完成节点」配置。

**它不是电子签章，不承担法律效力。** 各模板底部都固定写明「签字与印章仍以纸质单据为准」。

> 本服务只做单据核验这一件事。早期试验过的 `/api/ai-detect`（AI 图片取证）已下线删除，不要再引用。

除 build 接口外，本服务还提供一个**统一管理后台**（`/admin/login` 一个入口，六个页签：大盘 / 服务目录 / 日志审计 / 告警 / 系统设置 / 异常请求）、健康探活端点（`/healthz`、`/readyz`）、Prometheus 指标（`/metrics`），以及配套的探针/告警/消息推送脚本，详见第 6、11 章。

### 1.1 架构总览图

一张图看全系统：请求主链路（OA → 装配 → 接入 → 业务 → 公共 → 数据 → SQL Server）与旁路运维链路（探针 / 告警 / 调度推送）完全隔离，`OPS_ENABLED` 是运维链路的一键总闸。

```mermaid
flowchart TB
    OA["泛微 OA 归档节点<br/>(Java / Groovy)"]

    subgraph 主链路["主链路 · 业务 API（不受 OPS_ENABLED 影响）"]
        direction TB
        APP["装配层 app.py<br/>create_app · trace_id · CORS · 统一错误<br/>/healthz /readyz /metrics"]
        ROUTE["接入层 routes/permit_api.py<br/>限流 429 → 鉴权 401 → 取单号<br/>→ 白名单 400"]
        SVC["业务层 services/exit_719.py 等 4 个<br/>query_doc_bundle_xxx → 结构化 dict<br/>build_h5_html_xxx → 完整 HTML"]
        COMMON["公共层 services/common.py<br/>模板注入 · MD5 指纹 · 缓存判断<br/>原子写 · H5 签名 · 按路径锁"]
        DB["数据层 db.py<br/>pymssql 只读 SELECT · DbError(stage, cause)"]
        APP --> ROUTE --> SVC --> COMMON --> DB
    end

    SS[("SQL Server<br/>ecology（泛微 E9）")]
    H5[("单页落盘<br/>data/www/spa/H5/.../{requestid}.html")]

    DB --> SS
    COMMON --> H5

    subgraph 旁路["旁路 · 运维（与主链路零耦合，daemon 线程 / cron）"]
        direction TB
        PROBE["probe.py 探针<br/>查库 + 跑流程 → logs/health.json<br/>probe_history.jsonl"]
        SCHED["巡检调度线程<br/>start_patrol_scheduler<br/>文件锁多 worker 去重 · 到点触发"]
        NOTIFY["notify.py 告警状态机<br/>evaluate_alerts → send_oa_message"]
        OPS{"OPS_ENABLED<br/>运维总闸（默认 1，置 0 一键隔离）"}
        CONSOLE["console_admin.py 后台 6 页签<br/>大盘/服务目录/日志审计/告警/设置/安全<br/>读日志 + 探针 + 配置"]
        PROBE --> NOTIFY --> SCHED
        OPS -. 闸门 .-> PROBE
        OPS -. 闸门 .-> NOTIFY
        OPS -. 闸门 .-> SCHED
        CONSOLE --> PROBE
    end

    OA -->|POST /api/{flow}-permit/build-by-req| APP
    H5 -->|返回 url，OA 存进字段，二维码控件引用| OA
    SCHED -->|"到点自动推送<br/>OA 消息 / Webhook"| OA

    classDef main fill:#e8f0fe,stroke:#4285f4;
    classDef ops fill:#fef3e8,stroke:#f4a340;
    classDef store fill:#e8f5e9,stroke:#34a853;
    class APP,ROUTE,SVC,COMMON,DB main;
    class PROBE,NOTIFY,SCHED,CONSOLE ops;
    class SS,H5 store;
```

> 读图要点：① 主链路（蓝）是业务 API，与运维链路（橙）无调用关系，运维线程挂了不影响出单；② `OPS_ENABLED`（菱形）是旁路的总闸，置 0 时探针/告警/调度全部停摆，业务照常；③ 探针与调度都是 daemon 线程 + 文件锁去重，`probe.py --quiet` cron 兜底，到点自动推 OA，无需手动点「立即检测」。

---

## 2. 目录结构与文件职责

```
OA-Flask/
├── app.py                     应用工厂 create_app() 装配层
│                              蓝图注册 · 请求追踪(trace_id / X-Request-Id) · CORS 白名单
│                              · ProxyFix · 安全响应头 · 统一 JSON 错误 · /healthz /readyz /metrics
├── config.py                  配置唯一来源
│                              只读环境变量 + .env；_env_int 安全解析；write_env_keys 写回 .env
│                              · 版本号/发布记录 · 后台口令与登录策略 · 告警/消息配置 · check_db_config()
├── flows.py                   ★ 流程注册表 FLOWS：一种单据 = 一行 FlowDefinition
│                              路由生成 · SPA 白名单正则 · 探针 · 服务目录/大盘 全部从它派生
├── db.py                      SQL Server 访问（只读账号，仅 SELECT）
│                              连接 · DbError(stage) · 字段解析器 · 流程状态/完成节点 · 流转日志 · 可选节点
├── services/
│   ├── common.py              ★ 核心公共层：文本取值 · 模板注入 · 指纹 · 原子写 · 签名 · 缓存决策
│   ├── exit_719.py            719 查库 + 组装（读完成节点配置）
│   ├── temp_exit_720.py       720 查库 + 组装（含 sjzg 上级主管，读完成节点配置）
│   ├── internal_exit_724.py   724 查库 + 组装（读完成节点配置）
│   └── test_exit_726.py       726 查库 + 组装（测试流程，不读完成节点）
├── routes/
│   └── permit_api.py          接入层：4 个 build 接口（由 FLOWS 循环注册）+ /spa 文件服务
│                              鉴权 · 限流 · 单号提取与校验 · 全分支日志
├── auth_admin.py              后台登录中心：登录/登出/改口令/登录审计 · 失败限流与锁定
├── console_admin.py           统一后台渲染（登录壳 + 6 页签）与全部 /admin/* 路由
│                              大盘聚合 · 服务/日志/告警/模板/巡检 · 异常请求面板 · 导出
├── console_config.py          后台可编辑配置（logs/console_config.json）读写与严格校验
│                              三分区 patrol / services / templates · 审计写 admin_ops.jsonl
├── logger_admin.py            jsonl 访问日志读写、聚合、轮转；审计文件裁剪；客户端 IP
├── probe.py                   健康探针：数据库 + 四流程真实查询，结果落盘 logs/health.json
│                              历史记录 · 服务/探针配置 · 每日巡检摘要 · 告警评估
├── notify.py                  告警通知：状态机（触发/恢复/冷却/确认）· OA 消息(RSA) · Webhook
│                              消息模板渲染 · 告警记录/静默
├── metrics.py                 进程内指标计数器 + Prometheus 文本输出
├── sysmon.py                  宿主机监控采集（CPU/内存/磁盘/负载/进程/日志目录，趋势写 logs/sys_metrics.jsonl），供后台系统卡片
├── db_check.py                数据库连通性诊断，把错误码翻译成处置建议（ERROR_HINTS）
├── selftest.py                838 条逻辑自检，不连库，含健康端点/追踪/时钟稳定性断言
├── deploy_common.py           部署参数唯一口径（WORKERS/THREADS/TIMEOUT/BIND/PORT 等）
├── gunicorn_conf.py           生产 gunicorn 配置（chdir/user/sync/pidfile/日志路径）
├── start.sh                   服务器：启动 gunicorn（参数取自 deploy_common，可被 .env 覆盖）
├── reload.sh                  服务器：重启并验证 CORS/鉴权/健康
├── deploy.ps1                 本地：编译检查 → 打包 → 上传 → 远端重启
├── fix_online.sh              服务器：现场诊断（端口/进程/配置/日志）
├── Dockerfile / uwsgi.ini     容器化与非 gunicorn 部署参考
├── requirements.txt           6 个依赖（Flask/pymssql/python-dotenv/waitress/gunicorn/rsa）
├── .env.example               环境变量模板 + OA 对接说明
├── templates/                 ★ 四个 H5 版式，HTML 全部在这里
│   ├── exit_719.html
│   ├── temp_exit_720.html     含 sjzg 上级主管展示
│   ├── internal_exit.html
│   └── test_exit_726.html     测试版（测试徽章、OA 流程态拦截）
├── docs/                      设计/需求/迭代/验收文档（与运行无关）
├── data/www/spa/H5/           产物落盘。运行时自动创建，不入 git
└── logs/                      运行日志与状态（api_access.jsonl / admin_auth.jsonl / admin_ops.jsonl
                               / deploy.jsonl / health.json / alert_state.json / alerts.jsonl / notify.jsonl 等），不入 git
```

> 这里刻意不标行数 —— 行数每次改动都变，标了必然过期。

**一条强约束**：`services/*.py` 里不允许出现 HTML。页面一律在 `templates/`，`selftest.py` 会检查 service 里不含 `<style>`。

**一条新约定（本迭代）**：配置字段、页面、路由、探针、后台服务键，凡是「按流程维度」的东西，都从 `flows.py` 的 `FLOWS` 派生，不要在各处再各写一遍流程名。新增一个流程的最小改动是：`flows.py` 加一行 + 写一个 `services/xxx.py` + 加一个模板 + 在 `config.py` 加目录/前缀常量。

---

## 3. 架构总览

### 3.1 分层

```
  泛微 OA 归档节点（Java / Groovy）
        │  POST /api/{exit|temp-exit|internal-exit|test-exit}-permit/build-by-req
        │  {"requestid": "353228"}   Header: X-Api-Token（如启用）
        ▼
┌──────────────────────────────────────────────────────────────┐
│ 装配层   app.py:create_app()                                 │
│   before_request 定 trace_id / 计时 → OPTIONS 短路 204        │
│   after_request 先记指标、再加 CORS 头                        │
│   统一 JSON 错误（400/404/405/413/500）· 安全响应头            │
│   /healthz（存活）· /readyz（就绪）· /metrics（Prometheus）    │
└───────────────────────────┬──────────────────────────────────┘
                            ▼
┌──────────────────────────────────────────────────────────────┐
│ 接入层   routes/permit_api.py                                 │
│   限流(429) → 鉴权(401) → 取单号 → 白名单校验(400)             │
│   → 调 services.common.generate_or_read_page                  │
│   所有分支写 api_access.jsonl（含 trace_id）                   │
└───────────────────────────┬──────────────────────────────────┘
                            ▼
┌──────────────────────────────────────────────────────────────┐
│ 业务层   services/exit_719.py 等 4 个                         │
│   query_doc_bundle_xxx(req_id) → 结构化 dict（主单 + items +  │
│                                flowLogs + status/statusLevel） │
│   build_h5_html_xxx(data, data_hash) → 完整 HTML              │
└───────────────────────────┬──────────────────────────────────┘
                            ▼
┌──────────────────────────────────────────────────────────────┐
│ 公共层   services/common.py                                   │
│   模板占位注入 · MD5 指纹 · 缓存判断 · 原子写 · H5 签名        │
│   进程内按路径锁                                               │
└───────────────────────────┬──────────────────────────────────┘
                            ▼
┌──────────────────────────────────────────────────────────────┐
│ 数据层   db.py                                                │
│   pymssql 只读 SELECT · DbError(stage, cause)                 │
│   字段/人员/组织/下拉解析 · 流程状态 · 完成节点 · 流转日志      │
└───────────────────────────┬──────────────────────────────────┘
                            ▼
                   SQL Server：ecology（泛微 E9）

  旁路（同进程/相邻进程，与 build 请求不抢主链路）：
    probe.py  ──查库+跑流程──▶ logs/health.json ──`/readyz` 读它
       │                              │
       └─ notify.py ◀── 告警评估 ─────┘──▶ OA 消息 / Webhook（告警状态机）
    console_admin.py ──读日志/探针/配置──▶ /admin/*（统一登录，6 页签）
```

关键点：

- **装配层不写业务**：`app.py` 只负责「请求进来先干什么、出去前加什么头、出错怎么回」。具体单据逻辑一律在 `services/*.py`。
- **接入层不写 SQL**：`permit_api.py` 只负责「这个请求合不合法、该调哪个流程」，查库在业务层，连库在 `db.py`。
- **流程通过注册表驱动**：`flows.py` 的 `FLOWS` 是唯一流程清单，路由、SPA 白名单、探针检查项、后台服务目录/大盘的键都由它派生；`services/*.py` 通过 `FlowDefinition.query_ref/render_ref` 延迟导入，避免 import 顺序把 pymssql 绑死。
- **缓存与渲染在公共层**：四个流程共用同一条「查库 → 指纹 → 决定读缓存还是重渲染 → 原子写 → 返回」的路径，不存在某个流程绕过缓存直接写盘。
- **后台是独立蓝图**：`auth_admin`（登录）+ `console_admin`（页面与操作）两个蓝图挂在同一 app 上；后台所有写操作都有跨站来源守卫（见 10 章）。

### 3.2 为什么这样分层

- **改一个流程不动其它流程**：719/720/724/726 各自一个文件，字段差异各管各的；公共的指纹、缓存、签名逻辑只有一份，改一次全生效，不会出现「719 修了缓存 bug，720 没修」。
- **接入口收敛校验**：单号合法性、鉴权、限流只在接入层做一次。`is_valid_request_id` 是挡在 SQL 前的唯一一道闸——`requestid` 是 int 列，传字母会抛类型转换异常，传超长数字会溢出，传空会整表扫描，全部在进库前拦掉。
- **数据层可单独诊断**：`db.py` 每个查询都带 `stage` 名（如 `719.main`、`flow.complete_node`），异常包装成 `DbError(stage, cause)` 往上抛，接口 503 响应直接回 `stage`，排障不用翻日志猜是哪一步挂了（见 11.4）。
- **模板与代码分离**：页面是独立 HTML，改版式不用动 Python；模板里只有唯一一个数据岛占位符，注入逻辑集中在一处（见第 9 章）。
- **失败有层级**：参数错（400）、没授权（401）、没这个单（404）、库挂了（503）、代码 bug（500）、限流（429）语义分明，OA 侧能按状态码决定重试还是告警。

### 3.3 各 service 的形态（一致性示例，以 720 为例）

每个 `services/xxx.py` 只有两个公开入口，名字与签名固定：

```python
def query_doc_bundle_720(requestid) -> dict:   # 自己建连/关连，查库并组装 dict
    ...
    return data

build_h5_html_720 = make_h5_builder(TEMPLATE_FILE)  # 模块级 builder，签名 build(doc_data, data_hash="")
```

以 720（`services/temp_exit_720.py`）为例，`query_doc_bundle_720(requestid)` 的骨架是：

1. `req_id = int(requestid)` → `get_db_connection()` → `cursor(as_dict=True)`（`finally` 里 `conn.close()`）。
2. 主表：`fetch_one(cursor, "720.main", "SELECT TOP 1 * FROM formtable_main_720 WHERE requestId = %s", (req_id,))`；取不到行 → `raise LookupError(...)`（接入层转 404）。
3. 字段解析：
   - 人员字段 `sqr` → `resolve_user_name(cursor, ...)`；`sjzg`（上级主管）同样走 `resolve_user_name`；
   - 部门 `sqbm` / 单位 `sqdw` → `resolve_org_name(cursor, value, "dept"|"company")`；
   - 下拉 `cclx` → `resolve_select_label(cursor, "formtable_main_720", "cclx", raw)`；
   - 是否回厂 `sffhcq` 走 `resolve_select_label` 取显示名；显示名为「否」时 `yjfcsj` 置空；
   - 车牌 `plate` 取主表 `cphm`（724 是 `cph`）。
4. 明细：`fetch_all(cursor, "720.detail", "SELECT * FROM formtable_main_720_dt1 WHERE mainid = %s ORDER BY id ASC", (main_id,))`（`main_id = main_row.get("id")`），逐行组装 `{no, name, unit, qty, note}`（`name` 来自 `wzmcjgg`）。
5. 流程状态：`complete_node = console_config.get_service_complete_node("720")`，再 `query_flow_status(cursor, req_id, complete_node)` → `(status, statusLevel)`。
6. 流转日志：`query_flow_logs(cursor, req_id)`。
7. 组装返回 dict（字段见 8.1、8.2、8.4），带 `snapshotAt`。

渲染侧没有 `render_720` 这种函数：模块级 `build_h5_html_720 = make_h5_builder(TEMPLATE_FILE)`，调用签名为 `build(doc_data, data_hash=...)`，四个 service 共用同一套注入逻辑（见 9.1）。

四个 service 的差异只在：查哪张主表/明细表、字段清单不同、状态口径是否读完成节点（719/720/724 读，726 不读）。**没有哪个 service 自己写文件、算指纹或加签名**，这些全在公共层。

### 3.4 流程注册表 `FLOWS`

`flows.py` 声明 `FlowDefinition`（frozen dataclass），字段：

| 字段 | 含义 | 来源/示例 |
|---|---|---|
| `tag` | 流程号 | `"719"` |
| `name` | 中文显示名 | `"出门证"` |
| `table` | 泛微主表 | `"formtable_main_719"` |
| `output_dir` | 落盘目录 | `config.EXIT_OUTPUT_DIR` 等 |
| `url_prefix` | URL 前缀 | `/spa/H5/exit` |
| `route` | build 接口路径 | `/api/exit-permit/build-by-req` |
| `query_ref` | 「模块.函数名」延迟导入 | `"services.exit_719.query_doc_bundle_719"` |
| `render_ref` | 「模块.函数名」延迟导入 | `"services.exit_719.build_h5_html_719"` |

衍生用法：

- `flow.dir_name` → 由 `url_prefix` 末段推出（`exit` / `temp-exit` / `internal-exit` / `test-exit`）。
- `routes/permit_api.py` 模块加载时遍历 `FLOWS` 循环 `add_url_rule`，endpoint 为 `build_flow_<tag>`，methods 为 `POST, GET, OPTIONS`。
- SPA 白名单正则 `_SPA_RE` 由 `dir_name` 按长度降序拼接生成，避免 `exit` 抢先匹配 `temp-exit` 的前缀。
- `probe.py` 的 `FLOWS` 检查项、`console_config.SERVICE_KEYS = ("db",) + tags`、后台服务目录/大盘/指标的服务键都从注册表派生。
- 后台「服务目录」只有流程键才有 `complete_node` 字段（`db` 没有）；「告警/巡检服务范围」即 `SERVICE_KEYS`。

新增流程（如未来 728）时注意：**默认不套用节点 ID 抬升口径**——要在其 service 里显式读取 `console_config.get_service_complete_node("<tag>")` 并传给 `query_flow_status`，才会生效；同时要在 `console_config.py` 的 `DEFAULT_SERVICES` 里补默认项、确认数据库账号已 GRANT 对应主表/明细表，再跑 `selftest.py`。

---

## 4. 一次 build 请求的完整生命周期

以 `POST /api/exit-permit/build-by-req`，body `{"requestid":"353228"}` 为例。下面的顺序就是代码里的真实执行顺序。

**阶段 0：进 WSGI 之前**

- 生产环境前面通常有 Nginx，`EXIT_PROXY_FIX_COUNT=1` 时 `ProxyFix(wsgi_app, x_for=1, x_proto=1)` 生效，`request.remote_addr` 与 scheme 取 `X-Forwarded-For` / `X-Forwarded-Proto`。计数为 0 时不装 ProxyFix（直连场景）。
- gunicorn 同步 worker 接到请求，转发给 Flask。

**阶段 1：before_request（全局）**

1. `g.trace_id`：如果请求头带了合规的 `X-Request-Id`（`^[A-Za-z0-9_-]{1,64}$`）就沿用，否则生成 `uuid4().hex`；同时 `g.start_perf = time.perf_counter()`。
2. 日志过滤器 `_TraceIdFilter` 把 `trace_id` 注入每条日志记录的 `%(trace_id)s` 字段；pymssql 的 logger 级别压到 WARNING，避免刷屏。
3. 如果是 `OPTIONS`：命中 CORS 白名单则在 `before_request` 直接 `204` 短路（带 `Access-Control-*`、`Max-Age: 86400`、`Vary: Origin`），不鉴权、不进业务、不写访问日志。

**阶段 2：接入层校验（`permit_api.handle_build_route`）**

严格按以下顺序，任一步失败立即返回并写一条 `api_access.jsonl`：

| 顺序 | 检查 | 失败状态码 | 说明 |
|---|---|---|---|
| 1 | 限流 `is_rate_limited(client_ip)` | 429 | 默认关闭（`EXIT_RATE_LIMIT_PER_MINUTE=0`）；固定窗口进程内计数，上限 4096 键防膨胀 |
| 2 | 鉴权 `check_api_auth()` | 401 | `EXIT_PERMIT_API_TOKEN` 为空=关闭鉴权；否则比较 `X-Api-Token`，恒时比较 `safe_compare` |
| 3 | 取单号 `extract_req_id()` | — | 宽容提取，见下 |
| 4 | 校验 `is_valid_request_id` | 400 | 纯数字 1~18 位、去前导零非空、`<= 2^31-1` |

`extract_req_id()` 的宽容顺序（泛微各版本传参格式不统一）：

1. JSON body：键名不区分大小写，认 `requestid` / `request_id` / `requestno` / `request_no`，值非空即取；
2. query string 与 form 表单：同上键名；
3. 原始 body 里匹配 XML `<...request_?id...>数字<`；
4. 原始 body 整体是纯数字时直接当单号。

**失败响应长什么样：**

- **429**：`{"code":429,"msg":"Too Many Requests，请稍后重试"}`，日志 `action=error`。
- **401**：`{"code":401,"msg":"未授权访问","hint":...}`；`hint` 区分「缺少 X-Api-Token 头」和「X-Api-Token 与服务端配置不一致」。日志只记 `token_present` / `token_len` / `origin`，**绝不记明文**。
- **400**：`{"code":400,"msg":"requestid 参数无效","hint":"收到 Content-Type=...，请确认请求体里带有 requestid 字段","received":{"query":...,"form":{...},"json":...,"body":...}}`——把收到的 query/form/json/body（各截断）原样回显给 OA 排障，不用抓包；日志同时记 `content_type` 与 `body_preview`。

**阶段 3：`generate_or_read_page(req_id, output_dir, url_prefix, query_fn, render_fn)`**

这一步是「查库、渲染、缓存」的核心，细节在第 5 章，这里只列时序：

1. 拿到该输出路径的进程内锁 `_path_locks`（按目标文件路径一把锁，串行化同一单据的并发生成）。
2. 执行 `query_fn(req_id)`（四个 service 各自的查库与组装；连接由 service 内部 `get_db_connection()` 建、`finally` 关，函数只接 `requestid` 一个参数）。
   - 单号不存在：`LookupError` 冒到接入层 → 404；
   - 数据库异常：`DbError(stage, cause)` 冒到接入层 → 503；
   - 其它异常 → 500。
3. 计算 MD5 指纹 `calc_doc_fingerprint(data)`（剔除 `generatedAt` / `snapshotAt` 后 `sort_keys=True` 序列化取 MD5）。
4. 决定是否复用缓存：
   - 文件存在 **且** mtime 距今 `< CACHE_TTL_SECONDS`（默认 86400 秒 = 24h） **且** 文件头注释里旧的 `<!-- DATA_HASH: xxx -->` 等于新指纹 → 直接 `read_existing` 读回，不再渲染、不写盘。`action="read_existing"`，`msg="单页与数据库一致，直接读取缓存"`。
   - 否则调 `render_fn(data, data_hash=new_hash)` 重新渲染 → 原子写盘 → `overwrite_and_read`。`action="overwrite_and_read"`，`msg` 三种：
     - `"本地单页不存在，已生成新版本并读取"`
     - `"数据库数据已变更，已覆盖旧单页并读取"`
     - `"缓存已过期，已重新查库覆盖并读取"`
5. 读回落盘后的 HTML（用于统计 `htmlLength`），拼装返回值。

**阶段 4：成功响应（200）**

```json
{
  "code": 200,
  "msg": "本地单页不存在，已生成新版本并读取",
  "action": "overwrite_and_read",
  "fileExists": true,
  "requestid": "353228",
  "hash": "9f2c1e...（32 位 MD5）",
  "file": "data/www/spa/H5/exit/353228.html",
  "url": "https://oa.example.com/spa/H5/exit/353228.html",
  "htmlLength": 123456
}
```

- `code` 成功时为 200（与 HTTP 状态码同值）；失败时也是 400/401/404/429/500/503。
- `fileExists`：`read_existing` 时恒为 `true`；`overwrite_and_read` 时表示「覆盖前本地是否已有文件」。
- `url`：`EXIT_PUBLIC_BASE_URL` 非空则为 `PUBLIC_BASE_URL + url_prefix + "/" + reqid + ".html"`；否则是相对路径 `/spa/H5/exit/353228.html`。**OA 侧若直接用相对路径拼二维码，需要自己补域名**，这是扫码 404 的第二大原因。若配置了 `EXIT_H5_HMAC_SECRET`，URL 末尾会带 `?s=<16位签名>`；`EXIT_PAGE_TTL_SECONDS>0` 时变成 `?e=<过期时间戳>&s=<签名>`（`make_page_url` 生成；OA 必须原样保存返回的 url，不能自己拼）。
- 返回值由 `jsonify(res)` 输出，`X-Request-Id` 响应头由 `after_request` 回写，等于本次 `g.trace_id`。
- 同时 `record_api_log` 写一条成功记录（`action` 为上面两种之一、带 `hash`、`duration_ms`），`metrics.record_generation(tag, ok=True)` 与 `metrics.record_db(ok=True)` 计数。

**阶段 5：错误分支与返回**

- **404**：`LookupError` → `{"code":404,"msg":"单据不存在或尚未归档: 353228","requestid":"353228"}`。注意文案：**单号不存在 / 流程行不存在**都归到这里；「已作废」不是 404，而是正常出页但页面状态标红（见 8.4）。404 计入生成失败指标。
- **503**：`DbError` → `{"code":503,"msg":"数据库访问失败（<stage>），请稍后重试","requestid":..., "stage":"719.main","error_code":"<错误码>","hint":"<处置建议>"}`。`stage=="connect"` 时额外带 `"db": describe_connect_error(cause)`（目标服务器/端口/库/账号，不包含密码）。日志记 `error_stage/error_code/error_detail`，计入 `oa_db_queries_total{result="failed",stage}` 与生成失败。
- **500**：其它未捕获异常 → `{"code":500,"msg":"服务处理异常，请稍后重试","requestid":...}`，不泄漏堆栈，堆栈只进日志（`logger.exception`）。计入生成失败。
- **405 / 413 / 全局 404**：由 `app.py` 的错误处理器返回统一 JSON（带 `trace_id`）；413 来自 `MAX_CONTENT_LENGTH`（`EXIT_MAX_CONTENT_LENGTH`，默认 32MB）。

**阶段 6：after_request（全局）**

1. `record_metrics`：按 method/status 计 `oa_http_requests_total`，记 `oa_last_duration_ms{path}`；跳过 `/healthz`、`/readyz`、`/metrics` 与 `/admin/` 前缀（避免探针和后台把指标刷歪）。
2. `add_cors_headers`：命中白名单才回 `Access-Control-Allow-Origin` 与原请求头回显的 `Access-Control-Allow-Headers`；具体规则见第 10 章。
3. 安全响应头：`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`、`X-Frame-Options: DENY`。

**一句话版**：限流 → 鉴权 → 取号 → 校验 → 拿路径锁 → 查库 → 算指纹 → 决定读缓存还是重渲染 → 原子写 → 回包 + 写日志 + 记指标。任何一步失败都不会写出半截文件，也不会把内部异常泄漏给调用方。

---

## 5. 缓存与指纹：这里有个容易误解的点

### 5.1 实际行为

最常见的误解是「缓存 TTL 内直接读文件，不查库」。**不是。`generate_or_read_page` 每次都先查库。**

真实顺序是：

1. **每次都查库**（`query_fn`），拿到最新数据；
2. 算最新数据的 MD5 指纹；
3. 如果文件存在、**mtime 在 `CACHE_TTL_SECONDS` 内**、且文件头旧指纹等于新指纹 → 用旧文件（`read_existing`）；
4. 否则用新数据重新渲染、原子覆盖、再读回（`overwrite_and_read`）。

也就是说，**TTL 不是数据新鲜度的上限，只是「允许跳过重渲染」的窗口**，并且还要叠加「数据没变」这个条件：

| 场景 | 结果 |
|---|---|
| 数据库数据没变，文件在 TTL 内且指纹一致 | 读缓存，不重渲染（快） |
| 数据库数据变了，文件在 TTL 内 | 指纹不一致 → 立即重渲染，页面立刻更新 |
| 文件被删了 / 不在 TTL 内 | 重渲染（过期时会重新查库） |
| 数据没变但文件 mtime 超过 TTL | 仍会重渲染一次，然后刷新 mtime |

`msg` 只有四种（见 4 章阶段 3），`action` 只有两种（`read_existing` / `overwrite_and_read`）。日志和后台「服务目录」的统计都按这两个口径看。

### 5.2 审批流转后页面会立刻更新

因为每次请求都会查库、重算指纹，只要审批流转让页面数据发生变化（例如流转日志多了一条、状态从「审批中」变「已审批」），指纹就变，下一次 build 立即重渲染覆盖，**不需要等 TTL 过期，也不需要手动清缓存**。

两个例外（数据没变所以不会重渲染，符合预期）：

- 页面展示的字段都没变（例如只在 OA 里改了一个页面不展示的字段）→ 指纹相同 → 继续读缓存，页面本来就该一样；
- 726 这类不读完成节点的流程，状态只跟 `currentnodetype` 有关。

如果确实需要强制刷新（比如模板改了，数据没变，指纹相同不会触发重渲染），用后台的「清理缓存」或删文件即可——注意模板内容**不参与**指纹，只改模板不改数据时，要么清缓存，要么等 TTL 过期（或改 `EXIT_CACHE_TTL_SECONDS`）。详见 5.3 最后一条。

### 5.3 指纹的其他细节

- 计算对象是**数据 dict**，不是 HTML：`calc_doc_fingerprint(data)` 先顶层剔除 `generatedAt`、`snapshotAt` 两个时间戳字段，再 `json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")`，取 MD5 十六进制。
- 为什么剔除时间戳：`snapshotAt` 每次查库都会变，如果参与指纹，指纹永远不同，缓存永远命不中。
- 数据岛里的 `token` 字段 = 本次 `data_hash`（页面核验码，724 模板会显示前 12 位），注入发生在渲染时（`build` 里 `dict(doc_data, token=data_hash)`），不在原始 data 里，也不参与指纹。
- URL 上的 `?e=...&s=...` 是访问签名，由 `make_page_url` 现算，同样不参与指纹：`sign_page(req_id, exp) = HMAC-SHA256("{reqid}.{exp}")` 十六进制前 16 位；`exp=0` 表示不过期。只有 `EXIT_H5_HMAC_SECRET` 非空时才签名，`EXIT_PAGE_TTL_SECONDS>0` 时才带 `e`。
- 指纹写在 HTML 文件**第一行注释**：`<!-- DATA_HASH: <32位md5> -->`。`extract_existing_fingerprint` 读文件头匹配这一行，匹配不到视为「无指纹」，必然重渲染。
- HTML 里的数据岛占位只有一处：`<script type="application/json" id="doc-data">null</script>`。替换时先 `json.dumps` 再做了 `</` → `<\/` 转义，防止数据里出现 `</script>` 截断脚本。
- 模板本身的内容不参与指纹：只改模板不改数据，不会触发重渲染（指纹一致会读旧文件）。需要时清缓存或等 TTL。
- `CACHE_TTL_SECONDS` 默认 86400（24 小时）；`SPA_CACHE_KEEP_DAYS`（默认 30 天）只被后台「清理过期缓存」用作保留天数阈值，不自动跑，需人工触发或外部 cron 调 `POST /admin/cache/clean_expired`。

### 5.4 并发

- 同一进程内用**按目标文件路径的锁** `_path_locks` 串行化同一单据的生成：两个并发请求同一 `requestid`，后到的等前一个写完再判断，不会互相写坏。
- 写盘是**原子写** `_atomic_write`：先写同目录临时文件 `tmp.<pid>.<uuid8>.tmp`，`fsync` 后 `os.replace` 覆盖目标。读到的文件永远是完整版本，不会出现半截 HTML。
- **跨进程不共享锁**：生产是 4 个 gunicorn worker，同一单据的并发请求可能落到不同进程，各自写各自的临时文件，最后 `os.replace` 是原子的，结果一致（内容由同一份数据库数据决定）；只是可能多渲染一次，不会损坏。不要依赖这把锁做任何跨进程互斥。
- 连接每个请求独立获取（`db.get_db_connection()`），用完即关（上下文管理器），不维护连接池。

### 5.5 缓存清理

后台提供了几种清理入口（均为 POST，受跨站写守卫保护）：

- `POST /admin/cache/clean`：按流程 `tag`（可带 `dir` 二次校验）清理该流程 `output_dir` 顶层的全部 `*.html`。只删顶层、不递归、不跟随符号链接；`Accept` 含 `application/json` 时回 JSON（`{ok,tag,deleted,dir}`），否则 302 回大盘。
- `POST /admin/cache/clean_expired`：同样按流程，只删 mtime 超过 `EXIT_SPA_CACHE_KEEP_DAYS` 天的页（`<=0` 视为不清理）；参数与返回口径同上。
- 手动删 `data/www/spa/H5/<dir>/<id>.html` 也可，下一次 build 会重新生成。

清理不会动 `logs/`、配置或探针文件；清理动作会写运维审计（见 11.3）。

---

## 6. 接口清单

本服务的 HTTP 面分四块：**业务 build 接口**（4 个，从 `FLOWS` 生成）、**H5 静态页服务**（`/spa/...`）、**管理后台**（`/admin/...`，统一登录入口）、**健康与指标**（`/healthz`、`/readyz`、`/metrics`）。

### 6.1 四个 build 接口

| 流程 | 方法与路径 | endpoint | 鉴权 | 说明 |
|---|---|---|---|---|
| 719 出门证 | `POST/GET /api/exit-permit/build-by-req` | `build_flow_719` | 可选 `X-Api-Token` | 读完成节点配置 |
| 720 物资临时出厂凭单 | `POST/GET /api/temp-exit-permit/build-by-req` | `build_flow_720` | 同上 | 含 `sjzg` 上级主管；读完成节点配置 |
| 724 内部物资出门证 | `POST/GET /api/internal-exit-permit/build-by-req` | `build_flow_724` | 同上 | 读完成节点配置 |
| 726 测试流程 | `POST/GET /api/test-exit-permit/build-by-req` | `build_flow_726` | 同上 | 测试演示用；**不读**完成节点配置 |

路由不是手写的：`routes/permit_api.py` 在导入时遍历 `FLOWS`，逐个 `add_url_rule`，方法固定 `POST, GET, OPTIONS`（`OPTIONS` 在视图里直接返回 `204`，同时 `before_request` 也会对白名单 `Origin` 的预检短路）。加流程不用改这里。

**请求**

- 鉴权头：`X-Api-Token: <EXIT_PERMIT_API_TOKEN>`。服务端 Token 留空时**不鉴权**（内网默认），配了就必须带且一致，否则 401。
- 单号：JSON body `{"requestid":"353228"}`（大小写不敏感，也认 `request_id` / `requestno` / `request_no`）；也支持 query、form、XML `<...requestid>数字<`、纯数字 body。
- 单号规则：纯数字、1~18 位、去前导零后非空、`<= 2147483647`。不符合直接 400，不进数据库。
- `Content-Length` 上限 `EXIT_MAX_CONTENT_LENGTH`（默认 32MB），超了由全局错误处理器回 413 JSON。

**成功响应（200）**，字段固定：

| 字段 | 类型 | 说明 |
|---|---|---|
| `code` | int | 200 |
| `msg` | str | 四种之一：单页与数据库一致，直接读取缓存 / 本地单页不存在，已生成新版本并读取 / 数据库数据已变更，已覆盖旧单页并读取 / 缓存已过期，已重新查库覆盖并读取 |
| `action` | str | `read_existing` 或 `overwrite_and_read` |
| `fileExists` | bool | 读缓存恒 `true`；覆盖时表示覆盖前是否存在 |
| `requestid` | str | 请求单号 |
| `hash` | str | 本次数据指纹（32 位 MD5） |
| `file` | str | 落盘绝对路径（正斜杠展示） |
| `url` | str | 单页访问地址（可能带 `?s=` 或 `?e=...&s=`，取决于签名配置） |
| `htmlLength` | int | 落盘 HTML 的字符数 |

**失败响应**：统一 JSON，含 `code`（与 HTTP 状态码同值）与 `msg`；各状态码附加字段如下：

| HTTP | 附加字段 | 何时 |
|---|---|---|
| 400 | `hint`、`received{query,form,json,body}` | 单号缺失/非法 |
| 401 | `hint`（缺头 or 不一致） | Token 配了但对不上 |
| 404 | `requestid` | 主表查不到该单号（`LookupError`） |
| 429 | 无 | 触发限流（默认关） |
| 503 | `requestid`、`stage`、`error_code`、`hint`（有才给）；`stage=="connect"` 时另有 `db`（脱敏连接信息） | 数据库访问异常（`DbError`） |
| 500 | `requestid` | 未预期异常（堆栈只进日志） |

**日志与指标**：每次调用（含失败）写一条 `logs/api_access.jsonl`，字段随分支不同：基础字段 `timestamp/client_ip/method/path/requestid/status_code/action/duration_ms/msg/trace_id`，成功带 `hash`，401 带 `token_present/token_len/origin`，400 带 `content_type/query/body_preview`，503 带 `error_stage/error_code/error_detail`，500 带 `error_detail`。成功记 `oa_page_generation_total{flow}` 与 `oa_db_queries_total{result="ok"}`；失败记 `..._failed_total` 与 `...{result="failed",stage}`。400/401/429 不算生成。

**CORS**：仅白名单 `Origin` 才回 `Access-Control-Allow-Origin`（见 10 章）；非浏览器调用方（OA 后端）不受影响。

### 6.2 `GET /spa/<path:filename>` —— H5 文件服务

- **白名单形状**：`^H5/(exit|temp-exit|internal-exit|test-exit)/(\d+)\.html$`，目录名从 `FLOWS` 生成并按长度降序排列（避免 `exit` 抢先匹配 `temp-exit`）。不匹配一律 `403 {"code":403,"msg":"禁止访问该资源"}`（先挡一层，路径探测连 404 噪音都不给）。
- **签名校验**：`EXIT_H5_HMAC_SECRET` 为空时直接放行；非空时要求 `?s=<签名>`，可选 `?e=<过期时间戳>`。失败回 `403 {"code":403,"msg":"<reason>"}`，reason 为「缺少签名参数」「签名参数格式错误」「签名校验失败」「链接已过期」之一。注意 `e` 可缺省，但签名绑定了 `exp` 值，删除 `e` 无法绕过带过期签名的校验。
- **响应头**：`Cache-Control: private, no-store, must-revalidate`（保证扫码总看到最新页，不被中间缓存卡住）。
- 文件不存在由 `send_from_directory` 回 404（此时是 Flask 默认 404，非 JSON）。
- 该接口**不走鉴权、不查库、不写日志**（静态文件直出）。

### 6.3 后台：统一入口 `/admin/login`（图形化大盘 + 6 页签）

一个入口、一套登录态、六个页签：

| tab 值 | 名称 | 内容 |
|---|---|---|
| `dash` | 大盘 | 版本/运行时长、数据库与各流程健康、24h 请求/失败/耗时汇总与趋势、错误分布、最近事件、系统卡片（CPU/内存/磁盘/负载/进程/24h 趋势/宿主告警说明）、未确认告警数 |
| `services` | 服务目录 | 每个流程（含 `db`）一张卡：名称、表、路由、输出目录/前缀、当前状态（ok/slow/bad/none）、探针详情、24h 统计、最近错误、缓存页数与占用；可试跑、清缓存、清过期、配置完成节点 |
| `logs` | 日志审计 | 访问日志分页/筛选（单号、路径、动作、含归档）、聚合统计；「单据ID」列下方附单页 URL 路径（由 `flows` 注册表把 build 路由反查成 `/spa/H5/<dir>/<单号>.html`，配了 `EXIT_H5_HMAC_SECRET` 时链接自动带 `e`/`s` 签名，点击即开；仅成功的 build 行才有链接，失败行与非法单号不生成），CSV 导出多一列「单页地址」 |
| `alerts` | 告警 | 五个子页签：告警记录 / 巡检配置 / 巡检历史 / 消息模板 / 告警配置 |
| `settings` | 系统设置 | 改口令、当前生效配置、宿主机只读信息、最近发布记录、运维审计（分页+导出）、登录审计（分页+导出） |
| `security` | 异常请求 | 解析 gunicorn 错误日志里的非法请求：按类型（RDP 探测 / SSH 探测 / HTTP/2 探测 / 畸形 LF / 空请求 / 其它）与来源 IP（Top10，标注云厂商前缀或「未知来源」）聚合，显示最近 7 天、最多 200 条事件。日志路径解析顺序：环境变量 `EXIT_GUNICORN_ERROR_LOG` → 线上宝塔路径 `/www/wwwlogs/python/OA-Flask/gunicorn_error.log` → 仓库 `logs/gunicorn_error.log`（取首个存在的文件） |

**登录与会话（`auth_admin.py`）**

- `GET /admin/login`：渲染登录页/后台壳；`tab` 非法回落 `dash`；`tab=dash` 且带 `probe=1` 且非 fragment 时强制刷新探针（`get_health(force=True)`）。
- `POST /admin/login`：先检查失败限流（滑动窗口 `EXIT_LOGIN_WINDOW_SECONDS` + 锁定期 `EXIT_LOGIN_LOCK_SECONDS`，超限 429 渲染登录页）；未配置口令时直接登录；成功清失败计数，勾选「记住我」用 permanent session（`EXIT_ADMIN_REMEMBER_DAYS`，默认 7 天），否则浏览器会话（非 permanent，服务端 TTL `EXIT_ADMIN_SESSION_TTL_SECONDS`，默认 8 小时）；失败 401 渲染登录页并记失败。
- `GET|POST /admin/logout`：清登录态。
- `POST /admin/change-token`：需已登录 + 旧口令，新口令至少 8 位且两次一致；写 `.env` 失败回 500；成功改内存口令、轮换 `secret_key`（所有旧 cookie 失效，自己也要重新登录）、`session.clear()`，记 `change_token` 审计。
- **口令是同一个**：后台登录口令就是 `EXIT_PERMIT_API_TOKEN`（与 build 接口的 `X-Api-Token` 同一个值）。改口令会写回 `.env` 的 `EXIT_PERMIT_API_TOKEN` 并热更当前进程的 `auth_admin._runtime_token`；但 `routes/permit_api.py` 的 `check_api_auth` 用的是 `config.API_AUTH_TOKEN`（导入时快照），其它 worker 也不会自动感知——**改完口令要重启（reload）全部 worker，否则 build 鉴权与其它 worker 的后台登录仍按旧值校验**。`EXIT_PERMIT_API_TOKEN` 留空时：build 接口不鉴权、后台登录直接放行（仅内网可接受）。
- 会话 Cookie 设 `SameSite=Lax`；后台所有 POST 还有来源守卫（见 10 章）。
- 审计文件：`logs/admin_auth.jsonl`（登录/登出/改口令/告警测试/确认告警等），单文件超过 5MB 时裁剪保留最近 2000 行。

**页面与数据路由（GET）**

| 路由 | 行为 |
|---|---|
| `GET /admin/console/data` | 返回大盘 JSON（需登录，否则 302 登录）；字段：`version/git_commit/unacked/uptime_seconds/uptime_text/checked_at/probe_fresh/probe_age_minutes/db_ok/services[]/totals24h/hourly/daily/errors/events/metrics{generation,generation_failed}/history/system/window_hours`，每个 service 带 `probe{...}/stats24h{total,failed,avg_ms,success_rate}/last_error{...}/cache_pages/cache_usage`，状态 `state ∈ none|slow|ok|bad`，名称取后台配置的显示名 |
| `GET /admin/login?tab=<dash|services|logs|alerts|settings|security>` | 已登录渲染后台壳；未登录渲染登录页（保留 `tab/requestid/path/action/probe` 等参数，登录后跳回） |
| `GET /admin/console`、`/admin/services`、`/admin/logs`、`/admin/change-token` | 302 到 `/admin/login?tab=...`（兼容旧书签；`change-token` 的提交走上面登录态的 POST） |
| `GET /admin/alerts/config/export` | 导出告警配置 xlsx（零依赖生成；Webhook URL 里的 key/token 参数脱敏为 `***`；文件名 `alert_config_<时间戳>.xlsx`） |
| `GET /admin/alerts/patrol/export` | 导出巡检/服务/模板配置（JSON） |
| `GET /admin/alerts/history/export` | 导出巡检历史 CSV；`limit` 仅接受 10/20/50（默认 20） |
| `GET /admin/audit/export.csv` | 导出审计 CSV；`kind=ops`（运维审计，默认）或 `auth`（登录审计），`n` 夹紧 1~5000（默认 200，上限 5000 行） |

**操作路由（POST，均需登录 + 写守卫）**

| 路由 | 参数 | 行为 |
|---|---|---|
| `/admin/cache/clean` | `tag`、可选 `dir` | 清理该流程目录顶层全部 `*.html`，记运维审计；`Accept` 含 JSON 回 JSON，否则 302 回大盘 |
| `/admin/cache/clean_expired` | `tag`、可选 `dir` | 清理超过保留天数的页，同上口径 |
| `/admin/services/try_run` | `tag`、可选 `requestid` | 真实只读查询 + 内存渲染一次，**不写缓存页**；返回 `ok/tag/name/requestid/ms/query_ms/render_ms/html_len/items/stage/error_code/hint/detail`（`stage` 标识失败环节）；写运维审计 |
| `/admin/alerts/patrol/config` | `action=reset` 或保存字段 | 保存/重置巡检配置（巡检次数、时间点、宿主告警开关） |
| `/admin/alerts/patrol/services` | 各服务字段、`next=services` 可选 | 保存服务目录配置（显示名、备注、完成节点 ID、慢阈值、启用等）；`next=services` 回服务目录 |
| `/admin/alerts/patrol/reset` | `section=patrol|services` | 重置巡检或服务配置为默认值 |
| `/admin/alerts/patrol/import` | `payload`（≤20000 字） | 导入配置 JSON（严格校验，任一字段非法整体拒绝） |
| `/admin/alerts/mute` | `action=mute|cancel`、`next=dash|alerts` | 设置/取消告警静默 |
| `/admin/alerts/templates/save` | `action=save|preview|reset` | 保存/预览/重置消息模板（预览不落盘） |
| `/admin/alerts/config` | 告警配置表单 | 校验后写 `.env` 白名单键并热更当前进程；回显时 Webhook 参数打码 `***`；提示其它 worker 需 reload 才生效 |
| `/admin/alerts/test` | — | 发送测试告警消息；记 `alert_test` 审计 |
| `/admin/alerts/ack` | `id` | 人工确认告警；记 `alert_ack` 审计 |

**校验与容错要点**

- `console_config.py` 管三个分区 `patrol`/`services`/`templates`（`logs/console_config.json`，`schema_version: 1`）：**写入严格校验**（字段长度、HH:MM 格式、`{{`/`}}`/未闭合大括号禁止、完成节点只允许数字 ID 串；任一非法整体拒绝，失败也记审计）；**读取宽容**（文件坏了回默认值并带 `_degraded/_errors` 标记，后台顶部显示降级横幅，永不抛异常）。
- 配置写入用 `.bak` 备份 + 临时文件 + `os.replace` 原子替换，进程内锁串行化。
- 告警配置写入只允许 6 个白名单键（`EXIT_OA_MSG_ENABLED`、`EXIT_OA_MSG_RECEIVERS`、`EXIT_ALERT_FAIL_THRESHOLD`、`EXIT_ALERT_RECOVER_THRESHOLD`、`EXIT_ALERT_COOLDOWN_SECONDS`、`EXIT_ALERT_WEBHOOK_URL`），拒绝换行等注入；写 `.env` 时保留原有各行的换行符与其它键。OA 消息的 `URL / APPID / CODE / SENDER` 等参数只能在 `.env` 手工配置，后台不提供。
- 导出遵循防注入：xlsx 用 inlineStr，以 `= + - @` 开头的单元格值前加 `'`；sheet 名截断到 31 字符。
- 运维审计写 `logs/admin_ops.jsonl`（`ts/event/ok/tag/operator/ip/section/keys/detail`，可选 `deleted`），超过 5MB 裁剪保留最近 2000 行。
- 后台页面的所有 `/admin/` 路径在指标统计里被跳过。

### 6.4 健康探活端点 —— `/healthz` 与 `/readyz`（附 `/metrics`）

**`GET /healthz`**（存活探针，永远 200，不查库）：

```json
{"status":"ok","version":"1.1.0","uptime_seconds":12345,"timestamp":"2026-12-24 10:00:00"}
```

进程能响应就说明活着；不依赖数据库，适合给 systemd/K8s/Docker `HEALTHCHECK` 用（Dockerfile 即探测它）。

**`GET /readyz`**（就绪探针，只读探针缓存，**不现场查库**）：

- 读 `logs/health.json`（由 `probe.py` 定时跑出来）+ `probe._cache_fresh` 判断缓存是否新鲜（按 `EXIT_PROBE_INTERVAL_SECONDS`）。
- 缓存缺失或过期 → `503 {"status":"not_ready", ...}`。
- 缓存新鲜且 `all_ok`（数据库与所有流程都 ok）→ `200 {"status":"ready","checked_at":...,"version":...}`。
- 缓存新鲜但有失败 → `503 {"status":"not_ready","db_ok":...,"apis":{...},"checked_at":...}`。
- 设计意图：`/readyz` 不应把探针的查库开销带到每次负载均衡探测上，所以只读落盘结果；要强制刷新探针用后台 `GET /admin/login?tab=dash&probe=1` 或手工跑 `python probe.py`。

**`GET /metrics`**（Prometheus 文本格式 0.0.4，无需登录）：

| 指标 | 标签 | 含义 |
|---|---|---|
| `oa_http_requests_total` | `method,status` | HTTP 请求计数（不含 `/healthz /readyz /metrics /admin/*`） |
| `oa_page_generation_total` | `flow` | 各流程成功生成/读取次数 |
| `oa_page_generation_failed_total` | `flow` | 各流程失败次数 |
| `oa_db_queries_total` | `result`（ok）/ `result="failed",stage` | 数据库访问成功/失败（按 stage 细分） |
| `oa_last_duration_ms` | `path` | 各路径最近一次请求耗时（毫秒） |

指标是**进程内计数**（gunicorn 多 worker 各自一份，抓取时会看到多组样本），重启归零；不是持久化统计数据。后台大盘的 24h 统计来自 `api_access.jsonl`，与 `/metrics` 口径互补。

---

## 7. 配置项清单

所有配置只有两个入口：**环境变量**或项目根目录的 **`.env`**。`config.py` 是唯一读取点：模块顶层 `load_dotenv(_ENV_FILE, override=False)`（**已存在的真实环境变量优先于 `.env`**），随后所有 `os.getenv` 才执行；`_env_int(name, default)` 解析失败回落默认值，且不会把 `"0"` 当成空值吞掉（历史 bug）。`APP_TZ` 只在支持 `tzset` 的平台生效（默认 `Asia/Shanghai`）。

### 7.1 数据库账号必须是只读账号

`db.py` 只发 `SELECT`，但这靠**数据库权限**兜底，不靠代码自觉：

- 生产账号 `oaflask` 只授予 19 张表的 `GRANT SELECT`（4 个流程的主表 + 明细表共 8 张，`workflow_requestbase / workflow_requestlog / workflow_nodebase / workflow_base / workflow_flownode / workflow_bill / workflow_billfield / workflow_selectitem` 8 张，`hrmresource / hrmdepartment / hrmsubcompany` 3 张）。**不要**授 `db_datareader`（会连系统视图一起放开），更不要给写权限。
- 清单在 `DEPLOY_UBUNTU.md` 第三节，新增流程必须同步补该流程主表与明细表的 `GRANT SELECT`，否则接口一上线就是 503（且 `stage` 会指出是哪张表的查询失败）。
- 数据库连接本身也按只读用途配置：`OA_DB_LOGIN_TIMEOUT=5`、`OA_DB_TIMEOUT=10` 秒，短连接（不维护连接池），连接与查询异常统一包装成 `DbError(stage, cause)`。
- `config.check_db_config()` 会在启动时检查口令是否为空或仍是占位值（`请填写` / `changeme` / `change_me` / `your_password` / `<password>` / `todo`），占位值会被判为未配置。
- 在 cp936 库上**不要用中文做 `SQL LIKE`**（编码转换后中文匹配恒不命中）——历史教训，`db.py` 注释里已写明；节点匹配因此改成了「节点 ID + `IN (...)`」（见 3.3、8.x）。

### 7.2 完整配置表

**数据库（`OA_DB_*`）**

| 变量 | 默认 | 说明 |
|---|---|---|
| `OA_DB_SERVER` | `192.168.70.65` | SQL Server 地址 |
| `OA_DB_PORT` | `1433` | 端口 |
| `OA_DB_USER` | `oaflask` | 只读账号 |
| `OA_DB_PASSWORD` | 空 | **必填**，只从 `.env`/环境变量读，不写死在代码里；为空且未设 `EXIT_ALLOW_NO_DB_PASSWORD=1` 时进程启动即 preflight 失败 |
| `OA_DB_NAME` | `ecology` | 泛微 E9 库名 |
| `OA_DB_CHARSET` | `cp936` | 客户端字符集 |
| `OA_DB_LOGIN_TIMEOUT` | `5` | 登录超时（秒） |
| `OA_DB_TIMEOUT` | `10` | 查询超时（秒） |

**服务与路径**

| 变量 | 默认 | 说明 |
|---|---|---|
| `EXIT_PUBLIC_BASE_URL` | 空 | 对外基地址（如 `https://oa.example.com`），非空时 build 返回的 `url` 为绝对地址；结尾 `/` 自动去掉 |
| `SPA_ROOT_DIR` | `./data/www/spa` | 单页根目录；四个输出目录 `H5/exit`、`H5/temp-exit`、`H5/internal-exit`、`H5/test-exit` 由它派生（代码里是常量，不可改前缀） |
| `EXIT_PERMIT_API_TOKEN` | 空 | build 接口与后台登录共用口令（见 6.3 注意点）；空=不鉴权 |
| `EXIT_MAX_CONTENT_LENGTH` | `33554432`（32MB） | 请求体上限，超限 413 |
| `EXIT_RATE_LIMIT_PER_MINUTE` | `0` | 每客户端 IP 每窗口最大请求数，0=关闭 |
| `EXIT_RATE_LIMIT_WINDOW_SECONDS` | `60` | 限流窗口（秒） |

**H5 页面与缓存**

| 变量 | 默认 | 说明 |
|---|---|---|
| `EXIT_H5_HMAC_SECRET` | 空 | H5 访问签名密钥；**留空=不签名**。生产必须留空（见 10.x，填了会让 OA 自拼 URL 全站 403） |
| `EXIT_PAGE_TTL_SECONDS` | `0` | 签名有效期（秒），0=只签名不过期 |
| `EXIT_CACHE_TTL_SECONDS` | `86400` | 单页缓存新鲜期（秒）；只影响「要不要重渲染」，不影响「是否查库」 |
| `EXIT_SPA_CACHE_KEEP_DAYS` | `30` | 后台清理过期单页的天数阈值 |
| `EXIT_PROXY_FIX_COUNT` | `0` | 反向代理层数；>0 才启用 `ProxyFix`，Nginx 后应设 `1` |

**日志与发布**

| 变量 | 默认 | 说明 |
|---|---|---|
| `LOG_LEVEL` | `INFO` | 根日志级别（`logging.basicConfig(force=True)`） |
| `LOG_MAX_BYTES` | `20971520`（20MB） | 访问日志轮转阈值 |
| `LOG_KEEP_COUNT` | `10` | 轮转保留份数（`api_access_{YYYYmmdd_HHMMSS}.jsonl`） |
| `APP_VERSION` | `1.1.0` | 版本号；优先级 env > `version.json` > 内置 |
| `APP_AUTHOR` | `胡绍楠` | 非环境变量常量（`config.py`），后台页脚署名来源 |
| `APP_GIT_COMMIT` | `unknown` | 提交号；同上 |
| `APP_TZ` | `Asia/Shanghai` | 时区（仅 `tzset` 平台生效） |
| `BIND` | `127.0.0.1` | 仅 `start.sh` 读取（它自己 grep `.env` 里的这一行），gunicorn 绑定地址；`deploy_common.py` 的 `BIND` 为 `0.0.0.0` |

**CORS**

| 变量 | 默认 | 说明 |
|---|---|---|
| `EXIT_CORS_ORIGINS` | 空 | 追加放行来源（逗号分隔）；**叠加**在内置 3 个入口默认白名单之上，不是覆盖 |
| `EXIT_CORS_REFLECT_ANY` | `0` | `1`=反射任意 Origin（仅调试用，生产禁止） |

**后台与登录**

| 变量 | 默认 | 说明 |
|---|---|---|
| `EXIT_SECRET_KEY` | 空 | Flask session 密钥；为空时启动自动生成临时值（重启后所有登录态失效） |
| `EXIT_ADMIN_REQUIRE_LOGIN` | `0` | `0`=内网 IP 免登录（默认，靠 `_is_private_ip` 判断）；`1`=谁都要登录 |
| `EXIT_ADMIN_SESSION_TTL_SECONDS` | `28800` | 会话有效期（未勾选「记住我」时） |
| `EXIT_ADMIN_REMEMBER_DAYS` | `7` | 勾选「记住我」的天数（permanent session） |
| `EXIT_LOGIN_MAX_FAILS` | `5` | 窗口内允许失败次数 |
| `EXIT_LOGIN_WINDOW_SECONDS` | `600` | 失败计数窗口（秒） |
| `EXIT_LOGIN_LOCK_SECONDS` | `600` | 超限后的锁定时长（秒）；锁定期内登录返回 429 并渲染登录页 |

**探针与告警**

| 变量 | 默认 | 说明 |
|---|---|---|
| `EXIT_PROBE_INTERVAL_SECONDS` | `3600` | 探针/巡检间隔（秒）；也决定 `/readyz` 认为缓存是否新鲜 |
| `EXIT_PROBE_DAILY_SUMMARY_AT` | `08:30` | 每日摘要发送时间（`HH:MM`） |
| `EXIT_OA_MSG_ENABLED` | `0` | 是否启用 OA 内网消息通道 |
| `EXIT_OA_MSG_URL` | 空 | OA 消息接口地址（注册/发送用） |
| `EXIT_OA_MSG_TOKEN_URL` | 空 | 取 token 的地址；空则取 `url` 的 `scheme://host[:port]` |
| `EXIT_OA_MSG_APPID` | 空 | 消息来源 appid（`ECOLOGY_BIZ_EC`） |
| `EXIT_OA_MSG_CPK` | 空 | 注册用 cpk（官方不校验，缺省 `123`） |
| `EXIT_OA_MSG_CODE` | 空 | OA 后台「消息来源」code |
| `EXIT_OA_MSG_SENDER` | 空 | 创建人（系统 id / 登录名 / 编号 / 姓名） |
| `EXIT_OA_MSG_RECEIVERS` | 空 | 默认收件人，逗号分隔 |
| `EXIT_OA_MSG_TIMEOUT` | `3` | 发送超时（秒，最小 1） |
| `EXIT_OA_MSG_TOKEN_TTL` | `1800` | OA token 缓存时长（秒，最小 300） |
| `EXIT_ALERT_WEBHOOK_URL` | 空 | 群机器人 Webhook（钉钉/企微/飞书等，`http(s)` 且必须有 host，≤500 字） |
| `EXIT_ALERT_FAIL_THRESHOLD` | `2` | 连续失败多少次触发告警（≥1） |
| `EXIT_ALERT_RECOVER_THRESHOLD` | `2` | 连续成功多少次发恢复通知（≥1） |
| `EXIT_ALERT_COOLDOWN_SECONDS` | `1800` | 同一告警的冷却（静默自动）时长（秒，可为 0） |

> 后台「告警配置」页只允许回写 6 个白名单键（`ALERT_ENV_KEYS`：`EXIT_OA_MSG_ENABLED`、`EXIT_OA_MSG_RECEIVERS`、`EXIT_ALERT_FAIL_THRESHOLD`、`EXIT_ALERT_RECOVER_THRESHOLD`、`EXIT_ALERT_COOLDOWN_SECONDS`、`EXIT_ALERT_WEBHOOK_URL`）。写 `.env` 由 `config.write_env_keys()` 完成：白名单过滤（非白名单键直接拒绝，返回错误说明）、拒绝换行注入、按原始字节保留其它行及其换行符、重复键收敛、`tmp + fsync + os.replace` 原子写；写后 `apply_alert_env()` 只热更当前进程。**其它 worker 需 reload 才生效**（后台页面会给出这句话）。OA 消息的 `URL / TOKEN_URL / APPID / CPK / CODE / SENDER` 等参数只能在 `.env` 手工配置。

**回写 `.env` 的入口**：`config.py` 提供 `python config.py record-deploy [operator]` 往 `logs/deploy.jsonl` 追加发布记录（`ts/version/git_commit/operator`），后台「最近发布」读它。

---

## 8. 数据契约

四类单据共用同一个返回骨架，差异只在字段清单。契约的权威定义在四个 `services/*.py` 的 `query_doc_bundle_xxx()` 返回 dict 里，模板只消费这个 dict。

### 8.1 公共骨架

```json
{
  "requestid": "353228",
  "type": "OUT",
  "typeName": "出门证",
  "no": "CC-20261224-001",
  "status": "已审批",
  "statusLevel": "ok",
  "plateNo": "沪A12345",
  "applyDate": "2026-12-24",
  "fields": [{"k": "申请单位", "v": "某某公司"}],
  "items": [{"no": "1", "name": "物资", "spec": "...", "unit": "件", "qty": "2", "price": "10.00", "amount": "20.00", "remark": ""}],
  "flowLogs": [{"node": "归档", "actor": "张三", "action": "提交", "time": "2026-12-24 10:00", "remark": "", "state": "done"}],
  "snapshotAt": "2026-12-24 10:00:05"
}
```

- `statusLevel` 只有 `ok` / `warn` / `bad` 三档，由 `db.query_flow_status` 决定。
- `snapshotAt` 是查库时刻，不参与指纹（见 5.3），但会显示在页面上。
- `flowLogs` 来自 `db.query_flow_logs`：`LEFT JOIN workflow_nodebase / hrmresource`，`operator < 3` 显示「系统管理员」，`state` 目前恒为 `"done"`。
- 明细 `items` 每行都带 `no`（行号），模板按数组顺序渲染。

### 8.2 各流程差异

| 流程 | `type` / `typeName` | 主表 / 明细表 | 主表字段（`requestid` 主键） |
|---|---|---|---|
| 719 出门证 | `OUT` / 出门证 | `formtable_main_719` / `formtable_main_719_dt1` | `requestId, lcbh, sqdw, sqbm, sqr, sqrq, khmc, wzccly, xshth, cphm, zdcwsh, bz` |
| 720 物资临时出厂 | `LSCC` / 物资临时出厂凭单 | `formtable_main_720` / `formtable_main_720_dt1` | `requestId, lcbh, cclx, sqdw, sqbm, sqr, sjzg, sqrq, sffhcq, yjfcsj, cphm, bz, wzccly` |
| 724 内部物资出门 | `INT` / 内部物资出门证 | `formtable_main_724` / `formtable_main_724_dt1` | `requestId, lcbh, sqdw, sqbm, sqr, sqrq, cph, jsdw, jsbm, jsr, ccly, bz` |
| 726 测试流程 | `OUT` / 物资出门线上审批(测试) | `formtable_main_726` / `formtable_main_726_dt1` | 同 719，但**无 `zdcwsh`**（仅 10 个字段） |

719 主字段顺序（`MAIN_FIELD_ORDER_719`，`fields` 数组按此顺序）：流程编号 → 申请单位（`sqdw`，走 `resolve_org_name(kind="company")`）→ 申请部门（`sqbm`，`resolve_org_name(kind="dept")`）→ 申请人（`sqr` → `resolve_user_name`）→ 申请日期（`sqrq`）→ 客户名称（`khmc`）→ 物资出厂理由（`wzccly`）→ 销售合同号（`xshth`）→ 车牌号码（`cphm`）→ 指定财务审核（`zdcwsh` → `resolve_user_names`，多人用「、」连接）→ 备注（`bz`）。明细列：`no → name(wzmc) / spec(ggxh) / unit(dw) / qty(sl) / price(djy) / amount(jey) / remark(bz)`。

720 输出字段：`no`（=`lcbh`）、`status/statusLevel`、`cclx`（流程类型，下拉值走 `resolve_select_label` 翻译成中文名）、`sqdw`、`sqbm`、`sqr`、**`sjzg`（上级主管，`resolve_user_name` 解析为姓名，本迭代新增）**、`sqrq`、`backCampus`（`sffhcq` 下拉名）、`yjfcsj`（`sffhcq == "否"` 时置空）、`plate`（`cphm`）、`bz`、`reason`（`wzccly`）、`items`（明细：`name(wzmcjgg)/unit(dw)/qty(sl)/note(bz)`，**无单价金额**）、`flowLogs`、`snapshotAt`。

724 输出字段：`no(lcbh)`、`status/statusLevel`、`sqdw`、`sqbm`、`sqr`、`sqrq`、`plate(cph)`、`recvUnit(jsdw→resolve_org_name company)`、`recvDept(jsbm→resolve_org_name dept)`、`recvPerson(jsr→resolve_user_name)`、`reason(ccly)`、`bz`、`items`（`name(wzmcjgg)/qty(sl)/note(bz)`）、`flowLogs`、`snapshotAt`。

726 输出字段：同 719 的 10 项（去掉「指定财务审核」），`type` 仍为 `OUT`，`typeName` 为「物资出门线上审批(测试)」。

### 8.3 字段解析器（`db.py`）

| 函数 | 行为 |
|---|---|
| `resolve_user_name(cursor, value)` | `id < 3` 视为「系统管理员」；查不到返回 `未知人员(id)`；兼容传入已是姓名的情况 |
| `resolve_user_names(cursor, value)` | 多选人员（逗号/分号分隔）逐个解析后用「、」连接 |
| `resolve_org_name(cursor, value, kind)` | `kind="company"` 查 `hrmsubcompany`，`"dept"` 查 `hrmdepartment` |
| `resolve_select_label(cursor, table_name, field_name, value)` | 经 `workflow_billfield` 定位字段、查 `workflow_selectitem` 把下拉选项值翻成中文名；查不到原样返回 |
| `format_remark(value)` | 流转日志备注清洗（`query_flow_logs` 里对 `remark` 做归一/去富文本残留）；主表备注字段走 `text()` |
| `parse_node_id_list(text)` | 后台完成节点配置串 → 去重、去空的 int 列表；非数字整串判非法 |
| `query_flow_status(cursor, req_id, complete_node="")` | 见 8.4 |
| `query_flow_node_options(cursor, bill_table)` | `nodebase → flownode → base → bill` 逐级定位该流程的节点列表（`DISTINCT id, nodename ORDER BY id`）；异常只记日志并返回 `[]`，stage=`flow.node_options` |
| `query_flow_logs(cursor, req_id)` | 流转日志，stage=`flow.logs` |

### 8.4 状态判定口径（重点）

`query_flow_status` 先查 `workflow_requestbase`（按 `requestid` 取 `currentnodetype, deleted`）：

| 条件 | 返回 `status` | `statusLevel` |
|---|---|---|
| 查不到记录 | 流程不存在 | `bad` |
| `deleted = 1` | 已作废 | `bad` |
| `currentnodetype = 0` | 待提交 | `warn` |
| `currentnodetype = 1` | 审批中 | `warn` |
| `currentnodetype = 2` | 已退回 | `bad` |
| `currentnodetype = 3` | 已审批 | `ok` |
| 其它取值 | 状态未知 | `bad` |

**完成节点 ID 的命中逻辑**：仅当流程态不是「已审批(3)」也不是「已退回(2)」、且 `complete_node` 非空时，再查 `workflow_requestlog`：`nodeid IN (配置的节点ID列表) AND logtype = '0'`，查到即判定为 `("已审批", "ok")`，否则维持原状态。这样可以在流程未到归档节点、但某关键节点已审批时提前放行页面（前提是后台配了完成节点）。

**哪些流程用这套**：只有 **719 / 720 / 724** 传了 `complete_node=console_config.get_service_complete_node(tag)`；**726 不传**（按归档口径，查询调用是 `query_flow_status(cursor, req_id)`），**未来新增流程默认也不要套用**，除非业务明确需要。这是本迭代刻意划定的边界，别在扩展时「顺手统一」。

### 8.5 异常与 stage 命名

`DbError(stage, cause)` 的 `stage` 是错误定位的第一现场：

| stage | 出处 |
|---|---|
| `connect` | 建连失败（`get_db_connection`，接入层会额外附 `db=describe_connect_error(cause)`） |
| `719.main` / `720.main` / `724.main` / `726.main` | 主表查询（查不到 → `LookupError` → 404，不是 `DbError`） |
| `719.detail` / `720.detail` / `724.detail` / `726.detail` | 明细查询 |
| `flow.status` | 状态查询（`workflow_requestbase`） |
| `flow.complete_node` | 完成节点命中查询（`workflow_requestlog`） |
| `flow.logs` | 流转日志查询 |
| `flow.node_options` | 后台节点选项查询（异常不抛，返回 `[]`） |

---

## 9. 模板机制

### 9.1 注入方式：唯一占位符 + 数据岛

模板是一份纯 HTML 单文件（内联 CSS/JS，不引外部资源）。模板里**只有一个**占位符：

```html
<script type="application/json" id="doc-data">null</script>
```

在 `services/common.py` 里是常量 `DATA_ISLAND_PLACEHOLDER`，`make_h5_builder()` 只做这一件事：

1. 读模板文件（UTF-8）；
2. 把 `data` 复制一份并补上 `token = <本次 data_hash>`（页面核验码，部分模板会显示它；它不是 URL 上的访问签名）；
3. `json.dumps(..., ensure_ascii=False)`，并把结果里的 `</` 全部替换为 `<\/`（防数据里的 `</script>` 提前闭合脚本标签）；
4. 用替换后的 JSON 顶掉占位符；
5. 文件头前置一行 `<!-- DATA_HASH: {hash} -->\n`（供下次读缓存时比对指纹）。

模板里找不到该占位符 → 抛 `RuntimeError`（接入层回 500，日志有堆栈）。**没有第二套模板语法**，没有 Jinja，页面上的逻辑全在前端 JS 里读 `#doc-data` 渲染。H5 访问签名（`?e=...&s=...`）只出现在 URL 上，由 `make_page_url` 生成、`verify_page_token` 校验，不写进页面，也不参与指纹。

### 9.2 四个模板

| 模板 | 流程 | 备注 |
|---|---|---|
| `templates/exit_719.html` | 719 | 出门证版式 |
| `templates/temp_exit_720.html` | 720 | 物资临时出厂凭单，展示 `sjzg` 上级主管、回厂（`backCampus`/`yjfcsj`） |
| `templates/internal_exit.html` | 724 | 内部物资出门证，接收单位/部门/人员三段 |
| `templates/test_exit_726.html` | 726 | 测试版：测试徽章、演示参数、对非已审批状态做拦截提示（页面比前三个大得多） |

每个 service 在模块级用 `build_h5_html_xxx = make_h5_builder(TEMPLATE_FILE)` 造一个 builder（`TEMPLATE_FILE` 是该模板的绝对路径），`FLOWS` 的 `render_ref` 指向它；调用 `build_h5_html_xxx(data, data_hash=new_hash)` 只做注入，不拼接 HTML。

### 9.3 硬约束与自测检查

- `services/*.py` 里**不允许出现 HTML**（`selftest.py` 的 `[6b]` 段会检查 service 源码不含 `<style>`）。
- 指纹取的是 `data` 而非 HTML；模板改版会让旧缓存页「指纹相同但模板不同」——所以要换版式，请同时清缓存页（后台「清理全部单页」）或调小 `EXIT_CACHE_TTL_SECONDS`。
- 新增字段：改 service 的 `query_doc_bundle_xxx`（加字段/改解析）→ 改模板 JS 展示 → `selftest` 相应断言；**改了字段一定要回归 `calc_doc_fingerprint`**（新增字段会改变指纹，旧页面会被覆盖，这是预期行为）。

### 9.4 页面上的数据与签名

- 单页地址：`/spa/H5/{exit|temp-exit|internal-exit|test-exit}/{requestid}.html`。
- 签名开启时（`EXIT_H5_HMAC_SECRET` 非空）在 `common.make_page_url` 上追加查询参数：`EXIT_PAGE_TTL_SECONDS=0` 时为 `?s=<签名>`，>0 时为 `?e=<到期时间戳>&s=<签名>`；`verify_page_token` 校验，签名算法 `HMAC-SHA256(secret, "{reqid}.{exp}")` 取前 16 位十六进制（`exp=0` 表示永不过期，签名仍绑死单号）。
- `routes/permit_api.py` 的 `serve_spa_file` 校验路径（正则 `_SPA_RE` 白名单，按目录名长度降序构造 alternation，避免 `exit` 抢先匹配 `temp-exit`），并以 `Cache-Control: private, no-store, must-revalidate` 下发（防止代理缓存旧页面）。

---

## 10. 安全边界

### 10.1 接口鉴权

- `EXIT_PERMIT_API_TOKEN` 为空 → build 接口**不鉴权**（内网默认形态）；配置后必须带 `X-Api-Token` 且与配置相等。比较用 `services/common.safe_compare`（恒时比较，避免时序泄露）。
- 失败一律 401 `{"code":401,"msg":"未授权访问","hint":...}`，`hint` 区分「未携带 X-Api-Token」与「Token 不一致」。日志只记 `token_present / token_len / origin`，**绝不记明文**。
- `/api/*` 的 token 是 `config.API_AUTH_TOKEN` 导入时快照；后台改口令写 `.env` 并热更 `auth_admin._runtime_token`，**不影响已启动 worker 的 build 鉴权**，必须 reload（见 6.3）。
- 健康端点 `/healthz`、`/readyz`、`/metrics` **不鉴权**，只暴露是否就绪、版本号、进程内计数；如需对外隐藏，请在 Nginx 层限制来源 IP。

### 10.2 CORS 白名单

- 内置 `_CORS_DEFAULT`（3 个入口 × 典型来源共 6 条）+ `.env` 里 `EXIT_CORS_ORIGINS` 追加项，`dict.fromkeys` 去重保序；`EXIT_CORS_ORIGINS` 是**叠加**不是覆盖（历史坑：写成覆盖会把默认入口全踢掉）。
- 比对只看 `hostname`（`_CORS_HOSTS`），不比 scheme/port，兼容 https 反代与本地调试。
- 同源请求直接放行（`_same_origin`）；`Origin: null`（沙箱 iframe/data URL）**不反射**；未命中的 Origin 记一次性 warning（最多 50 条去重），便于发现被拦来源。
- `Access-Control-Allow-Headers` 基础为 `Content-Type, Authorization, X-Api-Token, X-Requested-With`；预检时回显 `Access-Control-Request-Headers`（`_allow_headers`）。允许方法来自路由自身 `methods`。
- 预检 `OPTIONS` 在 `before_request` 直接 204 短路，**白名单内**才带 CORS 响应头（含 `Max-Age: 86400`、`Vary: Origin`）；非白名单不带任何 CORS 头。
- `EXIT_CORS_REFLECT_ANY=1` 会把任意 Origin 反射为允许来源 —— 只用于临时调试，生产必须为 `0`。

### 10.3 后台登录与访问控制

- 后台口令与 build 接口共用 `EXIT_PERMIT_API_TOKEN`（一个口令，改了全入口一起变）。
- 登录策略：连续失败超过 `EXIT_LOGIN_MAX_FAILS`（默认 5）次锁定 `EXIT_LOGIN_LOCK_SECONDS`（默认 600s），锁定期内 429 并渲染登录页；失败计数按 IP 存进程内字典（上限 4096，定时清理）；口令比对同样用 `safe_compare`。
- **内网直通**：`EXIT_ADMIN_REQUIRE_LOGIN=0`（默认）时，`request.remote_addr` 属于私有地址（`ipaddress.is_private`）且未登录也放行；设为 `1` 后所有人必须登录。注意内网直通判的是 `remote_addr`，**前面有反代时必须正确设 `EXIT_PROXY_FIX_COUNT`**，否则所有人都会被看成反代 IP。
- 登录会话：session 里 `admin_ok=True`；未勾「记住我」用 `ADMIN_SESSION_TTL_SECONDS`（8h），勾了用 `ADMIN_REMEMBER_DAYS`（7 天永久会话）。
- 改口令：需已登录 + 旧口令，新口令 ≥ 8 位且两次一致；成功后写 `.env`、更新内存口令、`current_app.secret_key = secrets.token_urlsafe(48)`（旧 cookie 签名失效 → 全部下线）、`session.clear()`，并记 `change_token` 审计。写 `.env` 失败回 500 且不改内存。
- `_safe_next` 只允许站内 `/admin/*` 路径，`urlsplit` 后不得有 scheme/netloc，防开放重定向。
- 后台写操作（POST）统一挂 `_alerts_write_guard`：先 `is_admin_allowed()`，否则 302 到 `/admin/login`。

### 10.4 跨站写防护（CSRF）

`console_admin._reject_cross_site_write` 对所有后台 POST 生效：

1. 有 `Sec-Fetch-Site` 头时以它为准：`cross-site` 直接拒，其余（`same-origin` / `same-site` / `none`）放行；
2. 没有该头时退回 `Origin`，再退回 `Referer`；两者都为空或为 `"null"` → 放行（老浏览器/本地工具场景，需依赖登录态或内网边界兜底）；
3. 有来源时解析其 hostname，与 `_allowed_write_hosts()` 比对：本次请求 `Host`、`X-Forwarded-Host` 第一段、`PUBLIC_BASE_URL` 的 hostname，任一命中即放行；
4. 不通过返回 **403 `text/plain`**，正文写明来源、本次 Host 与允许主机清单，同时记 warning 日志，便于定位反代 `Host` 头丢失问题。

### 10.5 响应安全头

所有响应统一叠加：`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`、`X-Frame-Options: DENY`。H5 单页因此在 iframe 中无法被嵌入（防止点击劫持/伪造页面套壳）；若 OA 端确实需要 iframe 内嵌单页，需在反代层单独处理，**不要在代码里去掉 DENY**。

### 10.6 输入与输出防护

| 面 | 措施 |
|---|---|
| `requestid` | 必须以 `^[0-9]{1,18}$` 为底，去前导零非空，且 `<= 2^31-1`；不合法直接 400，**不进 SQL** |
| SQL | 全部参数化 `%s`，无字符串拼接；只读账号（7.1） |
| 页面注入 | 数据岛 JSON 里 `</` → `<\/`；模板只有唯一占位符，不接受用户可控模板 |
| 路径穿越 | `/spa/` 走白名单正则 `_SPA_RE`（只允许四个目录名 + 合法文件名），非白名单 403 `禁止访问该资源` |
| 导出公式注入 | xlsx 用 `inlineStr`，值以 `= + - @` 开头时前置单引号；sheet 名截 31 字符 |
| `.env` 注入 | `write_env_keys` 白名单键 + 拒绝换行；后台表单另行校验（收件人纯数字逗号串、阈值范围、URL 限 `http(s)` 且 ≤500 字） |
| 模板控制字符 | 消息模板禁 `{{`、`}}`、未闭合 `{`，变量只认 `\{([a-z_]{1,24})\}` |
| 配置长度 | 服务名 ≤30、备注 ≤200、模板 ≤500、慢阈值 ≤60000；导入 payload ≤20000 字 |

### 10.7 日志与脱敏

- 访问日志 `logs/api_access.jsonl`：请求参数只记 `query`、`body_preview`（截断）；token 只记长度/是否存在。
- 配置页/配置导出里口令类值只展示特征（长度/空白/#/引号）或掩成 `***`；Webhook key/token 参数在 xlsx 导出中也是 `***`。
- 审计双轨：`logs/admin_ops.jsonl`（运维操作：配置保存/重置/导入、清缓存、试跑、静默、告警确认等）与 `logs/admin_auth.jsonl`（登录/登出/改口令/测试发送），各自超 5MB 裁剪保留最近 2000 行。
- 启动时的安全提醒打到 stderr：未配 `EXIT_PERMIT_API_TOKEN` 打警告；`EXIT_H5_HMAC_SECRET` 非空打警告（会导致 OA 自拼 URL 全站 403）。

### 10.8 边界之外的事

- 本服务不是签章系统、不是审批系统，也没有二维码生成；页面底部固定写明「签字与印章仍以纸质单据为准」。
- 单页一经生成即公开可读（除非启用 `EXIT_H5_HMAC_SECRET` 签名）：**单号是可枚举的连续数字**，这是「扫到别人单据」的唯一风险面。缓解手段：签名 + TTL（但会与 OA 自拼 URL 冲突）、Nginx 层限来源、或对 URL 加不可猜 token（当前未实现，见第 12 章）。
- 后台没有多用户/角色体系：一个口令 + 内网直通就是全部权限模型；`_cfg_operator()` 只是审计里的署名（表单/`X-Operator` 头，缺省「后台操作员」），不是身份认证。

---

## 11. 部署、运维与排障

### 11.1 进程形态与启动

生产用 gunicorn，参数由 `deploy_common.py` 单点定义（`WORKERS=4`、`THREADS=2`、`TIMEOUT=120`、`BIND=0.0.0.0`、`PORT=5000`），`start.sh`、`gunicorn_conf.py`、`Dockerfile` 都从它取，**不要在各处手写 worker 数**（历史文档里 `--workers 2 --timeout 30` 是过时写法）。

| 方式 | 命令 | 说明 |
|---|---|---|
| 开发 | `python app.py` | Flask 自带服务器；`EXIT_DEV_HOST` 默认 `0.0.0.0`、`EXIT_DEV_PORT=5000`（注意默认对外监听，只在隔离网络用） |
| 生产脚本 | `bash start.sh` | 读 `deploy_common` 配置 + `.env` 的 `BIND=` 行（只 grep 这一行，不 source，默认 `127.0.0.1`）；校验 venv 与 `.env`；预建 `logs/` 与四个输出目录；前台 `gunicorn --capture-output app:app`，日志写 `$APP_DIR/logs/gunicorn_access.log` / `gunicorn_error.log` |
| systemd | `ExecStart=/www/wwwroot/OA-Flask/start.sh` | 由 `start.sh` 决定参数；注意 `gunicorn_conf.py` 预设 chdir `/www/wwwroot/OA-Flask`、user `www`、accesslog 在 `/www/wwwlogs/python/OA-Flask/gunicorn_acess.log`（文件名拼写保持原样）、errorlog 在 `/www/wwwlogs/python/OA-Flask/gunicorn_error.log`；后台安全面板按该宝塔路径优先解析，找不到才回退 `logs/gunicorn_error.log` |
| Docker | `docker build -t oa-flask .` / `docker run -e OA_DB_PASSWORD=... -p 5000:5000 oa-flask` | `python:3.12-slim`、`APP_TZ=Asia/Shanghai`、非 root `appuser(10001)`、`HEALTHCHECK` 打 `/healthz`、CMD 用 `gunicorn $(python -m deploy_common) ... app:app` |

蓝绿/多实例时注意：**告警状态与静默 `logs/alert_state.json`、告警记录 `logs/alerts.jsonl`、配置 `logs/console_config.json` 都是本机文件**，多实例不共享；建议只让一个实例跑 `probe.py`。

启动自检：模块导入时 `_check_flow_registry()` 校验注册表（tag/route 唯一、导入可解析、目录前缀一致）并与 `_preflight_or_exit()` 一起在 `create_app()` 之后执行；数据库口令未配置直接退出（除非 `EXIT_ALLOW_NO_DB_PASSWORD=1`），报错信息来自 `db_check.ERROR_HINTS`。

Nginx 反代要点（详见 `DEPLOY_UBUNTU.md`）：`proxy_pass http://127.0.0.1:5000`、透传 `Host / X-Real-IP / X-Forwarded-For / X-Forwarded-Proto`，`.env` 设 `EXIT_PROXY_FIX_COUNT=1`；静态单页也可由 Nginx 直接 `alias` 到 `data/www/spa/`（省掉 Python 那一跳，但要保留签名校验就不能直出）。

### 11.2 发布与回滚

- 本地：`deploy.ps1` 做编译检查（`py_compile`/`python -m compileall`）→ tar 打包 → `scp` → 远端重启；`reload.sh` 负责重启（systemd / supervisor / nohup 兜底）并**验证 CORS 与鉴权是否真的生效**（curl 打预检与鉴权失败用例），避免「重启了但新配置没生效」。
- 发布记录：每次发版跑 `python config.py record-deploy <operator>`，写 `logs/deploy.jsonl`（`ts/version/git_commit/operator`）；后台「系统设置 → 最近发布」倒序展示 10 条（坏行跳过）。版本号来自 `APP_VERSION`/`APP_GIT_COMMIT` 或仓库根 `version.json`（`utf-8-sig`）。
- 现场诊断：`bash fix_online.sh` 查端口占用、进程、`.env` 关键项、最近日志（只读诊断脚本，不改配置）。
- 回滚：回退代码 + `reload.sh`；若 `.env` 被后台改过，注意备份文件 `logs/console_config.json.bak`（配置）与 `.env` 自身需手工保留副本。

### 11.3 日常运维

**定时任务**

```cron
# 每小时跑一次探针，结果写 logs/health.json / health_history.jsonl
5 * * * * cd /www/wwwroot/OA-Flask && venv/bin/python probe.py --quiet >> logs/probe.log 2>&1
```

`probe.py` 支持 `--json`（JSON 输出）/ `--quiet`（只打结论）。每次运行：探数据库连通 + 按 `FLOWS` 逐个真实查询各流程一条样本 → `_classify` 成 ok/slow/bad（慢阈值 `SLOW_MS=3000`）→ 落 `logs/health.json` 与 `health_history.jsonl`（保留最近 2000 行）→ 依 `console_config` 的巡检次数/时间点决定是否发送巡检汇总 → 评估宿主告警（`_evaluate_host_alerts`）与每日摘要（`EXIT_PROBE_DAILY_SUMMARY_AT`）。

**健康与监控**：`/healthz` 存活、`/readyz` 就绪（读探针缓存）、`/metrics` Prometheus 文本；后台大盘「探活」卡片读同一份 `health.json`，`probe=1` 可强制现场刷新一次。

**日志文件一览**

| 文件 | 内容 / 轮转 |
|---|---|
| `logs/api_access.jsonl` | build 接口访问日志（含 trace_id、stage、耗时）；超 `LOG_MAX_BYTES` 轮转为 `api_access_{YYYYmmdd_HHMMSS}.jsonl`，保留 `LOG_KEEP_COUNT` 份 |
| `logs/admin_ops.jsonl` | 后台运维操作审计；超 5MB 裁剪保留最近 2000 行 |
| `logs/admin_auth.jsonl` | 登录/登出/改口令/测试告警审计；同上 |
| `logs/deploy.jsonl` | 发布记录 |
| `logs/console_config.json`（+`.bak`） | 后台配置（巡检/服务/模板三分区，`schema_version: 1`） |
| `logs/health.json` / `health_history.jsonl` | 探针结果与历史（最多 2000 行） |
| `logs/sys_metrics.jsonl` | 宿主机指标趋势（`sysmon.append_metrics` 追加，滚动保留 2000 行） |
| `logs/alerts.jsonl` / `alert_state.json` / `notify.jsonl` | 告警记录（最多 500 行）/ 告警状态机与静默窗口（`mute` 字段）/ 消息发送日志 |
| `logs/gunicorn_access.log` / `gunicorn_error.log` | gunicorn 日志；**后台「异常请求」安全面板解析的是 `logs/gunicorn_error.log`**（按 `Invalid request from ip=...` 行归因 RDP/SSH/HTTP2 探测等，默认看 7 天、最多 200 条，大于 5MB 只读末尾 5MB）。注意 `gunicorn_conf.py` 把 errorlog 配到 `/www/wwwlogs/python/OA-Flask/gunicorn_error.log`，若用 systemd + `gunicorn_conf.py` 启动，两者不是同一文件 —— 需要面板有数据时请让 errorlog 落到 `logs/gunicorn_error.log`（或做软链） |

**缓存治理**：后台「清理缓存」清某流程全部单页、「清理过期」按 `EXIT_SPA_CACHE_KEEP_DAYS` 删超龄文件；两者都记运维审计。紧急情况下也可直接删 `data/www/spa/H5/*/*.html`（下次请求自动重建）。

**后台配置运维**：巡检/服务/模板三分区支持导出（xlsx / JSON）、导入（严格校验整体拒绝）、重置默认；配置文件损坏时**读取宽容**：自动回落默认值并在所有后台页面顶部显示降级横幅，同时 `_audit` 记录。恢复可用 `logs/console_config.json.bak`。

### 11.4 错误分级：靠 `DbError.stage` 一步定位

接口失败时不要只看 500/503，先看响应里的 `stage`（同时写进 `api_access.jsonl` 的 `error_stage`、`/metrics` 的 `oa_db_queries_total{result="failed",stage}`）：

| `stage` | 含义 | 第一怀疑对象 | 处置 |
|---|---|---|---|
| `connect` | 建连失败（登录超时/网络/账号） | 数据库不可达、防火墙、口令过期 | 看响应 `db=describe_connect_error()` 给出的主机/库/账号/错误码；`db_check.ERROR_HINTS` 已把常见 SQL Server 错误码翻成步骤；核对 `OA_DB_*` |
| `<tag>.main` | 主表查询失败 | **漏授 `GRANT SELECT`**、字段被 OA 改名、表不存在 | 对照 7.1/`DEPLOY_UBUNTU.md` 第三节补授权；查 `workflow_billfield` 确认字段名 |
| `<tag>.detail` | 明细表查询失败 | 同上（明细表授权） | 同上 |
| `flow.status` | 状态查询失败 | `workflow_requestbase` 未授权或字段变更 | 补 `GRANT SELECT ON dbo.workflow_requestbase` |
| `flow.complete_node` | 完成节点命中查询失败 | `workflow_requestlog` 未授权，或后台配的节点 ID 非法 | 检查后台服务目录「完成节点」配置（只允许数字 ID 逗号串）；确认该流程应走归档口径（726 不走） |
| `flow.logs` | 流转日志查询失败 | `workflow_requestlog`/`workflow_nodebase`/`hrmresource` 授权 | 补授权 |
| `flow.node_options` | 后台节点下拉取不到 | 同上（`workflow_base`/`workflow_flownode`） | 不阻断业务，仅后台配置页节点选项为空；补授权后重试 |

其他分级线索：

- **404**：`LookupError`——主表查不到单号（未归档/单号错）。`msg` 带具体 id，不是故障。
- **400**：单号格式不合法（响应 `received` 回显 query/form/json/body，可核对 OA 传参）。
- **401**：token 问题（`hint` 已区分缺失/不一致）。
- **403（后台）**：跨站写守卫拦截，正文里有来源与允许主机（十有八九是反代没传 `Host`）。
- **429**：限流（调 `EXIT_RATE_LIMIT_*`）或登录锁定（等 `EXIT_LOGIN_LOCK_SECONDS`）。
- **500**：模板缺占位符、render 抛异常、代码 bug——看 `gunicorn_error.log`（带 trace_id 与堆栈）。
- **503**：`DbError`；响应永远带 `stage + error_code + hint`，绝不把 SQL 或堆栈回给调用方。

### 11.5 常见故障速查

| 现象 | 排查 |
|---|---|
| OA 扫码 404 | ① 返回 `url` 是相对路径而 OA 没补域名 → 设 `EXIT_PUBLIC_BASE_URL`；② 单页被清理（`EXIT_SPA_CACHE_KEEP_DAYS` 过期或手工清过）；③ 配了 `EXIT_H5_HMAC_SECRET` 但 OA 自拼 URL 没带签名 → 403/404 |
| 接口 503 `stage=connect` | 库不可达或口令错；看 `describe_connect_error`；确认 `EXIT_ALLOW_NO_DB_PASSWORD` 没被误设 |
| 接口 503 `stage=720.main` | 漏授权（最常见）、字段改名、表名错 |
| 页面拿到但状态一直是「审批中」 | 未归档则正常；已归归档但仍审批中 → 检查是否配了完成节点 ID，719/720/724 才生效，726 按归档口径 |
| 后台改完配置不生效 | 告警类配置只热更当前 worker，其它 worker 需 `reload.sh`；`console_config.json` 变更热读但按 `(mtime_ns,size)` 缓存，文件系统精度差时可重存一次 |
| 后台写操作 403 | 跨站守卫；正文里有「本次 Host / 允许主机」，把反代加 `proxy_set_header Host $host` 或设 `EXIT_PUBLIC_BASE_URL` |
| 登录被锁 | `EXIT_LOGIN_LOCK_SECONDS` 到期或重启进程（失败计数在内存）；也可清 `.env` 日志审计排查来源 |
| `/readyz` 503 | 探针没跑或缓存过期（> `EXIT_PROBE_INTERVAL_SECONDS`）；跑 `python probe.py` 或后台 `?probe=1` |
| 页面样式/字段没更新 | 指纹只比数据不比模板；换模板要清缓存页（见 9.3） |
| 告警不发送 | 看 `logs/notify.jsonl` 与后台「告警记录」：`OA_MSG` 是否 `enabled`、`receivers`/`code`/`sender` 是否填全、是否处于静默、是否在冷却期（`ALERT_COOLDOWN_SECONDS`） |

---

## 12. 已知限制与短板

**架构层面**

1. **单口令 + 无角色**：后台与 build 共用一个 `EXIT_PERMIT_API_TOKEN`；没有用户体系、没有操作权限分级，审计里的 `operator` 只是可伪造的署名。改口令需 reload 全部 worker 才对 build 鉴权生效（`permit_api` 用导入期快照）。
2. **多 worker 状态不共享**：限流计数、指标计数、登录失败计数、后台热更口令都在进程内；多 worker 下限流是「每 worker 各自计数」（实际放大约等于 worker 数），`/metrics` 会出现多组同名样本，改口令只热更当前 worker。
3. **文件状态不共享**：`alert_state.json` / `alerts.jsonl` / `console_config.json` / 单页缓存都在本机磁盘；多实例部署会各自维护告警状态与配置，必须做实例隔离或单实例写。
4. **同机并发写保护是进程内的**：`_path_locks` 只在单进程内串行；跨进程靠原子替换保证不出现半截文件，代价是偶发重复渲染（内容一致，无害）。
5. **短连接无连接池**：每次请求新建 pymssql 连接，库端连接数随并发线性增长，高并发下建议在 DB 侧限流或在 `db.py` 引入池化（当前未做）。
6. **缓存语义容易被误读**：每次请求都查库（TTL 只影响是否复用已有文件），所以「高频调用」等价于「高频查库」；如果 OA 在列表页频繁触发 build，会给库带来实际压力。

**功能与契约**

7. **完成节点 ID 化未覆盖全部流程**：只有 719/720/724 读配置，**726 与未来流程按归档口径**；后台服务目录里给 726 配完成节点是无效的（配置项存在但代码不读），容易误解。
8. **节点 ID 配置需人工维护**：后台下拉选项依赖 `workflow_base`/`workflow_flownode` 查询，漏授权时选项为空但不阻断；节点被 OA 重建后 ID 会变，需手工更新配置。
9. **726 是测试流程**：字段与 719 高度重合，模板特化最多（测试徽章/演示参数/状态拦截），存在与主流程逐渐漂移的风险。
10. **ZIP 式数据岛无分页/无大数据量优化**：明细全量塞进单页 JSON，超长单据（数百明细）页面体积与渲染耗时线性增长。
11. **单页公开可读**：单号连续可枚举，未提供不可猜 token（如 UUID 路径）；H5 签名与环境变量强耦合（开了就和 OA 自拼 URL 冲突），实际生产多处于「不签名」状态。
12. **无二维码生成**：二维码完全依赖 OA 侧控件引用字段，本服务只保证「返回 url 时文件已落盘」。

**运维与可观测性**

13. **`/metrics`、`/healthz`、`/readyz` 不鉴权**：暴露版本与计数，需靠网络边界收敛。
14. **指标不持久**：重启归零，长期趋势只能看 `api_access.jsonl` 聚合（大盘 24h 统计）或外部抓取 Prometheus。
15. **后台是服务端渲染单页（字符串拼接 HTML）**：无前端框架、无 API 化，页面逻辑集中在 `console_admin.py`（约 3500 行），扩展新页签需改这个巨大文件；模块头 docstring 仍只列旧 4 页签（`TABS` 已 6 个），属于已知文档滞后。
16. **安全面板依赖 gunicorn errorlog**：只解析 `Invalid request from ip=...` 这类格式；换了部署形态（如 uwsgi、容器 stdout）时该面板会显示无数据（`log_missing` 或空列表）。IP 归因是静态前缀表（18 条云厂商），未命中统一归为「未知来源（疑似海外 VPS/僵尸网络）」，不是精确威胁情报。
17. **自测 838 条不连真实库**：`selftest.py` 用 mock/替身校验逻辑与契约，能挡住回归与契约漂移，但挡不住「SQL 字段名与真实库不一致」「授权缺失」——这两类只有 `probe.py` 和接口实测能发现。
18. **文档与配置模板的滞后**：`DEPLOY_UBUNTU.md` 里 systemd 示例仍是旧参数（`--workers 2 --timeout 30`）、`app.py` 绑地址说明仍是 `127.0.0.1`；`.env.example` 残留已下线的 `AI_DETECT_TOKEN`、GRANT 注释少列部分表（本文与代码为准）。这类不一致每次迭代都要手工对齐，尚无自动校验。
19. **依赖版本偏旧**：`Flask 2.3.2 / pymssql 2.4.6 / gunicorn 23.0.0 / rsa 4.9.1 / waitress 2.1.2 / python-dotenv 1.0.1` 均为锁定版本，无自动化依赖巡检，升级需手工回归。
20. **告警通道单点**：OA 消息与 Webhook 二者状态机在同一份 `alert_state.json`，没有重试队列；发送失败只记 `notify.jsonl`，没有补偿重放机制。

**刻意不做的事**

- 不写库、不改流程状态、不发起流程（只读账号 + 只发 `SELECT`）。
- 不生成/不管理二维码。
- 不做电子签章，不主张法律效力。
- 不做多租户、不做用户权限体系 —— 内网单团队运维工具定位。

---

**版权与署名**

- 本项目由 **胡绍楠** 制作（By：胡绍楠 制作）。
- 署名只出现在**后台运维界面**：每个页面页脚与登录页 hero 底部（`config.APP_AUTHOR`）。四个 H5 单页凭证（`exit_719.html` / `temp_exit_720.html` / `internal_exit.html` / `test_exit_726.html`）不展示署名，`selftest.py` 已加断言确保模板内不出现作者名。
- `/healthz` 与 `/readyz` 响应不含署名，仅含 `version`/`commit`；后台只读，不建议把署名做成可配置项。

---

*本手册与代码同步维护。改架构、改契约、改配置项时，请顺手改这里；出现不一致时，以代码与 `selftest.py` 为准，并回来修正本文。*



