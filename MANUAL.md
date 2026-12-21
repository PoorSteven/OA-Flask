# 出入厂单据核验 API · 架构与使用手册

> 适用版本：本仓库当前代码（2026-12）。覆盖 719 / 720 / 724 / 726 四类单据（726 为毕业演示用测试流程）。
> 本文与代码同步维护 —— 改了架构就改这里，别让它变成传说。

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

支持的三种单据：

| 单据 | 流程 ID | 主表 | 明细表 | 输出目录 | URL 前缀 |
|---|---|---|---|---|---|
| 出门证 | 719 | `formtable_main_719` | `formtable_main_719_dt1` | `H5/exit` | `/spa/H5/exit` |
| 物资临时出厂凭单 | 720 | `formtable_main_720` | `formtable_main_720_dt1` | `H5/temp-exit` | `/spa/H5/temp-exit` |
| 内部物资出门证 | 724 | `formtable_main_724` | `formtable_main_724_dt1` | `H5/internal-exit` | `/spa/H5/internal-exit` |
| 物资出门线上审批(测试) | 726 | `formtable_main_726` | `formtable_main_726_dt1` | `H5/test-exit` | `/spa/H5/test-exit` |

**它不是电子签章，不承担法律效力。** 各模板底部都固定写明"签字与印章仍以纸质单据为准"。

> 本服务只做单据核验这一件事。早期试验过的 `/api/ai-detect`（AI 图片取证）已下线删除，不要再引用。

---

## 2. 目录结构与文件职责

```
OA-Flask/
├── app.py                     应用工厂 create_app() 装配层
│                              蓝图注册 · CORS 白名单 · ProxyFix · 请求追踪(X-Request-Id)
│                              · /healthz 与 /readyz · 统一 JSON 错误 · 安全响应头
├── config.py                  配置唯一来源
│                              只读环境变量 + .env；_env_int 安全解析；含 check_db_config()
├── db.py                      SQL Server 访问（只读账号，仅 SELECT）
│                              连接 · DbError(阶段名) · 4 个字段解析器 · 流程状态 · 流转日志
├── logger_admin.py            jsonl 访问日志读写与聚合（含 trace_id）；后台页面在 console_admin
├── auth_admin.py              后台登录中心：统一登录/登出/改 Token/登录审计（/admin/login）
├── console_admin.py           统一后台 /admin/login 渲染（登录卡 + 大盘/服务目录/日志审计/系统设置）与只读聚合
├── probe.py                   健康探针：数据库 + 四个流程跑真实查询，结果落盘 health.json
├── selftest.py                680 项逻辑自检，不连库，含健康端点/追踪断言
├── db_check.py                数据库连通性诊断，把错误码翻译成处置步骤
├── requirements.txt           5 个依赖
├── .env.example               环境变量模板 + OA 对接说明
│
├── routes/
│   ├── permit_api.py          业务接口：3 个 build + /spa 文件服务
│
├── services/
│   ├── common.py              ★ 核心公共层
│   │                          文本取值 · 模板注入 · 指纹 · 原子写 · 签名 · 缓存决策
│   ├── exit_719.py            719 查库 + 组装
│   ├── temp_exit_720.py       720 查库 + 组装
│   ├── internal_exit_724.py   724 查库 + 组装
│   ├── test_exit_726.py       726 查库 + 组装（字段同 719，使用独立测试版模板）
│
├── templates/                 ★ 四个 H5 版式，HTML 全部在这里
│   ├── exit_719.html
│   ├── temp_exit_720.html
│   ├── internal_exit.html
│   └── test_exit_726.html     726 测试版（带测试版徽章、演示参数、OA 流程态拦截）
│
├── data/www/spa/H5/           产物落盘。运行时自动创建，不入 git
├── logs/api_access.jsonl      访问日志。运行时自动创建，不入 git
│
└── 运维脚本
    ├── deploy.ps1             本地：编译检查 → tar 打包 → scp → 远端重启
    ├── start.sh               服务器：前台 gunicorn（systemd 也调它）
    ├── reload.sh              服务器：重启 + 验证 CORS/鉴权是否真的生效
    └── fix_online.sh          服务器：现场诊断（端口/进程/配置/日志）
```

> 这里刻意不标行数 —— 行数每次改动都变，标了必然过期。

**一条强约束**：`services/*.py` 里不允许出现 HTML。页面一律在 `templates/`，`selftest.py` 的 `[6b]` 段会检查 service 里不含 `<style>`。

---

## 3. 架构总览

### 3.1 分层

```
  泛微 OA 归档节点（Java / Groovy）
        │  POST /api/{exit|temp-exit|internal-exit|test-exit}-permit/build-by-req
        │  {"requestid": "353228"}
        ▼
┌──────────────────────────────────────────────────────────┐
│ 装配层   app.py:create_app()                             │
│   before_request 定 trace_id → CORS/安全头 → 统一 JSON 错误│
│   /healthz（存活） · /readyz（只读探针缓存判就绪）          │
└───────────────────────────┬──────────────────────────────┘
                            ▼
┌──────────────────────────────────────────────────────────┐
│ 接入层   routes/permit_api.py                             │
│   check_api_auth()  →  extract_req_id()  →  is_valid()   │
│   失败即记日志并返回 401 / 400                             │
└───────────────────────────┬──────────────────────────────┘
                            │ handle_build_route(output_dir, prefix, query_fn, render_fn)
                            ▼
┌──────────────────────────────────────────────────────────┐
│ 调度层   services/common.py :: generate_or_read_page()    │
│   缓存新鲜度判定 → 查库 → 算指纹 → 渲染 → 原子写         │
└───────────────────────────┬──────────────────────────────┘
                            │ query_fn / render_fn（由路由传入，各流程各一套，注册表见 flows.py）
           ┌──────────────┼──────────────┬──────────────┐
           ▼              ▼              ▼              ▼
   exit_719.py    temp_exit_720.py  internal_exit_724.py  test_exit_726.py
    查库+组装        查库+组装          查库+组装            查库+组装
              └─────────────┼─────────────┘
                            ▼
┌──────────────────────────────────────────────────────────┐
│ 数据层   db.py → pymssql → SQL Server: ecology            │
│   formtable_main_*  workflow_requestbase  workflow_requestlog│
│   hrmresource  hrmsubcompany  hrmdepartment  workflow_bill*│
└──────────────────────────────────────────────────────────┘

  渲染侧：templates/*.html ← make_h5_builder() ← 只替换一个数据岛占位
  产物侧：data/www/spa/H5/**/{id}.html  → 门卫 GET /spa/H5/...
```

### 3.2 为什么这样分层

| 决策 | 理由 |
|---|---|
| `handle_build_route()` 接受 `query_fn` / `render_fn` 参数 | 各流程的接口行为（鉴权、参数校验、日志、错误码）完全相同，只有数据源和模板不同。路由由 `flows.FLOWS` 注册表循环生成，新增流程只加一行注册 + 一个 service。 |
| 缓存/原子写/签名全在 `common.py` | 这三件事与业务无关，任何流程都该有同样行为。放在一处，加第四个单据时白拿。 |
| HTML 外置到 `templates/` | 改样式不该动 Python，也不该重启。模板每次生成时现读，磁盘上改完下一次请求即生效。 |
| 四个 service 结构一致 | 每个都是「连库 → 查主表（查不到抛 `LookupError`）→ 查明细 → 查流转 → 平铺组装 dict」。看会一个就看会全部（726 字段同 719，仅换表名）。 |

### 3.3 各 service 的形态（一致性示例，以 720 为例）

