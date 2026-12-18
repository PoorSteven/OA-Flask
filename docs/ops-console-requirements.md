# 运维后台功能需求清单（二期）

| 项 | 内容 |
|---|---|
| 文档版本 | v1.0（2026-12-17） |
| 适用系统 | OA-Flask 协同接口服务 · 运维后台（`/admin/login`） |
| 运行环境 | 泛微 OA E9 9.00.2407.02 / Windows Server 2019 / SQL Server / Python 3.9 / Flask 2.3 |
| 文档目的 | 需求评审 → 按项实施 → 逐项验收（同时作为毕设「系统需求分析」章节素材） |
| 关联文档 | `docs/expansion-roadmap.md`、`MANUAL.md`、`thesis-traceability.md` |

---

## 1. 背景与目标

一期已交付：单入口 `/admin/login` 的深色科技风运维后台，四个页签——大盘、服务目录、日志审计、系统设置（改口令）；登录走 `auth_admin.py` 会话 + 限流锁定，操作写 `logs/admin_auth.jsonl`；探针 `probe.py` 写 `logs/health.json`；`/healthz`、`/readyz`、`/metrics` 已上线。

一期解决的是「**看得见**」。二期目标是把后台从「被动查看」补成「**主动提醒 + 可追溯 + 可运维**」的闭环：

1. 出问题第一时间进 **泛微 OA 消息提醒**（首要渠道），不靠人盯大盘；
2. 每次巡检有历史、有日报，能回答「昨天稳不稳」；
3. 生效配置与操作记录可查，能快速定位 18456 这类「改了口令没生效」的问题；
4. 日志、缓存等日常运维动作能直接在后台完成且有审计。

### 1.1 通用运维平台能力对照（需求来源）

| 能力域 | 通用平台常见功能 | 本项目现状 | 二期覆盖 |
|---|---|---|---|
| 监控与可观测 | 指标、日志、探针拨测 | 有（大盘/探针/`/metrics`） | 补探针历史（R-03）、过期提示（R-04） |
| 告警与通知 | 阈值规则、分级、静默、通知渠道 | **缺** | R-01 OA 消息通道、R-02 规则与记录 |
| 巡检与报告 | 定时巡检、日报、可用率 | 仅手动「立即检测」 | R-03 |
| 配置与资产 | 生效配置脱敏查看、变更记录 | 仅改口令 | R-05 |
| 日志与审计 | 操作审计、登录记录、检索导出 | 审计只写不读、日志限 200 条 | R-06、R-07 |
| 自动化与任务 | 缓存清理、备份、日志轮转 | 日志轮转已有，缓存只读 | R-08 |
| 发布与变更 | 版本号、发布记录、回滚 | 仅 `APP_VERSION`/git | R-09 |
| 服务目录与文档 | 接口清单、在线试调 | 服务目录有，无试调 | R-10 |
| 权限与安全 | RBAC、SSO、会话管理 | 单口令 + 登录限流（够用） | 不做（见第 7 节） |
| 值班与应急 | 值班表、预案、复盘 | 无 | 不做（单人场景） |

---

## 2. 需求总览

| 编号 | 需求名称 | 优先级 | 模块 | 估算 | 依赖 |
|---|---|---|---|---|---|
| R-01 | 泛微 OA 消息提醒通道（首要） | P1 | 新增 `notify.py` | 0.5d | 泛微接口凭据（见 10.1） |
| R-02 | 告警规则、状态机与告警记录 | P1 | `notify.py` + `probe.py` + 后台 | 1d | R-01 |
| R-03 | 探针历史 + 每日巡检摘要 | P1 | `probe.py` + 后台 | 0.5d | R-01（摘要推送） |
| R-04 | 探针数据过期提示（黄条） | P1 | `console_admin.py` | 0.1d | 无 |
| R-05 | 生效配置只读面板（口令脱敏） | P1 | `console_admin.py` + `config.py` | 0.3d | 无 |
| R-06 | 操作审计查询（近期登录/改密/告警） | P1 | `console_admin.py` | 0.3d | R-02（含告警确认记录） |
| R-07 | 日志分页 + CSV 导出 | P2 | `console_admin.py` | 0.3d | 无（已完成）|
| R-08 | 单流程缓存清理（带审计） | P2 | `console_admin.py` | 0.3d | 无（已完成）|
| R-09 | 版本与发布记录 | P2 | `app.py`/部署脚本/后台 | 0.3d | 无（已完成）|
| R-10 | 服务目录「试跑一次」 | P2 | `console_admin.py` + `services/` | 0.5d | 无（已完成）|
| R-11 | 告警配置界面化（含企业微信等备用通道） | P2 | 后台 + `.env` 写入 | 0.5d | R-02（已完成）|

