# 运维后台功能需求清单（二期）

| 项 | 内容 |
|---|---|
| 文档版本 | v1.1（2026-12-18，新增 R-12 ~ R-16：界面统一改版、巡检配置中心、消息模板中心、服务器运行状态看板、统一配置存储） |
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

v1.1 增量目标（R-12 ~ R-16）：
1. **界面与公司平台对齐**：改为左侧导航 + 浅色为主/可切深色，统一卡片与配色 token，登录页与主界面同一套视觉语言；
2. **巡检与消息可配置**：每日巡检次数/时间点、各巡检项（数据库、719 出门证、720 临时物资出门、724 内部物资出门）明细、OA 消息模板（测试/日报/告警/恢复）全部界面可编辑；
3. **服务器运行可见**：大盘与系统设置暴露宿主 CPU、内存、磁盘、负载、进程与日志目录状态；
4. **配置可追溯**：新增统一配置文件与变更审计，可恢复默认、导入导出。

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
| 视觉与交互（v1.1） | 统一设计 token、浅/深主题、左侧导航 | 单主题横向页签 | R-12 |
| 巡检编排（v1.1） | 多次巡检、时间点、巡检项开关与阈值 | 仅 `.env` 单时间点 | R-13 + R-16 |
| 通知模板（v1.1） | 模板可视化编辑与预览 | 文案硬编码 | R-14 |
| 宿主机监控（v1.1） | CPU/内存/磁盘/负载/进程 | 仅进程 uptime | R-15 |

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
| R-12 | 后台界面统一改版（对齐公司平台视觉，浅/深主题，左侧导航） | P1 | `console_admin.py` | 1.5d | 无 |
| R-13 | 巡检配置中心（每日巡检次数/时间点 + 各巡检项明细可编辑） | P1 | `console_admin.py` + `probe.py` + 配置存储 | 0.8d | R-16 |
| R-14 | OA 消息模板中心（测试/每日巡检/告警/恢复/确认 模板可编辑） | P1 | `notify.py` + `console_admin.py` | 0.5d | R-16 |
| R-15 | 服务器运行状态看板（CPU/内存/磁盘/负载/进程/日志目录） | P1 | `metrics.py` + `probe.py` + 大盘/设置页 | 0.8d | R-12（样式） |
| R-16 | 统一后台配置文件与变更审计（原子写、校验、恢复默认、导入导出） | P1 | 新增 `console_config.py` | 0.5d | 无 |

v1.1 新增 R-12 ~ R-16 约 4.1 人日（均为 P1）。

原二期总工作量约 5 人日（P1 约 2.7d）。原则：**零新增 Python 依赖**（仅 stdlib `urllib`/`json`/`hmac`），Python 3.9 兼容，不改业务接口契约。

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
1. 告警对象以服务为粒度：`db` + 各已注册 API（当前 719/720/724/726，来自 `flows.py` 注册表自动生成）。
2. 触发/恢复规则：
   - 连续失败 ≥ `EXIT_ALERT_FAIL_THRESHOLD`（默认 2）→ 触发告警，推 OA 消息；
   - 已告警状态下连续成功 ≥ `EXIT_ALERT_RECOVER_THRESHOLD`（默认 2）→ 发送恢复通知；
   - 同一服务冷却期 `EXIT_ALERT_COOLDOWN_SECONDS`（默认 1800 秒）内不重复发送告警（状态仍记录）；
   - 失败但未达阈值不发送（记入状态文件，便于排查偶发抖动）。
   - **告警静默窗口（P0-1，维护/发版免打扰）**：`notify.set_mute(minutes 1~1440, operator, reason)` / `clear_mute(operator)` / `get_mute()`，状态存 `logs/alert_state.json` 的 `mute` 字段（不改 `console_config.json`）。窗口内 `trigger/recover` 事件照常写 `alerts.jsonl`、状态机照常推进（`alerting`/`fired_at` 照常变），只是不调用通知通道，事件标 `muted=True, notified=False`；窗口到期后故障仍在则按冷却规则重新触发通知。后台入口：大盘顶栏与告警页的静默表单（时长下拉 30 分钟 / 1 小时 / 2 小时 + 原因输入框 `reason`，≤100 字，超长截断；「开启静默」提交）与「取消静默」（`POST /admin/alerts/mute`，守登录 + 同源校验，审计 `alert_mute`），原因在静默中回显于大盘顶栏与告警页。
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
- 已实现补充：`db` 检查失败时 `_service_results` 只保留 `db` 一条，不再对各流程重复发 trigger；后台所有 POST 写路由经蓝图级 `before_request` 做同源校验（Origin/Referer 主机名与请求自身不匹配即 403，两者都缺时按原约定放行）。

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
1. 大盘顶部在 `not data["probe_fresh"]` 时显示黄色警示条：`探针数据已过期 N 分钟（上次检测 hh:mm）`，并附「立即检测」链接（`?tab=dash&probe=1`，手动同步跑一轮探针后回大盘）。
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
- 试跑接口 `POST /admin/services/try_run`（表单字段 `tag`、可选 `requestid`；服务目录页已不展示按钮，仅保留「查看该接口日志」入口）：走该流程真实 `query_fn` 做一次只读查库 + `render_fn` 内存渲染（不写缓存页、不落盘），返回 ok/tag/name/requestid/ms/query_ms/render_ms/html_len/items/stage/error_code/hint/detail。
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

## 4A. v1.1 新增需求详述（R-12 ~ R-16）

> 来源：2026-12-18 需求补充。对应三项诉求：① 界面向公司平台看齐；② 告警页下补巡检配置与消息模板编辑；③ 大盘/系统设置体现服务器运行状态；并做合理延伸（统一配置存储、审计、恢复默认、导入导出、宿主机阈值告警预留）。

### R-12 后台界面统一改版（对齐公司平台视觉）