```python
TEMPLATE_FILE = os.path.join(BASE_DIR, "templates", "temp_exit_720.html")
build_h5_html_720 = make_h5_builder(TEMPLATE_FILE)

def query_doc_bundle_720(requestid) -> dict:
    """查库组装临时出门证的渲染数据。

    参数 requestid 会被 int() 转成整数（requestId 是 int 列，直接比才走索引）。
    单据不存在抛 LookupError；数据库异常抛 DbError（带出错阶段）。
    """
    req_id = int(requestid)                      # ← 类型错误在这里就炸，不进 SQL
    conn = None
    try:
        conn = get_db_connection()               # 失败 → DbError("connect", e)
        cursor = conn.cursor(as_dict=True)
        run_query(cursor, "720.main",
                  "SELECT TOP 1 * FROM formtable_main_720 WHERE requestId = %s",
                  (req_id,))                     # ← int 直比，命中索引
        main_row = cursor.fetchone()
        if not main_row:
            raise LookupError(f"单据不存在: {req_id}")   # ← 绝不生成空白页
        run_query(cursor, "720.detail", "SELECT * FROM formtable_main_720_dt1 WHERE mainid = %s", (main_row["id"],))
        detail_rows = [ ... for idx, r in enumerate(cursor.fetchall(), start=1) ]
        return { ...平铺 dict..., "requestid": str(req_id) }   # 对 OA 仍回字符串
    finally:
        if conn:
            conn.close()
```

⚠️ **不要写 `CAST(requestId AS NVARCHAR(64)) = %s`**。那会让 SQL Server 对 `requestId` 做函数变换，索引直接失效退化成扫描。实测换成 int 直比后，三个接口是 113ms / 76ms / 67ms。同时 `int()` 顺带把「传了 `abc` 或 `1 OR 1=1`」变成明确的异常，而不是悄悄返回空结果。

值的取用一律走 `common.text()`：

```python
def text(val) -> str:
    return "" if val is None else str(val).strip()
```

⚠️ **不要写 `str(val or "").strip()`** —— 数量为 `0` 时会被吞成空串，页面显示「—」而不是「0」。这是个真发生过的 bug。

---

## 4. 一次 build 请求的完整生命周期

以 `POST /api/internal-exit-permit/build-by-req` 为例：

```
 0. 追踪 ID            app.py before_request 定 g.trace_id
                       （调用方 X-Request-Id 合规则原样用，否则 uuid4 hex）
                       记日志时 logger_admin.record_api_log() 从 g 统一注入，
                       响应头回写同名 X-Request-Id；日志格式也带 [trace_id]
 1. OPTIONS 预检       app.py::handle_preflight 直接回 204 + CORS 头（若 Origin 在白名单）
 2. 鉴权               check_api_auth()
                       EXIT_PERMIT_API_TOKEN 为空 → 放行
                       非空 → safe_compare(X-Api-Token, 配置值)（按 UTF-8 字节比较，非 ASCII 不崩）
                       失败 → 记日志(401) → {"code":401}
 3. 取单号             extract_req_id()
                       依次尝试：JSON body（键名不分大小写）→ query string / form
                                 → XML 节点 → 纯数字纯文本 body
                       兼容 requestid / requestId / REQUESTID / request_id / requestno
 4. 校验               is_valid_request_id()：挡在 SQL 之前唯一的一道闸
                       非 str / 空 / 非纯数字 / 超 18 位 / 去前导零后为空
                       / 超 2^31-1 → 全部拒
                       失败 → 记日志(400，含收到的 Content-Type、query、body 前 300 字)
                            → 响应体回显 received{}，OA 侧不抓包就能定位
 5. 缓存判定           generate_or_read_page()
                       ┌ 文件存在 且 mtime 在 EXIT_CACHE_TTL_SECONDS 内 且 文件头有 DATA_HASH
                       │   → 直接读文件，返回 action="read_existing"（★ 不查库）
                       └ 否则继续
 6. 查库               query_doc_bundle_724()
                       req_id = int(requestid) 先转类型
                       SELECT TOP 1 * FROM formtable_main_724 WHERE requestId = %s
                       查不到 → LookupError → 404（绝不落一张空页）
                       → 查明细表 _dt1 → 查 workflow_requestlog → 查 workflow_requestbase
                       任一步 SQL 异常 → DbError(阶段名) → 503（区别于 404：可重试）
 7. 算指纹             md5(json.dumps(doc_data, sort_keys=True, ensure_ascii=False))
                       跳过 generatedAt / snapshotAt（时间戳每次都变）
 8. 渲染               build_h5_html_724(doc_data, data_hash=new_hash)
                       读 templates/internal_exit.html
                       把 <script type="application/json" id="doc-data">null</script>
                       替换成真实 JSON 数据岛
                       最长前缀加一行 <!-- DATA_HASH: xxx -->（供下次比对）
 9. 原子写             {路径}.{pid}.tmp → write → flush → fsync → os.replace
                       并发/中断都不会让门卫扫到半截 HTML
10. 读回 + 返回        jsonify({code, msg, action, fileExists, requestid, hash, file, url, htmlLength})
11. 记日志             logs/api_access.jsonl 一行一个 JSON（成功/失败都记）
                       字段：timestamp client_ip method path requestid status_code
                             action duration_ms hash msg [error_stage] [error_detail]
```

**错误码**

| HTTP | 触发条件 | 说明 | OA 侧该做什么 |
|---|---|---|---|
| 401 | Token 缺失或不匹配 | fail-closed：配置了就必须对 | 修配置，别重试 |
| 400 | `requestid` 不合法（非纯数字 / 超 18 位 / 超 int 上限 / 空） | 兼防路径穿越，响应回显收到的内容 | 修 OA 侧传参，重试无用 |
| 413 | 请求体超过 `MAX_CONTENT_LENGTH`（默认 32MB） | 返回 JSON 而非 HTML，含 `max_bytes` | 缩体积，重试无用 |
| 404 | 库里查不到该单据 | 未归档、已删除或单号不是流程实例 ID | 确认单号，重试无用 |
| 503 | 连库失败或任一步 SQL 异常 | 响应体带 `stage` 指出失败在哪一步 | **可重试**。DB 恢复后再打一次 |
| 500 | 渲染异常 / 模板缺占位 / 其余未预期错误 | 栈进 logger，响应只给类型名不外泄 | 看日志，重试无用 |

404 与 503 必须分开 —— 前者是「这单不存在」，后者是「我这边暂时故障」。混在一起 OA 侧无法判断要不要重试。

---

## 5. 缓存与指纹：这里有个容易误解的点

### 5.1 实际行为

只有两条路径，不是四条：

| 情况 | 动作 | 日志 action | 查库 |
|---|---|---|---|
| 文件存在 且 mtime < `EXIT_CACHE_TTL_SECONDS` 且文件头有 `DATA_HASH` | 直接读文件返回 | `read_existing` | **否** |
| 其余全部情况（首次 / 超 TTL / 文件损坏无 hash） | 查库 → 算指纹 → 渲染 → 覆盖写 → 读回 | `overwrite_and_read` | 是 |

### 5.2 ⚠️ 常见误解：TTL 内改了数据，页面不会变

**在缓存有效期内，服务根本不查库**，也就没有"比对指纹发现数据变了所以覆盖"这回事。

指纹（`DATA_HASH`）只在**已经决定重查**之后才用：拿新数据算出的指纹与旧页头里的指纹比较，决定返回的 `msg` 写「指纹已变更，已覆盖旧单页」还是「缓存已过期，已重新查库覆盖」——纯文案，不参与决策。

这是个刻意的取舍：门卫扫码必须在 1 秒内出页，且不能依赖数据库实时可用。代价是**数据新鲜度上限 = TTL**。

**运维含义**：

- OA 里改了备注、但页面不变 → **正常现象**，不是 bug。等 TTL，或删掉那张 html。
- 单据被作废，但流程态没变 → 指纹也不会变。只能靠 TTL 兜底。
- 因此 `EXIT_CACHE_TTL_SECONDS` 是**业务新鲜度参数**，不是纯性能参数。默认 86400（24h）。要求"改完立即可见"就调小，但要接受查库压力同比上升。
- 想立刻生效：`rm data/www/spa/H5/<类型>/<单号>.html`，下次请求重建。

### 5.3 指纹的其他细节

- 算法：`md5(json.dumps(payload, ensure_ascii=False, sort_keys=True))`，只用于变更检测，不是安全用途。
- 忽略键：`generatedAt`、`snapshotAt`。后者是渲染时间，每次都变；前者是历史键名，留着只为兼容旧页面。
- 读取方式：只读文件前 300 字节，正则抓 `<!-- DATA_HASH: ([a-f0-9]{32}) -->`，不读整个 HTML。
- 指纹不影响签名：`token`（页面核验码）是在渲染时才注入的，不参与指纹计算。

### 5.4 并发