总工作量约 5 人日（P1 约 2.7d）。原则：**零新增 Python 依赖**（仅 stdlib `urllib`/`json`/`hmac`），Python 3.9 兼容，不改业务接口契约。

---

## 3. P1 需求详述

### R-01 泛微 OA 消息提醒通道（首要）

**现状问题**：告警无出口，只能人盯大盘。

**功能描述**
1. 新增 `notify.py`，对外仅暴露少量函数（如 `send_oa_message(text)`、`notify_alert_event(evt)`），供 `probe.py` 与后台调用。
2. 调用泛微 E9 集成中心「消息推送」接口：按 `.env` 配置的 `appid`/`secret` 获取并缓存 token（有效期内复用），向 `OA_MSG_RECEIVERS` 中的 OA 账号/工号发送文本消息。
3. 支持多收件人（逗号分隔）；接收人默认运维本人 + 背岗一人，均配置化。
4. 发送使用 stdlib `urllib.request`，超时 `EXIT_OA_MSG_TIMEOUT` 默认 3 秒；失败仅写 `logs/notify.log`/`api_access.jsonl` 同类日志，**不抛出、不重试超过 1 次、不阻塞探针与主业务**。
5. 预留其余通道：`.env` 配 `EXIT_ALERT_WEBHOOK_URL` 才发（企业微信/钉钉群机器人），不填则跳过；代码只需一个通用 `_post_json`，不为其单独开发。
6. `EXIT_OA_MSG_ENABLED=0`（默认）时全部走空发（只打日志），便于本地自测；后台提供「发送测试消息」按钮。

**新增配置项（`.env` / `.env.example`）**

| 变量 | 默认 | 说明 |
|---|---|---|
| `EXIT_OA_MSG_ENABLED` | `0` | `1` 启用 OA 消息 |
| `EXIT_OA_MSG_URL` | 空 | OA 根地址 `http://host:port`（自动补 `/api/ec/dev/...`），也可填完整消息接口 URL |
| `EXIT_OA_MSG_TOKEN_URL` | 空 | 取 token 前缀地址，空则用 URL 的 `scheme://host:port` |
| `EXIT_OA_MSG_APPID` | 空 | OA 库 `ECOLOGY_BIZ_EC.APPID`（必须已存在，regist 不会自动创建） |
| `EXIT_OA_MSG_CPK` | 空 | 注册用异构公钥，官方不校验，留空按 `123` 传 |
| `EXIT_OA_MSG_CODE` | 空 | `ECOLOGY_MESSAGE_TYPE.typecode`（对外 code，必须已建好） |
| `EXIT_OA_MSG_SENDER` | 空 | 创建人 creater：OA 系统 id/登录名/工号/姓名 |
| `EXIT_OA_MSG_RECEIVERS` | 空 | 接收人 userIdList（OA 系统 id），逗号分隔 |
| `EXIT_OA_MSG_TIMEOUT` | `3` | 单次请求超时（秒） |
| `EXIT_ALERT_WEBHOOK_URL` | 空 | 备用 Webhook，不填不发 |

**落点文件**：`notify.py`（新）、`config.py`（读配置，独立读取避免影响现有 `SQLSERVER_CONFIG`）、`.env.example`。

**验收标准**
- 配 `EXIT_OA_MSG_ENABLED=0` 时调用不报错、只记日志；`selftest` 断言「未启用时 `send_oa_message` 返回 False 且无网络请求」。
- 本地起一个 `http.server` 桩，`EXIT_OA_MSG_URL` 指向桩：断言收到 POST 且 body 含消息文本；桩返回 500 时函数返回 False 且不抛异常。
- 实测向运维本人 OA 收到一条测试消息（上线验收项）。

