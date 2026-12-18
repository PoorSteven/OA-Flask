# 全量自测报告

- **日期**：2026-12-18
- **代码版本**：`99e0950`（main，已推送 origin/main）
- **提交内容**：R-16 配置存储 + R-13 巡检配置中心 + R-14 OA 消息模板中心 + R-15 服务器运行状态看板
- **执行命令**：`python selftest.py`、`python -m compileall -q app.py auth_admin.py console_admin.py probe.py notify.py sysmon.py console_config.py`
- **运行环境**：Windows 10 / Python 3.13 / 本机，不连库、不联网（桩与临时目录）
- **结论**：**510 条 PASS / 0 FAIL**，编译检查通过，工作区干净（`git status --short` 无输出）

## 一、总览

| 项 | 结果 |
| --- | --- |
| 自检断言总数 | 510 |
| PASS | 510 |
| FAIL | 0 |
| 分段数 | 35 |
| 编译检查 | 通过（7 个模块全部 `COMPILE_OK`） |
| 运行副作用 | 探针回归段会在 `logs/sys_metrics.jsonl` 追加 2 行（`logs/` 已 gitignore） |

## 二、本轮新增/变更模块覆盖（R-13 ~ R-16）

| 段 | 覆盖范围 | 断言数 | 结果 |
| --- | --- | --- | --- |
| [26] | R-16 统一后台配置存储 `console_config.py`（读写/校验/备份/审计/导入导出） | 19 | PASS |
| [27] | R-13 巡检配置中心（后台视图/路由 + 探针与告警消费） | 40 | PASS |
| [28] | R-14 OA 消息模板中心（后台视图/路由 + 渲染与发送消费） | 29 | PASS |
| [29] | R-15 服务器运行状态看板（`sysmon` 采集/缓存/阈值/趋势截断、大盘与设置页渲染、`/admin/console/data` 脱敏、宿主机 warn 级告警触发与恢复） | 39 | PASS |

## 三、回归覆盖（全部既有能力）

| 段 | 覆盖范围 | 断言数 | 结果 |
| --- | --- | --- | --- |
| [1] | 签名与校验 | 5 | PASS |
| [1b] | TTL=0 只签名不过期 | 2 | PASS |
| [2] | 未配密钥降级 | 2 | PASS |
| [3] | 缓存 TTL + 原子写入 | 8 | PASS |
| [4] | `EXIT_PUBLIC_BASE_URL` | 2 | PASS |
| [5] | `extract_req_id` 宽容取参 | 10 | PASS |
| [6] | 内部物资出门证模板注入 | 19 | PASS |
| [6b] | 三个流程模板外置一致性 | 7 | PASS |
| [7] | 流程状态映射 | 12 | PASS |
| [8] | 724 主表/明细表字段映射 | 12 | PASS |
| [8b] | 720 是否返回厂区联动 | 6 | PASS |
| [9] | `requestid` 严格校验 | 16 | PASS |
| [10] | DbError 出错阶段 | 3 | PASS |
| [11] | 非 ASCII Token 容错 | 5 | PASS |
| [12] | 请求体上限 | 3 | PASS |
| [13] | CORS 白名单 | 16 | PASS |
| [10'] | SQL Server 错误码提取 | 10 | PASS |
| [11'] | 503 响应阶段说明 | 2 | PASS |
| [12'] | 健康探活 + 请求追踪 | 14 | PASS |
| [14] | flows 注册表 | 15 | PASS |
| [15] | 进程内限流 | 3 | PASS |
| [16] | `/metrics` 指标端点 | 3 | PASS |
| [17] | 后台登录中心 + 图形化大盘 | 60 | PASS |
| [18] | R-01 OA 消息通道 + R-02 告警状态机 | 30 | PASS |
| [19] | R-03 探针历史 + 每日巡检摘要 | 9 | PASS |
| [20] | R-07 日志分页 + CSV 导出 | 14 | PASS |
| [21] | R-08 单流程缓存清理 | 21 | PASS |
| [22] | R-09 版本与发布记录 | 20 | PASS |
| [23] | R-10 服务目录试跑 | 22 | PASS |
| [24] | R-11 告警配置界面化 + 备用通道 | 25 | PASS |
| [25] | 告警配置导出 Excel | 7 | PASS |

## 四、风险与说明

- 本次自检为**离线桩测试**，不连 OA/SQL Server；真实环境验收仍需人工在 OA 后台与线上探针各跑一轮。
- Linux 宿主机指标读取（`/proc/stat`、`/proc/meminfo`、`os.getloadavg`）尚未在 Linux 实机手测，仅通过 Windows 实机与桩覆盖。
- R-15 预留项 `hide_hostname`（主机名打码）按需未实现。
