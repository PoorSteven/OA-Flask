# Ubuntu + 宝塔 部署说明

目标：Python 3.11 + gunicorn + Nginx 反代，服务只监听 `127.0.0.1:5000`，由 Nginx 对外。
环境基线：Ubuntu 20.04（glibc 2.31）。

> 架构原理不在这里，见 [`MANUAL.md`](MANUAL.md)。

---

## 一、Python 版本：推荐 3.11，最低 3.9

**唯一硬约束来自 pymssql。**

| 依赖 | `Requires-Python` | 结论 |
|---|---|---|
| `pymssql==2.4.6` | `>=3.9` | **唯一卡版本的一项**，3.8 及以下装不上 |
| `gunicorn==23.0.0` | `>=3.7` | 无约束 |
| `Flask==2.3.2` | `>=3.8` | 无约束 |

代码本身不用 3.10+ 语法（无 `match`、无 `X | None` 注解），3.9 能跑，本地开发环境就是 3.9.9。

**但仍然建议服务器用 3.11**：`pymssql 2.4.6` 的 `cp311` Linux wheel 齐全，装完即用；3.9 也有 `cp39` wheel，同样不必编译。

`pymssql 2.4.6` 的 Linux wheel（已核实 PyPI 文件清单，cp39 / cp310 / cp311 / cp312 / cp313 全都有）：

```
pymssql-2.4.6-cp311-cp311-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl
```

- `x86_64` 与 `aarch64` 均有 wheel → **Ubuntu 20.04 直接装，不需要 gcc / freetds-dev**。
- `manylinux_2_28` 要求 glibc ≥ 2.28，Ubuntu 20.04 是 2.31 → 满足。

> **踩坑记录**：本文档早期版本写的是 `gunicorn==27.0.1`，该版本在 PyPI 上**不存在**（最高 23.0.0），导致 `pip install -r requirements.txt` 必然失败。已修正，若在旧机器上看到 27.0.1，改回 23.0.0。

### ⚠️ 不要用 deadsnakes PPA

deadsnakes 已移除 focal 包，下面的命令会失败：

```bash
# 已失效，不要执行
sudo add-apt-repository ppa:deadsnakes/ppa
sudo apt install python3.11     # → E: Unable to locate package python3.11
```

### 做法 A：宝塔「Python 项目管理器」（推荐）

1. 软件商店 → 搜「Python项目管理器」→ 安装
2. 版本管理 → 勾选 **Python 3.11.x** → 安装（自带编译环境，不污染系统 Python）
3. 记下路径，通常是 `/www/server/python_manager/versions/3.11.x/bin/python3.11`

装完先验一句：

```bash
/www/server/python_manager/versions/3.11.9/bin/python3.11 -V   # 期望 3.11.x
```

### 做法 B：pyenv（不装宝塔组件时）

```bash
sudo apt update
sudo apt install -y build-essential libssl-dev zlib1g-dev libbz2-dev \
    libreadline-dev libsqlite3-dev libffi-dev liblzma-dev curl git

curl -L https://github.com/pyenv/pyenv-installer/raw/master/bin/pyenv-installer | bash
# 安装器末尾会提示三行，照抄进 ~/.bashrc，然后：
exec "$SHELL"

pyenv install 3.11.9
pyenv global 3.11.9
python3 -V
```

---

## 二、上传代码与安装依赖

代码放到 `/www/wwwroot/OA-Flask/`（宝塔「文件」拖拽上传，或 git clone）。

```bash
cd /www/wwwroot/OA-Flask

# 用 3.11 建虚拟环境（路径按实际安装位置替换）
/www/server/python_manager/versions/3.11.9/bin/python3.11 -m venv venv

venv/bin/pip install -U pip
venv/bin/pip install -r requirements.txt
```

`requirements.txt` 共 5 行，已含 gunicorn，无需另装：

```
Flask==2.3.2
pymssql==2.4.6
python-dotenv==1.0.1
waitress==2.1.2
gunicorn==23.0.0
```

验证：

```bash
venv/bin/python -c "import pymssql, flask, gunicorn; print(pymssql.__version__, flask.__version__)"
```

`pymssql` 若报编译错误，说明没命中 wheel → 检查架构（`uname -m` 应为 `x86_64` 或 `aarch64`）与 Python 版本（必须 3.11），再试：