同一单据被同时请求时，可能多个进程各写一个 `{路径}.{pid}.tmp` 并 `os.replace`。`os.replace` 在 POSIX 上是原子操作，最终内容一致，代价只是多查几次库。没有加锁，也不需要。

---

## 6. 接口清单

### 6.1 四个 build 接口

四者行为完全一致，仅数据源与输出目录不同。均接受 `POST`、`GET`（参数走 query string）、`OPTIONS`。

| | 719 出门证 | 720 临时出厂凭单 | 724 内部物资出门证 | 726 测试流程 |
|---|---|---|---|---|
| 路径 | `/api/exit-permit/build-by-req` | `/api/temp-exit-permit/build-by-req` | `/api/internal-exit-permit/build-by-req` | `/api/test-exit-permit/build-by-req` |
| 主表 | `formtable_main_719` | `formtable_main_720` | `formtable_main_724` | `formtable_main_726` |
| 明细表 | `formtable_main_719_dt1` | `formtable_main_720_dt1` | `formtable_main_724_dt1` | `formtable_main_726_dt1` |
| 输出目录 | `H5/exit/` | `H5/temp-exit/` | `H5/internal-exit/` | `H5/test-exit/` |
| 页 URL | `/spa/H5/exit/{id}.html` | `/spa/H5/temp-exit/{id}.html` | `/spa/H5/internal-exit/{id}.html` | `/spa/H5/test-exit/{id}.html` |

> **二维码由泛微 OA 的二维码控件绘制，OA 侧是自己拼 `域名 + /spa/H5/{目录}/{单号}.html` 得到地址的，不会带上 `?s=`。** 因此 `EXIT_H5_HMAC_SECRET` 必须留空 —— 一旦填了密钥，`GET /spa/...` 会强制要求签名，**全部扫码 403**。启动时若检测到密钥非空，stderr 会打警告。
| 模板 | `exit_719.html` | `temp_exit_720.html` | `internal_exit.html` | `test_exit_726.html` |

**请求**

```http
POST /api/exit-permit/build-by-req
Content-Type: application/json
X-Api-Token: <配了 EXIT_PERMIT_API_TOKEN 才需要>

{"requestid": "353228"}
```

`requestid` 是**流程实例 ID**，不是流程编号（如 `ZBCZ-2026-0001`）。这是 404 最常见的原因。

**成功响应**

```json
{
  "code": 200,
  "msg": "本地单页不存在，已生成新版本并读取",
  "action": "overwrite_and_read",
  "fileExists": false,
  "requestid": "353228",
  "hash": "a1b2c3d4e5f6...",
  "file": "/www/wwwroot/OA-Flask/data/www/spa/H5/exit/353228.html",
  "url": "http://192.168.70.49:5000/spa/H5/exit/353228.html?s=ad887d9fd36ba69e",
  "htmlLength": 18742
}
```

`msg` 的四种取值：`本地单页存在且在缓存有效期内，直接读取` / `本地单页不存在，已生成新版本并读取` / `指纹已变更，已覆盖旧单页并读取` / `缓存已过期，已重新查库覆盖并读取`。

`url` 是否绝对地址取决于 `EXIT_PUBLIC_BASE_URL`（见 7 章）。正常情况下 `url` 不带任何参数，因为 OA 是自行拼路径的，签名默认关闭（见 6.2）。

### 6.2 `GET /spa/<path:filename>` —— H5 文件服务

- 白名单正则：`^H5/(exit|temp-exit|internal-exit)/(\d+)\.html$`，其余一律 403。这条正则同时挡掉了路径穿越。
- `Cache-Control: private, no-store, must-revalidate` —— 单据可能被作废，浏览器绝不能缓存。
- **默认不校验签名**：`EXIT_H5_HMAC_SECRET` 留空时跳过校验，链接永久有效 —— 这是当前生产配置。原因是 OA 侧自行拼接地址生成二维码，拼出来的 URL 不带 `?s=`。
- 只有在 OA 改为「原样存储 build 接口返回的 url」之后，才能填密钥启用 `s` 校验；届时不符返回 403（`缺少签名参数` / `签名参数格式错误` / `签名校验失败`）。
- `EXIT_PAGE_TTL_SECONDS > 0` 时 URL 还带 `e`（过期秒戳），超时返回 403 `链接已过期`。

**签名算法**（默认关闭，仅作扩展说明；`common.sign_page()`，OA 侧要自签就照这个抄）：

```
msg  = "{requestid}.{exp}"           exp 为秒级 Unix 时间戳；0 = 不过期
sig  = HMAC-SHA256(EXIT_H5_HMAC_SECRET, msg).hexdigest()[:16]
url  = /spa/H5/{dir}/{requestid}.html?s={sig}          # TTL=0（默认）
url  = /spa/H5/{dir}/{requestid}.html?e={exp}&s={sig}  # TTL>0
```

三点容易错：截断是**前 16 位十六进制**（不是 16 字节）；密钥按 UTF-8 编码；校验**先比签名后判过期** —— 顺序反了会变成"过期信息可被探测"。

`exp` 参与签名，所以「带过期签名的 URL 删掉 `e` 参数」不会变成永久链接：删了 `e` 就按 `exp=0` 校验，签名不符，依旧 403。

### 6.3 后台：统一入口 `/admin/login`（图形化大盘 + 页签）

浏览器用的页面，不是 API。**全部后台页面只有一个地址 `/admin/login`**：未登录时渲染登录卡，登录后渲染带页签的运维外壳，页签切换用 `?tab=dash|services|logs|alerts|settings` 在页内完成，地址栏不会在多个 `/admin/*` 之间乱跳。旧地址 `/admin/console`、`/admin/services`、`/admin/logs`、`/admin/change-token` 一律 302 落到对应页签（保留筛选参数），仅作兼容。

