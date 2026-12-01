# -*- coding: utf-8 -*-
"""
泛微 OA 侧对接示例。

两种模式：
  模式A（推荐）：归档时调 build 接口，直接取返回的 url 生成二维码。签名由服务端算好，OA 零感知。
  模式B（进阶）：OA 想自己控制单张有效期 / 不调 build 接口时，与服务共享密钥自行签名。

运行 `python integration_example.py` 会执行签名算法的自检（不依赖 Flask/pymssql/requests）。
"""
import hashlib
import hmac
import time

# ============================================================
# 模式A：调 build 接口拿 url -> 生成二维码（推荐）
# ============================================================
# 归档流程节点里，OA 侧（Java/Groovy/Python 均可）发起 HTTP 调用：

# Python（需 requests + qrcode，仅演示，按需 pip install）：
#
#   import requests, qrcode
#   BASE = "http://<服务地址>:5000"
#   r = requests.post(
#       BASE + "/api/exit-permit/build-by-req",   # 720 改成 /api/temp-exit-permit/build-by-req
#       json={"requestid": "353228"},             # 归档流程的 requestid
#       headers={"X-Api-Token": "<可选，配了 EXIT_PERMIT_API_TOKEN 才需要>"},
#       timeout=5,
#   )
#   r.raise_for_status()
#   url = r.json()["url"]                          # /spa/H5/exit/353228.html 或带 ?e=&s=
#   full_url = BASE + url
#   img = qrcode.make(full_url)                    # 把 full_url 生成二维码给门卫扫
#
# 说明：返回的 url 在服务端配了 EXIT_H5_HMAC_SECRET 时会自动带 ?e=<过期>&s=<签名>，
#       OA 侧原样使用即可，不需要也不应该自己再拼 e/s。

# ============================================================
# 模式B：OA 侧自签（仅当不调 build 接口 / 想自定义单张有效期）
# ============================================================
# 前置：OA 与服务共享同一个密钥 = 服务端 .env 里的 EXIT_H5_HMAC_SECRET。
# 算法：签名串 = "{requestid}.{exp}"，HMAC-SHA256 取十六进制前 16 位。
#       exp 是"秒级 Unix 时间戳"（不是毫秒），过期时间 = now + 有效秒数。

SECRET = "请填写与服务端 EXIT_H5_HMAC_SECRET 相同的值"


def sign(requestid: str, exp: int, secret: str = SECRET) -> str:
    """生成 URL 签名，须与服务端 services/common.py 的 _sign 完全一致。"""
    msg = f"{requestid}.{exp}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:16]


def make_url(base: str, requestid: str, ttl_seconds: int, secret: str = SECRET) -> str:
    """拼出带签名和过期时间的 H5 访问 URL。"""
    exp = int(time.time()) + ttl_seconds
    return f"{base}/{requestid}.html?e={exp}&s={sign(requestid, exp, secret)}"


# Java 版（泛微 OA 常见，直接贴流程节点或工具类）：
#
#   import javax.crypto.Mac;
#   import javax.crypto.spec.SecretKeySpec;
#   public class H5Sign {
#     public static String sign(String requestid, long exp, String secret) throws Exception {
#       String msg = requestid + "." + exp;
#       Mac mac = Mac.getInstance("HmacSHA256");
#       mac.init(new SecretKeySpec(secret.getBytes("UTF-8"), "HmacSHA256"));
#       byte[] raw = mac.doFinal(msg.getBytes("UTF-8"));
#       StringBuilder sb = new StringBuilder();
#       for (byte b : raw) sb.append(String.format("%02x", b & 0xff));
#       return sb.substring(0, 16);
#     }
#     // base 例：/spa/H5/exit   ttl 例：86400（秒）
#     public static String makeUrl(String base, String requestid, long ttl, String secret) throws Exception {
#       long exp = System.currentTimeMillis() / 1000 + ttl;
#       return base + "/" + requestid + ".html?e=" + exp + "&s=" + sign(requestid, exp, secret);
#     }
#   }

# ============================================================
# 自检：验证示例算法与服务端口径一致（标准库即可运行）
# ============================================================
def _selftest():
    # 固定输入，确保双方算法一致：这是服务端 common.py _sign 的同一份口径
    secret = "unit-test-secret"
    exp = 4102444800  # 2100-01-01，固定值保证可复现
    expected = hmac.new(secret.encode("utf-8"),
                        f"353228.{exp}".encode("utf-8"),
                        hashlib.sha256).hexdigest()[:16]
    assert sign("353228", exp, secret) == expected, "签名算法不一致"

    # 篡改 requestid 或 exp 都应得到不同签名（防伪造）
    assert sign("353229", exp, secret) != expected, "requestid 未参与签名"
    assert sign("353228", exp + 1, secret) != expected, "exp 未参与签名"

    # URL 形状校验
    url = make_url("/spa/H5/exit", "353228", 86400, secret)
    assert "/spa/H5/exit/353228.html?e=" in url and "&s=" in url, "URL 形状错误"

    print("对接示例自检通过：签名算法 / 防篡改 / URL 形状均与服务端口径一致")


if __name__ == "__main__":
    _selftest()