**现状问题**：现后台为深色单主题 + 顶部横向大页签，与公司内部平台（浅色 + 左侧导航 + 卡片化）观感割裂；新增 R-13/R-14 后页签与表单更多，顶部页签横向已无扩展空间。

**参考平台实测结论**（依据：抓取 `http://192.168.70.82:2008/` 入口页与静态资源 `index-Cgu8USDy.css`、`layout-BQ3xX2jU.css`、`dashboard-DQQ__43E.css`、`layout-UPNKLGrs.js`）：

| 维度 | 参考平台做法 | 本后台对齐口径 |
|---|---|---|
| 整体布局 | 左侧可折叠侧栏（`sidebar` / `logo-area` / `menu-list` / `menu-item`，支持 `collapsed`）+ 右侧内容区 | 顶栏 56px（品牌 + 面包屑 + 主题切换 + 用户）+ 左侧 220px 导航（折叠 64px），替换顶部横向页签 |
| 主题 | 浅色默认 + 深色双套 CSS 变量 | 默认浅色，右上角切换深色，`localStorage` 记忆 |
| 主色 | `--primary:#2563eb`、hover `#1d4ed8`、pressed `#1e40af`、soft `#eff6ff`、border `#bfdbfe`、ring `rgba(37,99,235,.16)` | 原样采用 |
| 中性色（浅色） | 页面 `#f5f5f7`、卡片 `#fff`、正文 `#1d1d1f`、次文 `#6e6e73`、弱化 `#86868b`、边框 `#d2d2d7` / 浅边框 `#e8e8ed`、斑马纹 `#fbfbfd` | 原样采用 |
| 中性色（深色） | 页面 `#1c1c1e`、卡片 `#2c2c2e`、正文 `#f5f5f7`、次文 `#a1a1a6`、边框 `#3a3a3c` | 原样采用 |
| 圆角/阴影 | `--radius-sm:8px`、`--radius:12px`、`--radius-md:16px`、`--radius-lg:18px`；`--shadow-sm/md/lg` | 卡片 16px、控件 8px、登录卡 18px |
| 卡片 | `.ui-section`：白底 + 1px `#eceff4` 边框 + 16px 圆角 + hover 阴影 `0 8px 24px #0f172a0f`；标题 14px/600，左侧 3px 渐变色条（`#2563eb→#38bdf8`），副标题 12px `#94a3b8` | 统一为 `.card` / `.ui-section` 同款 |
| 菜单选中态 | `.n-menu-item--selected` 用 `--primary-soft` 底 + `--primary` 文字，圆角 7px | 导航当前项同样处理 |
| 字体 | `-apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Microsoft YaHei", "Segoe UI", sans-serif` | 原样采用，不引外链字体（内网离线） |
| 滚动条 | 5px 细滚动条 | 同样 5px |

**功能描述**
1. **布局**：顶部栏 + 左侧导航（大盘 / 服务目录 / 告警 / 日志审计 / 系统设置），当前项高亮；侧栏折叠状态记忆；<768px 时侧栏变抽屉、卡片单列、表格横向滚动。
2. **主题**：CSS 变量双套 token（`:root` 浅色、`[data-theme="dark"]` 深色），所有颜色/圆角/阴影走变量，渲染层不得硬编码浅色或深色色值；切换按钮写 `<html data-theme>` 并持久化 `oa_theme`（`localStorage`），无 JS 时默认浅色可用。
3. **组件规范**：卡片、KPI、状态徽标（ok/warn/bad/none 四色）、按钮（主/次/危险）、输入控件（高 36px、圆角 8px、focus ring）、表格（斑马纹、表头 12px）、空态/错误态、横幅统一重写为浅色 token 版本；现有 SVG 图表保持纯 SVG，仅改配色变量。
4. **登录页**：左右分屏（左：品牌名、版本、内网运维标识；右：登录卡——口令、记住我、限流与审计提示），与主界面共用 token；窄屏单列居中；错误提示样式统一。
5. **告警页下的子导航**：告警页内以二级标签切分「告警记录 / 巡检配置（R-13）/ 巡检历史（P1-2）/ 消息模板（R-14）/ 告警配置（R-11）」，避免页面无限纵向堆叠。
6. **兼容约束**：仍为单入口 `/admin/login`，`?tab=` 取值不变（`dash/services/logs/alerts/settings`），旧地址 302 与 `/admin/console/data` JSON 契约不变；纯内联 CSS/JS，零前端框架、零构建、零 CDN 外链。
7. **无障碍**：`nav/main` 语义标签、键盘焦点可见、文字与背景对比度 ≥ 4.5:1、提交按钮防连点。

**落点文件**：`console_admin.py`（`_CSS` 重写为双主题 token、`_shell_html` 改侧栏布局、`render_login_page` 改分屏、各 `_render_*` 类名对齐）、`selftest.py`。

**验收标准**
- 五个页签与登录页 200 渲染；页面无任何 `https://fonts.` 等外链资源。
- selftest 断言：主壳含侧栏/导航/主题切换元素，五页签链接指向 `/admin/login?tab=*`，登录页含登录表单；页面 HTML 不出现硬编码的旧深色变量（如 `--bg:#070c18`）。
- 浅/深切换后 `data-theme` 变化且两套变量值不同；折叠侧栏后仍可点开全部菜单。
- 原 377 条断言全部保持通过（涉及旧 HTML 文案/类名的断言随改版同步更新，不删断言）。

---

### R-13 巡检配置中心（每日巡检次数/时间点 + 巡检项明细可编辑）

**现状问题**：每日巡检只在 `.env` 里有一个 `EXIT_PROBE_DAILY_SUMMARY_AT=08:30`，想一天巡检多次、改时间点、暂停某个巡检项或改显示名/慢阈值都得改 `.env` 并重启；数据库与三个出门流程的巡检明细在后台看不到也改不了。