| 功能 | 地址 | 说明 |
|---|---|---|
| 登录 / 登出 | `GET|POST /admin/login`、`GET|POST /admin/logout` | 未登录 GET 直接渲染登录卡（不再 302 到自身）。「记住我」种 7 天 permanent 会话，普通登录按会话 TTL（默认 8 小时）。校验在 `auth_admin.admin_login`，页面渲染在 `console_admin.admin_login_page` |
| 大盘（默认页签） | `GET /admin/login`（`tab=dash`） | 4 张指标卡（注册 API 服务数 / 数据库探针 / 近 24 小时调用与成功率 / 近 24 小时失败数）+ 调用趋势（纯 SVG 柱图：蓝=成功、红=失败；默认近 24h 小时桶，点卡片右上「7 天」切按日桶 `?tab=dash&trend=7d`，7 天汇总连轮转归档一起读并缓存在 `logs/daily_stats.json` 120 秒）+ 错误分布横条（按失败状态码聚合，人话映射）+ 服务健康卡（状态灯、成功率、平均耗时、24h 次数、缓存页数与占用字节、过期页数、「清空缓存」与「清理过期（>N 天）」按钮、探针异常展开）+ 最近异常事件；顶栏控制条含「立即检测」（`?tab=dash&probe=1` 同步跑一轮探针）与告警静默按钮；整卡下钻到 `?tab=logs&path=<路由>`；页面每 30 秒静默比对 `/admin/console/data`，有变化时只拉 `GET /admin/login?tab=dash&frag=1` 替换 `#dashRoot` 内部 HTML（不整页 reload，筛选/滚动/其它页签状态不丢） |
| 巡检历史 | `GET /admin/login?tab=alerts&sub=history`、`GET /admin/alerts/history/export?limit=N` | 近 N 轮探针历史表（`limit` 10/20/50，默认 20）：时间 / 整体结果 / 数据库 / 各服务（正常/失败 + 耗时 + 错误码，停用显示已停用），表头给近 N 轮可用率、最大连续失败、最近恢复；导出 CSV（带 BOM、防公式注入）；无历史显示「暂无历史」 |
| 服务目录 | `GET /admin/login?tab=services`、`POST /admin/alerts/patrol/services`（带隐藏 `next=services`） | 每个流程一张卡片：名称 / tag / 主表 / build 路由 / 缓存目录与 URL 前缀 / 落盘目录 / 当前探针状态 / 近 24h 成功率 / 缓存页数 / 产物占用（字节 · 页数 · 过期页数）/ 查看该接口日志；卡片内联表单可改 `display_name`、`slow_ms`、`note`、`enabled_check`、`enabled_alert`、`in_daily_summary`，保存复用巡检项接口并回本页带横幅（与「告警 → 巡检配置」5 张卡片共用同一份 `services` 配置，审计 `config_save`） |
| 日志审计 | `GET /admin/login?tab=logs` | 服务健康探针面板（含「立即检测」`?probe=1` 强制复测）、5 张统计卡片（记录数 / 直接读取 / 首次生成 / 异常数 / 平均耗时）、筛选器（单据 ID / 接口 / 动作，GET 到 `/admin/login` 带 hidden `tab=logs`）与日志表格 |
| 告警 | `GET /admin/login?tab=alerts`、`POST /admin/alerts/test`、`POST /admin/alerts/ack`、`POST /admin/alerts/mute` | 告警通道状态（已启用/未配置 + 上次发送结果 + 规则阈值）、「发送测试消息」按钮（`EXIT_OA_MSG_ENABLED=0` 时只记日志不发网络）、最近 50 条告警记录（可按服务/事件筛选，含触发/冷却/恢复/人工确认），未配齐时页面给 `.env` 引导；写操作守登录，审计入 `admin_auth.jsonl`（alert_test / alert_ack）。**告警静默窗口**：大盘顶栏与告警页提供静默表单（时长下拉 30 分钟 / 1 小时 / 2 小时 + 原因输入框 `reason`，选填 ≤100 字 +「开启静默」）与「取消静默」（`POST /admin/alerts/mute`，静默状态存 `logs/alert_state.json` 的 `mute` 字段，1~1440 分钟），静默中回显到期时间/剩余/操作人/原因，窗口内告警事件照常记录与推进状态机但不发 OA 消息（事件标 `muted=true`、表格显示「静默未发」），到期后故障仍在按冷却规则重新通知；审计 `alert_mute` |
| 告警（OA 消息口径） | `.env`：`EXIT_OA_MSG_ENABLED=1`、`EXIT_OA_MSG_URL=http://<oa-host>:<port>`、`EXIT_OA_MSG_APPID`、`EXIT_OA_MSG_CODE`、`EXIT_OA_MSG_SENDER`、`EXIT_OA_MSG_RECEIVERS`（逗号分隔 userIdList）；可选 `EXIT_OA_MSG_TOKEN_URL`（空则用 URL 的 scheme://host:port）、`EXIT_OA_MSG_CPK`（空按 123）、`EXIT_OA_MSG_TIMEOUT`、`EXIT_OA_MSG_TOKEN_TTL` | 泛微 E9 官方链路：`POST /api/ec/dev/auth/regist`（appid+cpk → spk+secrit）→ `POST /api/ec/dev/auth/applytoken`（appid+time+secret=RSA(spk,secrit) → token，进程内缓存）→ `POST /api/ec/dev/message/sendCustomMessageSingle`（头 appid/token/skipsession=1，form 体 code/userIdList/creater/title/context）。OA 侧配置位置：**后台 → 应用中心 → 消息中心 → 消息类型设置**（`MainMenuInfo.id=15003`，父级 `10004 /middlecenter/AppIndex.jsp`，`relatedModuleId=28`=`应用中心`；子菜单含消息中心配置/提醒设置维护/消息订阅设置/订阅日志/推送日志/广播类型）。**不在「集成中心 → 功能集成」**（那十二项都不用于普通消息推送），若菜单不可见查 `SystemRights` 消息权限项（2377/2378/2379/2380/2382）。两项前置缺一不可：APPID 须已在 `ECOLOGY_BIZ_EC`（否则 regist 报「注册失败没有在找到正确的APPID」）；消息来源 code 须已在 `ECOLOGY_MESSAGE_TYPE`（否则报「无法找到自定义消息来源,请检查配置」），建好后仿 `ISDEFAULT='n'` 行补 `ECOLOGY_MESSAGE_CONFIG(userid=-1, enable='y', enabletray='y', hasdetail='n', detatilType='1')`。传接口的是对外 `typecode`（未必等于内部 `id`）。发送后先落 `ECOLOGY_MESSAGE_LOG`（`state=0` 待消费），由 OA 消费进程写入 `ECOLOGY_MESSAGE_INFO` 才在消息中心可见——若 LOG 有记录而 INFO 无，需 OA 管理员查消费任务是否存活。依赖 `rsa`（已在 requirements.txt） |
| 系统设置 | `GET /admin/login?tab=settings`、`POST /admin/change-token` | 修改后台口令：必须已登录且额外校验**旧口令**；新口令 ≥8 位、两次一致。写回 `.env` + 热更新进程内口令 + 轮换 `SECRET_KEY` → 全部旧会话签名失效；错误时复用统一外壳带红条提示（401/400/500） |
| 大盘数据 | `GET /admin/console/data` | 大盘 JSON（30 秒刷新比对用，非导航地址；登录守卫同页面），含 `services / totals24h / hourly / daily / errors / events / history / system / unacked`；`unacked` 为未确认告警数（`alerting=True` 且 `acked_at=0` 的服务数），侧栏「告警」页签的红点徽标 `#navAlertsBadge` 用它刷新（0 时隐藏，>99 显示 99+） |
| 大盘片段 | `GET /admin/login?tab=dash&frag=1` | 只返回 `#dashRoot` 内部 HTML（无外壳/无脚本），供 30 秒异步局部替换；守卫同页面，未登录仍给登录卡 |

守卫统一走 `auth_admin.is_admin_allowed()`（已登录 或 内网直通且未强制登录）：`GET /admin/login` 未通过时直接渲染登录卡；`/admin/console/data` 等机器接口走 `require_admin()` 302 回 `/admin/login?next=...`（回跳白名单只允许站内 `/admin/*`，防开放重定向）。

登录与业务共用**同一个口令** `EXIT_PERMIT_API_TOKEN`，不另建账号体系；校验用 `safe_compare()` 常量时间比较。登录失败限流为进程内滑动窗口（`EXIT_LOGIN_MAX_FAILS` / 窗口 / 锁定时长可调），口径与 `/metrics` 一样为进程内（多 worker 各锁各的，已知取舍）；登录/登出/改密追加写入独立审计文件 `logs/admin_auth.jsonl`，不混业务日志。内网免登默认保留：`EXIT_ADMIN_REQUIRE_LOGIN=0` 时内网 IP 直通、公网须登录；置 `1` 则全员强制登录。

> 未配 Token 时后台完全敞开（登录中心放行）。这是"内网 + 没人知道地址"的假设，别用在公网；正式使用请配非空 `EXIT_PERMIT_API_TOKEN`，并建议配 `EXIT_SECRET_KEY`（否则重启后旧会话全部失效、需重登）。

### 6.4 健康探活端点 —— `/healthz` 与 `/readyz`

给机器读的探活接口（systemd 对账、宝塔健康检查、负载均衡摘流都用它们），不进后台页面。

| 端点 | 含义 | 查库吗 | 200 条件 |
|---|---|---|---|
| `GET /healthz` | **存活**：进程活着 | 否 | 进程能响应即 200，响应含 `version`/`uptime_seconds`/`timestamp`，`status` 为 `ok`/`degraded`（`check_db_config()` 有问题时标 degraded） |
| `GET /readyz` | **就绪**：最近一轮探针测过且全绿 | 否，只读探针缓存 | `probe` 落盘结果（`logs/health.json`）在 `EXIT_PROBE_INTERVAL_SECONDS` 内且 `all_ok`；无缓存/缓存过期/任一探针红 → 503 `not_ready` |

`/readyz` 的设计要点：

- **只读缓存、永不触发查库**。库真挂时探活请求不该跟着堵在登录超时（默认 5s）上，否则探活本身就成了故障源。
- **判定 fail-closed**：首次部署还没有任何一轮探针结果时返回 503，运维跑一次 `python probe.py`（或打开 `/admin/login?tab=logs&probe=1` 强制复测）后转绿。若用 cron 每小时跑 `probe.py`，缓存自然保持新鲜。
- 响应带 `checked_at`、`db_ok`、`apis` 分流程布尔值，负载均衡摘流前能一眼看出是哪个流程挂了，不用再去翻后台页。