```bash
venv/bin/pip install --only-binary :all: pymssql==2.4.6
```

---

## 三、配置 .env

```bash
cp .env.example .env
vi .env
```

生产至少填这些：

```ini
# 数据库（只读账号，不要用 sa）
OA_DB_SERVER=192.168.70.65
OA_DB_PORT=1433
OA_DB_USER=oaflask
OA_DB_PASSWORD=<只读账号密码>
OA_DB_NAME=ecology
OA_DB_CHARSET=cp936

# 接口与后台鉴权。留空 = 完全不校验，启动会打警告
EXIT_PERMIT_API_TOKEN=<一段随机串>

# AI 识图接口专用 Token（可以同上，也可以另生成一段）。留空 = 该接口不校验
AI_DETECT_TOKEN=<同上或另一段>

# 日志后台 session 密钥（不填则每次重启都要重新登录后台）
EXIT_SECRET_KEY=<另一段随机串>

# H5 链接签名与过期。必须留空！
# OA 是在表单里拼 /spa/H5/{exit|temp-exit|internal-exit|test-exit}/{单号}.html 生成二维码的，
# 拼出来的地址不带 ?s=。填了密钥 => 全部扫码 403「缺少签名参数」。
EXIT_H5_HMAC_SECRET=
EXIT_PAGE_TTL_SECONDS=0

# 走 Nginx 反代，必须 1，否则日志里的来源 IP 全是 127.0.0.1
EXIT_PROXY_FIX_COUNT=1

# CORS：留空会回落到内置默认值 http://192.168.70.66，不是"不输出 CORS 头"
EXIT_CORS_ORIGINS=

# 页面缓存（= 数据新鲜度上限）。要求改完立即生效就调小，接受查库压力
EXIT_CACHE_TTL_SECONDS=86400

# stderr 日志级别。排障临时改 DEBUG，稳定后回 INFO
LOG_LEVEL=INFO

# 单次请求体上限（字节），默认 32MB。一般不用改
# EXIT_MAX_CONTENT_LENGTH=33554432

# 填了则接口直接返回绝对 URL，OA 不用再拼域名
# EXIT_PUBLIC_BASE_URL=https://your.domain
```

生成随机串：

```bash
openssl rand -hex 32
```

### 数据库账号：先建只读账号，再填 .env

本服务对数据库**只做 SELECT**。用 `sa` 等于把 ecology 库的写权限挂在 Web 接口上，不要这么干。

在 SQL Server（SSMS 或 `sqlcmd`）执行一次：

```sql
CREATE LOGIN oaflask WITH PASSWORD = '改成你的密码', CHECK_POLICY = OFF;
GO
USE ecology;
GO
CREATE USER oaflask FOR LOGIN oaflask;
GO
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
GRANT SELECT ON dbo.workflow_base           TO oaflask;
GRANT SELECT ON dbo.workflow_flownode       TO oaflask;
GRANT SELECT ON dbo.workflow_bill          TO oaflask;
GRANT SELECT ON dbo.workflow_billfield     TO oaflask;
GRANT SELECT ON dbo.workflow_selectitem    TO oaflask;
GRANT SELECT ON dbo.hrmresource            TO oaflask;
GRANT SELECT ON dbo.hrmdepartment          TO oaflask;
GRANT SELECT ON dbo.hrmsubcompany          TO oaflask;
GO
```

授权后立刻验：

```bash
venv/bin/python db_check.py
```

它会登录并实测 `workflow_requestbase`、`hrmresource`。其余表在首次调接口时暴露 —— 漏授权表现为 **503 + `stage` 指向那一步**，日志里 SQL Server 报 `SELECT permission denied`。

> 只给 `GRANT SELECT`，不要加 `db_datareader` 角色 —— 那个会连系统视图一起放开。
> 新增单据流程时，**必须同步补该表的 `GRANT SELECT`**，否则接口一上线就是 503。

### 三个必须想清楚的配置

**① `EXIT_PERMIT_API_TOKEN` 留空 = 谁都能调。**
任何能访问到 5000 端口（或经 Nginx 访问到域名）的人都能生成任意单据页，也能看后台 `/admin/login`。留空时启动会在 stderr 打一行警告，看到那行就当它是个待办。

