"""
卡密提取站。只用 Python 标准库，无第三方依赖。

    python server.py --host 127.0.0.1 --port 8870

前台  /            用户粘卡密（一行一个）→ 换出 邮箱----邮件url----AT
后台  /ggbo        管理员补货 / 生成卡密 / 看统计

管理员账号固定在下面 ADMIN_USER / ADMIN_PASS，登录后发一个随机会话 token（内存里，
重启即失效）。**注意：这个站会明文吐 accessToken，默认只绑 127.0.0.1。**
要对外开放请自行加 HTTPS 和更强的鉴权。
"""

from __future__ import annotations

import argparse
import hmac
import json
import mimetypes
import os
import secrets
import sys
import threading
import time
import traceback
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

# Windows 上把日志重定向到文件时，stdout 默认用 GBK，打印中文/emoji 会抛
# UnicodeEncodeError 直接崩掉进程。强制 UTF-8，避免启动即挂。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

import checker
from store import get_store, normalize_key

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"

# ---------------------------------------------------------------------------
# 管理员
# ---------------------------------------------------------------------------
# 用户名 / 密码从环境变量读：ADMIN_USER / ADMIN_PASS
#   （也兼容 CARDKEY_ADMIN_USER / CARDKEY_ADMIN_PASS）
#
# 源码里**不放任何可用的默认密码** —— 这个仓库是公开的，写死密码等于没有密码。
# 没设 env 时随机生成一个（重启即变），并在启动日志里打出来，逼你去设 env。
ADMIN_USER = (os.environ.get("ADMIN_USER") or os.environ.get("CARDKEY_ADMIN_USER") or "").strip() or "admin"
_pass_env = (os.environ.get("ADMIN_PASS") or os.environ.get("CARDKEY_ADMIN_PASS") or "").strip()
ADMIN_PASS = _pass_env or secrets.token_urlsafe(12)
_PASS_FROM_ENV = bool(_pass_env)
# 后台路径也可用 env 换掉（换个隐蔽路径能挡掉一批扫描器）
ADMIN_PATH = "/" + (os.environ.get("ADMIN_PATH") or "ggbo").strip().lstrip("/")

# ---------------------------------------------------------------------------
# 开放 API 的静态 key（加货用）
# ---------------------------------------------------------------------------
# 查数量接口公开；加货接口需要在请求头 X-API-Key 里带这个 key。
# 同样不写死：设环境变量 CARDKEY_API_KEY；没设就随机生成并在启动日志打出来。
_key_env = os.environ.get("CARDKEY_API_KEY", "").strip()
API_KEY = _key_env or ("ck_" + secrets.token_urlsafe(24))
_KEY_FROM_ENV = bool(_key_env)
API_PREFIX_DEFAULT = "KM"
SESSION_COOKIE = "ck_admin"
SESSION_TTL = 8 * 3600

# ---------------------------------------------------------------------------
# 探活（防止把死号发给顾客）
# ---------------------------------------------------------------------------
# 兑换时逐个探活，只把活号交出去。死号标 dead、耗尽标 exhausted，然后换下一个继续找。
# transient（网络抖动 / 非永久 403）绝不标死号 —— 误判一次就白毁一个好号。
VERIFY_ON_REDEEM = os.environ.get("CARDKEY_VERIFY", "1").strip().lower() not in ("0", "false", "no", "off")   # 关掉就退回"不检查直接发"
ALLOW_EXHAUSTED = False      # True = 额度耗尽的号也发（号是活的，只是没额度）
CHECK_WORKERS = 6            # 并行探活数，别太大免得触发风控
CHECK_TIMEOUT = 30.0
CHECK_PROXY: str | None = None   # 需要走代理时填 "http://127.0.0.1:7890"
REDEEM_ROUNDS = 4            # 一张卡最多换几轮候选号