**功能描述**
1. **入口**：告警页签下二级标签「巡检配置」（`/admin/login?tab=alerts&sub=patrol`）。
2. **每日巡检计划（可编辑次数与时间点）**：
   - 每日巡检次数 `count`：整数 1~24，默认 1；
   - 时间点 `times`：`HH:MM` 列表，数量必须等于 `count`，默认 `["08:30"]`；改次数时页面按 24h 均分给出建议时间点（如 2 次 → 08:30、20:30），允许手工逐个修改；同一时间点不可重复，保存时按时间升序；
   - 每到一个时间点后当天首轮探针发一条日报（沿用 R-03 去重机制，去重键由日期升级为 `日期@时间点`，默认单时间点行为与现网一致）；
   - 探针采集间隔 `probe.interval_seconds` 只读展示（来自 `EXIT_PROBE_INTERVAL_SECONDS`，不在后台改，避免改后不生效的误解）。
3. **巡检项明细（可编辑详细数据）**：对 `db`、`719 出门证`、`720 临时物资出门`、`724 内部物资出门` 四项各自提供一行/一卡编辑：
   - 可编辑字段：显示名称 `display_name`（≤30 字）、是否参与巡检 `enabled_check`、是否参与告警 `enabled_alert`、慢响应阈值 `slow_ms`（0~60000，超过在页面标黄）、说明备注 `note`（≤200 字）、是否计入每日摘要 `in_daily_summary`；
   - 只读展示字段：类型（DB / 流程查询）、主表名 `table`、路由/页面路径、超时配置来源（`.env`）、当前探针结果；
   - `db` 项只读展示 `server/port/database/user` 与口令特征（复用 R-05 脱敏口径），**不提供改库连接串入口**；
   - 边界：**不允许在后台编辑表名或自定义 SQL**（只读查询面保持由 `flows.py` 代码注册表决定，防止误改成写库或拖垮数据库）；停用巡检项只影响探针与告警聚合，不删流程、不影响业务接口。
4. **生效方式**：配置写 `logs/console_config.json`（见 R-16），探针每轮开始读取（按文件 mtime 缓存），无需重启；配置缺失/损坏回落到默认值（四服务全启用、单时间点 08:30）。
5. **安全**：全部字段服务端校验（类型、长度、枚举、范围），非法 400 且不写文件；页面渲染一律 `escape`；写操作走同源校验与管理员守门；变更写审计 `admin_ops.jsonl`（事件 **`config_save` / `config_reset` / `config_import`**，带 `section=patrol|services|templates` 与变更键名，不记旧值正文）。

**落点文件**：`console_config.py`（新，R-16）、`probe.py`（多时间点日报 + 读取巡检项开关与阈值）、`console_admin.py`（`sub=patrol` 视图与保存路由）、`notify.py`（放行的服务集合）、`selftest.py`。

**验收标准**
- selftest 断言：保存 2 个时间点后 `_maybe_daily_summary` 在两个时间点各触发一次、同日不重复；`count` 与 `times` 数量不一致 400；重复时间点 400；24/1 越界 400；停用 719 后 `evaluate_alerts` 不为 719 触发，业务接口不受影响；`slow_ms` 越界 400；名称/备注超长 400；未登录或跨站写被拒；保存后审计可查。

---

### R-14 OA 消息模板中心（测试/每日巡检/告警/恢复/确认）

**现状问题**：所有消息文案硬编码在 `notify.py` / `probe.py`，改一句措辞就要改代码发版。

**功能描述**
1. **入口**：告警页签下二级标签「消息模板」（`/admin/login?tab=alerts&sub=templates`）。
2. **模板清单（5 个，每个一张卡片：编辑区 + 变量说明 + 实时预览 + 恢复默认）**：

| 模板 id | 用途 | 默认可编辑正文（与现网一致） | 可用变量 |
|---|---|---|---|
| `test` | 后台测试消息 | `【OA-Flask测试】运维后台测试消息 · {stamp}` | `stamp` |
| `daily_summary` | 每日巡检摘要 | `【OA-Flask巡检】{date} · {ok_count}/{total} 服务正常 · 近24h调用 {calls} 次（失败 {fails}）· 错误 Top：{err_top}` | `date` `ok_count` `total` `calls` `fails` `err_top` |
| `alert_trigger` | 异常告警 | `【OA-Flask告警】{name} 连续失败 · 错误码{code} · 阶段{stage} · {ts}` + 换行 `{detail}` | `name` `code` `stage` `ts` `detail` |
| `alert_recover` | 恢复通知 | `【OA-Flask恢复】{name} 已恢复 · {ts}` | `name` `ts` |
| `alert_ack` | 人工确认通知（预留） | `【OA-Flask确认】{name} 已确认 · 操作人 {operator} · {ts}` | `name` `operator` `ts` |

3. **变量规则**：变量占位符格式 `{key}`，仅允许 `[a-z_]{1,24}`；未知变量渲染时原样保留；值为空时替换为空串；`detail` 等长文本渲染前截断 300 字符并去除控制字符与换行（避免伪造多行消息）；变量映射由各发送点组装，模板不含逻辑判断。
4. **保存校验**：单模板 ≤ 500 字符；至少含一个变量或文本非空（空白模板拒绝，改为恢复默认）；含 `{` 未闭合拒绝；保存前页面给出用示例数据渲染的预览（不发送）；「恢复默认」逐模板生效（只写回该模板默认正文，不连带重置其它已自定义模板）；所有保存/恢复走 `console_config` 写审计 **`config_save` / `config_reset`**（只记 `section=templates`、模板 id 与长度，不记正文）。
5. **热加载与容错**：`notify` 发送时按 R-16 读取模板（mtime 缓存），保存后即时生效、无需重启；配置缺失/损坏/模板非法时回落内置默认模板，发送不失败。
6. **兼容**：默认模板输出与现网文案保持一致，升级不改现有消息观感；旧有 `format_alert_text(evt)` 保留签名，内部改为套模板。

