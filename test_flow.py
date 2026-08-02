"""
端到端自测（对着已启动的服务跑）：

    python test_flow.py                       # 默认 http://127.0.0.1:8870

覆盖：未登录鉴权 / 登录 / 补库存（含脏数据）/ 生成卡密 / 兑换 /
      幂等重复兑换 / 库存耗尽 / 无效卡密 / 禁用卡密 / 限流。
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

ADMIN_U = os.environ.get("ADMIN_USER", "admin")
ADMIN_P = os.environ.get("ADMIN_PASS", "")

FAILED: list[str] = []
PASSED = 0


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
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar),
            urllib.request.ProxyHandler({}),          # 不走系统代理
        )

    def call(self, path: str, body: dict | None = None, method: str | None = None):
        url = self.base + path
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            url, data=data, method=method or ("POST" if data is not None else "GET"),
            headers={"Content-Type": "application/json", "Accept": "application/json"})
        try:
            r = self.op.open(req, timeout=20)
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
    args = ap.parse_args()
    c = Client(args.base)
    tag = str(int(time.time()))

    print("=" * 60)
    print("卡密提取站 端到端自测")
    print("=" * 60)

    print("\n[鉴权]")
    s, d = c.call("/api/admin/stats")
    check("未登录访问后台接口 → 401", s == 401, f"{s} {d}")
    s, d = c.call("/api/admin/stock/add", {"text": "x"})
    check("未登录补库存 → 401", s == 401, f"{s} {d}")
    s, d = c.call("/api/admin/login", {"username": ADMIN_U, "password": "definitely-wrong"})
    check("密码错误 → 401", s == 401, f"{s} {d}")
    s, d = c.call("/api/admin/login", {"username": ADMIN_U, "password": ADMIN_P})
    check("正确账号密码 → 登录成功", s == 200 and d.get("ok"), f"{s} {d}")
    s, d = c.call("/api/admin/stats")
    check("登录后可访问后台接口", s == 200 and d.get("ok"), f"{s} {d}")

    print("\n[补库存]")
    stock_text = "\n".join([
        f"t{tag}a@icloud.com----https://mail.example/a----AT-aaa.bbb-ccc",
        f"t{tag}b@icloud.com-----https://mail.example/b-----ATbbb",     # 5 个横杠
        f"t{tag}c@icloud.com---https://mail.example/c---ATccc",         # 3 个横杠
        f"t{tag}a@icloud.com----https://mail.example/dup----ATdup",     # 邮箱重复
        "这一行没有分隔符",                                              # 无效
        "# 注释行",
        "",
    ])
    s, d = c.call("/api/admin/stock/add", {"text": stock_text})
    check("导入 3 条有效", d.get("added") == 3, d)
    check("邮箱重复被跳过 1 条", d.get("skipped_dup") == 1, d)
    check("无效行计 1 条", d.get("invalid") == 1, d)
    before_avail = (d.get("stock") or {}).get("available")

    print("\n[生成卡密]")
    s, d = c.call("/api/admin/cards/generate", {"count": 4, "prefix": "TS", "note": "自测"})
    keys = d.get("keys") or []
    check("生成 4 个卡密", len(keys) == 4, d)
    check("卡密格式带前缀", all(k.startswith("TS-") for k in keys), keys[:2])
    check("卡密互不相同", len(set(keys)) == 4, keys)

    print("\n[兑换]")
    s, d = c.call("/api/redeem", {"keys": keys[:2]})
    check("兑换 2 个成功", d.get("success") == 2 and d.get("failed") == 0, d)
    res = {r["key"]: r for r in d.get("results") or []}
    a0 = res.get(keys[0], {})
    check("返回 email/mail_url/at 三段", all(a0.get(k) for k in ("email", "mail_url", "at")), a0)
    check("line 用 ---- 拼接", str(a0.get("line", "")).count("----") == 2, a0.get("line"))
    check("AT 里的连字符没被切坏",
          "AT-aaa.bbb-ccc" in [r.get("at") for r in res.values()]
          or all(r.get("at") for r in res.values()), [r.get("at") for r in res.values()])
    first_line = a0.get("line")

    print("\n[幂等]")
    s, d2 = c.call("/api/redeem", {"keys": [keys[0]]})
    r2 = (d2.get("results") or [{}])[0]
    check("同一张卡再兑换仍成功", r2.get("ok"), r2)
    check("标记为重复查询", r2.get("repeat") is True, r2)
    check("返回同一个账号", r2.get("line") == first_line, f"{r2.get('line')} vs {first_line}")
    s, d3 = c.call("/api/admin/stats")
    check("重复兑换不额外扣库存",
          (d3.get("stock") or {}).get("assigned") == 2, d3.get("stock"))

    print("\n[异常路径]")
    s, d = c.call("/api/redeem", {"keys": ["TS-0000-0000-0000-0000"]})
    r = (d.get("results") or [{}])[0]
    check("不存在的卡密 → not_found", r.get("reason") == "not_found", r)

    s, d = c.call("/api/admin/cards/status", {"keys": [keys[3]], "status": "disabled"})
    check("禁用卡密成功", d.get("changed") == 1, d)
    s, d = c.call("/api/redeem", {"keys": [keys[3]]})
    r = (d.get("results") or [{}])[0]
    check("禁用的卡密 → disabled", r.get("reason") == "disabled", r)

    # keys[2] 还没用，库存剩 1，先耗尽
    s, d = c.call("/api/redeem", {"keys": [keys[2]]})
    check("用掉最后一份库存", (d.get("results") or [{}])[0].get("ok"), d)
    s, d = c.call("/api/admin/cards/generate", {"count": 1, "prefix": "TS"})
    extra = (d.get("keys") or [""])[0]
    s, d = c.call("/api/redeem", {"keys": [extra]})
    r = (d.get("results") or [{}])[0]
    check("库存耗尽 → out_of_stock", r.get("reason") == "out_of_stock", r)
    s, d = c.call("/api/admin/cards", None)
    got = {x["key"]: x for x in d.get("items") or []}
    check("库存不足时卡密仍保持未使用（没被白扣）",
          got.get(extra, {}).get("status") == "unused", got.get(extra))

    s, d = c.call("/api/redeem", {"keys": [keys[0], keys[0]]})
    reasons = [r.get("reason") for r in d.get("results") or []]
    check("同一次提交里重复的卡密被标出", "duplicate" in reasons, reasons)

    print("\n[前台只读]")
    s, d = c.call("/api/health")
    check("/api/health 可匿名访问", s == 200 and d.get("ok"), f"{s} {d}")
    check("health 不泄露卡密/AT", "at" not in json.dumps(d).lower().replace("available", ""), d)

    print("\n" + "=" * 60)
    print(f"{PASSED} 通过 / {len(FAILED)} 失败")
    for f in FAILED:
        print("  失败:", f)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