def _verify_batch(items: list[dict]) -> dict[str, dict]:
    """给 store.redeem 用的探活回调：一批库存条目 → {id: 结果}。"""
    rows = checker.check_many(
        items, proxy=CHECK_PROXY, workers=CHECK_WORKERS, timeout=CHECK_TIMEOUT,
    )
    return {r["id"]: r for r in rows if r.get("id")}


_sessions: dict[str, float] = {}
_sess_lock = threading.Lock()

# 兑换限流：同一 IP 短时间内狂刷时挡一下
_rate: dict[str, list[float]] = {}
_rate_lock = threading.Lock()
RATE_WINDOW = 60.0
RATE_MAX = 20


def _new_session() -> str:
    tok = secrets.token_urlsafe(24)
    with _sess_lock:
        now = time.time()
        for k, exp in list(_sessions.items()):
            if exp < now:
                _sessions.pop(k, None)
        _sessions[tok] = now + SESSION_TTL
    return tok


def _valid_session(tok: str | None) -> bool:
    if not tok:
        return False
    with _sess_lock:
        exp = _sessions.get(tok)
        if not exp:
            return False
        if exp < time.time():
            _sessions.pop(tok, None)
            return False
        return True


def _rate_ok(ip: str) -> bool:
    now = time.time()
    with _rate_lock:
        hits = [t for t in _rate.get(ip, []) if now - t < RATE_WINDOW]
        if len(hits) >= RATE_MAX:
            _rate[ip] = hits
            return False
        hits.append(now)
        _rate[ip] = hits
        return True


# ---------------------------------------------------------------------------


def send_json(h: BaseHTTPRequestHandler, code: int, payload: Any) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    h.send_response(code)
    h.send_header("Content-Type", "application/json; charset=utf-8")
    h.send_header("Content-Length", str(len(body)))
    h.send_header("Cache-Control", "no-store")
    h.end_headers()
    try:
        h.wfile.write(body)
    except (BrokenPipeError, ConnectionResetError):
        pass


def send_file(h: BaseHTTPRequestHandler, path: Path, code: int = 200) -> None:
    if not path.is_file():
        return send_json(h, 404, {"ok": False, "error": "not found"})
    data = path.read_bytes()
    ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
    if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
        ctype += "; charset=utf-8"
    h.send_response(code)
    h.send_header("Content-Type", ctype)
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Cache-Control", "no-store")
    h.end_headers()
    try:
        h.wfile.write(data)
    except (BrokenPipeError, ConnectionResetError):
        pass