**② `EXIT_H5_HMAC_SECRET` 必须留空，填了全站扫码 403。**
OA 生成二维码时是自己在表单里拼 `/spa/H5/{exit|temp-exit|internal-exit|test-exit}/{单号}.html`，拼出来的地址不带 `?s=`；而签名校验一旦开启就是强制的，没带 `s` 一律 403。

- 想要访问控制 → 只能先改 OA：让它**原样存储 build 接口返回的整串 `url`**（含 `?s=`），再用这份 url 生成二维码。改完之后才能填密钥。
- 改之前填密钥 = 门卫全部扫不开。启动时检测到密钥非空会打一行 stderr 警告，看到就当配置错了。

链接默认**永不过期**（`EXIT_PAGE_TTL_SECONDS=0`），二维码扫到纸质单作废为止。若确实要设有效期，填正数秒；注意**纸质单活过这个秒数就扫不开了**，出门证挂三天以上就别填 86400。

**③ `EXIT_CORS_ORIGINS` 留空不等于"关掉 CORS"。**
`config.py` 里留空会回落到 `http://192.168.70.66`。OA 换了地址而这里没改，浏览器报 CORS 错 —— 日志里会打 `CORS 未放行 Origin=http://xxx`，把那串原样填进来再重启即可，不用抓包猜。

---

## 四、启动

### 方式 1：宝塔「Python项目」（推荐，带进程守护）

网站 → Python项目 → 添加：

| 字段 | 值 |
|---|---|
| 项目路径 | `/www/wwwroot/OA-Flask` |
| 项目名称 | `oa-permit-api` |
| 项目端口 | `5000` |
| Python版本 | `3.11.x` |
| 框架 | `flask` |
| 启动方式 | `gunicorn` |
| 启动文件 | `app.py`（入口对象 `app:app`） |
| 启动用户 | `www` |
| 进程数 / 线程数 | `2` / `2` |

**权限** —— `www` 用户必须能写产物与日志：

```bash
sudo chown -R www:www /www/wwwroot/OA-Flask/data /www/wwwroot/OA-Flask/logs
```

`data/` 与 `logs/` 不存在也没关系，服务启动时会自动 `makedirs`。

### 方式 2：systemd（手工管理）

```bash
sudo tee /etc/systemd/system/oa-permit-api.service > /dev/null <<'EOF'
[Unit]
Description=OA Permit QR API
After=network.target

[Service]
Type=simple
User=www
WorkingDirectory=/www/wwwroot/OA-Flask
ExecStart=/www/wwwroot/OA-Flask/venv/bin/gunicorn \
    --bind 127.0.0.1:5000 --workers 2 --timeout 30 \
    --access-logfile /www/wwwroot/OA-Flask/logs/gunicorn_access.log \
    --error-logfile /www/wwwroot/OA-Flask/logs/gunicorn_error.log \
    app:app
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now oa-permit-api
sudo systemctl status oa-permit-api
```

### 方式 3：`start.sh`（前台，systemd 也可指向它）

```bash
chmod +x start.sh && ./start.sh
```

脚本会先检查 `venv` 与 `.env` 是否存在，预建 `logs/` 与四个 H5 目录，再用固定参数拉起 gunicorn。可覆盖：`PORT=5001 WORKERS=4 ./start.sh`。

> `python app.py` 也能跑，但那是 Flask dev server，**不能对外**。它默认绑 `127.0.0.1`；要让同网段手机连，才设 `EXIT_DEV_HOST=0.0.0.0`，且此时必须已经配了 `EXIT_PERMIT_API_TOKEN`。

---

## 五、Nginx 反代

宝塔：网站 → 站点 → 设置 → 反向代理 → 添加（名称 `oa-permit`，目标 `http://127.0.0.1:5000`，发送域名 `$host`）。

或手工：

```nginx
location / {
    proxy_pass http://127.0.0.1:5000;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 30s;
}
```

**不要在 Nginx 层加 `proxy_cache`。** 单据可能作废，页面必须每次回源；应用侧已经发了 `Cache-Control: no-store`。

配好后 `EXIT_PROXY_FIX_COUNT=1` 才会让日志记录真实客户端 IP。

---

## 六、验收

