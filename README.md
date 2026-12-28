# OA 出入厂单据核验 API

泛微 OA 的四类出入厂单据归档时，调本服务生成一张自包含的 H5 核验页。**二维码由 OA 自带的二维码控件生成**，本服务只提供页面地址：OA 调一次 build 接口，拿到 `url` 存进表单字段，控件引用该字段。接口返回时页面已落盘，不存在"码先出、页未生成"。

| 流程 | 接口 | 业务表 | 页面 |
|---|---|---|---|
| 719 出门证 | `/api/exit-permit/build-by-req` | `formtable_main_719` | `/spa/H5/exit/{id}.html` |
| 720 物资临时出厂凭单 | `/api/temp-exit-permit/build-by-req` | `formtable_main_720` | `/spa/H5/temp-exit/{id}.html` |
| 724 内部物资出门证 | `/api/internal-exit-permit/build-by-req` | `formtable_main_724` | `/spa/H5/internal-exit/{id}.html` |
| 726 物资出门线上审批(测试) | `/api/test-exit-permit/build-by-req` | `formtable_main_726` | `/spa/H5/test-exit/{id}.html` |

**它不是电子签章**，页面底部固定写明"签字与印章仍以纸质单据为准"。

## 快速开始

```bash
pip install -r requirements.txt
cp .env.example .env                    # 必须填 OA_DB_PASSWORD，否则启动即退出
python db_check.py                      # 先验配置/网络/认证，全 OK 再启动
python selftest.py                      # 逻辑自检，838 项，不连库
python app.py                           # 默认只绑 127.0.0.1:5000
```

`db_check.py` 会把 `18456` 这类错误码翻译成具体处置（密码错 / 账号未启用 / 未开混合验证 / 无权访问库）。连不上库时先跑它，别猜。

数据库用**只读账号**（默认 `oaflask`，19 张表 SELECT 权限）。本服务只做 SELECT，别用 `sa` —— 建号与授权 SQL 见 `MANUAL.md` 7.1。新增流程须同步补 `GRANT SELECT`。

## 出错时先看哪里

响应码已经分好级，照这张表走，不用翻代码：

| 码 | 含义 | 处置 |
|---|---|---|
| 400 | 单号不合法，**没碰数据库** | 响应体 `received{}` 里看 OA 传了什么 |
| 404 | 查不到这单 | 单号是否流程实例 ID、`deleted` 是否为 1 |
| 413 | 请求体超 32MB 上限 | 正常单据请求只有几百字节，多半是误传了附件 |
| 503 | 数据库故障，响应体带 `stage` | `connect`=连不上；`724.main`=某步 SQL 失败；`flow.*`=流程表。**可重试** |
| 500 | 渲染/模板/代码 | 看 stderr 堆栈 |
| 503（就绪探针） | `/readyz`：最近一轮探针未全绿或缓存已过期 | 跑 `python probe.py` 或打开 `/admin/login?tab=logs&probe=1` 强制复测 |

**健康探活**：`GET /healthz` = 进程存活（不碰数据库，含 version/uptime）；`GET /readyz` = 只读探针缓存判定就绪（缓存超过一个探针周期作废，fail-closed），供 systemd/宝塔/负载均衡使用。

`stage` 也会写进 `logs/api_access.jsonl` 的 `error_stage` 字段，日志页签（`/admin/login?tab=logs`）标红显示。详见 `MANUAL.md` 11.4。

## 文档导航

| 文档 | 什么时候看 |
|---|---|
| **本文** | 第一次接触项目，想知道它是什么、怎么跑起来 |
| [`MANUAL.md`](MANUAL.md) | **架构的完整说明**：分层、一次请求的生命周期、缓存策略、数据契约、模板机制、安全边界、排障 |
| [`DEPLOY_UBUNTU.md`](DEPLOY_UBUNTU.md) | 要部署到 Ubuntu + 宝塔了，按步骤抄 |
| [`docs/single-page-paths.md`](docs/single-page-paths.md) | 查每个流程单页的落盘路径、访问 URL、缓存与签名规则 |

