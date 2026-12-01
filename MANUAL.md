# 出入厂单据核验 API · 架构与使用手册

> 适用版本：`oa-permit-api/`（生产版，2026-11-24 定稿）
> 根目录同名文件为旧版存档，差异见第 10 章，**不要用旧版部署**。

---

## 1. 这个系统在做什么

泛微 OA（ecology）里走完审批的出入厂单据，会在归档节点调用本服务。本服务做三件事：

1. **查库**：按 `requestid` 从 SQL Server 拉出单据主表、物资明细、审批流转记录。
2. **渲染**：把数据塞进一个自包含的单文件 H5 页面（HTML + 内联 CSS + 内联 JS，无外部依赖）。
3. **落盘**：写到 `data/www/spa/H5/{exit|temp-exit}/{requestid}.html`，返回可扫的 URL。
   OA 拿这个 URL 生成二维码，门卫用手机扫，看到的是单据核验页。

**它不是电子签章，不承担法律效力。** 页面底部固定写明"签字与印章仍以纸质单据为准"。

支持的两种单据：

| 单据 | 业务表 | 输出目录 | URL 前缀 |
|---|---|---|---|
| 出门证（719） | `formtable_main_719` + `_dt1` | `H5/exit` | `/spa/H5/exit` |
| 物资临时出厂凭单（720） | `formtable_main_720` + `_dt1` | `H5/temp-exit` | `/spa/H5/temp-exit` |

---

## 2. 目录结构与文件职责

```
Flask/
├── oa-permit-api/                  ★ 生产版，部署这一套
│   ├── app.py                      应用工厂：蓝图注册、CORS 白名单、ProxyFix
│   ├── config.py                   全部配置。只读环境变量，无外部依赖
│   ├── db.py                       SQL Server 连接 + 4 个字段解析器 + 流转日志查询
│   ├── logger_admin.py             jsonl 访问日志读写 + /admin/logs 可视化后台
│   ├── selftest.py                 核心逻辑自检（不依赖 Flask/pymssql）
│   ├── integration_example.py      OA 侧对接示例 + 签名算法自检（Python + Java）
│   ├── requirements.txt           Flask / pymssql / waitress
│   ├── .env.example                环境变量清单与对接说明
│   ├── routes/
│   │   └── permit_api.py           3 个路由：build×2、spa 文件服务
│   └── services/
│       ├── common.py               指纹计算、原子写、HMAC 签名、缓存新鲜度
│       ├── exit_719.py             719 查库 + 719 H5 渲染
│       └── temp_exit_720.py        720 查库 + 720 H5 渲染
│
├── data/www/spa/H5/                产物落盘（运行时创建，不要提交 git）
│   ├── exit/*.html
│   └── temp-exit/*.html
├── logs/api_access.jsonl           访问日志（运行时创建）
│
└── ⚠ 以下为旧版 / 原型，保留参考，不要部署
    ├── app.py、config.py、db.py、logger_admin.py
    ├── routes/permit_api.py、routes/ai_probe_api.py
    ├── services/{common,exit_719,temp_exit_720,ai_probe}.py
    ├── app[出门证].py              单文件原型（649 行，历史形态）
    ├── app copy.py                 更早备份
    ├── demo.html / demo.js         H5 版式原型 + 泛微前端取数脚本
    └── demo_sql_*.py               早期连库调试脚本（⚠ 硬编码了明文密码）
```

> `routes/ai_probe_api.py` + `services/ai_probe.py` 是 AI 图片识别接口，与本系统无关。
> 完整的 AI 识别项目在 `ai-image-detector/`，不要混在一起部署。

---

## 3. 架构

### 3.1 分层

```
                    ┌──────────────────────────────┐
   泛微 OA 归档节点  │  POST /api/exit-permit/build-by-req
   （Java/Groovy）   │  POST /api/temp-exit-permit/build-by-req
                    └──────────────┬───────────────┘
                                   │  {"requestid":"353228"}
                    ┌──────────────▼───────────────┐
   接入层            │ routes/permit_api.py          │
                    │  鉴权 → 参数校验 → 分流        │
                    └──────────────┬───────────────┘
                    ┌──────────────▼───────────────┐
   业务层            │ services/common.py            │
                    │  generate_or_read_page()      │
                    │  指纹比对 → 缓存新鲜度 → 原子写 │
                    └──────┬────────────────┬──────┘
                    ┌──────▼───────┐  ┌─────▼──────────┐
   数据层            │ services/    │  │ services/      │
                    │ exit_719.py  │  │ temp_exit_720  │
                    │ query+render │  │ query+render   │
                    └──────┬───────┘  └─────┬──────────┘
                    ┌──────▼───────────────▼──────┐
   存储层            │ db.py → pymssql              │
                    │ SQL Server: ecology           │
                    └──────────────────────────────┘
                                   │
                    ┌──────────────▼───────────────┐
   产物              │ data/www/spa/H5/**.html      │
                    │ 门卫扫码 → GET /spa/H5/...   │
                    └──────────────────────────────┘
```