```bash
# 1. 服务活着（文件不存在是正常的，这里看的是状态码含义）
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:5000/spa/H5/exit/1.html
#   404 = 服务活着、白名单正则通过、文件还没生成（未配密钥时的预期结果）
#   403 = EXIT_H5_HMAC_SECRET 被误填（OA 拼的地址不带 s），或路径不在白名单内
#   502 = 服务没起来

# 2. 真实单号生成（把 354583 换成库里的真实流程 ID）
curl -s -X POST http://127.0.0.1:5000/api/exit-permit/build-by-req \
     -H "Content-Type: application/json" \
     -H "X-Api-Token: $TOKEN" \
     -d '{"requestid":"354583"}' | python -m json.tool

# 3. 幂等：立刻再来一次，action 应为 read_existing
# 4. 不存在的单号应 404
curl -s -o /dev/null -w "%{http_code}\n" -X POST http://127.0.0.1:5000/api/exit-permit/build-by-req \
     -H "Content-Type: application/json" -H "X-Api-Token: $TOKEN" -d '{"requestid":"999999999"}'

# 5. 不带 Token 应 401
curl -s -o /dev/null -w "%{http_code}\n" -X POST http://127.0.0.1:5000/api/exit-permit/build-by-req \
     -H "Content-Type: application/json" -d '{"requestid":"1"}'

# 6. 外网经域名
curl -I https://你的域名/spa/H5/exit/354583.html
```

四个流程都要各验一次（719 / 720 / 724 / 726 用各自的路径与单号；726 为测试流程）。

运维入口：

- 访问日志：`logs/api_access.jsonl`（含 `error_stage` 字段）
- 日志后台：`https://域名/admin/login`（配了 Token 会先要求登录：大盘 / 服务目录 / 日志审计 / 系统设置都在这个地址内切页签，`stage` 标红显示）
- gunicorn 报错：`logs/gunicorn_error.log`

`stage` 是排障的主要抓手 —— 它直接指出失败在哪一步查询，不用从头读代码：

```bash
# 哪一步最容易挂，一眼看出
grep -o '"error_stage":"[^"]*"' logs/api_access.jsonl | sort | uniq -c | sort -rn
```

---

## 七、排障

| 现象 | 原因与处置 |
|---|---|
| `pip install` 报 `No matching distribution found for pymssql==2.4.6` | Python 版本低于 3.9。`venv/bin/python -V` 确认 ≥3.9（建议 3.11）；不是就用 3.11 重建 venv |
| `pip install pymssql` 报编译错误 | 没命中 wheel。确认 `uname -m` 是 x86_64/aarch64、Python 是 3.11；再 `pip install --only-binary :all: pymssql==2.4.6` |
| 启动即退出，提示 `OA_DB_PASSWORD ...` | `.env` 没读到。检查：在项目根目录、`=` 后无空格、值无引号。临时排障可加 `EXIT_ALLOW_NO_DB_PASSWORD=1` |
| `18456 Login failed` | 认证失败，不是网络。跑 `venv/bin/python db_check.py`，它会按 State 号给处置 |
| 接口 503，响应体 `stage":"connect"` | 连不上库。密码/账号/端口/防火墙。跑 `db_check.py` |
| 接口 503，`stage` 是 `724.main` 之类 | 连上了但那条 SQL 失败。多半是**只读账号漏授权**，按第三节的 `GRANT SELECT` 清单补该表；其次看字段是否被 OA 改名 |
| 接口 503，`stage` 是 `flow.*` | 主表和明细都成功，卡在 `workflow_requestbase` / `workflow_requestlog` 权限 |
| 接口 404 但单号确实存在 | 单号必须是**流程实例 ID**（如 354819），不是流程编号（如 ZBCZ-2026-0001） |
| `20002` TDS 连接失败 | 网络/端口。查 SQL Server 服务、TCP/IP 协议、防火墙 1433 |
| 日志里来源 IP 全是 127.0.0.1 | `EXIT_PROXY_FIX_COUNT` 不是 1 |
| 页面 403「缺少签名参数」 | `EXIT_H5_HMAC_SECRET` 被误填。OA 拼的地址不带 `?s=`，**把它清空并重启** |
| 页面 403「链接已过期」 | `EXIT_PAGE_TTL_SECONDS` 填了正数且已超时。二维码寿命必须 ≥ 纸质单寿命，这类值改 0 可彻底避免 |
| 页面 403「链接已过期」 | `EXIT_PAGE_TTL_SECONDS` 填了正数且已超时。二维码寿命必须 ≥ 纸质单寿命，这类值改 0 可彻底避免 |
| 扫码 404 | OA 表单字段里存的 url 与 `EXIT_PUBLIC_BASE_URL` 不匹配，或单页被清理。接口返回时页面必然已落盘，不存在"还没生成" |
| 页面一直不更新 | 正常缓存行为。删 `data/www/spa/H5/<类型>/<单号>.html`，或调小 `EXIT_CACHE_TTL_SECONDS` |
| 中文乱码 | `OA_DB_CHARSET=cp936`；若是 utf8 库才改 `utf8` |
| 后台页面样式全丢 | 已修（旧登录常量的 `{{ }}` 转义问题）。复现则检查 `console_admin._CSS` 是否被写成双大括号 |
| 502 Bad Gateway | gunicorn 没起。`systemctl status oa-permit-api` 或 `journalctl -u oa-permit-api -n 50` |

