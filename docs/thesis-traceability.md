# 毕设追溯矩阵：需求 — 设计 — 实现 — 测试

课题：《基于 Flask 的企业业务协同接口服务设计与实现——以泛微 OA 物资出入凭证为例》

用途：答辩时把「论文里写的」和「代码里跑的」一一对上号。每一行都能在仓库里找到落点。

## 需求 → 设计 → 实现 → 测试

| # | 需求（功能/非功能） | 设计决策 | 代码落点 | 验证方式 |
|---|---|---|---|---|
| R1 | OA 归档节点自动生成核验页，二维码由 OA 控件绘制 | 服务只返回落盘后的页面 URL，落盘先于响应 | `services/common.py::generate_or_read_page` + `_atomic_write`；`routes/permit_api.py::handle_build_route` | selftest [3] 原子写断言；[11.7] 上线自检脚本 |
| R2 | 719/720/724/726 各流程行为一致、可扩展 | 注册表 `flows.FLOWS` 驱动路由生成，公共参数注入（query_fn/render_fn），各 service 形态一致 | `routes/permit_api.py::handle_build_route`；`services/exit_719.py` 等 | selftest [6b] 模板数据岛与 service 无 HTML 检查 |
| R3 | 单号参数在进 SQL 前被拦（防注入/防全表扫） | 纯数字/≤18 位/≤2^31-1 白名单 + int 直比走索引 | `routes/permit_api.py::is_valid_request_id`；各 service `int(requestid)` | selftest [4] 取参兼容与校验 |
| R4 | 错误可分级重试（404 不重试、503 可重试） | HTTP 码分级 + `DbError.stage` 定位出错步骤 + 错误码翻译 | `db.py::DbError`；`db_check.py::ERROR_HINTS`；`permit_api.handle_build_route` | selftest [10][11] 错误码提取与 503 翻译 |
| R5 | 页面被篡改/链接被挪用不可行 | HMAC 签名（默认关，OA 自拼路径时开启会全站 403 的取舍已在手册写明） | `services/common.py::sign_page/verify_page_token` | selftest [1][1b][2] 签名/过期/TTL=0 |
| R6 | 审批状态变化后单页实时一致（不出现旧「审批中」页） | 每次先查库算指纹；指纹一致且 TTL 内才复用缓存，不一致立即重渲染覆盖 | `services/common.py::generate_or_read_page`、`calc_doc_fingerprint` | selftest [3] 指纹一致复用 + 指纹变化即时覆盖 |
| R7 | 全链路可观测：一次请求能串起来看 | 请求追踪 ID（`X-Request-Id` 回写 + jsonl `trace_id` + 日志格式 `[trace_id]`） | `app.py::_new_trace_id/_TraceIdFilter`；`logger_admin.py::record_api_log` 统一注入 | selftest [12] 追踪头透传/替换不合规值 |
| R8 | 进程存活与就绪可被机器探活 | `/healthz` 不碰 DB；`/readyz` 只读探针缓存 fail-closed | `app.py::healthz/readyz`；`probe.py::run_checks/load_cached` | selftest [12] 两端点状态码断言 |
| R9 | 数据库不可用时探针变红且能直接处置 | 探针跑真实查询函数（非另写 SQL）+ 错误码/阶段展开 | `probe.py::check_flow`；`console_admin.py::_render_logs` 探针面板 | `/admin/login?tab=logs` 面板 + `python probe.py` CLI 退出码 |
| R10 | 配置错误启动即暴露，不带病运行 | import 期自检 fail-fast；env_int 非法值回落默认不崩 import | `config.py::check_db_config/_env_int`；`app.py::_preflight_or_exit` | `python db_check.py`；缺密码时启动退出码 |
| R11 | 密钥/密码零硬编码，只读账号最小权限 | 全部走环境变量；DB 只 SELECT 17 张表 | `config.py`；`MANUAL.md` 7.1 建号 SQL | `.env.example` 对照；`git log` 无真实密钥 |
| R12 | 防浏览器侧攻击面（MIME 嗅探、iframe 套壳、Referer 外泄） | 安全响应头三件套 + CORS 主机名白名单 | `app.py::add_cors_headers`、`_allowed_origin` | selftest [12] 安全头断言；[13] CORS 三入口 |

## 部署与运维章节素材（对应论文第 6 章）

- 进程模型：gunicorn 4 workers × 2 threads（`gunicorn_conf.py`），`app:app` 兼容工厂实例。
- 重启路径：`reload.sh`（找监听进程 → 查代码新鲜度 → systemd/supervisor/pkill 兜底）。
- 定时探针（保持 `/readyz` 新鲜）：

  ```cron
  0 * * * * cd /www/wwwroot/OA-Flask && venv/bin/python probe.py --quiet
  ```

- 改模板/字段上线：删缓存页 `rm -f data/www/spa/H5/*/*.html` 再 reload，否则旧页在 TTL 内不变。
- CI：`.github/workflows/ci.yml`（compileall + selftest，377 项），push main 自动跑。

## 仍未做（答辩可坦白的取舍）

- 已有 `Dockerfile`（gunicorn 多 worker、非 root、健康检查），服务器现网仍以宝塔+gunicorn 直跑为主，容器化作为可选部署路径。
- 无 pytest 框架，`selftest.py` 为手写断言套件（377 项）——体量与毕设规模匹配，迁移路径已在手册 12.5 写明。
- `uwsgi.ini` 为宝塔残留，与 gunicorn 双轨并存，实际以 gunicorn 为准。
