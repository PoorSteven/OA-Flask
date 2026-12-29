# 单页路径与访问地址说明

本文对应代码：`config.py`（目录/前缀常量）、`flows.py`（流程注册表）、`services/common.py`（出页与签名）、`routes/permit_api.py`（build 接口与 `/spa` 静态门禁）。文中数值为当前仓库默认值；生产以实际 `.env` 为准。

---

## 1. 两层路径模型

生成一张单页分「落盘」和「访问」两件事，两者由同一条注册表声明推导，不会各写一份：

```
注册表（flows.py）
  ├─ output_dir  ──►  磁盘：${SPA_ROOT_DIR}/H5/<dir>/<单号>.html
  └─ url_prefix  ──►  地址：/spa/H5/<dir>/<单号>.html  （可被 EXIT_PUBLIC_BASE_URL 补成绝对地址）
```

`dir` 就是 `url_prefix` 的最后一段（`FlowDefinition.dir_name`），`build` 路由的 SPA 白名单正则 `_SPA_RE` 也按它自动生成，所以注册表里加一行，路径、地址、鉴权白名单三处同时生效。

**单号定义**：`<单号>` = 请求参数 `requestid`（兼容 `requestId` / `request_id` / `requestNo`），必须为纯数字、1~18 位、在 int 范围内；非法值在进库前就被 400 拦掉，不会产生文件。

---

## 2. 各流程对照表

| 流程 | tag | 表 | build 接口 | 磁盘目录（默认） | 访问地址前缀 | 模板 |
|---|---|---|---|---|---|---|
| 出门证 | 719 | `formtable_main_719` | `/api/exit-permit/build-by-req` | `data/www/spa/H5/exit` | `/spa/H5/exit` | `exit_719.html` |
| 物资临时出厂凭单 | 720 | `formtable_main_720` | `/api/temp-exit-permit/build-by-req` | `data/www/spa/H5/temp-exit` | `/spa/H5/temp-exit` | `temp_exit_720.html` |
| 内部物资出门证 | 724 | `formtable_main_724` | `/api/internal-exit-permit/build-by-req` | `data/www/spa/H5/internal-exit` | `/spa/H5/internal-exit` | `internal_exit.html` |
| **测试流程** | **726** | `formtable_main_726` | **`/api/test-exit-permit/build-by-req`** | **`data/www/spa/H5/test-exit`** | **`/spa/H5/test-exit`** | `test_exit_726.html` |

---

## 3. 726 测试流程（毕业演示用）

| 项 | 值 |
|---|---|
| 接口 | `POST` / `GET` / `OPTIONS` `/api/test-exit-permit/build-by-req` |
| 请求头 | `X-Api-Token: <EXIT_PERMIT_API_TOKEN>` |
| 请求体（JSON） | `{"requestid": "770001"}`（也接受表单、query string、XML/纯文本里的 requestid） |
| 磁盘文件 | `E:\PythonProject\OA-Flask\data\www\spa\H5\test-exit\770001.html`（本机示例；生产为 `/www/wwwroot/OA-Flask/data/www/spa/H5/test-exit/770001.html`） |
| 相对访问地址 | `/spa/H5/test-exit/770001.html` |
| 绝对访问地址（当前 `.env`） | `http://192.168.65.225:5000/spa/H5/test-exit/770001.html` |
| 配置常量 | `TEST_EXIT_OUTPUT_DIR` / `TEST_EXIT_PUBLIC_URL_PREFIX`（`config.py`） |
| 模板 | `templates/test_exit_726.html`（测试版，带「（测试版）」徽章与 `?state=void|verified|expired`、`?empty=1` 演示参数） |

接口成功返回体（200）关键字段：

```json
{
  "code": 200,
  "msg": "本地单页不存在，已生成新版本并读取",
  "action": "overwrite_and_read",
  "fileExists": false,
  "requestid": "770001",
  "hash": "…",
  "file": "E:/PythonProject/OA-Flask/data/www/spa/H5/test-exit/770001.html",
  "url": "http://192.168.65.225:5000/spa/H5/test-exit/770001.html",
  "htmlLength": 18500
}
```