**落点文件**：`notify.py`（`DEFAULT_TEMPLATES`、`render_template(tpl_id, vars)`、`format_alert_text`/`send_test_message` 改走模板）、`probe.py`（`_summary_text` 改走模板）、`console_admin.py`（`sub=templates` 视图与路由）、`selftest.py`。

**验收标准**
- selftest 断言：默认模板渲染结果与既有文案一致（回归）；自定义 `test` 模板后 `send_test_message` 走新文案；未知变量原样保留；`detail` 截断 300 与去控制字符；超 500 字/空白/`{` 未闭合 400；恢复默认后回到内置文案；配置损坏回落默认不抛错；未登录 302、跨站 403。

---

### R-15 服务器运行状态看板

**现状问题**：大盘只反映本服务（探针 + 接口流量），宿主 CPU、内存、磁盘、负载看不到；服务器变慢/磁盘写满无感知。

**功能描述**
1. **位置**：大盘新增「服务器状态」卡片（4 个指标卡 + 近 24h 趋势小图），系统设置页新增「运行环境（只读）」明细表；`/admin/console/data` 增加 `system` 字段（只增不改，前端 30s 刷新一并更新）。
2. **指标口径（零新增依赖，双平台）**：

| 指标 | Linux 取值 | Windows 取值 | 展示 |
|---|---|---|---|
| CPU 使用率 | `/proc/stat` 两次采样（间隔 ≤0.2s）差值 | `kernel32.GetSystemTimes` 差值 | 百分比 + 核数 |
| 1/5/15 分钟负载 | `os.getloadavg()` | 显示「不支持」 | 三位小数 |
| 内存总量/已用/使用率 | `/proc/meminfo` MemTotal/MemAvailable | `GlobalMemoryStatusEx` | GB + % |
| 磁盘（项目盘 / 日志盘）总量/已用/使用率 | `shutil.disk_usage` | 同左 | GB + %，剩余 <10% 标红 |
| 进程 | PID、Python 版本、主机名、平台、worker 启动时间与运行时长、RSS 内存、线程数 | 同左（RSS 取 Windows 进程工作集，取不到显示 N/A） | 文本/数值 |
| 日志目录 | `logs/` 总大小、文件数、最大文件 | 同左 | MB / 个 |
| 趋势 | 每轮探针把 `cpu/mem/disk` 追加 `logs/sys_metrics.jsonl`，滚动保留最近 2000 行 | 同左 | 近 24h 纯 SVG 折线 |

3. **分级与容错**：<60% 正常（绿）、60%~80% 偏高（黄）、≥80% 告警（红）；磁盘剩余 <10% 标红；采集失败或平台不支持返回 `None` 并显示「—/暂无数据」，不影响大盘其余区块；采样结果进程内缓存 5 秒，避免 30s 轮询频繁读 `/proc`。
4. **延伸（预留）**：巡检配置中提供 `host_alert_enabled`（默认 `0` 关闭），开启后 CPU/内存/磁盘任一进入 `warn`（≥60%）或 `bad`（≥80% / 磁盘剩余 <10%）即视为失败，连续 `EXIT_ALERT_FAIL_THRESHOLD` 轮按服务名 `server` 走告警状态机（共用冷却期与恢复阈值），避免偶发尖峰误报。
5. **安全**：只展示汇总数值，不暴露环境变量、进程命令行、数据库连接串、口令；主机名可按需隐藏（配置 `hide_hostname`，默认显示）。

**落点文件**：`metrics.py` 或新 `sysmon.py`（单文件采集 + 缓存 + 磁盘/内存/CPU 读取）、`probe.py`（每轮追加 `sys_metrics.jsonl`）、`console_admin.py`（大盘卡片 + 设置页明细 + 数据接口 `system`）、`selftest.py`。

**验收标准**
- selftest 断言（不依赖真实宿主，采集函数可注入假数据）：各字段结构存在且类型正确；阈值分色边界（59/60/80）；采集抛异常返回空结构且页面仍 200；`shutil.disk_usage` 桩数据下剩余 <10% 标红；`/admin/console/data` 含 `system` 且不含 `password/token/secret` 字样；`sys_metrics.jsonl` 截断到 2000 行；未登录访问数据接口 302。
- 真实环境：大盘显示 CPU/内存/磁盘与运行时长，Linux 与 Windows 各手测一次。

---

### R-16 统一后台配置文件与变更审计

**现状问题**：R-13/R-14/R-15 引入可编辑配置（巡检计划、巡检项明细、消息模板、宿主机告警开关），需要统一的存储、校验、审计与恢复手段，避免散落多个文件。

**功能描述**
1. 新增 `console_config.py`：读写 `logs/console_config.json`（JSON，`schema_version:1`），结构分区：`patrol`（count/times/host_alert_enabled）、`services`（`db` + 注册表各流程 tag，当前 `db/719/720/724/726` 的明细）、`templates`（5 个模板正文）。
2. **写入**：仅允许白名单键与类型；写入用「临时文件 + `os.replace`」原子写（与 `alert_state.json` 同法）；进程内锁 `threading.Lock` 防并发写；每次成功保存保留上一版本为 `logs/console_config.bak`，支持「恢复上一版本」（P2 可只保留恢复默认）。
3. **读取**：按 mtime 进程内缓存，文件缺失/坏 JSON/字段非法逐字段回落默认值并在页面提示「部分配置已回落默认」；读取失败绝不抛出到请求或探针主链路。
4. **接口**：`load_config()`、`save_section(section, data, operator, ip)`（校验 + 写 + 审计）、`default_config()`、`export_config()`（剔除无关注释类字段，可直接 JSON 下载）、`import_config(text)`（校验 schema_version 与全部字段，任一非法整体拒绝不落盘）、`reset_section(section)`。
5. **审计**：统一写 `logs/admin_ops.jsonl`，事件 `config_save` / `config_reset` / `config_import`，记录 `section`、变更键列表、成功与否；不落模板正文与任何口令。
6. **导出/导入入口**：巡检配置与消息模板卡片右上角「导出 JSON / 导入 JSON / 恢复默认」，导入结果页面给出成功或逐项错误文案。

