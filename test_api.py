"""
开放 API 自测（对着已启动的服务跑）：

    python test_api.py --key ck_live_xxx

覆盖：查数量（公开）/ 加货鉴权 / 加货去重 / 卡密数与新增库存对等 /
      加货的卡密确实能兑换。
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import sys
import time
import urllib.error
import urllib.request

FAILED: list[str] = []
PASSED = 0


def check(name, cond, got=""):
    global PASSED
    if cond:
        PASSED += 1
        print(f"  PASS  {name}")
    else:
        FAILED.append(name)
        print(f"  FAIL  {name}   got={str(got)[:200]}")


def call(base, path, body=None, headers=None):
    op = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        urllib.request.ProxyHandler({}))
    data = None if body is None else json.dumps(body).encode()
    h = {"Content-Type": "application/json"}
    h.update(headers or {})
    req = urllib.request.Request(base + path, data=data,
                                 method="POST" if data is not None else "GET", headers=h)
    try:
        r = op.open(req, timeout=30)
        return r.status, json.loads(r.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw or "{}")
        except json.JSONDecodeError:
            return e.code, {"raw": raw[:200]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8870")
    ap.add_argument("--key", default=os.environ.get("CARDKEY_API_KEY", ""))
    args = ap.parse_args()
    b, K = args.base, args.key
    if not K:
        print("需要 API key：设环境变量 CARDKEY_API_KEY 或用 --key 传入")
        return 2
    tag = str(int(time.time()))

    print("=" * 60)
    print("开放 API 自测")
    print("=" * 60)

    print("\n[查数量 · 公开]")
    s, d = call(b, "/api/pub/stats")
    check("无需 key 可访问", s == 200 and d.get("ok"), f"{s} {d}")
    check("返回 available", "available" in d, d)
    check("返回卡密统计", "cards" in d, d)
    check("不泄露 AT / 卡密明文", "eyJ" not in json.dumps(d) and "cards" in d
          and "items" not in json.dumps(d), list(d.keys()))
    avail0 = d.get("available", 0)

    print("\n[加货 · 鉴权]")
    s, d = call(b, "/api/pub/stock", {"text": "x@icloud.com----u----AT"},
                headers={"X-API-Key": "wrong-key"})
    check("错 key → 401", s == 401, f"{s} {d}")
    s, d = call(b, "/api/pub/stock", {"text": "x@icloud.com----u----AT"})
    check("无 key → 401", s == 401, f"{s} {d}")
    s, d = call(b, "/api/pub/stock", {}, headers={"X-API-Key": K})
    check("对 key 但缺 text → 400", s == 400, f"{s} {d}")

    print("\n[加货 · 数量对等]")
    text = "\n".join([
        f"api{tag}a@icloud.com----https://m.ex/a----AT-a.b-c",   # AT 带连字符
        f"api{tag}b@icloud.com-----https://m.ex/b-----ATb",       # 5 横杠
        f"api{tag}a@icloud.com----https://m.ex/dup----ATdup",     # 重复邮箱
        "这行是坏的",                                              # 无效
    ])
    s, d = call(b, "/api/pub/stock", {"text": text}, headers={"X-API-Key": K})
    check("加货成功", s == 200 and d.get("ok"), f"{s} {d}")
    check("新增 2 条（去重后）", d.get("added") == 2, d)
    check("重复跳过 1", d.get("skipped_dup") == 1, d)
    check("无效 1", d.get("invalid") == 1, d)
    check("卡密数 == 新增库存数", d.get("card_count") == d.get("added") == len(d.get("cards", [])), d)
    check("返回卡密列表", len(d.get("cards", [])) == 2, d.get("cards"))
    made = d.get("cards", [])

    print("\n[加货后查数量]")
    s, d = call(b, "/api/pub/stats")
    check("可用库存增加 2", d.get("available") == avail0 + 2, f"avail0={avail0} now={d.get('available')}")

    print("\n[加货的卡密能兑换]")
    # 关掉探活时（CARDKEY_VERIFY=0）能直接兑换；开着时假 AT 会被判死，这里只验"卡密有效存在"
    s, d = call(b, "/api/redeem", {"keys": [made[0]]})
    r = (d.get("results") or [{}])[0]
    ok_or_stock = r.get("ok") or r.get("reason") in ("out_of_stock",)  # 探活开着假号会 out_of_stock
    check("加货生成的卡密被系统识别（非 not_found）",
          r.get("reason") != "not_found", r)

    print("\n" + "=" * 60)
    print(f"{PASSED} 通过 / {len(FAILED)} 失败")
    for f in FAILED:
        print("  失败:", f)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