`url` 就是可直接给二维码使用的地址；`file` 是实际落盘位置，接口返回时文件必然已经存在。

---

## 4. 地址的组成规则

由 `services/common.py::make_page_url` 拼接，按 `.env` 三段开关决定形态：

1. 基础部分：`{url_prefix}/{单号}.html`。
2. 配了 `EXIT_H5_HMAC_SECRET` 则追加 `?s=<签名>`；若 `EXIT_PAGE_TTL_SECONDS > 0`，再带 `e=<过期时间戳>`，形如 `?e=<ts>&s=<sig>`。
3. 配了 `EXIT_PUBLIC_BASE_URL` 则拼成绝对地址，否则返回相对路径，由 OA 侧自己拼域名。

**当前 .env 状态**：`EXIT_H5_HMAC_SECRET` 留空（不签名）、`EXIT_PAGE_TTL_SECONDS=0`（不过期）、`EXIT_PUBLIC_BASE_URL=http://192.168.65.225:5000`（返回绝对地址）。也就是当前访问地址就是上表那一行裸 URL，可直接扫码。

---

## 5. 磁盘路径的根目录

- 根目录：`SPA_ROOT_DIR`，默认 `BASE_DIR/data/www/spa`，应用环境变量 `SPA_ROOT_DIR` 可覆盖。
- 目录不存在时按需创建：`build` 出页前 `os.makedirs(output_dir, exist_ok=True)`；启动自检 `flows.validate_registry()` 也会检查并创建；`start.sh` 预建四个目录（含 `H5/test-exit`）。
- 写入方式：临时文件 + `os.replace` 原子替换，并发读永远读到完整文件。
- 缓存：每次 build 请求都先查库算指纹。文件存在、mtime 在 `EXIT_CACHE_TTL_SECONDS`（默认 86400 秒）内、且旧指纹 == 新指纹 → 直接读缓存，返回 `action=read_existing`；指纹不一致（审批流转/表单修改）立即重渲染覆盖，不等 TTL；超 TTL 也强制重渲染。数据库不可用抛 `DbError`（503），已落盘的静态页仍可经 `/spa/` 直接访问。

---

## 6. 访问门禁

对外访问走 `GET /spa/<path>`，规则：

- 只放行 `H5/<注册表目录>/<纯数字>.html`，即 `_SPA_RE = ^H5/(exit|temp-exit|internal-exit|test-exit)/(\d+)\.html$`（目录按长度降序拼，`temp-exit` 不会被 `exit` 抢先匹配）。
- 不在白名单形状的路径（如 `H5/evil/1.html`、含 `../`、非数字文件名）一律 403。
- 配了 `EXIT_H5_HMAC_SECRET` 后必须带合法 `s`（且过期时间内），否则 403，原因会写在响应 `msg` 里（缺少签名 / 签名校验失败 / 链接已过期）。
- 响应头 `Cache-Control: private, no-store, must-revalidate`，扫码每次都回源校验。

---

## 7. 逐项自查清单

| 检查 | 期望 |
|---|---|
| `python -c "from config import TEST_EXIT_OUTPUT_DIR as d; print(d)"` | 输出 726 磁盘目录，且目录存在 |
| `POST /api/test-exit-permit/build-by-req` 带正确 token 与 `{"requestid":"<单号>"}` | 200，`url` 以 `/spa/H5/test-exit/` 结尾 |
| 返回的 `file` 路径 | 文件存在且 `<单号>.html` |
| 浏览器打开 `url` | 正常出页（若配了签名则 URL 自带 `?s=`） |
| 访问 `/spa/H5/test-exit/abc.html` 或 `/spa/H5/evil/1.html` | 403 |

---

## 8. 与其他流程的关系

726 只是注册表多一行：接口路径、输出目录、URL 前缀、模板独立，其余（鉴权、单号校验、缓存、原子写盘、签名、日志、告警、后台卡片、日志筛选、巡检项、探针）全部与 719/720/724 共用同一条 `handle_build_route` 流水线。演示时只测 726 的单据数据请求，即可验证这条公共链路的请求逻辑；唯一 726 与其它流程不同的点是表单内容与表名。