---

### R-02 告警规则、状态机与告警记录

**现状问题**：探针只存最新一次结果，无法知道「连续失败几次」「之前是否已提醒过」。

**功能描述**
1. 告警对象以服务为粒度：`db` + 三个 API（719/720/724，来自 `flows.py` 注册表自动生成）。
2. 触发/恢复规则：
   - 连续失败 ≥ `EXIT_ALERT_FAIL_THRESHOLD`（默认 2）→ 触发告警，推 OA 消息；
   - 已告警状态下连续成功 ≥ `EXIT_ALERT_RECOVER_THRESHOLD`（默认 2）→ 发送恢复通知；
   - 同一服务冷却期 `EXIT_ALERT_COOLDOWN_SECONDS`（默认 1800 秒）内不重复发送告警（状态仍记录）；
   - 失败但未达阈值不发送（记入状态文件，便于排查偶发抖动）。
3. 状态持久化到 `logs/alert_state.json`（每个服务：`fail_streak`、`ok_streak`、`alerting`、`fired_at`、`last_notified_at`）；告警历史追加到 `logs/alerts.jsonl`（字段：`ts/service/tag/event(trigger|recover|silence|ack)/ok/ms/code/stage/detail/notified`），滚动上限同类日志做法。
4. 后台新增「告警」页签（`/admin/login?tab=alerts`，第五个页签，沿用现有深色科技风页签样式）：
   - 顶部显示告警通道状态（已启用/未配置/上次发送结果）；
   - 告警记录表（最近 50 条，支持按服务/事件筛选）；
   - 按钮：`发送测试消息`（POST）、每条告警 `确认`（写一条 ack，带操作人/时间，写审计）；
   - 告警通道未配置时页面给出明确引导（需要在 `.env` 填哪些变量）。
5. 所有 POST 动作遵守现有守门（`require_admin`）、CSRF 同源校验（如现有写操作做法）、幂等（重复点击不重复发）。

**新增配置项**

| 变量 | 默认 | 说明 |
|---|---|---|
| `EXIT_ALERT_FAIL_THRESHOLD` | `2` | 触发告警所需连续失败次数 |
| `EXIT_ALERT_RECOVER_THRESHOLD` | `2` | 恢复通知所需连续成功次数 |
| `EXIT_ALERT_COOLDOWN_SECONDS` | `1800` | 同服务告警冷却期（秒） |

**落点文件**：`notify.py`（状态机 + 文件读写）、`probe.py`（`run_checks` 结束后调用 `evaluate_alerts(result)`，失败不影响探针落盘）、`console_admin.py`（`_render_alerts` + `_TAB_LABEL` 加 `alerts`）、`auth_admin.py`（POST 路由放这里或 `console_admin.py`，按现有职责分工）、`selftest.py`。

**验收标准**
- 单测风格断言（不连库、不联网）：构造连续失败序列，验证第 2 次触发、冷却期内不重复、连续 2 次成功后发恢复。
- 状态文件与 jsonl 在 `logs/` 下生成、可读、JSON 合法。
- 后台告警页 200 渲染，未启用通道时给出引导文案而非报错。
- 告警发送异常（桩返回 500）时探针仍正常退出、`health.json` 仍正常更新。
- 已实现补充：`db` 检查失败时 `_service_results` 只保留 `db` 一条，不再对 719/720/724 重复发 trigger；后台所有 POST 写路由经蓝图级 `before_request` 做同源校验（Origin/Referer 主机名与请求自身不匹配即 403，两者都缺时按原约定放行）。

---

### R-03 探针历史 + 每日巡检摘要

**现状问题**：`health.json` 只保留最新一轮，无法回答「昨天稳不稳」；每天要人工看大盘。