**落点文件**：`console_config.py`（新）、`console_admin.py`（通用保存路由与视图）、`probe.py`/`notify.py`（消费方改用本模块读取）、`selftest.py`。

**验收标准**
- selftest 断言：默认结构可序列化；保存后文件内容合法 JSON 且仅含白名单键；非法键/错误类型拒绝且原文件字节不变；原子写（写入中途失败不破坏旧文件，可用桩验证）；mtime 变更后读取到新值、未变时命中缓存；坏 JSON 读取返回默认且标记 `degraded`；导出→导入往返一致；审计含事件与 section；未登录 302、跨站 403。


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
| 风格 | 后台页面统一走双主题 CSS 变量 token（浅色默认 + `data-theme="dark"`），对齐公司平台（R-12）；渲染层不得硬编码色值；旧「深色科技风」单主题约束作废 |
| 宿主机采集 | CPU/内存/磁盘/负载仅用 stdlib（`/proc`、`shutil.disk_usage`、`ctypes` 调 kernel32），采集失败不抛异常、返回空值；采样缓存 ≥5s |
| 可配置 | 巡检计划、巡检项明细、消息模板只存 `logs/console_config.json`（原子写、白名单、回退默认）；不允许后台改库连接串、表名或自定义 SQL |

---

## 7. 本期明确不做（及理由）

| 项 | 理由 |
|---|---|
| 多角色 RBAC / 自建账号体系 | 单管理员足够，账号体系维护成本 > 收益 |
| CMDB 资产表 | 单机单库，无资产管理诉求 |
| 工单/审批流 | 变更频率低，群内确认足够 |
| 值班表、应急预案 | 单人运维场景不成立 |
| 接入 Prometheus/Grafana、ELK | 内网单机 4 worker，现有 `/metrics` + jsonl 已够用；引入重型栈增加维护面 |
| 前端框架/图表库 | 现有纯 SVG 零依赖，离线可用、体积小（R-12 仍为纯内联 CSS/JS，只对齐视觉，不引 Vue/Naive UI/图表库） |
| 后台改表名 / 自定义巡检 SQL | 只读查询面由 `flows.py` 代码注册表固定，放开等于给出任意查库入口；巡检项只开放显示名/启停/阈值等安全字段 |
| 服务器监控接 Prometheus/node_exporter | 单机场景 stdlib 采样 + jsonl 足够；R-15 预留 `host_alert_enabled` 并入现有状态机即可 |
| 直写 OA 消息数据库表 | E9 版本间表结构差异大，升级风险高；只走官方接口 |
| 泛微 SSO | 一期已决定不做，保持 Cookie 会话 |

---

## 8. 实施顺序与里程碑

| 里程碑 | 内容 | 出口标准 |
|---|---|---|
| M1 | R-04 + R-05 + R-06（纯渲染类，0.7d） | 五页签渲染正常、selftest 全过 |
| M2 ✅ 已完成（桩自测通过；待 OA 凭据到位做实发验收） | R-01 + R-02（OA 通道 + 告警状态机 + 告警页签，1.5d） | 桩测试通过；实发测试消息一条 |
| M3 | R-03（历史 + 日报，0.5d） | 两轮探针后有历史，日报去重生效 |
| M4 ✅ 已完成 | R-07 ~ R-11（P2，按需，约 2d） | 每项验收标准逐条打勾；全量 377 PASS / 0 FAIL |
| M5 | R-12（界面统一改版，1.5d） | 五页签 + 登录页新样式 200、浅/深主题可切、旧地址兼容、原断言更新后全过 |
| M6 | R-16 配置存储 + R-13 巡检配置 + R-14 消息模板（1.8d） | 次数/时间点/巡检项/模板可保存即时生效、非法输入 400、恢复默认与审计通过｜**已完成**：R-16 19 条 + R-13 40 条 + R-14 29 条，全量 471 PASS |
| M7 ✅ 已完成 | R-15 服务器运行状态看板（0.8d） | 大盘与设置页显示 CPU/内存/磁盘/进程，Windows 与 Linux 各手测一次；selftest [29] 39 条，全量 510 PASS |

每阶段结束统一跑：`python -m compileall -q app.py auth_admin.py console_admin.py probe.py notify.py sysmon.py` + `python selftest.py` 全过（当前 718 PASS / 0 FAIL） + `python probe.py`，并提交一次 git（一次提交一件事）。

**后续增强（M15，已完成）**：运维体验优化。① 大盘 30s 局部刷新 `_swap` 先判断 `document.activeElement`，焦点落在 `#dashRoot` 内的 INPUT/SELECT/TEXTAREA 时跳过本次替换（静默原因/时长输入不被吞）；② 设置页顶部加页内锚点目录（`#set-token` `#set-cfg` `#set-env` `#set-deploy` `#set-ops` `#set-auth`），卡片 `scroll-margin-top:72px` 避免被 sticky 顶栏遮挡；③ 近期运维操作 / 近期操作两张审计表支持 `?tab=settings&ops_limit=20|50|200`（非法/越界回落 20）分页（`ops_page` / `auth_page`，越界夹取到首末页，非法回落 1，链接带 `#set-ops` / `#set-auth` 锚点），标题右侧加每页条数切换与「导出 CSV」（默认 `n=5000`）；新增只读路由 `GET /admin/audit/export.csv?kind=ops|auth&n=N`（BOM、`_csv_safe` 防公式注入、未登录 302、`n` 夹取 1~5000，非法 kind 回落 ops）；④ `docs/expansion-roadmap.md` 旧计数 377 → 718。selftest [37] 19 条，全量 718 PASS。

