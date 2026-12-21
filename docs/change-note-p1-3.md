# 变更说明：P1-3 过期产物清理与占用展示

- **提交**：`4f04b19`（`feat: P1-3 过期产物清理与占用展示（按 mtime 清理 + 服务卡/服务目录/设置页占用）`）
- **日期**：2026-12-21
- **范围**：7 个文件，+268 / -10
- **自检**：`selftest.py` 新增 `[36]` 段 19 条，全量 **699 PASS / 0 FAIL**；`compileall` 通过；`probe.py` 四流程正常

## 一、背景

`data/www/spa/` 下每个流程的落盘目录会持续累积历史单页（单页约 12–17KB）。此前只有 R-08 的「清空缓存」能整目录全清，既没有按时间的过期清理，后台也看不到各流程产物占用了多少空间（对应 `docs/backup-plan-api-platform.md` 的 D3 条目）。

本次一次补齐两件事：

1. 按 mtime 清理过期历史页（保留近期页面，不动未过期文件）；
2. 在大盘服务卡、服务目录、设置页展示产物占用（字节 / 页数 / 过期页数）。

## 二、改动文件

| 文件 | 改动 |
|---|---|
| `config.py` | 新增 `SPA_CACHE_KEEP_DAYS = _env_int("EXIT_SPA_CACHE_KEEP_DAYS", 30)` |
| `console_admin.py` | 清理函数、占用统计、新路由、审计事件、三处页面展示（+127 行） |
| `selftest.py` | 新增 `[36]` 段 19 条断言（+130 行） |
| `MANUAL.md` | 功能表（大盘 / 服务目录）、环境变量表、限制行 |
| `docs/ops-console-requirements.md` | 「后续增强（M14，已完成）」段 + 对照表 P1-3 行 + 全量计数 699 |
| `docs/backup-plan-api-platform.md` | D3 条目标注已完成（P1-3） |
| `README.md` | 自检计数 680 → 699 |

## 三、功能变更

### 1. 过期阈值配置

`config.py`：

```python
# 历史单页保留天数（P1-3）：mtime 超过 N 天的 data/www/spa/**/*.html 可在服务卡「清理过期」手动清理
SPA_CACHE_KEEP_DAYS = _env_int("EXIT_SPA_CACHE_KEEP_DAYS", 30)
```

- 与 `CACHE_TTL_SECONDS`（`EXIT_CACHE_TTL_SECONDS`，业务新鲜度，秒）相互独立，互不影响。
- `<= 0` 视为不清理，防止配置成 0 时把全部页面删光。
- 走 `.env`，修改需重启 worker；未放进 `console_config.py`（避免改动 `SCHEMA_VERSION` 与分区白名单校验）。

### 2. 过期清理逻辑

`console_admin.py` 新增：

- `_clear_expired_flow_cache(output_dir, keep_days=None, now=None) -> int`
  - 只处理 `output_dir` **顶层** `*.html`（大小写不敏感）；不递归、不碰子目录、不跟随符号链接；
  - `mtime < now - keep_days*86400` 才删除；`keep_days <= 0` 直接返回 0；
  - 复用 `_cache_clean_lock`，与 R-08 全清互斥；
  - 单个文件 `OSError` 跳过不中断；重复执行结果一致（幂等）。
- `_cache_dir_usage(output_dir) -> dict`
  - 返回 `{"pages", "expired", "bytes", "keep_days"}`；仅统计顶层普通文件（不计符号链接），异常回落 0。
- `_spa_usage_txt() -> str`
  - 汇总所有注册流程的占用，输出如 `— / 0 页（超过 30 天未访问的过期页 0 个）`，不暴露绝对路径。
- `_fmt_bytes(n) -> str`
  - `B / KB / MB / GB`，保留 1 位小数；`None` 或非法返回 `—`。

### 3. 新路由 `POST /admin/cache/clean_expired`

| 项 | 说明 |
|---|---|
| 表单参数 | `tag`（流程 tag）+ `dir`（流程 `dir_name` 令牌） |
| 登录校验 | 未登录：`_safe_record_denied("未登录")` 后 302 回 `/admin/login` |
| 目录安全校验 | 复用 `_resolve_flow_for_clean(tag, token)`：tag 必须在 `FLOWS` 中、`dir` 必须等于该流程 `dir_name`、`output_dir` 必须严格位于 `SPA_ROOT_DIR` 之内（等于根或越界均拒） |
| 成功响应 | 浏览器：302 → `/admin/login?tab=dash&exp_done=<tag>&exp_n=<n>`；`Accept: application/json`：`{"ok": true, "tag", "deleted", "dir", "keep_days"}` |
| 失败响应 | 浏览器：302 → `?tab=dash&exp_err=<原因>`；JSON：400 `{"ok": false, "error": "..."}` |
| 审计事件 | 成功 `cache_expired_clean`（`deleted=<n>`，`detail=dir=<dir_name> keep_days=<n>`）；被拒 `cache_expired_denied`；写入 `logs/admin_ops.jsonl` |