class Handler(BaseHTTPRequestHandler):
    server_version = "cardkey/1.0"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        print(f"[http] {self.address_string()} {fmt % args}", flush=True)

    # ---------- 工具 ----------

    def _body(self) -> dict[str, Any]:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            return {}
        try:
            raw = self.rfile.read(n).decode("utf-8", errors="replace")
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _cookie(self, name: str) -> str | None:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        try:
            c = SimpleCookie()
            c.load(raw)
            m = c.get(name)
            return m.value if m else None
        except Exception:  # noqa: BLE001
            return None

    def _client_ip(self) -> str:
        # 套了 Cloudflare/反代后，socket 源 IP 是回源地址（大家都一样），
        # 真实访客 IP 在 CF-Connecting-IP（Cloudflare）/ X-Forwarded-For（普通反代）里。
        # 优先取这些头，限流才是按访客算而不是全体共享一个桶。
        # 注意：这些头可被伪造，仅当你确实在 CF/反代后才可信（源站要限制只接受 CF 回源）。
        cf = self.headers.get("CF-Connecting-IP")
        if cf:
            return cf.strip()
        xff = self.headers.get("X-Forwarded-For")
        if xff:
            return xff.split(",")[0].strip()   # 链路里第一个是最初的客户端
        return (self.client_address or ("", 0))[0] or ""

    def _is_admin(self) -> bool:
        return _valid_session(self._cookie(SESSION_COOKIE))

    def _need_admin(self) -> bool:
        if self._is_admin():
            return True
        send_json(self, 401, {"ok": False, "error": "未登录"})
        return False

    # ---------- GET ----------

    def do_GET(self) -> None:  # noqa: N802
        u = urlparse(self.path)
        path, qs = u.path, parse_qs(u.query)
        store = get_store()
        try:
            if path in ("/", "/index.html"):
                return send_file(self, STATIC / "index.html")
            if path in (ADMIN_PATH, ADMIN_PATH + "/", ADMIN_PATH + "/index.html"):
                return send_file(self, STATIC / "admin.html")
            if path.startswith("/static/"):
                rel = path[len("/static/"):].strip("/")
                target = (STATIC / rel).resolve()
                if not str(target).startswith(str(STATIC.resolve())):
                    return send_json(self, 403, {"ok": False, "error": "forbidden"})
                return send_file(self, target)
            if path == "/favicon.ico":
                return send_json(self, 404, {"ok": False})

            if path == "/api/health":
                return send_json(self, 200, {
                    "ok": True,
                    "stock": store.stock_stats(),
                    "time": time.time(),
                })

            # ---- 开放 API：查数量（公开，无需 key）----
            if path in ("/api/pub/stats", "/api/pub/count", "/api/stock/count"):
                st = store.stock_stats()
                cd = store.card_stats()
                return send_json(self, 200, {
                    "ok": True,
                    "available": st.get("available", 0),     # 可直接售卖的可用库存
                    "stock": st,                             # 各状态明细
                    "cards": {"total": cd.get("total", 0),
                              "unused": cd.get("unused", 0),
                              "used": cd.get("used", 0)},
                    "time": time.time(),
                })

            # ---- 后台只读接口 ----
            if path == "/api/admin/me":
                return send_json(self, 200, {"ok": True, "admin": self._is_admin()})
            if path == "/api/admin/stats":
                if not self._need_admin():
                    return None
                return send_json(self, 200, {"ok": True, "stock": store.stock_stats(),
                                             "cards": store.card_stats(),
                                             "batches": store.batches()})
            if path == "/api/admin/stock":
                if not self._need_admin():
                    return None
                return send_json(self, 200, {"ok": True, **store.list_stock(
                    status=(qs.get("status") or [None])[0],
                    q=(qs.get("q") or [None])[0],
                    provider=(qs.get("provider") or [None])[0],
                    limit=int((qs.get("limit") or ["100"])[0]),
                    offset=int((qs.get("offset") or ["0"])[0]))})
            if path == "/api/admin/providers":
                # 分供应商核算账单：谁供了多少、卖了多少、坏了多少
                if not self._need_admin():
                    return None
                return send_json(self, 200, {"ok": True,
                                             "providers": store.provider_stats()})

            if path == "/api/admin/cards":
                if not self._need_admin():
                    return None
                return send_json(self, 200, {"ok": True, **store.list_cards(
                    status=(qs.get("status") or [None])[0],
                    batch=(qs.get("batch") or [None])[0],
                    q=(qs.get("q") or [None])[0],
                    limit=int((qs.get("limit") or ["200"])[0]),
                    offset=int((qs.get("offset") or ["0"])[0]))})

            return send_json(self, 404, {"ok": False, "error": "not found"})
        except Exception:  # noqa: BLE001
            # 完整堆栈只进服务端日志，客户端只给通用提示，不泄露内部细节
            traceback.print_exc()
            return send_json(self, 500, {"ok": False, "error": "服务器内部错误"})

    # ---------- POST ----------

    def do_POST(self) -> None:  # noqa: N802
        u = urlparse(self.path)
        path = u.path
        body = self._body()
        store = get_store()
        try:
            # ---- 前台兑换 ----
            if path == "/api/redeem":
                ip = self._client_ip()
                if not _rate_ok(ip):
                    return send_json(self, 429, {"ok": False,
                                                 "error": f"提交太频繁，请 {int(RATE_WINDOW)} 秒后再试"})
                keys = body.get("keys")
                if isinstance(keys, str):
                    keys = keys.splitlines()
                if not isinstance(keys, list):
                    return send_json(self, 400, {"ok": False, "error": "keys 必须是数组或多行文本"})
                keys = [normalize_key(k) for k in keys]
                keys = [k for k in keys if k]
                if not keys:
                    return send_json(self, 400, {"ok": False, "error": "没有有效卡密"})
                if len(keys) > 200:
                    return send_json(self, 400, {"ok": False, "error": "一次最多 200 个卡密"})
                results = store.redeem(
                    keys, ip=ip,
                    verify=_verify_batch if VERIFY_ON_REDEEM else None,
                    allow_exhausted=ALLOW_EXHAUSTED,
                    max_rounds=REDEEM_ROUNDS,
                )
                ok_n = sum(1 for r in results if r.get("ok"))
                return send_json(self, 200, {
                    "ok": True, "total": len(results), "success": ok_n,
                    "failed": len(results) - ok_n, "verified": VERIFY_ON_REDEEM,
                    "results": results,
                })

            # ---- 开放 API：加货（需静态 key）----
            if path in ("/api/pub/stock", "/api/pub/add", "/api/pub/restock"):
                key = self.headers.get("X-API-Key") or body.get("api_key") or ""
                if not hmac.compare_digest(str(key), API_KEY):
                    time.sleep(0.4)
                    return send_json(self, 401, {"ok": False, "error": "无效的 API key"})
                text = body.get("text")
                if text is None:
                    text = body.get("lines") or body.get("data")
                if isinstance(text, list):
                    text = "\n".join(str(x) for x in text)
                if not str(text or "").strip():
                    return send_json(self, 400, {"ok": False, "error": "缺少 text（库存内容，一行一条）"})
                prefix = str(body.get("prefix") or API_PREFIX_DEFAULT)
                # 供应商标记：provider_name 为主，provider / supplier 也认
                provider = str(body.get("provider_name")
                               or body.get("provider")
                               or body.get("supplier") or "").strip()
                res = store.add_stock_with_cards(
                    str(text), prefix=prefix,
                    note=str(body.get("note") or "api"),
                    batch=str(body.get("batch") or ""),
                    provider=provider)
                return send_json(self, 200, {
                    "ok": True,
                    "added": res.get("added", 0),
                    "skipped_dup": res.get("skipped_dup", 0),
                    "invalid": res.get("invalid", 0),
                    "invalid_lines": res.get("invalid_lines", []),
                    "card_count": res.get("card_count", 0),
                    "cards": res.get("cards", []),
                    "batch": res.get("batch"),
                    "provider_name": res.get("provider") or "",
                    "stock": store.stock_stats(),
                })

            # ---- 后台登录 ----
            if path == "/api/admin/login":
                user = str(body.get("username") or "")
                pw = str(body.get("password") or "")
                # 用 compare_digest 避免按字符早退造成的时序差异
                good = hmac.compare_digest(user, ADMIN_USER) and hmac.compare_digest(pw, ADMIN_PASS)
                if not good:
                    time.sleep(0.6)  # 拖慢暴力破解
                    return send_json(self, 401, {"ok": False, "error": "用户名或密码错误"})
                tok = _new_session()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header(
                    "Set-Cookie",
                    f"{SESSION_COOKIE}={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL}",
                )
                payload = json.dumps({"ok": True}).encode()
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return None

            if path == "/api/admin/logout":
                tok = self._cookie(SESSION_COOKIE)
                with _sess_lock:
                    _sessions.pop(tok or "", None)
                return send_json(self, 200, {"ok": True})

            # ---- 以下都需要管理员 ----
            if path.startswith("/api/admin/"):
                if not self._need_admin():
                    return None

            if path == "/api/admin/stock/add":
                res = store.add_stock(
                    str(body.get("text") or ""),
                    provider=str(body.get("provider_name") or body.get("provider") or ""))
                return send_json(self, 200, {"ok": True, **res, "stock": store.stock_stats()})

            if path == "/api/admin/stock/status":
                n = store.set_stock_status(body.get("ids") or [], str(body.get("status") or "available"))
                return send_json(self, 200, {"ok": True, "changed": n, "stock": store.stock_stats()})

            if path == "/api/admin/stock/delete":
                n = store.delete_stock(body.get("ids") or [])
                return send_json(self, 200, {"ok": True, "removed": n, "stock": store.stock_stats()})

            if path == "/api/admin/stock/check":
                # 后台主动巡检：把库存里的死号/耗尽号提前挑出来，
                # 这样兑换时基本一次就能命中活号，用户不用等。
                # body: { status?: "available", ids?: [...], limit?: int, workers?: int }
                ids = body.get("ids") or None
                want_status = str(body.get("status") or "available")
                limit = int(body.get("limit") or 200)
                rows = store.stock_for_check(
                    ids=ids, status=None if ids else want_status, limit=limit)
                if not rows:
                    return send_json(self, 200, {"ok": True, "total": 0,
                                                 "summary": {}, "stock": store.stock_stats(),
                                                 "message": "没有待检查的条目"})
                results = checker.check_many(
                    rows, proxy=CHECK_PROXY,
                    workers=int(body.get("workers") or CHECK_WORKERS),
                    timeout=CHECK_TIMEOUT)
                applied = store.apply_check_results(results, allow_exhausted=ALLOW_EXHAUSTED)
                return send_json(self, 200, {
                    "ok": True, "total": len(results),
                    "summary": checker.summarize(results),
                    "applied": applied, "stock": store.stock_stats(),
                    "details": [{k: r.get(k) for k in
                                 ("stock_email", "verdict", "http", "plan_type",
                                  "used_percent", "detail", "email_match", "ms")}
                                for r in results][:200],
                })

            if path == "/api/admin/cards/generate":
                keys = store.generate_cards(
                    int(body.get("count") or 1),
                    prefix=str(body.get("prefix") or "KM"),
                    note=str(body.get("note") or ""),
                    batch=str(body.get("batch") or ""),
                )
                return send_json(self, 200, {"ok": True, "count": len(keys),
                                             "keys": keys, "cards": store.card_stats()})

            if path == "/api/admin/cards/import":
                res = store.import_cards(str(body.get("text") or ""),
                                         note=str(body.get("note") or ""),
                                         batch=str(body.get("batch") or ""))
                return send_json(self, 200, {"ok": True, **res, "cards": store.card_stats()})

            if path == "/api/admin/cards/status":
                n = store.set_card_status(body.get("keys") or [], str(body.get("status") or "unused"))
                return send_json(self, 200, {"ok": True, "changed": n, "cards": store.card_stats()})

            return send_json(self, 404, {"ok": False, "error": "not found"})
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            return send_json(self, 500, {"ok": False, "error": "服务器内部错误"})


def main() -> None:
    ap = argparse.ArgumentParser(description="卡密提取站")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8870)
    args = ap.parse_args()

    store = get_store()
    print(f"卡密提取站  →  http://{args.host}:{args.port}")
    print(f"  后台      →  http://{args.host}:{args.port}{ADMIN_PATH}   ({ADMIN_USER})")
    print(f"  库存      →  {store.stock_stats()}")
    print(f"  卡密      →  {store.card_stats()}")
    if not _PASS_FROM_ENV:
        print(f"  [!] 没设 ADMIN_PASS，本次随机生成：{ADMIN_PASS}")
        print("      （重启就会变。正式部署请设环境变量 ADMIN_USER / ADMIN_PASS）")
    if not _KEY_FROM_ENV:
        print(f"  [!] 没设 CARDKEY_API_KEY，本次随机生成：{API_KEY}")
        print("      （重启就会变。要长期用请设环境变量 CARDKEY_API_KEY）")
    if args.host not in ("127.0.0.1", "localhost"):
        print("  [!] 对外监听中：本站会明文返回 accessToken，务必让 Cloudflare/反代回源走 HTTPS")

    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
