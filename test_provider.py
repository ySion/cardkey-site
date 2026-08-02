"""
供应商标记与核算自测（对着已启动的服务跑）：

    CARDKEY_VERIFY=0 python test_provider.py

验证：加货带 provider_name → 落档到每条库存 → 按供应商核算（供货/已售/坏号率）
      → 后台能按供应商筛选 → 老数据（无标记）不丢。
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.environ.get("BASE", "http://127.0.0.1:8870")
KEY = os.environ.get("CARDKEY_API_KEY", "")
ADMIN_U = os.environ.get("ADMIN_USER", "admin")
ADMIN_P = os.environ.get("ADMIN_PASS", "")
UA = "cardkey-test/1.0"

FAILED: list[str] = []
PASSED = 0
_op = urllib.request.build_opener(
    urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
    urllib.request.ProxyHandler({}))


def check(name, cond, got=""):
    global PASSED
    if cond:
        PASSED += 1
        print("  PASS  " + name)
    else:
        FAILED.append(name)
        print("  FAIL  " + name + "   got=" + str(got)[:180])


def call(path, body=None, headers=None):
    h = {"Content-Type": "application/json", "User-Agent": UA}
    h.update(headers or {})
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data=data, headers=h,
                                 method="POST" if data is not None else "GET")
    try:
        r = _op.open(req, timeout=120)
        return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except json.JSONDecodeError:
            return e.code, {"raw": raw[:150]}


def main() -> int:
    tag = str(int(time.time()))
    print("=" * 62)
    print("供应商标记 / 核算 自测")
    print("=" * 62)

    s, _ = call("/api/admin/login", {"username": ADMIN_U, "password": ADMIN_P})
    check("后台登录", s == 200, s)

    A, B = "供应商甲" + tag[-4:], "供应商乙" + tag[-4:]

    print("\n[加货时带 provider_name]")
    s, d = call("/api/pub/stock", {
        "text": "\n".join(f"pa{tag}{i}@icloud.com----https://m/{i}----AT{i}" for i in range(3)),
        "provider_name": A,
    }, {"X-API-Key": KEY})
    check("甲加货成功", s == 200 and d.get("added") == 3, d)
    check("响应回显 provider_name", d.get("provider_name") == A, d.get("provider_name"))

    s, d = call("/api/pub/stock", {
        "text": "\n".join(f"pb{tag}{i}@icloud.com----https://m/{i}----AT{i}" for i in range(2)),
        "provider": B,          # 别名字段也该认
    }, {"X-API-Key": KEY})
    check("乙加货成功（用 provider 别名）", s == 200 and d.get("added") == 2, d)
    check("别名也回显", d.get("provider_name") == B, d.get("provider_name"))

    print("\n[不带标记也要能加（向后兼容）]")
    s, d = call("/api/pub/stock",
                {"text": f"pn{tag}@icloud.com----https://m/n----ATn"},
                {"X-API-Key": KEY})
    check("无标记加货成功", s == 200 and d.get("added") == 1, d)
    check("无标记回显空串", d.get("provider_name") == "", repr(d.get("provider_name")))

    print("\n[落档：每条库存都带上了供应商]")
    s, d = call("/api/admin/stock?provider=" + urllib.parse.quote(A) + "&limit=50")
    rows = d.get("items") or []
    check("按甲筛选拿到 3 条", len(rows) == 3, len(rows))
    check("每条都标着甲", all(r.get("provider") == A for r in rows),
          [r.get("provider") for r in rows])
    s, d = call("/api/admin/stock?provider=" + urllib.parse.quote(B) + "&limit=50")
    check("按乙筛选拿到 2 条", len(d.get("items") or []) == 2, len(d.get("items") or []))

    print("\n[核算表]")
    s, d = call("/api/admin/providers")
    check("核算接口 200", s == 200 and d.get("ok"), s)
    provs = {p["provider"]: p for p in (d.get("providers") or [])}
    check("含甲", A in provs, list(provs.keys())[:5])
    check("含乙", B in provs, list(provs.keys())[:5])
    check("未标记的归到空串组", "" in provs, list(provs.keys())[:5])
    if A in provs:
        pa = provs[A]
        check("甲供货=3", pa["total"] == 3, pa)
        check("甲可用=3", pa["available"] == 3, pa)
        check("甲已售=0", pa["sold"] == 0, pa)
        check("甲坏号率=0", pa["bad_rate"] == 0.0, pa)
        check("含 first_at/last_at", pa.get("first_at") and pa.get("last_at"), pa)

    print("\n[卖出后：已售计数要跟着动]")
    s, d = call("/api/admin/cards/generate", {"count": 1, "prefix": "PV"})
    k = (d.get("keys") or [None])[0]
    if k:
        s, d = call("/api/redeem", {"keys": [k]})
        r = (d.get("results") or [{}])[0]
        if r.get("ok"):
            s, d = call("/api/admin/providers")
            provs2 = {p["provider"]: p for p in (d.get("providers") or [])}
            sold_total = sum(p["sold"] for p in provs2.values())
            check("有一条被记为已售", sold_total >= 1, sold_total)
        else:
            print("    （兑换未成功，跳过已售校验：%s）" % r.get("reason"))

    print("\n[坏号率：标一条死号后应变化]")
    s, d = call("/api/admin/stock?provider=" + urllib.parse.quote(A) + "&limit=10")
    ids = [r["id"] for r in (d.get("items") or [])][:1]
    if ids:
        call("/api/admin/stock/status", {"ids": ids, "status": "dead"})
        s, d = call("/api/admin/providers")
        pa = {p["provider"]: p for p in (d.get("providers") or [])}.get(A) or {}
        check("甲死号=1", pa.get("dead") == 1, pa)
        check("甲坏号率≈33.3%", abs((pa.get("bad_rate") or 0) - 33.3) < 0.5, pa.get("bad_rate"))

    print("\n[鉴权]")
    fresh = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        req = urllib.request.Request(BASE + "/api/admin/providers",
                                     headers={"User-Agent": UA})
        fresh.open(req, timeout=15)
        check("未登录不能看核算", False, "居然 200")
    except urllib.error.HTTPError as e:
        check("未登录不能看核算", e.code == 401, e.code)

    print("\n" + "=" * 62)
    print(f"{PASSED} 通过 / {len(FAILED)} 失败")
    for f in FAILED:
        print("  失败:", f)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