### 3.2 一次请求的完整生命周期

```
1. 鉴权          X-Api-Token 与 EXIT_PERMIT_API_TOKEN 比对（hmac.compare_digest）
                 └─ 配置为空 = 关闭鉴权（内网场景），启动时会打 WARNING
2. 参数校验      requestid 必须纯数字且 ≤18 位，防路径穿越
3. 查库          走 formtable_main_{719|720}，查不到抛 LookupError → 404
                 （绝不生成一张"查不到单据"的空页面）
4. 算指纹        md5(JSON(去掉 generatedAt/snapshotAt, sort_keys))
5. 读旧页        从文件头 300 字节里抓 <!-- DATA_HASH: xxx -->
6. 判缓存        ① 文件存在 ② 在 CACHE_TTL 内 ③ 指纹一致 → read_existing，零渲染
                 任一不满足 → 重新渲染
7. 原子写        写 {file}.{pid}.{ms}.tmp → fsync → os.replace 覆盖
                 （防止并发/中断产生半截 HTML，门卫扫到空页）
8. 拼 URL        HMAC_SECRET 为空 → /spa/H5/exit/353228.html
                 HMAC_SECRET 非空 → ...?e=<过期秒戳>&s=<签名16位>
9. 记日志        无论成功/失败都落 jsonl，含耗时、hash、错误类型
10. 返回 JSON    { code, msg, action, requestid, hash, file, url, htmlLength }
```

### 3.3 四层缓存策略（这是性能的核心）

| 条件 | 动作 | 日志 action |
|---|---|---|
| 文件不存在 | 查库 + 渲染 + 写盘 | `overwrite_and_read` |
| 存在 & TTL 内 & 指纹一致 | 直接读文件，不查库 | `read_existing` |
| 存在 & TTL 内 & 指纹变了 | 查库 + 覆盖写 | `overwrite_and_read`（"指纹已变更"） |
| 存在 & 超 TTL | 强制查库 + 覆盖写 | `overwrite_and_read`（"缓存已过期"） |

**指纹忽略 `generatedAt` / `snapshotAt`**（这俩是渲染时间戳，每次都变）。所以内容不变时指纹恒定。
**TTL 是必要的兜底**：单据在 OA 里被作废，数据没变但状态变了，靠指纹发现不了，只能靠 TTL 定期重查。

---

## 4. 接口清单

### 4.1 `POST /api/exit-permit/build-by-req`（出门证）

### 4.2 `POST /api/temp-exit-permit/build-by-req`（临时出厂凭单）

两者行为完全一致，仅数据源与输出目录不同。均同时接受 `GET`（参数走 query string）与 `OPTIONS`（CORS 预检）。

**请求**

```http
POST /api/exit-permit/build-by-req
Content-Type: application/json
X-Api-Token: <配置了 EXIT_PERMIT_API_TOKEN 才需要>

{"requestid": "353228"}
```

**成功响应**

```json
{
  "code": 200,
  "msg": "本地单页不存在，已生成新版本",
  "action": "overwrite_and_read",
  "fileExists": false,
  "requestid": "353228",
  "hash": "a1b2c3...",
  "file": "D:/Flask/data/www/spa/H5/exit/353228.html",
  "url": "/spa/H5/exit/353228.html",
  "htmlLength": 18742
}
```

**错误码**

| HTTP | code | 触发条件 | 说明 |
|---|---|---|---|
| 401 | 401 | Token 缺失或不匹配 | fail-closed，配置非空时必拒 |
| 400 | 400 | `requestid` 非纯数字 / 超 18 位 | 兼防路径穿越 |
| 404 | 404 | 库里查不到该单据 | 未归档或被删除 |
| 500 | 500 | 查库异常 / 渲染异常 | 栈走 logger，响应只给类型名 |