**功能描述**
1. `probe.py` 每轮结束后追加一行到 `logs/probe_history.jsonl`：`ts/all_ok/db_ok/apis:[{tag,ok,ms,code}]`；滚动保留最近 2000 行。
2. 大盘服务卡/顶部展示：近 10 轮可用率、当前连续失败次数、最近一次恢复时间（由历史 + 状态文件读出）。
3. 每日巡检摘要：当时间跨过 `EXIT_PROBE_DAILY_SUMMARY_AT`（默认 `08:30`）后第一轮探针结束时，向 OA 推送一条摘要（每天最多一条，用 `logs/alert_state.json` 记录 `last_daily_summary_date` 去重）：
   `【OA-Flask巡检】12-17 · 3/3 服务正常 · 近24h调用 N 次 · 错误 Top：…`
4. 无数据/文件缺失时页面显示「暂无历史」，不报错。

**新增配置项**：`EXIT_PROBE_DAILY_SUMMARY_AT`（默认 `08:30`，留空则不发日报）。

**落点文件**：`probe.py`、`console_admin.py`、`config.py`。

**验收标准**
- 连续跑两次 `python probe.py` 后 `probe_history.jsonl` 有两行，字段齐全。
- 历史超过 2000 行时截断到最近 2000 行。
- 摘要去重：同一天第二轮不重复发送。
- 大盘在有历史/无历史两种情况下均正常渲染。

---

### R-04 探针数据过期提示（黄条）

**现状问题**：`_build_dashboard_data()` 已算出 `probe_fresh`（约 186、233 行），渲染层未使用；探针停了页面仍显示旧绿。

**功能描述**
1. 大盘顶部在 `not data["probe_fresh"]` 时显示黄色警示条：`探针数据已过期 N 分钟（上次检测 hh:mm）`，并附「立即检测」链接（`?tab=logs&probe=1`）。
2. 下次检测后自动消失。

**落点文件**：`console_admin.py`（约 3 行 + 1 条 CSS）。

**验收标准**：selftest 断言过期时 HTML 含过期提示、新鲜时不含；真实页面手测一次。

---

### R-05 生效配置只读面板（口令脱敏）

**现状问题**：设置页只能改口令，看不到进程内实际生效的配置；改 `.env` 忘重启时无从分辨（18456 事故直接诱因）。

**功能描述**
1. 设置页新增「当前生效配置（只读）」表格：DB server/port/user/database、登录/查询超时、限流开关与阈值、探针间隔、缓存 TTL、管理员强制登录开关、`APP_VERSION`、本 worker 启动时间与已运行时长。
2. 口令只显示特征：长度、是否首尾有空白、是否含 `#`、是否含引号；**绝不打明文、不打前后缀**。
3. 标注「配置在进程启动时读取，修改 `.env` 后需重启 worker 生效」。

**落点文件**：`console_admin.py`、`config.py`（如有需要导出只读快照）。

**验收标准**：selftest 断言设置页包含各配置键且不含口令明文（用占位口令注入后断言）；页面只读无表单。

---

### R-06 操作审计查询

**现状问题**：`logs/admin_auth.jsonl` 只写不读。

**功能描述**
1. 设置页新增「近期操作」列表：最近 20 条登录成功/失败/退出/改密/告警确认记录（时间、事件、IP、结果），只读。
2. 文件不存在/为空时显示「暂无记录」。

**落点文件**：`console_admin.py`（参考现有 `read_recent_logs` 读尾思路，独立小函数读取 jsonl）。

**验收标准**：selftest 断言种入若干条后按时间倒序显示、空文件不报错；不展示任何口令或 cookie。

---

## 4. P2 需求详述

### R-07 日志分页 + CSV 导出
- 日志页增加 `limit`（默认 200）与「下一页 / 上一页」（基于当前筛选条件透传），或「加载更多」二选一（实现更省事者优先）。
- `?tab=logs&export=csv` 输出当前筛选结果，`Content-Type: text/csv; charset=utf-8`，`Content-Disposition: attachment; filename=...`；需带 BOM 以便 Excel 打开中文不乱码。
- 验收：selftest 断言分页参数生效、导出响应头正确且行数与筛选一致；导出字段按 §6 防公式注入（`_csv_safe`：首字符 `=`/`+`/`-`/`@` 前加 `'`，与 xlsx 同一口径）。