健康探针本身见 `probe.py`（跑四个 service 的真实查询函数，判据是接口能不能出数据，不是另写一套 SQL）。

---

## 7. 配置项清单

全部走环境变量，`config.py` 是唯一读取点。启动时 `check_db_config()` 会在**模块导入阶段**执行，密码缺失直接 `sys.exit(1)`（`EXIT_ALLOW_NO_DB_PASSWORD=1` 可临时跳过，仅用于排障）。

| 变量 | 默认 | 必填 | 说明 |
|---|---|---|---|
| `OA_DB_SERVER` | `192.168.70.65` | 是 | SQL Server 地址 |
| `OA_DB_PORT` | `1433` | | |
| `OA_DB_USER` | `oaflask` | 是 | **只读账号**，不要用 `sa`。见 7.1 |
| `OA_DB_PASSWORD` | **空** | **是** | 无默认值。空/占位符 → 启动即退出，避免误连或跑到 500 才发现 |
| `OA_DB_NAME` | `ecology` | | 泛微 OA 主库 |
| `OA_DB_CHARSET` | `cp936` | | 中文必须 cp936，改 utf8 通常乱码 |
| `EXIT_PERMIT_API_TOKEN` | 空 | 内网可空 | 非空即开启鉴权；**为空时启动会在 stderr 打警告** |
| `EXIT_SECRET_KEY` | 空 | 否 | 后台 session 签名密钥（登录中心会话）。空则每次启动随机 → 重启需重新登录后台；改 Token 时轮换它使旧会话失效 |
| `EXIT_ADMIN_REQUIRE_LOGIN` | `0` | 否 | `1` = 所有来源强制登录后台；默认 `0` = 内网 IP 免登直通、公网须登录 |
| `EXIT_ADMIN_SESSION_TTL_SECONDS` | `28800` | 否 | 普通登录会话有效期（秒），默认 8 小时 |
| `EXIT_ADMIN_REMEMBER_DAYS` | `7` | 否 | 「记住我」permanent 会话天数 |
| `EXIT_LOGIN_MAX_FAILS` | `5` | 否 | 同一 IP 在窗口内登录失败满此次数即锁定 |
| `EXIT_LOGIN_WINDOW_SECONDS` | `600` | 否 | 登录失败滑窗时长（秒） |
| `EXIT_LOGIN_LOCK_SECONDS` | `600` | 否 | 登录锁定持续时长（秒） |
| `EXIT_H5_HMAC_SECRET` | 空 | **必须留空** | 非空则 H5 URL 强制校验 `s` 签名。OA 自行拼路径不带 `s`，填了会导致全部扫码 403 |
| `EXIT_PAGE_TTL_SECONDS` | `0` | | `0` = 只签名不过期；正数 = 链接有效期（秒），超时 403。仅在密钥非空时生效 |
| `EXIT_CACHE_TTL_SECONDS` | `86400` | | **页面缓存新鲜度**。同时也是数据新鲜度上限，见第 5 章 |
| `EXIT_SPA_CACHE_KEEP_DAYS` | `30` | | 历史单页保留天数（P1-3）：mtime 超过 N 天的 `data/www/spa/**/*.html` 可在大盘服务卡点「清理过期（>N 天）」删掉；`0` = 不清理。清理只删顶格 `*.html`，不递归、不碰子目录 |
| `EXIT_PUBLIC_BASE_URL` | 空 | 否 | 填了则 `url` 返回绝对地址，OA 不用再拼域名 |
| `EXIT_CORS_ORIGINS` | `http://192.168.70.66` | 否 | 逗号分隔白名单。**留空不是"不开 CORS"，而是回落到这个内网默认值** |
| `EXIT_CORS_REFLECT_ANY` | `0` | | ⚠ 仅调试。置 1 反射任意 Origin，等于全开 |
| `EXIT_PROXY_FIX_COUNT` | `0` | 否 | Nginx 后必须填 1，否则日志 IP 全是 127.0.0.1 |
| `EXIT_DEV_HOST` | `127.0.0.1` | 否 | 仅 `app.run()` 用。默认只绑本机；要给手机调试才设 `0.0.0.0` |
| `EXIT_DEV_PORT` | `5000` | | 仅 `app.run()` 用 |
| `LOG_MAX_BYTES` | `20971520` | | 单文件 20MB 触发轮转 |
| `LOG_KEEP_COUNT` | `10` | | 轮转文件保留数 |
| `LOG_LEVEL` | `INFO` | | stderr 日志级别。排障临时设 `DEBUG`，稳定后回 `INFO` |
| `MAX_CONTENT_LENGTH` | `33554432` | | 单次请求体上限 32MB，环境变量名 `EXIT_MAX_CONTENT_LENGTH`。超出返回 413(JSON) |
| `SPA_ROOT_DIR` | `./data/www/spa` | 否 | 产物根目录，容器化时改这个 |
| `OA_DB_LOGIN_TIMEOUT` | `5` | | 登录超时（秒）。过大只会拖慢探活与故障定位 |
| `OA_DB_TIMEOUT` | `10` | | 单条查询超时（秒） |
| `APP_VERSION` | `1.0.0` | | `/healthz` 与 `/readyz` 暴露的版本号，部署新版时改这里方便核对线上版本 |
| `EXIT_PROBE_INTERVAL_SECONDS` | `3600` | | 探针结果有效期（秒）。同时决定 `/readyz` 认多旧的缓存（见 6.4） |

**生产至少设这三项**：`OA_DB_PASSWORD`、`EXIT_PERMIT_API_TOKEN`、`EXIT_PROXY_FIX_COUNT=1`。

> `EXIT_H5_HMAC_SECRET` **不要设**。OA 自行拼 `/spa/H5/{目录}/{单号}.html`，地址不带签名参数，设了就是全站 403。

**三个容易踩的默认值**：

1. `EXIT_CORS_ORIGINS` 留空 ≠ 无 CORS。它回落成 `http://192.168.70.66`。OA 换了地址而这里没改，浏览器会报 CORS 错，日志里会出现 `CORS 未放行 Origin=http://xxx`，把那串原样填进来即可。
2. `EXIT_DEV_HOST` 默认 `127.0.0.1`（仅本机）。要给同网段手机调页面，得显式设 `0.0.0.0` —— 此时如果 `EXIT_PERMIT_API_TOKEN` 还是空，等于把未鉴权接口暴露给整个网段。
3. `EXIT_PERMIT_API_TOKEN` 留空 = build 接口与后台 `/admin/login` 全部不校验鉴权。启动时 stderr 会打一行警告，内网可接受、公网等于裸奔 —— 这行警告就是用来逼你看见它的，千万别当噪音关掉。

### 7.1 数据库账号必须是只读账号

本服务对数据库**只做 SELECT**，没有任何写操作。用 `sa` 跑等于把整个 ecology 库的写权限挂在一个 Web 接口上 —— 一旦 `%s` 参数化有疏漏，或哪天有人加了一句 `UPDATE`，后果不可逆。

生产用只读账号 `oaflask`。建号与授权（在 SQL Server 上执行一次）：

```sql
-- 登录名（混合验证模式）
CREATE LOGIN oaflask WITH PASSWORD = '改成你的密码', CHECK_POLICY = OFF;
GO
USE ecology;
GO
CREATE USER oaflask FOR LOGIN oaflask;
GO
-- 只给 SELECT，不给 db_datareader（那会连系统视图一起放开）
GRANT SELECT ON dbo.formtable_main_719     TO oaflask;
GRANT SELECT ON dbo.formtable_main_719_dt1 TO oaflask;
GRANT SELECT ON dbo.formtable_main_720     TO oaflask;
GRANT SELECT ON dbo.formtable_main_720_dt1 TO oaflask;
GRANT SELECT ON dbo.formtable_main_724     TO oaflask;
GRANT SELECT ON dbo.formtable_main_724_dt1 TO oaflask;
GRANT SELECT ON dbo.formtable_main_726     TO oaflask;
GRANT SELECT ON dbo.formtable_main_726_dt1 TO oaflask;
GRANT SELECT ON dbo.workflow_requestbase   TO oaflask;
GRANT SELECT ON dbo.workflow_requestlog    TO oaflask;
GRANT SELECT ON dbo.workflow_nodebase      TO oaflask;
GRANT SELECT ON dbo.workflow_bill          TO oaflask;
GRANT SELECT ON dbo.workflow_billfield     TO oaflask;
GRANT SELECT ON dbo.workflow_selectitem    TO oaflask;
GRANT SELECT ON dbo.hrmresource            TO oaflask;
GRANT SELECT ON dbo.hrmdepartment          TO oaflask;
GRANT SELECT ON dbo.hrmsubcompany          TO oaflask;
GO
```