`_CACHE_CLEAN_EVENTS` 与 `_AUDIT_EVENT_LABEL` 各增两项：

- `cache_expired_clean` → 「清理过期缓存」
- `cache_expired_denied` → 「清理过期缓存（被拒）」

### 4. 占用展示

- **大盘服务卡**（`_build_dashboard_data` 的 `services[i]` 新增 `cache_usage` 字段，`_render_dash` 渲染）：
  - 文案 `近 24h N 次 · 缓存页 X（Y KB）· 过期 M`；
  - 在「清空缓存」按钮下方新增「清理过期（>N 天）」按钮，`confirm` 提示过期数量，POST 到 `/admin/cache/clean_expired`；
  - 新增成功提示「已清理流程 `<tag>` 的 `<n>` 个过期缓存页」与失败提示 `清理过期缓存失败：<原因>`（`exp_done` / `exp_n` / `exp_err` 参数）。
- **服务目录**（`_render_services`）：每张卡片新增只读行「产物占用：字节 · 页数 个缓存页 · 超过 N 天未访问的过期页 M 个」。
- **设置页 → 运行环境（只读）**（`_env_rows`）：新增行「SPA 产物目录大小 / 页数」，值为 `_spa_usage_txt()` 汇总。

### 5. 未改动 / 保持兼容

- R-08 `POST /admin/cache/clean`（`admin_cache_clean`）、`_clear_flow_cache`、`_resolve_flow_for_clean`、`_cache_page_count` 行为与既有 `[21]` 段断言不变。
- 大盘 `/admin/console/data`、`/admin/login?tab=dash&frag=1` 轮询结构与签名比对逻辑不变，仅在 `services[i]` 多一个 `cache_usage` 子对象。
- 巡检配置页 5 张服务卡保留，未改。
- 无新增 Python 依赖，Python 3.9 兼容。

## 四、自检覆盖（`selftest.py` `[36]`，19 条）

| # | 断言 |
|---|---|
| 1 | 占用统计：页数 / 过期页 / 字节数 |
| 2 | `_fmt_bytes` 格式化 |
| 3 | 测试会话登录成功 |
| 4 | 大盘服务卡显示占用、过期数及「清理过期」按钮 |
| 5 | 服务目录卡片显示产物占用明细 |
| 6 | 设置页运行环境显示 SPA 产物汇总 |
| 7 | POST 清理过期 302 带 `exp_done` / `exp_n=2` |
| 8 | 过期 html 被删；未过期 html、非 html、子目录保留 |
| 9 | 其它流程的过期页不受影响 |
| 10 | 大盘显示清理过期成功提示 |
| 11 | 重复清理幂等（0 个） |
| 12 | `dir` 不匹配被拒且不删文件 |
| 13 | 审计记录 `cache_expired_clean(deleted=2)` 与 `cache_expired_denied` |
| 14 | `Accept: application/json` 返回 `deleted` / `keep_days` |
| 15 | 未过期页保留 |
| 16 | `output_dir` 越界被拒 |
| 17 | 未登录 POST 302 回登录 |
| 18 | `keep_days=0` 不删任何页 |
| 19 | 大盘页面不泄露绝对路径 |

## 五、部署与使用

1. `.env` 可选追加 `EXIT_SPA_CACHE_KEEP_DAYS=30`（不填默认 30；填 `0` 即关闭清理能力），重启 worker 生效。
2. 后台 → 大盘 → 任一服务卡 → 点「清理过期（>N 天）」→ 确认，页面提示删除数量。
3. 占用查看：大盘服务卡 `缓存页 X（Y KB）· 过期 M`；服务目录卡片「产物占用」行；设置页「运行环境（只读）」的「SPA 产物目录大小 / 页数」。
4. 审计：设置页「近期运维操作」可见「清理过期缓存」/「清理过期缓存（被拒）」，落盘 `logs/admin_ops.jsonl`。
5. 验证：`python -m compileall -q app.py auth_admin.py console_admin.py probe.py notify.py sysmon.py console_config.py config.py selftest.py` 与 `python selftest.py`（应为 699 PASS / 0 FAIL）。

## 六、已知边界与后续

- 清理只覆盖 `FLOWS` 注册流程的落盘目录顶层 `*.html`，不递归清子目录，也不清理 `SPA_ROOT_DIR` 下未注册的目录。
- 仅手动触发，不做定时自动清理：需要时在 `probe.py` 每轮探针调 `_clear_expired_flow_cache` 即可。
- 阈值走环境变量不在后台配置页：若需后台可改，要在 `console_config.py` 的 `DEFAULT_PATROL` / `_check_patrol` 增加键并同步校验。
- 删除后的页面下次访问 `build` 路由会重新查库生成（与 R-08 全清一致）。
- 回滚：`git revert 4f04b19`（仅新增代码与文档，无数据结构或已有接口变更）。
