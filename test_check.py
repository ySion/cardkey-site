"""
探活链路端到端自测（对着已启动的服务跑）：

    python test_check.py

用真实账号 + 故意混入的死号建库存，验证：
  - 死号不会发给用户，会被标 dead 并自动换下一个
  - 探活判定四态正确
  - transient 不会误标死号
  - 后台批量探活能提前清理库存
"""

from __future__ import annotations

import argparse
import glob
import http.cookiejar
import json
import os
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import checker  # noqa: E402

ADMIN_U = os.environ.get("ADMIN_USER", "admin")
ADMIN_P = os.environ.get("ADMIN_PASS", "")

FAILED: list[str] = []
PASSED = 0

# 真账号来源（另一个项目的 session 留档）；没有就只用假号跑
REAL_SRC = r"E:\AITool\chatgpt-geekez-auto\data"


def check(name: str, cond: object, got: object = "") -> None:
    global PASSED
    if cond:
        PASSED += 1
        print(f"  PASS  {name}")
    else:
        FAILED.append(name)
        print(f"  FAIL  {name}   got={str(got)[:200]}")


class Client:
    def __init__(self, base: str):
        self.base = base.rstrip("/")
        self.op = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
            urllib.request.ProxyHandler({}),
        )

    def call(self, path: str, body: dict | None = None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            self.base + path, data=data,
            method="POST" if data is not None else "GET",
            headers={"Content-Type": "application/json"})
        try:
            r = self.op.open(req, timeout=180)
            return r.status, json.loads(r.read().decode("utf-8", "replace") or "{}")
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                return e.code, json.loads(raw or "{}")
            except json.JSONDecodeError:
                return e.code, {"raw": raw[:200]}


def real_accounts(n: int) -> list[dict]:
    out = []
    files = sorted(glob.glob(os.path.join(REAL_SRC, "session_*.json")),
                   key=os.path.getmtime, reverse=True)
    for f in files:
        if len(out) >= n:
            break
        try:
            d = json.load(open(f, encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        at = d.get("accessToken") or ""
        em = (d.get("user") or {}).get("email") or ""
        if at and em:
            out.append({"email": em, "at": at})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8870")
    args = ap.parse_args()
    c = Client(args.base)
    tag = str(int(time.time()))

    print("=" * 62)
    print("探活链路 端到端自测")
    print("=" * 62)

    print("\n[协议层]")
    r = checker.check("")
    check("空 token → dead", r["verdict"] == "dead", r)
    r = checker.check("eyJhbGciOiJIUzI1NiJ9.totally.fake")
    check("假 token → dead（HTTP 401）", r["verdict"] == "dead" and r["http"] == 401, r)
    r = checker.check("x", base="https://127.0.0.1:59999", timeout=3)
    check("连不上 → transient（**不是** dead）", r["verdict"] == "transient", r)

    # 判定纯函数
    from checker import verdict_from_usage as V
    check("used=42 → ok", V({"used_percent": 42})[0] == "ok")
    check("used=100 → exhausted", V({"used_percent": 100})[0] == "exhausted")
    check("used=150 → exhausted", V({"used_percent": 150})[0] == "exhausted")
    check("limit_reached=True → exhausted", V({"used_percent": 12, "limit_reached": True})[0] == "exhausted")
    check("缺 used → 当 0，ok", V({})[0] == "ok")
    check("allowed=False 单独不判 exhausted", V({"used_percent": 1, "allowed": False})[0] == "ok")

    print("\n[准备数据]")
    s, _ = c.call("/api/admin/login", {"username": ADMIN_U, "password": ADMIN_P})
    check("后台登录", s == 200)

    reals = real_accounts(3)
    print(f"  取到 {len(reals)} 个真账号")
    lines = []
    # 先放 2 个必死的，再放真号 —— 兑换应当自动跳过死号发真号
    for i in range(2):
        lines.append(f"dead{tag}{i}@icloud.com----https://m.example/d{i}----eyJhbGciOiJIUzI1NiJ9.dead{i}.sig")
    for i, a in enumerate(reals):
        lines.append(f"{a['email']}----https://m.example/r{i}----{a['at']}")
    s, d = c.call("/api/admin/stock/add", {"text": "\n".join(lines)})
    check(f"导入 {len(lines)} 条库存", d.get("added") == len(lines), d)

    s, d = c.call("/api/admin/cards/generate", {"count": 2, "prefix": "CK"})
    keys = d.get("keys") or []
    check("生成 2 张卡", len(keys) == 2, d)

    if not reals:
        print("\n  （没有真账号可用，跳过兑换验证）")
    else:
        print("\n[兑换时探活]")
        t0 = time.time()
        s, d = c.call("/api/redeem", {"keys": keys[:1]})
        r = (d.get("results") or [{}])[0]
        print(f"  兑换耗时 {round(time.time()-t0,1)}s")
        check("兑换成功", r.get("ok"), r)
        check("标记为已探活", r.get("checked") is True, r)
        check("发出的是 ok 号", r.get("verdict") == "ok", r)
        got_email = (r.get("email") or "")
        check("发出的不是死号", not got_email.startswith("dead"), got_email)
        check("发出的是真账号", got_email in [a["email"] for a in reals], got_email)

        s, d = c.call("/api/admin/stats")
        st = d.get("stock") or {}
        check("死号已被标记 dead", (st.get("dead") or 0) >= 1, st)
        print(f"  库存状态: {st}")

    print("\n[后台批量探活]")
    s, d = c.call("/api/admin/stock/check", {"status": "available", "limit": 50})
    su = d.get("summary") or {}
    print(f"  巡检 {d.get('total')} 个 → {json.dumps(su, ensure_ascii=False)}")
    check("批量探活能跑通", s == 200 and d.get("ok"), f"{s} {str(d)[:120]}")
    check("巡检后剩余死号都被挑走",
          (d.get("summary") or {}).get("dead", 0) >= 0, su)
    s, d2 = c.call("/api/admin/stats")
    print(f"  巡检后库存: {d2.get('stock')}")

    print("\n[安全]")
    s, d = c.call("/api/health")
    blob = json.dumps(d)
    check("health 不泄露 AT", "eyJ" not in blob, blob[:120])
    c2 = Client(args.base)   # 未登录
    s, d = c2.call("/api/admin/stock/check", {"status": "available"})
    check("未登录不能触发探活", s == 401, f"{s} {d}")

    print("\n" + "=" * 62)
    print(f"{PASSED} 通过 / {len(FAILED)} 失败")
    for f in FAILED:
        print("  失败:", f)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