### 4.3 `GET /spa/<path:filename>`（H5 文件服务）

- 白名单正则 `^H5/(exit|temp-exit)/\d{1,18}.html$`，其余一律 403。
- `Cache-Control: no-cache, no-store, must-revalidate` —— 单据可能被作废，绝不能缓存。
- `HMAC_SECRET` 非空时校验 `e`（过期）与 `s`（签名），不符 403。

### 4.4 `GET /admin/logs`（运维后台）

浏览器直接打开，自带统计卡片（记录数 / 直接读取 / 覆盖生成 / 异常数 / 平均耗时）+ 表格 + 三个筛选器。
配置了 `EXIT_PERMIT_API_TOKEN` 时需带 `?token=xxx`。

---

## 5. 配置项清单

全部走环境变量，`config.py` 只做读取与兜底。建议用 `.env` + systemd `EnvironmentFile`。

| 变量 | 默认 | 必填 | 说明 |
|---|---|---|---|
| `OA_DB_SERVER` | 192.168.70.65 | 是 | SQL Server 地址 |
| `OA_DB_PORT` | 1433 | | |
| `OA_DB_USER` | sa | 是 | |
| `OA_DB_PASSWORD` | **空** | 是 | 无默认值，防误连生产库 |
| `OA_DB_NAME` | ecology | | 泛微 OA 主库 |
| `OA_DB_CHARSET` | cp936 | | 中文必须 cp936，改 utf8 会乱码 |
| `EXIT_PERMIT_API_TOKEN` | 空 | 内网可空 | 非空即开启鉴权（fail-closed） |
| `EXIT_H5_HMAC_SECRET` | 空 | 否 | 非空则 URL 带过期+签名 |
| `EXIT_PAGE_TTL_SECONDS` | 86400 | | H5 链接有效期（秒） |
| `EXIT_CACHE_TTL_SECONDS` | 86400 | | 本地页面缓存有效期，超时强制重查库 |
| `EXIT_CORS_ORIGINS` | 空 | 否 | 逗号分隔白名单；空=不输出 CORS 头（同源推荐） |
| `EXIT_CORS_REFLECT_ANY` | 0 | | ⚠ 仅调试。置 1 反射任意 Origin |
| `EXIT_PROXY_FIX_COUNT` | 0 | 否 | Nginx 后填 1，否则日志 IP 全是代理地址 |
| `LOG_MAX_BYTES` | 20971520 | | 单文件 20MB 触发轮转 |
| `LOG_KEEP_COUNT` | 10 | | 轮转文件保留数 |
| `SPA_ROOT_DIR` | `./data/www/spa` | 否 | 产物根目录，容器化时改这个 |

**部署时至少要设的**：`OA_DB_PASSWORD`、`EXIT_PERMIT_API_TOKEN`、`EXIT_H5_HMAC_SECRET`、`EXIT_PROXY_FIX_COUNT`。

---

## 6. 部署与运行

### 6.1 本地开发

```bash
cd oa-permit-api
pip install -r requirements.txt
cp .env.example .env          # 填 OA_DB_PASSWORD
python selftest.py            # 核心逻辑自检，不连库
python integration_example.py # 签名算法自检
python app.py                 # 仅绑 127.0.0.1:5000，dev server 不可对外
```

### 6.2 生产

```bash
waitress-serve --host=0.0.0.0 --port=5000 app:app
```

Nginx 反代示例：

```nginx
location / {
    proxy_pass         http://127.0.0.1:5000;
    proxy_set_header   X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header   X-Real-IP $remote_addr;
    proxy_set_header   Host $host;
    proxy_read_timeout 15s;
}
```

配合 `EXIT_PROXY_FIX_COUNT=1`，日志里才是真实客户端 IP。

### 6.3 OA 侧对接（两种模式）

**模式 A（推荐）**：归档节点调 build 接口，原样使用返回的 `url` 拼域名生成二维码。签名由服务端算好，OA 零感知。

```python
r = requests.post(BASE + "/api/exit-permit/build-by-req",
                  json={"requestid": "353228"},
                  headers={"X-Api-Token": TOKEN}, timeout=5)
r.raise_for_status()
full_url = BASE + r.json()["url"]
qrcode.make(full_url)     # 给门卫扫
```