**新增单据流程时，必须同步补该表的 `GRANT SELECT`**。漏了会得到 `DbError("<tag>.main")` → 503，日志里 SQL Server 报 `SELECT permission denied` —— 这个错是权限问题，不是密码问题，别去改 `.env`。

改完账号先跑 `python db_check.py`，它会登录后实测 `workflow_requestbase` 和 `hrmresource` 两张表（其余表由接口调用时暴露）。

---

## 8. 数据契约

### 8.1 公共骨架

四个 `query_doc_bundle_*` 返回同一套骨架，只有业务字段随流程不同。模板只认这些键。

**入参**：签名是 `query_doc_bundle_*(requestid)`，内部第一行就是 `req_id = int(requestid)`。传 `str`/`int` 都行，传 `None`、`"abc"`、`"1 OR 1=1"` 会直接抛 `ValueError`（在路由层已被 `is_valid_request_id()` 挡掉，到不了这里）。返回值里的 `requestid` 仍然是**字符串**，因为 OA 侧按字符串处理。

```jsonc
{
  "requestid": "353228",          // 流程实例 ID
  "type": "OUT",                  // OUT | LSCC | INT
  "typeName": "出门证",            // 页面标题用
  "no": "ZBCZ-2026-0001",         // 流程编号（lcbh）
  "status": "已审批",              // 流程状态文案，见 8.3
  "statusLevel": "ok",            // ok | warn | bad，模板按它决定横幅颜色
  "items": [],                    // 物资明细，见 8.2
  "flowLogs": [],                 // 审批流转，见 8.4
  "snapshotAt": "2026-12-04 10:54:13"
}
```

各流程的额外字段：

| 流程 | 额外键 |
|---|---|
| 719 / 726 | `plateNo`、`applyDate`、`fields[]`（10 项中文键值对：流程编号/申请单位/申请部门/申请人/申请日期/客户名称/物资出厂理由/销售合同号/车牌号码/备注） |
| 720 | `cclx`（出厂类型，下拉已翻译）、`sqdw`、`sqbm`、`sqr`、`sqrq`、`yjfcsj`（预计出厂时间）、`plate`、`bz`、`reason` |
| 724 | `sqdw`、`sqbm`、`sqr`、`sqrq`、`plate`、`recvUnit`（接收单位）、`reason`、`bz` |

`token`（页面核验码）不在 `query_doc_bundle_*` 的返回值里 —— 它由 `make_h5_builder()` 在渲染时注入（值 = `data_hash`，724 模板显示前 12 位）。这样它不参与指纹计算。

### 8.2 明细 `items[]`

| 流程 | 键 | 来源字段 |
|---|---|---|
| 719 / 726 | `no, name, spec, unit, qty, price, amount, remark` | `wzmc, ggxh, dw, sl, djy, jey, bz` |
| 720 | `no, name, unit, qty, note` | `wzmcjgg, dw, sl, bz` |
| 724 | `no, name, qty, note` | `wzmcjgg, sl, bz` |

`no` 是**前端渲染用的序号**，由 `enumerate(..., start=1)` 生成，不是数据库 id。所有值都经 `text()` 转成字符串（`0` 保留为 `"0"`）。

### 8.3 流程状态映射

`db.query_flow_status()` 按 `workflow_requestbase.currentnodetype` 映射：

| 值 | 文案 | statusLevel | 含义 |
|---|---|---|---|
| `0` | 待提交 | warn | 草稿，未提交 |
| `1` | 审批中 | warn | 流转中 |
| `2` | 已退回 | bad | 被退回 |
| `3` | 已审批 | ok | 已归档 |
| 其他 | 状态未知 | bad | 未知态，按不可信处理 |
| `deleted=1` | 已作废 | bad | 优先于以上判断 |
| 查不到流程记录 | 流程不存在 | bad | |

设计原则：**门卫扫的是纸面单，未归档的单子绝不能显示成"已审批"**，否则等于放行未批物资。所以未知态一律 `bad`，颜色判据是 `statusLevel` 而不是文案比对。

### 8.4 流转 `flowLogs[]`

```jsonc
{
  "node": "部门负责人",        // workflow_nodebase.nodename
  "actor": "孙磊",            // hrmresource.lastname；id<3 → 系统管理员
  "action": "批准",            // logtype 翻译，见下
  "time": "2026-12-03 09:20",
  "remark": "同意",            // 已剥 HTML 标签、<br> 转换行、多行用「；」连接
  "state": "done"
}
```

`logtype` 翻译表（`db.py::LOGTYPE_TEXT`）：`0`批准 `1`保存 `2`提交 `3`退回 `4`重新打开 `5`删除 `6`激活 `7`转发 `9`批注 `a`意见征询 `b`转办 `e`强制收回 `i`干预 `t`自动流转。

### 8.5 字段解析器（`db.py`）

| 函数 | 输入 | 查不到时 |
|---|---|---|
| `resolve_user_name` | `hrmresource.id` | `未知人员(123)`；id<3 → `系统管理员` |
| `resolve_org_name(cursor, val, "company")` | `hrmsubcompany.id` | 原样返回数字 |
| `resolve_org_name(cursor, val, "dept")` | `hrmdepartment.id` | 原样返回数字 |
| `resolve_select_label` | 下拉值 | 原样返回原值 |

⚠️ **`kind` 必须按 `workflow_billfield.type` 定，不能"两张表都试一遍"**。同一个 id 在 `hrmdepartment` 和 `hrmsubcompany` 里可能同时存在但指向不同对象 —— 真实踩过：`id=13` 在部门表是「风控法务部」、在单位表是「精工复合材料有限公司」，724 的 `jsdw`（type=194 单位浏览按钮）曾被错误解析成部门名。

⚠️ **这些解析器有静默兜底**：查不到不抛异常、不告警，退回 `未知人员(N)` 或原始数字。数据"看着有值"其实是脏的。排障时看到 `未知人员(N)` 就该去查 `hrmresource`。

### 8.6 依赖的 OA 系统表

| 表 | 用途 |
|---|---|
| `formtable_main_{719,720,724,726}` + `_dt1` | 单据主表 / 物资明细 |
| `workflow_requestbase` | 流程态（`currentnodetype`、`deleted`） |
| `workflow_requestlog` | 审批流转记录 |
| `workflow_nodebase` | 节点名称 |
| `workflow_bill` + `workflow_billfield` + `workflow_selectitem` | 下拉选项值 → 中文标签 |
| `hrmresource` | 人员姓名 |
| `hrmsubcompany` / `hrmdepartment` | 单位 / 部门名称 |

所有 SQL 参数化 `%s`，表名/字段名为常量，无字符串拼接。

这 17 张表就是只读账号需要 `GRANT SELECT` 的全部范围（清单见 7.1）。新增流程时这里是第一处要改的地方 —— 少一张表的权限，接口一上线就是 503。

---

## 9. 模板机制

### 9.1 唯一占位

四个模板里都有一行**字面完全一致**的占位：

```html
<script type="application/json" id="doc-data">null</script>
```

`common.DATA_ISLAND_PLACEHOLDER` 就是这个字符串。`make_h5_builder()` 做三件事：

1. `json.dumps(doc, ensure_ascii=False)` 并把 `</` 转成 `<\/`（防 `</script>` 提前闭合）
2. 把占位整段替换成真实数据岛
3. 若 `data_hash` 非空，在文件最前面加 `<!-- DATA_HASH: xxx -->`

模板缺这个占位 → 直接 `RuntimeError`，不会静默输出空页。

### 9.2 为什么用数据岛，不拼 HTML 字符串

**防存储型 XSS**。单据备注是用户可填的，如果有人写 `<script>alert(1)</script>`：