### R-08 单流程缓存清理（已完成）
- 服务卡增加「清空缓存」按钮（POST `/admin/cache/clean`，带 `onsubmit confirm` 确认提示），只清该流程 `output_dir` 顶层 `*.html`（不递归子目录、不删非 html、不跟随符号链接）；幂等；结果跳回大盘顶部提示 `已清空流程 719 的 N 个缓存页`。
- 写审计：统一 `logs/admin_ops.jsonl`（`ts/event/ok/tag/operator/ip/detail/deleted`），事件 `cache_clean`（成功）与 `cache_clean_denied`（未登录/未知流程/dir 与流程不匹配/目录越界）；系统设置页新增「近期运维操作（最近 20 条）」区块只读展示。
- 安全：`tag` 必须命中 `FLOWS`；`dir` 若传入须等于流程 `dir_name`；`output_dir` 实路径必须严格位于 `SPA_ROOT_DIR` 之内且不等于它（防配置写错清掉整个 SPA 目录）。
- 验收：selftest `[21]` 共 22 条断言（临时目录造文件/子目录/非 html/符号链接 → POST 清理 → 只清本流程顶层 html、其它流程文件保留、幂等、未登录 302 被拒并记审计、越界拒绝）。
- 备注：清理后下一次访问会重新查库生成，可能短暂变慢（属预期）；未加回收站/软删除。

### R-09 版本与发布记录（已完成）
- 大盘页脚显示 `v{APP_VERSION} · commit {APP_GIT_COMMIT}` + 最近发布（时间/操作人），无记录显示「暂无发布记录」；系统设置页新增「发布记录（最近 10 条）」只读表（时间/版本/提交号/操作人），并把原「版本 / worker 启动」拆为「版本 / 提交号」与「worker 启动」两行。
- 提交号来源优先级：环境变量 `APP_GIT_COMMIT` > `version.json` 的 `commit` > `unknown`；版本号来源：`APP_VERSION` > `version.json` 的 `version` > `1.0.0`。`version.json` 缺失/坏 JSON/非对象一律返回 `{}` 不抛错（`config._read_version_file`）。
- `deploy.ps1`：打包前生成 `version.json`（版本/短提交号/构建时间）随包上传，远端重启后调 `python3 config.py record-deploy <操作人>` 追加发布记录；`reload.sh`：校验成功分支追加一条（失败不影响退出码）。
- `logs/deploy.jsonl` 字段：`ts/version/commit/operator`；`config.record_deploy()` 写失败只吞掉，`console_admin.read_deploy_log()` 读缺失文件/坏行跳过。
- 验收：selftest `[22]` 16 条断言（version.json 缺失/坏 JSON/合法读取、优先级、record_deploy 追加、read_deploy_log 倒序/limit/缺文件、页脚与设置页展示、空态、CLI 入口）。

### R-10 服务目录「试跑一次」（已完成）
- 服务目录页每行增加「试跑」按钮（`POST /admin/services/try_run`，表单字段 `tag`、可选 `requestid`）：走该流程真实 `query_fn` 做一次只读查库 + `render_fn` 内存渲染（不写缓存页、不落盘），返回 ok/tag/name/requestid/ms/query_ms/render_ms/html_len/items/stage/error_code/hint/detail。
- 不传 `requestid` 时自动取该流程主表最新一单（`SELECT TOP 1 requestId FROM <table> ORDER BY requestId DESC`）做样例；表可读但无单据时 `stage=sample` 不抛错。
- 失败分级 `stage`：`tag`（未知流程）/ `requestid`（非 1~18 位纯数字）/ `probe`（读主表失败）/ `sample`（无单据）/ `query`（单据不存在或查询异常，DbError 时用其阶段名如 `724.main`）/ `render`（模板或渲染异常）；带 `error_code`（SQL Server 错误码）与 `hint`（处置建议，复用 `db_check.ERROR_HINTS`）。
- 页面 POST 返回服务目录页并顶部显示成功/失败横幅（耗时拆查询/渲染）；`Accept: application/json` 返回结构化 JSON（成功 200 / 失败 400，未登录 401）。写审计 `logs/admin_ops.jsonl`：`try_run` / `try_run_failed` / `try_run_denied`，系统设置页「近期运维操作」展示。
- 验收：selftest `[23]` 22 条断言（桩函数不连库：返回结构、不落盘、未知流程/非法 requestid/查询 DbError/单据不存在/渲染失败/自动取样例单/空表/读主表失败、表单与 JSON 路由、未登录拒并记审计、设置页展示）；真实环境对 719/720/724 各试跑一次全部成功（355560 213ms、355527 138ms、355466 69ms，缓存目录未变动）。