**模式 B（进阶）**：不调 build 接口，或想按单据自定义有效期。与服务共享 `EXIT_H5_HMAC_SECRET`，自签：
签名串 `"{requestid}.{exp}"`，HMAC-SHA256 取十六进制**前 16 位**，`exp` 是**秒级** Unix 时间戳。
Python / Java 两版实现见 `integration_example.py`。

---

## 7. 运维

### 7.1 日志

- 位置：`logs/api_access.jsonl`，一行一个 JSON，UTF-8，中文不转义。
- 轮转：超 `LOG_MAX_BYTES` 改名为 `api_access_{时间戳}.jsonl`，只留最近 `LOG_KEEP_COUNT` 个。
- 查看：直接打开 `/admin/logs`，可按单据 ID / 接口 / 动作筛选。
- 字段：`timestamp / client_ip / method / path / requestid / status_code / action / duration_ms / hash / msg / error_detail`。

### 7.2 常见排障

| 现象 | 先查什么 |
|---|---|
| 接口 401 | `EXIT_PERMIT_API_TOKEN` 是否与服务端一致；`X-Api-Token` 头拼写 |
| 接口 404 | OA 里该流程是否真的归档了；`requestid` 是不是流程实例 ID（不是流程编号） |
| 门卫扫到 403 | `EXIT_H5_HMAC_SECRET` 非空且链接过期 → 调 build 重发一张 |
| 门卫扫到空页 | 检查是否有 `.tmp` 残留文件；原子写失败会留痕 |
| 改了 OA 数据但页面不变 | 正常。指纹一致就直读缓存；等 `EXIT_CACHE_TTL_SECONDS` 过期，或删掉该 html |
| 中文乱码 | `OA_DB_CHARSET` 必须 `cp936` |
| 日志 IP 全是同一个 | `EXIT_PROXY_FIX_COUNT` 没配 |
| 存了单据但显示"已审批" | 见 8.2 第 1 条 |

### 7.3 应急操作

```bash
# 删掉某张单据的缓存，下次请求强制重生成
rm data/www/spa/H5/exit/353228.html

# 全量重建（谨慎：门卫正在扫的页面会短暂不可用）
rm -rf data/www/spa/H5/exit/*.html data/www/spa/H5/temp-exit/*.html
```

---

## 8. 数据契约

### 8.1 渲染输入结构（`doc_data`）

719（`exit_719.py` 返回）：

```
requestid, typeName="出门证", no(流程编号), plateNo(车牌),
applyDate, status, fields[10项], items[], flowLogs[], generatedAt
```

720（`temp_exit_720.py` 返回）：

```
requestid, type="LSCC", typeName, no, status,
cclx, sqdw, sqbm, sqr, sqrq, yjfcsj, plate, bz, reason,
items[], flowLogs[], snapshotAt
```

**两边结构不一致**，这是历史遗留。渲染函数各自写死自己的字段，不要试图统一——改一处会连带两套模板。

### 8.2 两个必须知道的短板（如实记录）

**① 单据状态是假的。**
两套 `query_doc_bundle_*` 里 `status` 都硬编码为 `"已审批"`。模板里有"已作废 / 已超期"的红色/黄色横幅分支，
但库里没有任何字段喂给它们——**这些分支永远不会被触发**。
后果：OA 里作废了单据，扫码页依然显示绿色"单据有效｜请核对放行"。
这在门卫场景下是实质风险，不是小瑕疵。
升级路径：从 `workflow_requestlog` 的作废记录或单据状态字段读真实状态；在此之前，
**不要指望扫码页能拦住作废单据，业务上仍需靠 OA 通知或人工核对。**

**② 字段解析有静默兜底。**
`resolve_user_name` / `resolve_org_name` / `resolve_select_label` 查不到时退化成 `"未知人员(123)"` 或返回原始 ID 数字，
不抛异常、不告警。数据看着"有值"，其实是脏的。排障时看到 `未知人员(N)` 就该去查 `hrmresource`。

### 8.3 依赖的 OA 系统表

| 表 | 用途 |
|---|---|
| `formtable_main_719` / `_dt1` | 出门证主表 / 物资明细 |
| `formtable_main_720` / `_dt1` | 临时出厂凭单主表 / 明细 |
| `workflow_requestlog` | 审批流转记录（节点、操作人、意见、时间） |
| `workflow_nodebase` | 节点名称 |
| `workflow_bill` + `workflow_billfield` + `workflow_selectitem` | 下拉选项值 → 中文标签 |
| `hrmresource` | 人员姓名 |
| `hrmsubcompany` / `hrmdepartment` | 单位 / 部门名称 |