## 目录速览

```
app.py              应用工厂 create_app()：蓝图注册、CORS、ProxyFix、请求追踪、/healthz 与 /readyz、统一 JSON 错误；模块级 app 兼容 gunicorn 的 app:app
config.py           所有配置的唯一来源（只读环境变量，_env_int 安全解析）
db.py               SQL Server 连接 + 4 个字段解析器 + 流转日志
logger_admin.py     jsonl 访问日志读写与聚合（含 trace_id）
console_admin.py    统一运维后台 /admin/login：登录卡 + 图形化大盘/服务目录/日志审计/告警/系统设置/异常请求
auth_admin.py       后台登录校验、会话、限流、改密、审计
probe.py            健康探针：数据库 + 四个流程跑真实查询函数，结果落盘 logs/health.json
routes/             permit_api（业务接口，四个 build 共用 handle_build_route）
services/           common（缓存/签名/模板注入）+ 四个流程各一个查询文件
templates/          四个 H5 版式（HTML 全在这里，service 里没有 HTML；726 为独立测试版模板）
selftest.py         838 项逻辑自检（签名/缓存/取参/模板注入/CORS/错误码/健康端点/追踪/四个流程/后台）
```

## 常用脚本

| 脚本 | 在哪跑 | 干什么 |
|---|---|---|
| `db_check.py` | 本地/服务器 | 数据库连通性诊断（不依赖 Flask） |
| `selftest.py` | 本地 | 签名 / 缓存 / 取参 / 模板注入自检 |
| `deploy.ps1` | 本地 Windows | 编译检查 → 打包上传 → 远端重启 |
| `reload.sh` | 服务器 | 重启服务并自证 CORS/鉴权是否生效 |
| `fix_online.sh` | 服务器 | 现场诊断：端口、进程、配置、日志一次看全 |
| `start.sh` | 服务器 | 前台 gunicorn 启动（systemd 也调它） |

## 改完怎么上线

```powershell
.\deploy.ps1 -DryRun    # 先看会传哪些文件
.\deploy.ps1            # 编译检查 → 上传 → 重启
```

需本机免密 ssh 到服务器，一次性配置见 `deploy.ps1` 顶部注释。`.env`、`data/`、`logs/` 不上传，服务器配置与已生成页面不受影响。

⚠️ **改了模板或字段后，服务器上的旧页面不会自动更新**（缓存 TTL 默认 24h）。要么等过期，要么删掉：

```bash
rm -f /www/wwwroot/OA-Flask/data/www/spa/H5/*/*.html
```

## 安全约定

- 数据库密码、API Token、HMAC 密钥**只走环境变量**，仓库内无真实值。
- 数据库账号是**只读账号**，只对本项目用到的表有 `SELECT`（清单见 `MANUAL.md` 7.1，当前 19 张）。新增流程必须同步补授权。
- `.env` / `logs/` / `data/` 已在 `.gitignore` 排除。
- 鉴权留空时启动会在 stderr 打警告 —— 内网可接受，但不能是"没人知道没开"。`EXIT_PERMIT_API_TOKEN` 留空即全站裸奔。
- 每个请求自动带 `X-Request-Id`（调用方给且合规就原样用，否则服务端生成），响应头回写，`logs/api_access.jsonl` 的 `trace_id` 字段与之对应，后台页时间列下方是可复制的 trace_id。
- Token 比较走 `safe_compare`（UTF-8 字节 + 常量时间）。直接用 `hmac.compare_digest` 时，一个中文 Token 头就会抛 `TypeError` 刷 500。
- `requestid` 在进 SQL 之前先过白名单（纯数字 / ≤18 位 / ≤ int 上限），再由 `int()` 转换。
- 请求体上限 32MB（`EXIT_MAX_CONTENT_LENGTH`）。不加这行，`get_data()` 会把整个 body 读进内存，一个超大 POST 就能吃光 worker。

细节见 `MANUAL.md` 第 10 章。