现场一次性诊断（不用上传任何东西）：

```bash
bash fix_online.sh      # 端口 / 进程 / 配置 / 日志 一次看全
bash reload.sh          # 重启并自证 CORS 与鉴权是否真的生效
```

---

## 八、上线后要盯的三件事

1. **内存** —— `ps -o rss= -p $(pgrep -f gunicorn)` 记一次基线，一周后对比。持续上涨说明有泄漏（多半是 pymssql 连接没关干净，检查 service 的 `finally`）。
2. **日志目录** —— `du -sh logs/`。轮转保留 10 个后不再增长，确认 `LOG_KEEP_COUNT` 生效。
3. **磁盘** —— `data/www/spa/` 累积历史单页，**无自动清理**。单页 12–17KB，10 万张约 1.5GB。按业务量定期归档即可，不紧急。

---

## 九、迭代部署（改完代码怎么上）

本地 Windows 一条命令（需先配好免密 ssh，见 `deploy.ps1` 顶部注释）：

```powershell
.\deploy.ps1 -DryRun    # 先看会传哪些文件
.\deploy.ps1            # 编译检查 → tar 打包 → scp → 远端解包 → 重启
```

脚本会先跑 `compileall`，语法错就不上传，避免把线上搞挂。

**不上传的**：`.env`（服务器自己的配置）、`data/`、`logs/`、`__pycache__`、`.git`。

⚠️ **两个必须记住的坑**：

1. **`tar -xzf` 是覆盖式，不是同步。** 本地删掉的文件，服务器上会残留。要干净同步改用 `rsync --delete`。
2. **改了模板或字段后，已生成的页面不会自动更新。** 缓存 TTL 默认 24h。要么等，要么手动清：

   ```bash
   ssh root@192.168.70.49 'rm -f /www/wwwroot/OA-Flask/data/www/spa/H5/*/*.html'
   ```

## 健康探针（db + 四个 API）

`probe.py` 检查数据库连接和四个 build 接口（跑的是真实查询函数，所以 OA 升级
改了字段名也能发现），结果写到 `logs/health.json`，日志页签 `/admin/login?tab=logs` 顶部
以色块展示：绿=正常、黄=慢（≥3s）、红=异常（带错误码和处置建议、出错阶段）。

**两种刷新方式，二选一或都用：**

1. **被动**：打开后台时，若 `health.json` 超过 `EXIT_PROBE_INTERVAL_SECONDS`
   （默认 3600 秒）就自动重测一次。点页面上的「立即检测」可强制重测。
2. **主动（推荐，能真正做到每小时）**：挂 cron。没有访客时也会按时检测，
   异常能在日志里留下时间点。

```bash
# 每小时的 5 分执行一次，失败（有异常）时输出存到日志便于回溯
crontab -e
5 * * * * cd /www/wwwroot/OA-Flask && venv/bin/python probe.py --quiet >> logs/probe.log 2>&1
```

手动跑一次看明细：

```bash
cd /www/wwwroot/OA-Flask
venv/bin/python probe.py            # 人看的表格
venv/bin/python probe.py --json     # 机器读的 JSON
echo $?                             # 0=全部正常，1=有异常（可接监控告警）
```

> 探针不常驻后台线程：gunicorn 4 个 worker，每个开线程就是 4 倍探测还要加锁。
> 结果落盘 + 按需刷新，多 worker 同时检测的结果一样，最多多连两次库。
>
> 探针自身导入失败不会连累日志后台——面板会显示「探针模块导入失败」，日志照常能看。