- 拼字符串方案：直接进 DOM，执行。
- 数据岛方案：它只是 JSON 字符串里的字符。前端用 `JSON.parse(document.getElementById("doc-data").textContent)` 读取，再用 `textContent` 赋值，永远不会被当 HTML 解析。

719 早期用的是 `window.__DOC_DATA__ = {...}` 内联写法，备注含 `</script>` 时会截断页面，已一并改掉。

### 9.3 前端读取方式

四个模板都有同一个函数：

```js
function readDoc() {
  var txt = document.getElementById("doc-data").textContent;
  ...return JSON.parse(txt);
}
```

值是 `null`（占位未替换）时返回空对象，页面不崩。

### 9.4 改页面

| 想改什么 | 改哪里 | 要不要重启 |
|---|---|---|
| 样式 / 文案 / 布局 | `templates/*.html` | 不用。模板每次生成现读 |
| 加/改字段 | `services/<流程>.py` 的 `query_doc_bundle_*` + 模板里的渲染函数 | 要（Python 变了） |
| 数据岛占位 | 别动。各模板必须是同一字面值 | — |

**改完必须清旧页**，否则 TTL 内返回的还是旧 HTML：

```bash
rm -f /www/wwwroot/OA-Flask/data/www/spa/H5/*/*.html
```

### 9.5 模板里的禁止项

- **不允许 `{{` 和 `}}`**：那是 f-string 转型遗留的双写大括号，会让 CSS 失效。`selftest.py` 的 `[6b]` 段会拦。（旧日志页登录常量曾因这个原因样式全丢，已修并加了同类检查。）
- **service 里不允许出现 `<style>`**：`[6b]` 段检查。

---

## 10. 安全边界

| 面 | 现状 | 备注 |
|---|---|---|
| 接口鉴权 | `EXIT_PERMIT_API_TOKEN` + `safe_compare`（UTF-8 字节 + 常量时间） | 防时序攻击。**不能直接用 `hmac.compare_digest`** —— 它对 str 只接受 ASCII，一个中文 Token 头就抛 `TypeError` 刷 500 |
| 请求体炸弹 | `MAX_CONTENT_LENGTH` = 32MB | 不加这行，`get_data()` 会把整个 body 读进内存。超限 413(JSON) |
| 路径穿越 | `requestid` 白名单（纯数字 ≤18 位 ≤ int 上限）；`/spa` 白名单正则 | 双层独立校验 |
| 参数类型混淆 | `is_valid_request_id()` 拒绝非 str（含 `None`、`int`），再 `int()` 转换 | 挡在 SQL 之前，异常不进数据库 |
| 数据库权限 | 只读账号，仅 17 张表 `SELECT` | 见 7.1。无写权限，改不出数据 |
| H5 链接泄露 | 默认无签名，知道 URL 即可看 | 纯内网接受。校验代码保留，OA 改为原样存 url 后可启用 |
| H5 浏览器缓存 | `no-store, must-revalidate` | 单据可能作废，不能让手机缓存 |
| CORS | 白名单精确匹配，默认 `http://192.168.70.66` | 未命中的 Origin 不输出头，并打日志提示 |
| 危险开关 | `EXIT_CORS_REFLECT_ANY=1` 反射任意 Origin | **生产必须为 0** |
| 存储型 XSS | 数据岛 + `textContent` | 见 9.2 |
| SQL 注入 | 全部参数化 `%s`；表名字段名是常量 | 无拼接 |
| 数据库密码 | 仅环境变量/.env，不入仓 | `.gitignore` 排除 `.env` |
| 响应头 | `X-Content-Type-Options: nosniff` | |
| 错误信息 | 500 只回类型名 | 栈进 logger，不外泄表名/路径 |
| SSRF | 单据接口无 URL 入参、无主动外连 | 出站请求只有 SQL Server 连接（目标由 `.env` 配置），不接受用户提供的地址 |

**已知的薄弱点，如实记录**：

- 后台 `/admin/login` 与 build 接口共用同一个 Token。能看日志的人也能生成单据页。
- Token 走 HTTP 明文头。内网可接受；跨网段建议套 HTTPS。
- H5 链接无签名（`EXIT_H5_HMAC_SECRET` 被故意留空，因为 OA 自行拼路径）。任何拿到 URL 的人都能查看该单据（含客户名称、合同号），且可把链接转发给别人。单号是连续整数，但遍历需要知道确切路径形状。要收紧只有一条路：OA 改为原样存储 build 接口返回的 `url`，然后填密钥。
- session cookie 是 `HttpOnly` + `SameSite=Lax`，但没有 `Secure` 标志。HTTPS 部署时应补。

---

## 11. 部署、运维与排障

### 11.1 本地开发

```bash
pip install -r requirements.txt
cp .env.example .env          # 填 OA_DB_PASSWORD
python db_check.py            # 配置 / 端口 / 认证 / 目标库四步逐项验证
python selftest.py            # 680 项逻辑自检，不连库（签名/缓存/取参/模板注入/CORS/错误码/健康端点）
python app.py                 # 默认 127.0.0.1:5000（仅本机）；要让同网段手机访问才设 EXIT_DEV_HOST=0.0.0.0
```

> 本项目本地用 Python 3.9（`D:/Python/python.exe`），不建 venv。`gunicorn` 只装在生产（要求 Python ≥3.10）。

### 11.2 生产

```bash
venv/bin/gunicorn --bind 127.0.0.1:5000 --workers 2 --timeout 30 app:app
# 或 ./start.sh（封装了同样参数 + 目录预创建 + venv/​.env 检查）
```

完整 Ubuntu + 宝塔步骤见 [`DEPLOY_UBUNTU.md`](DEPLOY_UBUNTU.md)。

### 11.3 日志

- 位置：`logs/api_access.jsonl`，一行一个 JSON，UTF-8，中文不转义。
- 轮转：超 `LOG_MAX_BYTES`（默认 20MB）改名为 `api_access_{ts}.jsonl`，只留最近 `LOG_KEEP_COUNT`（默认 10）个。
- 查看：`/admin/login?tab=logs`（带筛选与统计），或直接 `grep`。
- 只读文件尾部：日志页签用 `deque(maxlen=limit*4)` 扫尾部再倒序，看不到很久以前的记录 —— 历史请直接 grep。

**两套日志分工**（排障时别只看一边）：

| 输出 | 内容 | 谁消费 |
|---|---|---|
| `logs/api_access.jsonl` | 业务事件：谁在什么时候调了哪个单号、结果如何、耗时多少 | `/admin/login?tab=logs` 页面、grep 溯源 |
| stderr（gunicorn/systemd 收走） | 异常堆栈、SQL 失败、CORS 未放行、启动警告 | `journalctl -u oa-flask`、`tail log/*.err` |

stderr 用的是统一格式 `%(asctime)s %(levelname)-7s %(name)s - %(message)s`，形如：

```
2026-12-04 10:54:13 ERROR   db - SQL 执行失败 stage=724.main err=(18456, b'Login failed')
2026-12-04 10:54:13 ERROR   routes.permit_api - build 失败 stage=724.main ...
```

`%(name)s` 直接告诉你是哪个模块 —— 这是快速定位的关键。之前没有 `basicConfig`，异常走 Python 的 lastResort handler，只有裸消息、没有时间戳和模块名。

### 11.4 错误分级：靠 `DbError.stage` 一步定位

出现异常时，先看 HTTP 码，再看 `stage`，不要一上来就翻代码。

| 现象 | 含义 | 第一步查 |
|---|---|---|
| 400 | 单号不合法，**没碰数据库** | 响应体 `received{}`，看 OA 到底传了什么 |
| 413 | 请求体超 32MB 上限 | 正常单据请求只有几百字节。这么大的 body 通常是把图片/附件误 POST 到这个接口了 |
| 404 | 走了数据库，但查不到这单 | 单号对不对（是流程实例 ID 不是流程编号）、`deleted` 是否为 1 |
| 503 + `stage=connect` | 连不上 SQL Server | 密码/账号/端口/防火墙。跑 `python db_check.py` |
| 503 + `stage=*.*`（如 `724.main`） | 连上了，但这条 SQL 失败 | 该阶段涉及的**表和字段**：权限？字段被 OA 改名了？见 7.1 |
| 503 + `stage=flow.status` / `flow.logs` | 主表和明细都成功了，卡在流程信息 | `workflow_requestbase` / `workflow_requestlog` 的权限或结构 |
| 500 | 与数据库无关：渲染、模板、代码 bug | stderr 里的堆栈 |

