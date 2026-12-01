# OA 出入厂单据核验 API

泛微 OA 单据（719 出门证 / 720 临时出门证）归档时生成扫码核验页：OA 调接口 → 服务端查库渲染 H5 → 返回 URL/二维码 → 门卫扫码核对放行。

## 目录说明

| 路径 | 说明 |
| --- | --- |
| `oa-permit-api/` | **生产版**（11-24 定稿）。部署这一套 |
| 根目录同名 `.py` | 早期存档，缺 HMAC 签名 / 缓存 TTL / 原子写 / CORS 白名单，仅作参考 |
| `MANUAL.md` | 架构与使用手册（12 章，含部署、对接、排障） |

## 快速开始

```bash
cd oa-permit-api
cp .env.example .env          # 填 OA_DB_PASSWORD；上线再加 EXIT_PERMIT_API_TOKEN / EXIT_H5_HMAC_SECRET
pip install -r requirements.txt
python app.py                 # 开发；生产用 waitress-serve
```

自检（不连库也能跑）：

```bash
python selftest.py            # 指纹 / 鉴权 / HMAC 防篡改防过期
python integration_example.py # OA 侧签名对接示例
```

## 主要接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/exit-permit/build-by-req` | 719 出门证，body `{"requestid":"353228"}` |
| POST | `/api/temp-exit-permit/build-by-req` | 720 临时出门证 |
| GET | `/spa/H5/exit/<requestid>.html` | 门卫访问的核验页 |

配了 `EXIT_H5_HMAC_SECRET` 后，生成的 URL 自动带 `?e=<过期秒>&s=<签名>`，过期返回 403。

## 安全约定

- 数据库密码、API Token、HMAC 密钥**只走环境变量**，仓库内不出现真实值。
- `.env`、`logs/`、`data/` 已在 `.gitignore` 中排除。

详见 `MANUAL.md`。