**后续增强（M8，已完成）**：P0-1 告警静默窗口（维护/发版免打扰）+ P0-2 大盘「立即检测」（`?tab=dash&probe=1` 同步跑一轮探针）。selftest [31] 39 条，全量 601 PASS。

**后续增强（M9，已完成）**：P0-3 多时间窗趋势（大盘趋势卡在「24 小时 / 7 天」间切换，`?tab=dash&trend=7d`）。日汇总按自然日分桶落 `logs/daily_stats.json`（120s 缓存，当日切换/过期自动重算），数据来源 `logger_admin.aggregate_logs_since(include_archives=True)` 连轮转归档一起读；`/admin/console/data` 增 `daily` 字段。selftest [32] 26 条，全量 627 PASS。

**后续增强（M11，已完成）**：静默原因输入框。大盘顶栏与告警页的静默控件由三个独立提交按钮改为一个表单：时长下拉（30/60/120 分钟）+ `reason` 文本输入（`maxlength=100`，选填）+「开启静默」；后端 `notify.set_mute` 已有 `reason` 截断 100 字，静默中大盘顶栏与告警页回显原因。selftest [31] 新增 3 条，全量 680 PASS。

**后续增强（M12，已完成）**：P1-2 告警未确认徽标（巡检历史表见 M13）。`notify.unacked_count()` 统计 `alert_state.json` 中 `alerting=True` 且 `acked_at=0` 的服务数；`channel_status()` 与 `/admin/console/data` 增 `unacked` 字段。`_shell_html` 在侧栏「告警」页签后输出 `<span class="mi-badge" id="navAlertsBadge">`（0 时带 `hidden`，>99 显示 `99+`，侧栏折叠时隐藏）；大盘 30s 轮询顺带用 `d.unacked` 刷新徽标数字与显隐。selftest [34] 18 条，全量 680 PASS。

**后续增强（M13，已完成）**：P1-2 巡检历史表（补齐 P1-2 后半段）。告警页新增二级标签「巡检历史」（`/admin/login?tab=alerts&sub=history`），读 `logs/probe_history.jsonl` 最近 N 轮（`limit` 支持 10/20/50，默认 20，非法值回落 20）：列为 时间 / 整体结果 / 数据库 / 各服务（名称+tag）；服务单元格显示 正常/失败 + 耗时 ms + 错误码，停用项显示「已停用」，坏行跳过；表头概览沿用 `_history_summary()`（近 N 轮可用率、当前最大连续失败、最近恢复）。导出 `GET /admin/alerts/history/export?limit=N`（CSV 带 BOM、防公式注入、未登录 302）。大盘原「探针历史（近 10 轮）」摘要卡保留。selftest [35] 14 条，全量 680 PASS。

**后续增强（M14，已完成）**：P1-3 过期产物清理与占用展示。`config.SPA_CACHE_KEEP_DAYS`（`EXIT_SPA_CACHE_KEEP_DAYS`，默认 30 天，<=0 不清理）为过期阈值；`_clear_expired_flow_cache(output_dir)` 只删顶格 `*.html` 中 mtime 超阈值的（不递归、不跟符号链接、幂等），`_cache_dir_usage()` 统计目录占用（字节 / 页数 / 过期页）。路由 `POST /admin/cache/clean_expired` 复用 `_resolve_flow_for_clean` 目录安全校验与 `_cache_clean_lock`，审计 `cache_expired_clean`（`deleted` + `detail=dir=.. keep_days=..`）/ `cache_expired_denied`，重定向 `?tab=dash&exp_done=<tag>&exp_n=<n>`（失败 `exp_err`），`Accept: application/json` 返回 `{ok,tag,deleted,dir,keep_days}`。展示：大盘服务卡 `缓存页 N（X KB）· 过期 M` + 「清理过期（>N 天）」按钮；服务目录卡片「产物占用：字节 · 页数 · 过期页数」；设置页「运行环境（只读）」新增「SPA 产物目录大小 / 页数」汇总行。`_AUDIT_EVENT_LABEL` 增两条中文名。selftest [36] 19 条，全量 699 PASS。