### R-11 告警配置界面化 + 备用通道（已完成）
- 告警页签新增「告警配置」卡片（`POST /admin/alerts/config`），可在线改 6 个白名单键：`EXIT_OA_MSG_ENABLED`、`EXIT_OA_MSG_RECEIVERS`、`EXIT_ALERT_FAIL_THRESHOLD`、`EXIT_ALERT_RECOVER_THRESHOLD`、`EXIT_ALERT_COOLDOWN_SECONDS`、`EXIT_ALERT_WEBHOOK_URL`；表单值以 `.env` 现读回填（不是进程快照），保存即写 `.env` + `apply_alert_env()` 热更新本进程（其它 worker 需 reload）。
- 白名单实现在 `config.ALERT_ENV_KEYS` + `config.write_env_keys()`：非白名单键直接拒绝（`不允许写入非白名单键：xxx`），值含 `\r\n` 拒绝（防注入新键），重复键收敛为一条；**逐行按原换行符写回**，未命中的行一个字节都不动（保存同值后 `.env` 字节完全一致，不会把整个文件 diff 刷红）。
- 表单校验：接收人必须是纯数字 OA 人员 ID（中英文逗号都可，去空项）；三个整数项必须是非负整数且在区间内（阈值 1~1000，冷却 0~604800）；Webhook 非空时必须是 `http(s)://` 且 ≤500 字符。非法一律 400 且不写文件。
- 口令类键（`EXIT_PERMIT_API_TOKEN` / `OA_DB_PASSWORD` / `EXIT_H5_HMAC_SECRET` 等）页面既不可读也不可写；提交里夹带这些字段被忽略，审计里 Webhook 只记键名不回显值。
- 备用通道（R-01 预留口打通）：`notify.send_test_message()` 在 OA 未启用 / 未配齐 / 发送失败三种情况下，只要配了 `EXIT_ALERT_WEBHOOK_URL` 就自动走 `send_webhook()` 兜底并在页面文案里说明；两者都失败才如实报错。告警事件本身早由 `notify_alert_event()` 同样兜底。
- 审计：`logs/admin_ops.jsonl` 增 `alert_config`（含 `keys=...` 与成功/失败），设置页「近期运维操作」展示为「修改告警配置」。
- 导出 Excel：告警页签「导出 Excel」(`GET /admin/alerts/config/export`，未登录 302 挡回) 零依赖（`zipfile` + 内联字符串 XML）产出 xlsx，含 6 个白名单键与当前值，Webhook key 脱敏为 `key=***`，公式注入字段加 `'` 前缀、XML 正确转义。
- 验收：selftest `[24]` 25 条断言（白名单写入、非白名单键 4 类被拒、换行注入被拒、热更新、越界夹取、页面字段与脱敏、保存成功与夹带口令被忽略、4 类非法输入 400 且不写文件、未登录 302、Webhook 三种兜底分支、设置页审计展示）；全量 377 PASS / 0 FAIL。真实环境验证：告警页 6 字段回填正确、口令与 DB 口令均未出现在页面；同值保存后 `.env` 字节完全一致（4778 字节，CRLF 保留）。

---

## 5. 泛微 OA 消息提醒接入设计（R-01/R-02 约束）

### 5.1 渠道优先级

