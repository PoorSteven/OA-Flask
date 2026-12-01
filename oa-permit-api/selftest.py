"""核心逻辑自检：不依赖 Flask/pymssql，直接 python selftest.py 运行。"""
import time
import services.common as c

# 1) 指纹：忽略时间字段后稳定，内容变化则变化
d1 = {"no": "X1", "fields": [{"k": "a", "v": "b"}], "generatedAt": "t1"}
d2 = {"fields": [{"k": "a", "v": "b"}], "no": "X1", "snapshotAt": "t2"}
d3 = {"no": "X1", "fields": [{"k": "a", "v": "CHANGED"}]}
assert c.calc_doc_fingerprint(d1) == c.calc_doc_fingerprint(d2), "指纹应忽略时间字段"
assert c.calc_doc_fingerprint(d1) != c.calc_doc_fingerprint(d3), "内容变化指纹应变化"
print("[ok] 指纹计算")

# 2) 未开启 HMAC：任何 URL 都放行（沿用旧行为）
c.HMAC_SECRET = ""
assert c.verify_page_url("123", "", "")
print("[ok] 无签名模式放行")

# 3) 开启 HMAC：签名 URL 通过，伪造/过期被拒
c.HMAC_SECRET = "test-secret"
url = c.make_page_url("/spa/H5/exit", "353228")
exp, sig = url.split("?e=")[1].split("&s=")
assert c.verify_page_url("353228", exp, sig), "合法签名应通过"
assert not c.verify_page_url("353229", exp, sig), "换单号应拒绝"
assert not c.verify_page_url("353228", exp, sig[:-1] + "0"), "篡改签名应拒绝"
expired = str(int(time.time()) - 1)
assert not c.verify_page_url("353228", expired, c._sign("353228", int(expired))), "过期应拒绝"
print("[ok] HMAC 签名 / 防篡改 / 过期")

print("\nALL SELFTESTS PASSED")