**后续增强（M10，已完成）**：P1-1 服务目录配置视图。`/admin/login?tab=services` 从六列表格改为每流程一张卡片（主表 / build 路由 / 缓存目录与 URL 前缀 / 落盘目录 / 当前探针状态 / 近 24h 成功率 / 缓存页数 / 查看该接口日志），卡片内联表单可改 `display_name`、`slow_ms`、`note`、`enabled_check`、`enabled_alert`、`in_daily_summary`；保存复用 `POST /admin/alerts/patrol/services`（表单隐藏 `next=services` 时回服务目录页并带成功/失败横幅，`Accept: application/json` 返回 `{ok,msg,service}`）。巡检配置页 5 张服务卡保留（两处可编辑同一份 `services` 分区，审计均记 `config_save section=services`）。大盘服务卡 `name` 优先取 `display_name`。selftest [33] 17 条，全量 680 PASS。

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
| R-12 | `console_admin.py` | `_CSS` 双主题 token、`_shell_html` 侧栏、`render_login_page` 分屏 | 侧栏/导航/主题切换/登录表单、无外链、旧断言回归 |
| R-13 | `console_admin.py`、`probe.py`、`console_config.py` | 巡检计划与巡检项保存路由、`_maybe_daily_summary` 多时间点 | 次数/时间点校验、多时间点日报、停用项不告警 |
| R-14 | `notify.py`、`probe.py` | `DEFAULT_TEMPLATES`、`render_template` | 默认文案回归、自定义模板生效、变量/长度校验、损坏回落 |
| R-15 | 新 `sysmon.py`、`probe.py`、`console_admin.py` | 采集函数（可注入假数据） | 字段结构、阈值分色边界、异常兜底、`system` 字段无敏感信息 |
| R-16 | 新 `console_config.py` | `load_config`、`save_section`、`import_config` | 白名单校验、原子写、mtime 缓存、坏 JSON 回落、导入导出往返 |
| R-13（已完成） | `console_admin.py`（`_render_patrol`、`admin_patrol_*`）、`probe.py`（`_svc_cfg`/`_apply_conf`/`_disabled_result`/`_patrol_times`）、`notify.py`（`_alert_svc_cfg`/`_service_results`） | 路由 `/admin/alerts/patrol/{config,services,reset,import,export}`；子页 `?tab=alerts&sub=patrol`；去重键 `日期@时间点` | 页面与二级标签、计划校验 400、巡检项校验 400、停用项不跑探针且不告警、显示名/`slow_ms` 生效、多时间点日报去重与旧版兼容、恢复默认、导入导出、未登录/跨站守门（selftest [27] 40 条，全量 471 PASS） |
| R-14（已完成） | `notify.py`（`_render_body`/`render_template`/`_tpl_body`/`_tpl_defaults`）、`console_admin.py`（`_render_templates`、`_tpl_preview`、`admin_templates_save`） | 路由 `/admin/alerts/templates/save`（`action=save/preview/reset`）；子页 `?tab=alerts&sub=templates` | 默认五模板渲染回归、未知变量原样保留、`detail` 截断 300 并去控制字符、自定义模板即时生效（测试/告警/摘要）、非法保存 400、预览不落盘不发送、逐模板恢复默认、损坏回落、未登录/跨站守门（selftest [28] 29 条，全量 471 PASS） |
| R-15（已完成） | 新 `sysmon.py`（`collect`/`sample_*`/`append_metrics`/`read_metrics`）、`probe.py`（每轮追加趋势点 + `_evaluate_host_alerts`）、`notify.py`（`_service_results` 放行 `server`）、`console_admin.py`（`_system_data`/`_system_card_html`/`_system_trend_svg`/`_env_rows`） | 大盘「服务器状态（宿主机）」4 指标卡 + 24h 趋势 SVG；设置页「运行环境（只读）」；`/admin/console/data` 增 `system` | 阈值分级 59/60/80、磁盘剩余 <10% 标红、字段结构与类型、5s 缓存、`disk_usage` 桩数据、采集异常空结构且页面 200、`sys_metrics.jsonl` 2000 行截断与坏行跳过、`system` 无敏感字样、未登录数据接口 302、宿主机告警开关与 warn 级即告警/恢复（selftest [29] 39 条，全量 510 PASS） |
| P0-1/P0-2（已完成） | `notify.py`（`get_mute`/`set_mute`/`clear_mute`、`_transition(muted=)`、`evaluate_alerts` 判窗口）、`console_admin.py`（`_dash_controls_html`、`admin_alerts_mute`、`_render_alerts` 静默区、`admin_login_page` 的 dash probe=1） | 路由 `POST /admin/alerts/mute`；状态 `alert_state.json.mute`；审计 `alert_mute` | 1~1440 分钟校验与非法入参不落盘、静默期内 trigger/recover 事件照常写但 `muted=True/notified=False` 且不调通知、状态机照常推进、到期后故障仍在重新 trigger 并通知、取消幂等、未登录 302、JSON 400/200、大盘与告警页静默表单（时长下拉 + reason 输入框 + 超 100 字截断 + 静默中回显原因）、`tab=dash&probe=1` 触发 `get_health(force=True)` 且 frag=1 不重复、探针异常不影响渲染（selftest [31] 42 条，全量 680 PASS） |
| P1-1（已完成） | `console_admin.py`（`_render_services`、`_SVC_STATE_LABEL`、`admin_patrol_services` 的 `next=services` 分支、`_render_login_or_shell` 透传 `msg/kind`、`_build_dashboard_data` 的 `display_name` 优先） | 服务目录卡片表单（隐藏 `next=services`）；保存路由 `POST /admin/alerts/patrol/services`；巡检配置页 5 卡保留 | 四流程各一张表单与六字段齐全、只读信息与日志入口保留、无试跑按钮、保存落盘与回显、非法 `slow_ms`/空名/未知键 400 且文件不变、审计 `config_save(services)`、JSON `{ok,msg,service}`、未登录 302 不落盘、巡检页 5 卡保留且保存仍回巡检页、大盘 `name` 取 `display_name`、`msg/kind` 透传（selftest [33] 17 条，全量 680 PASS） |
| P1-2 徽标（已完成） | `notify.py`（`unacked_count`、`channel_status.unacked`）、`console_admin.py`（`_shell_html` 徽标节点、`.mi-badge` 样式、`_build_dashboard_data` 的 `unacked`、大盘轮询刷新徽标） | 侧栏告警页签 `#navAlertsBadge`；`/admin/console/data` 增 `unacked` | 无告警 0 且 hidden、连续失败触发后计数 1/2、确认减 1、重复确认不变、恢复归零并 hidden、已确认未恢复不计入、超 99 显示 99+、徽标只在告警页签出现一次、轮询脚本含徽标刷新、计数异常不影响页面 200（selftest [34] 18 条，全量 680 PASS） |
| P1-2 巡检历史表（已完成） | `console_admin.py`（`_render_history`、`_history_rows`/`_history_tags`/`_history_cell`、`_history_csv`、`admin_history_export`、`_ALERT_SUBTABS` 增 `history`、`_render_login_or_shell` 的 `sub == "history"` 分支） | 页面 `/admin/login?tab=alerts&sub=history`（`limit` 10/20/50，默认 20）；导出 `GET /admin/alerts/history/export?limit=N` | 无历史显示「暂无历史」且 200、子页签含入口、默认 20 行、表头含时间/整体结果/数据库/服务（名称+tag）、失败行显示失败与错误码 207、正常行显示耗时、整体与 DB 标记、limit=10/50 与非法 limit 回落 20、CSV 带 BOM/表头/25 行/失败码、未登录 302、历史含坏行仍 200（selftest [35] 14 条，全量 680 PASS） |
| P1-3（已完成） | `config.py`（`SPA_CACHE_KEEP_DAYS`）、`console_admin.py`（`_clear_expired_flow_cache`、`_cache_dir_usage`、`_spa_usage_txt`、`_fmt_bytes`、`admin_cache_clean_expired`、`_CACHE_CLEAN_EVENTS`/`_AUDIT_EVENT_LABEL` 增项、大盘服务卡与服务目录卡片、`_env_rows`） | 路由 `POST /admin/cache/clean_expired`（`tag` + `dir`）；重定向 `?tab=dash&exp_done=&exp_n=` / `exp_err`；审计 `cache_expired_clean`/`cache_expired_denied`；`?tab=services` 产物占用行；设置页「SPA 产物目录大小 / 页数」 | 占用统计（页数/过期页/字节）、`_fmt_bytes`、大盘服务卡占用+过期+按钮、服务目录占用明细、设置页汇总行、POST 清理 302 带 `exp_n=2`、过期 html 删/未过期与非 html/子目录保留、其它流程不受影响、大盘成功提示、重复清理幂等 0、dir 不匹配被拒且不删、审计两类事件带 `deleted=2`、JSON 返回 `deleted/keep_days/dir`、越界拒绝、未登录 302、`keep_days=0` 不删、页面不泄露绝对路径（selftest [36] 19 条，全量 699 PASS） |
| P0-3（已完成） | `logger_admin.py`（`_log_files`/`_iter_file_since`、`aggregate_logs_since(include_archives=)`）、`console_admin.py`（`_daily_buckets`/`_daily_stats`、`_trend_svg(aria=)`、大盘切换链接与轮询 `_tp`） | 大盘 `?tab=dash&trend=7d`；缓存 `logs/daily_stats.json`（120s TTL，gitignore）；`/admin/console/data` 增 `daily` | 7 天日桶最旧在左与超窗不入桶、归档文件合并读且坏行跳过、缓存落盘/TTL 命中/refresh 绕过/过期重算/坏缓存回落、`daily` 字段结构、默认 24h 与 trend=7d 切换、frag=1 保留 trend、轮询签名含 daily、零调用不除零（selftest [32] 26 条，全量 627 PASS） |
| R-16（已完成） | `console_config.py` | `load_config`、`save_section`、`reset_section`、`export_config`、`import_config` | 白名单校验、原子写 + `.bak`、mtime 缓存、坏 JSON 回落、导入导出往返、审计 `config_save`/`config_reset`/`config_import`（selftest [26] 19 条，全量 402 PASS） |