| 优先级 | 渠道 | 是否必须 | 说明 |
|---|---|---|---|
| 1（首要） | 泛微 OA 消息提醒（集成中心消息推送接口） | 是 | 运维日常在 OA 里办公，消息必达；接收人为 OA 账号/工号 |
| 2（可选） | 企业微信/钉钉群机器人 Webhook | 否 | 只留配置位，不填不发 |
| 3（不接） | 短信/邮件 | 否 | 内网场景无必要，不引入 SMTP 配置负担 |

### 5.2 告警状态机（每服务独立）

```
       连续失败 >= FAIL_THRESHOLD
 正常 ─────────────────────────────▶ 告警中 ──(冷却期外)──▶ 发送告警 + 写 alert.jsonl
  ▲                                      │
  │ 连续成功 >= RECOVER_THRESHOLD        │ 再次失败（冷却期内）
  └────────── 发送恢复通知 ◀────────────┘ → 仅更新计数，不重复发
```

- 每次探针结束对每个服务跑一次状态机；`db` 检查失败等价于全部 API 不可用（只对 `db` 发告警，避免 3 条重复消息——API 的失败原因已含在同一文案里）。
- 状态机文件写入用与 `probe.py` 相同的「临时文件 + `os.replace`」原子写法。
- 崩溃恢复：状态文件损坏/缺失时当「全新状态」处理，不阻塞探针。

### 5.3 消息模板

- 告警：`【OA-Flask告警】724 内部物资出门证 连续2次失败 · 错误码18456 · 阶段connect · 12-17 09:20`
- 恢复：`【OA-Flask恢复】724 内部物资出门证 已恢复正常（连续2次成功）· 12-17 09:35`
- 日报：`【OA-Flask巡检】12-17 · 3/3 服务正常 · 近24h调用 N 次 · 错误 Top：503×2`
- 测试：`【OA-Flask】告警通道测试消息 · 时间 …`

### 5.4 失败隔离与安全

- `notify.py` 内部统一 `try/except Exception`，任何异常只落日志；调用方（`probe.py`）不需要 try。
- HTTP 超时 3 秒；不重试或仅重试 1 次。
- `secret`、token 不进日志、不进异常文案、不在后台显示。
- token 缓存进程内（带过期时间），避免每轮重复换取。

---

## 6. 非功能需求

| 项 | 要求 |
|---|---|
| 依赖 | 零新增 pip 依赖；仅 stdlib（`urllib.request`/`json`/`hmac`/`datetime`） |
| 兼容 | Python 3.9（`from __future__ import annotations`），Windows/Linux 均可跑 |
| 安全 | 管理操作先守门；不打印口令/secret/token；CSV 导出防公式注入（以 `=`/`+`/`-`/`@` 开头字段加前缀 `'`） |
| 幂等 | 告警按状态机去重；清缓存/确认操作可重复点击 |
| 性能 | 消息发送不进入请求主链路；探针追加写为 O(1) |
| 可测试 | 全部新逻辑不连库、不联网可测（本地桩/环境变量开关）；selftest 断言数量相应增加 |
| 风格 | 后台新增页面必须沿用深色科技风（`_CSS` 变量、页签样式），不得引入浅色硬编码 |

---

## 7. 本期明确不做（及理由）

| 项 | 理由 |
|---|---|
| 多角色 RBAC / 自建账号体系 | 单管理员足够，账号体系维护成本 > 收益 |
| CMDB 资产表 | 单机单库，无资产管理诉求 |
| 工单/审批流 | 变更频率低，群内确认足够 |
| 值班表、应急预案 | 单人运维场景不成立 |
| 接入 Prometheus/Grafana、ELK | 内网单机 4 worker，现有 `/metrics` + jsonl 已够用；引入重型栈增加维护面 |
| 前端框架/图表库 | 现有纯 SVG 零依赖，离线可用、体积小 |
| 直写 OA 消息数据库表 | E9 版本间表结构差异大，升级风险高；只走官方接口 |
| 泛微 SSO | 一期已决定不做，保持 Cookie 会话 |

---

## 8. 实施顺序与里程碑