---

## 9. 安全边界

| 面 | 现状 | 备注 |
|---|---|---|
| 接口鉴权 | `EXIT_PERMIT_API_TOKEN`，`hmac.compare_digest` 防时序攻击 | 留空则关闭，启动打 WARNING |
| 路径穿越 | `requestid` 限纯数字 ≤18 位；SPA 白名单正则 | 双层 |
| H5 链接泄露 | `EXIT_H5_HMAC_SECRET` 签名 + 过期 | 留空则永久有效，等于公开 |
| CORS | 默认不输出 CORS 头 | 同源部署最优；跨域需填白名单 |
| 危险开关 | `EXIT_CORS_REFLECT_ANY=1` 反射任意 Origin | **生产必须为 0** |
| SSRF | 无 | 不接 URL 入参，不主动外连 |
| 数据库密码 | 仅环境变量 | 旧版 `demo_sql_server.py` 硬编码明文，**建议直接删掉** |
| SQL 注入 | 全部参数化 `%s` | 表名/字段名为常量，无拼接 |

---

## 10. 旧版差异（为什么不要用根目录那套）

| 能力 | 旧版（根目录） | 生产版（`oa-permit-api/`） |
|---|---|---|
| 接口鉴权 | 有，但用 `==` 比对 | `hmac.compare_digest` |
| H5 签名 / 过期 | **无** | 有（`e` + `s`） |
| 缓存 TTL | **无**（改数据永不刷新） | 有 |
| 单据不存在 | **生成空页面当"有效"** | 抛 `LookupError` → 404 |
| 写盘方式 | 直接 `open().write()` | 临时文件 + `fsync` + `os.replace` |
| CORS | 反射任意 Origin（**等于全开**） | 白名单，默认不输出头 |
| ProxyFix | 无（日志 IP 全错） | 有 |
| 日志轮转保留数 | 无上限 | `LOG_KEEP_COUNT` |
| 数据库密码默认 | 写死在 `config.py` | 空，强制环境变量 |

一句话：**旧版能跑，但等于裸奔 + 缓存死锁。** 迁移只需把 `data/` 与 `logs/` 目录搬过去。

---

## 11. 自检清单（上线前过一遍）

```bash
cd oa-permit-api

# 1. 逻辑自检（不连库，秒级）
python selftest.py                 # 期望：ALL SELFTESTS PASSED
python integration_example.py      # 期望：签名算法 / 防篡改 / URL 形状均与服务端口径一致

# 2. 连库自检
curl -s -X POST http://127.0.0.1:5000/api/exit-permit/build-by-req \
  -H "Content-Type: application/json" -H "X-Api-Token: $TOKEN" \
  -d '{"requestid":"353228"}' | python -m json.tool

# 3. 幂等性：连打两次，第二次 action 应为 read_existing
# 4. 404：用一个必然不存在的 requestid，应返回 404 而非空页
curl -s -o /dev/null -w '%{http_code}\n' -X POST \
  http://127.0.0.1:5000/api/exit-permit/build-by-req \
  -H "X-Api-Token: $TOKEN" -d '{"requestid":"999999999"}'

# 5. 鉴权：不带 Token 应 401
curl -s -o /dev/null -w '%{http_code}\n' -X POST \
  http://127.0.0.1:5000/api/exit-permit/build-by-req -d '{"requestid":"1"}'

# 6. 签名过期：配了 HMAC 后，改 e 参数访问 H5 应 403
# 7. 浏览器打开 /admin/logs（带 token），确认能看到刚才这几条
```

---

## 12. 已知限制汇总

1. **状态字段是假的**（见 8.2 ①）—— 最重要，业务要另行兜底。
2. **719 / 720 数据结构不统一** —— 加新单据类型要写第三套，别试图抽象。
3. **指纹是 MD5** —— 只用于变更检测，不是安全用途，无需升级。
4. **单进程单文件锁** —— 高并发下同一单据可能同时写临时文件，`os.replace` 保证最终一致，但会多查几次库。
5. **日志读最近 200 条** —— `/admin/logs` 的 `deque(maxlen=limit*4)` 只扫文件尾部，历史记录请直接 grep jsonl。
6. **无队列、无重试** —— build 接口失败就是失败，由 OA 侧决定是否重试。