> 审计口径说明：R-13/R-14 全部写入统一走 `console_config`，审计事件为 `config_save`（带 `section=patrol|services|templates` 与 `keys`，不记模板正文）/ `config_reset`（单分区或逐模板恢复）/ `config_import`；不再单独建 `patrol_config`、`template_save/template_reset` 事件名。

---

## 10. 待确认事项与风险

### 10.1 待确认（开始 R-01/R-02 前必须明确）
1. 泛微 E9 集成中心是否已开放「消息推送」接口，接口地址、`appid`/`secret`、发送人账号由谁提供（OA 管理员）。
2. 消息推送接口的鉴权方式（是否先换 token、token 有效期、字段名）——以 OA 实际文档/抓包为准，配置化处理，不写死。
3. 接收人：运维本人 OA 账号 + 是否需要备岗/领导。
4. 探针每日摘要推送时间（默认 08:30 是否合适）。

### 10.1.1 v1.1（R-12 ~ R-16）待确认
> 已确认（2026-12-18，按最稳妥口径）：1) 只改后台控制台，业务页 `templates/*.html` 不动；2) 每日巡检保持 08:30 单次；3) 宿主机阈值 60%/80%、磁盘剩余 10%，`host_alert_enabled` 默认关闭；4) 巡检项显示名沿用现网叫法。
1. 参考平台视觉对齐范围：仅后台运维控制台，还是业务页（`templates/*.html` 出门证页面）也同步换肤？（建议先只改后台，业务页单独排期）
2. 每日巡检默认时间点：保留 08:30 单次，还是上线即启用 2 次（如 08:30 / 20:30）？巡检次数过多会带来多条 OA 日报。
3. 宿主机阈值：CPU/内存/磁盘告警线是否沿用 60%/80% 与剩余 10%，默认是否关闭 `host_alert_enabled`（上线先观察一周再开）？
4. 巡检项展示名称是否需要与 OA 业务侧叫法统一（如「719 出门证」正式名称）。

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
| R-12 改版破坏既有 selftest 对 HTML 的断言 | 断言按新结构同步更新而非删除；改版与 R-13~R-16 分里程碑提交，便于二分定位 |
| Windows 缺 `/proc` 导致指标为空 | 采集函数双平台实现，不支持返回 `None` 显示「—」；selftest 注假数据，不依赖宿主 |
| 后台可编辑配置被误改导致巡检失效 | 白名单 + 范围校验 + 保存前预览 + `console_config.bak` + 一键恢复默认；`flows.py` 表名仍不可改 |
| 模板正文过长/多行伪造消息 | 单模板 ≤500 字，`detail` 截断 300 并去控制字符；未知变量原样保留 |