| 里程碑 | 内容 | 出口标准 |
|---|---|---|
| M1 | R-04 + R-05 + R-06（纯渲染类，0.7d） | 五页签渲染正常、selftest 全过 |
| M2 ✅ 已完成（桩自测通过；待 OA 凭据到位做实发验收） | R-01 + R-02（OA 通道 + 告警状态机 + 告警页签，1.5d） | 桩测试通过；实发测试消息一条 |
| M3 | R-03（历史 + 日报，0.5d） | 两轮探针后有历史，日报去重生效 |
| M4 | R-07 ~ R-11（P2，按需，约 2d） | 每项验收标准逐条打勾；全量 377 PASS / 0 FAIL |

每阶段结束统一跑：`python -m compileall -q app.py auth_admin.py console_admin.py probe.py notify.py` + `python selftest.py` 全过（当前 377 PASS / 0 FAIL） + `python probe.py`，并提交一次 git（一次提交一件事）。

**上线验收（人工）**：
1. `.env` 填泛微接口参数，后台点「发送测试消息」，运维本人 OA 收到；
2. 人为停掉 DB 或改错探针场景，连续两轮后 OA 收到告警，恢复后收到恢复消息；
3. 次日 08:30 后收到一条巡检日报。

---

## 9. 需求 ↔ 代码落点 ↔ 验收对照（答辩可指认）

| 编号 | 新增/改动文件 | 关键符号 | selftest 断言（预计） |
|---|---|---|---|
| R-01 | `notify.py`、`config.py`、`.env.example` | `send_oa_message`、`_get_oa_token` | 未启用干跑、桩收包、500 不抛 |
| R-02 | `notify.py`、`probe.py`、`console_admin.py` | `evaluate_alerts`、`_render_alerts` | 触发/冷却/恢复状态机、页面渲染 |
| R-03 | `probe.py`、`console_admin.py` | `append_probe_history`、`_probe_history_stats` | 两行历史、截断、日报去重 |
| R-04 | `console_admin.py` | `_render_dash` | 过期黄条有/无 |
| R-05 | `console_admin.py` | `_render_settings` | 配置键存在、无口令明文 |
| R-06 | `console_admin.py` | `_read_admin_audit` | 种入显示、空文件不报错 |
| R-07 | `console_admin.py` | `_render_logs`、`_logs_csv`、`_csv_safe` | 分页参数、CSV 头、防公式注入 |
| R-08 | `console_admin.py` | `_api_clear_cache` | 临时目录清理、越权被拒 |
| R-09 | `app.py`/部署脚本 | `version.json` 读取 | 缺文件不报错 |
| R-10 | `console_admin.py` | `_api_try_run` | 返回结构断言（已完成 22 条）|
| R-11 | `console_admin.py`、`config.py` | 白名单写 `.env` | 非白名单键被拒（已完成 25 条）|

---

## 10. 待确认事项与风险

### 10.1 待确认（开始 R-01/R-02 前必须明确）
1. 泛微 E9 集成中心是否已开放「消息推送」接口，接口地址、`appid`/`secret`、发送人账号由谁提供（OA 管理员）。
2. 消息推送接口的鉴权方式（是否先换 token、token 有效期、字段名）——以 OA 实际文档/抓包为准，配置化处理，不写死。
3. 接收人：运维本人 OA 账号 + 是否需要备岗/领导。
4. 探针每日摘要推送时间（默认 08:30 是否合适）。

### 10.2 风险

| 风险 | 应对 |
|---|---|
| 泛微接口凭据未到位 | R-01 先按 `.env` 占位 + 本地桩完成；
上线验收留到最后一步；R-04~R-06 不受影响先做 |
| 多 worker 下探针状态文件并发写 | 与 `health.json` 同样原子写；告警状态机只在探针进程（或单 worker 触发）内写 |
| OA 消息接口异常拖慢探针 | 3 秒超时 + 异常吞掉只记日志 + 探针结果先落盘再通知 |
| 告警风暴 | 冷却期 + 连续阈值 + `db` 失败不重复发 3 条 API 告警 |
| 口令/secret 泄漏 | 只读面板只显示特征；消息与日志过滤 secret/token |
| 需求蔓延（做成大一统平台） | 第 7 节「不做清单」写入评审结论，新增需求另立一期 |