`stage` 的命名规则是 `<流程>.<阶段>`：

| stage 取值 | 对应查询 |
|---|---|
| `connect` | `get_db_connection()` 建立连接 |
| `719.main` / `720.main` / `724.main` / `726.main` | 主表 `formtable_main_<tag>` |
| `719.detail` / `720.detail` / `724.detail` / `726.detail` | 明细表 `_dt1` |
| `flow.status` | `db.query_flow_status()` → `workflow_requestbase` |
| `flow.logs` | `db.query_flow_logs()` → `workflow_requestlog` + `workflow_nodebase` |

`stage` 同时出现在三个地方，任选一个都好定位：

1. 响应体 `{"code":503,"stage":"724.main","msg":"..."}` —— OA 侧日志直接能看
2. `api_access.jsonl` 的 `error_stage` 字段 —— `grep -o '"error_stage":"[^"]*"' logs/api_access.jsonl | sort | uniq -c` 一眼看出哪一步最容易挂
3. 日志页签（`/admin/login?tab=logs`）的「说明与异常」列，`stage` 标红显示

### 11.5 排障表

| 现象 | 先查什么 |
|---|---|
| 启动即退出，提示 `OA_DB_PASSWORD ...` | 正常保护。编辑 `.env` 填真实密码；`.env` 需在项目根目录、值不带引号、`=` 后无空格 |
| **18456 登录失败** | 跑 `python db_check.py`。按 State：8/5=密码错、7=账号禁用、11=登录名不存在、38=无权访问该库。再确认账号已启用、服务器为混合验证模式 |
| **账号对但 SELECT 被拒** | 只读账号漏授权。按 7.1 的 `GRANT SELECT` 清单补该表，重启服务不需要 |
| **20002 TDS 连接失败** | 网络/端口层。查 SQL Server 服务、TCP/IP 协议是否启用、防火墙 1433 |
| 接口 401 | `EXIT_PERMIT_API_TOKEN` 两边是否一致；`X-Api-Token` 头拼写 |
| 接口 404 | 该流程是否真的归档了；`requestid` 是不是**流程实例 ID**（不是流程编号）；`deleted` 是否被置 1 |
| 接口 503 | 看响应体 `stage`：`connect` 是连不上库；`<流程>.main/.detail` 是权限或字段被改；`flow.*` 是流程表。详见 11.4 |
| 接口 400 | 响应体 `received{}` 里直接看 OA 到底传了什么；字段名兼容性见 4 章第 3 步 |
| 门卫扫到 403 | 检查 `EXIT_H5_HMAC_SECRET` 是否被误填 —— OA 拼的地址不带 `?s=`，填了密钥必然 403。必须留空 |
| 门卫扫到空白页 | 查 `.tmp` 残留；查该 html 是否有 `DATA_HASH` 注释；查模板是否缺数据岛占位 |
| **改了 OA 数据但页面不变** | **正常**。TTL 内不查库（见第 5 章）。删掉那张 html，或调小 `EXIT_CACHE_TTL_SECONDS` |
| 中文乱码 | `OA_DB_CHARSET` 必须 `cp936` |
| 日志 IP 全是 127.0.0.1 | `EXIT_PROXY_FIX_COUNT` 没设成 1 |
| 浏览器报 CORS 错 | 日志里找 `CORS 未放行 Origin=...`，原样填进 `EXIT_CORS_ORIGINS` 后重启 |
| 后台登录页样式全丢 | 已修（旧日志页的 `{{ }}`）。如再出现，检查 `console_admin._CSS` 是否被误写成双大括号 |
| 页面显示「—」而数据是 0 | 有人用了 `str(v or "").strip()`，改回 `text(v)` |

### 11.6 应急操作

```bash
# 单张单据强制重生成
rm /www/wwwroot/OA-Flask/data/www/spa/H5/exit/353228.html

# 全量重建（门卫正在扫的页面会短暂 404，慎用，建议低峰期）
rm -f /www/wwwroot/OA-Flask/data/www/spa/H5/*/*.html

# 现场诊断（端口/进程/配置/日志一次看全）
bash fix_online.sh

# 重启并自证
bash reload.sh
```

### 11.7 上线前自检

```bash
python selftest.py                    # 期望：全部通过（680 项）

# 真实单号生成
curl -s -X POST http://127.0.0.1:5000/api/exit-permit/build-by-req \
  -H "Content-Type: application/json" -H "X-Api-Token: $TOKEN" \
  -d '{"requestid":"354583"}' | python -m json.tool

# 404：不存在的单号
curl -s -o /dev/null -w '%{http_code}\n' -X POST \
  http://127.0.0.1:5000/api/exit-permit/build-by-req \
  -H "X-Api-Token: $TOKEN" -d '{"requestid":"999999999"}'

# 401：不带 Token
curl -s -o /dev/null -w '%{http_code}\n' -X POST \
  http://127.0.0.1:5000/api/exit-permit/build-by-req -d '{"requestid":"1"}'

# 幂等：连打两次，第二次 action 应为 read_existing
# 蓝图在浏览器打开 /admin/login?tab=logs（配了 Token 会先要求登录），确认能看到上面几条
```

---

## 12. 已知限制与短板

按"会不会让人做错事"排序。

### 12.1 状态粒度只到「流程态」，不是「单据态」

`currentnodetype` 反映的是流程走到哪，不是这张纸能不能放行。残留问题：

- **没有超期判定**。出门证的有效期字段不在 `workflow_requestbase`，尚未接入，所以"已超期"分支永远不会触发。
- 若有人用"强制归档"处理，页面同样显示绿色「已审批」。
- 已生成的旧缓存页（TTL 内）里仍是旧结论。改完代码要清 `data/www/spa/H5/*/`。

**业务要另行兜底**：门卫看到绿色只代表"流程已归档"，不代表"这张纸今天有效"。

### 12.2 缓存 TTL = 数据新鲜度上限

见第 5 章。TTL 内改数据页面不变，是设计而非缺陷。要求实时可见就调小 TTL 或清缓存。

### 12.3 `724.xgfj`（相关附件）未接入

附件是 fileid 列表，页面无法直接展示 —— OA 的附件要经过鉴权的下载接口才能取。需要另做一个下载代理，目前没做。页面上不显示附件，不等于单据没有附件。

### 12.4 已下线能力：`/api/ai-detect`

早期试验的 AI 图片取证接口（C2PA / GB 45438-2025 元数据取证）已下线，代码（`routes/ai_probe_api.py`、`services/ai_probe.py`）与注册（`app.py`）一并删除。本服务只做单据核验一件事——这条写在限制里，是为了防止后来有人在文档里又把它当成「附带能力」复活。

### 12.5 其他

| 限制 | 说明 |
|---|---|
| 指纹是 MD5 | 仅变更检测，非安全用途，无需升级 |
| 无锁并发 | 同一单据并发会多查几次库，`os.replace` 保证最终一致 |
| 无队列、无重试 | build 失败就是失败，由 OA 侧决定是否重试 |
| 日志页签只见最近 200 条 | `deque(maxlen=limit*4)` 只扫文件尾部，历史请 grep jsonl |
| 产物仅手动清理 | `data/www/spa/` 会累积历史单页（单页约 12–17KB，10 万张约 1.5GB）。后台提供「清理过期（>N 天）」手动按钮（`POST /admin/cache/clean_expired`，阈值 `EXIT_SPA_CACHE_KEEP_DAYS`，默认 30 天，带审计），不做定时自动清理；大盘/服务目录/设置页可看各流程产物占用 |
| 加新单据 | 补一个 `templates/xxx.html`（含数据岛占位）+ 一个 `services/xxx.py`（照抄 724，改表名与字段）+ `flows.py` 加一行 `FlowDefinition` + `config.py` 输出目录常量。不要试图抽象成配置驱动的通用引擎 —— 各流程的字段差异已经证明，硬抽象比复制更难改 |
