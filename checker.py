"""
账号探活：`GET {base}/backend-api/wham/usage`

协议依据 codex-usage-quota-http.md。四态判定：

    ok         能用（未触顶）
    exhausted  额度已耗尽（limit_reached 或 used_percent >= 100）—— 号还活着，但没额度
    dead       401，或**明确**永久失效的 403（owner inactive / deactivated …）
    transient  网络错误、其它 4xx/5xx、JSON 解析失败 —— **绝不能当死号**

最后一条是这套判定里最要命的：把 transient 误判成 dead 会把好号一片片删掉。
所以 403 只有 body 命中明确标记才判 dead，其余一律 transient。

传输：默认先用 urllib（省一次进程），被 Cloudflare 挑战（403 + Cf-Mitigated）时
自动改用 curl 重试一次 —— 实测同一请求 urllib 会被 CF 挡、curl 能过，挑的是 TLS 指纹。
"""

from __future__ import annotations

import concurrent.futures as cf
import json
import re
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Iterable

DEFAULT_BASE = "https://chatgpt.com"
USAGE_PATH = "/backend-api/wham/usage"

# 与 Codex CLI 对齐，避免被当成异常客户端
CODEX_UA = "codex_cli_rs/0.76.0"

# 403 里命中这些才判永久死号，其余 403 一律 transient
PERMANENT_403 = re.compile(
    r"owner\s*inactive|account[_\s-]*deactivated|deactivated|suspended|banned|"
    r"account[_\s-]*disabled|terminated|closed",
    re.I,
)

VERDICT_OK = "ok"
VERDICT_EXHAUSTED = "exhausted"
VERDICT_DEAD = "dead"
VERDICT_TRANSIENT = "transient"


def _headers(at: str, account_id: str = "") -> dict[str, str]:
    h = {
        "Authorization": at if at.lower().startswith(("bearer ", "agentassertion ")) else f"Bearer {at}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": CODEX_UA,
        "originator": "codex_cli_rs",
        "OpenAI-Beta": "responses=experimental",
    }
    if account_id:
        h["chatgpt-account-id"] = account_id
    return h


def _via_urllib(url: str, headers: dict[str, str], proxy: str | None,
                timeout: float) -> tuple[int | None, str, str]:
    """返回 (状态码, body, 错误)。状态码 None 表示连不上。"""
    op = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {})
    )
    try:
        r = op.open(urllib.request.Request(url, headers=headers), timeout=timeout)
        return r.status, r.read().decode("utf-8", "replace"), ""
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        # 记下 CF 挑战标记，供上层决定要不要换 curl
        if exc.headers.get("Cf-Mitigated"):
            body = "__CF_CHALLENGE__" + body
        return exc.code, body, ""
    except Exception as exc:  # noqa: BLE001
        return None, "", f"{type(exc).__name__}: {str(exc)[:120]}"


def _via_curl(url: str, headers: dict[str, str], proxy: str | None,
              timeout: float) -> tuple[int | None, str, str]:
    cmd = ["curl", "-s", "-m", str(int(timeout)), "-w", "\n__HTTP__%{http_code}"]
    if proxy:
        cmd += ["--proxy", proxy]
    for k, v in headers.items():
        cmd += ["-H", f"{k}: {v}"]
    cmd.append(url)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 10)
    except FileNotFoundError:
        return None, "", "找不到 curl"
    except subprocess.TimeoutExpired:
        return None, "", f"curl 超时 {timeout}s"
    body, _, code = (p.stdout or "").rpartition("\n__HTTP__")
    try:
        return int(code.strip()), body, ""
    except ValueError:
        return None, body, (p.stderr or "curl 无输出")[:120]


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return None


def _reset_text(v: Any) -> str | None:
    """reset_at 可能是 ISO 字符串，也可能是 epoch 数字，统一存成文本。"""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return str(int(v))
    return str(v)


def parse_usage(body: str) -> dict[str, Any]:
    """解析 200 的 body。空 body / null / {} 都当作"没有额度信息"，不报错。"""
    out: dict[str, Any] = {
        "plan_type": None, "email": None, "account_id": None,
        "allowed": None, "limit_reached": None,
        "used_percent": None, "reset_at": None,
        "secondary_used_percent": None, "secondary_reset_at": None,
    }
    try:
        d = json.loads(body or "{}")
    except json.JSONDecodeError:
        return out
    if not isinstance(d, dict):
        return out

    out["plan_type"] = d.get("plan_type")
    out["email"] = d.get("email")
    out["account_id"] = d.get("account_id")

    rl = d.get("rate_limit")
    if not isinstance(rl, dict):
        return out          # rate_limit 缺失 → 视为无额度信息，上层当 ok
    out["allowed"] = rl.get("allowed") if isinstance(rl.get("allowed"), bool) else None
    out["limit_reached"] = rl.get("limit_reached") if isinstance(rl.get("limit_reached"), bool) else None

    pw = rl.get("primary_window")
    if isinstance(pw, dict):
        out["used_percent"] = _num(pw.get("used_percent"))
        out["reset_at"] = _reset_text(pw.get("reset_at"))
    sw = rl.get("secondary_window")
    if isinstance(sw, dict):
        out["secondary_used_percent"] = _num(sw.get("used_percent"))
        out["secondary_reset_at"] = _reset_text(sw.get("reset_at"))
    return out


def verdict_from_usage(u: dict[str, Any]) -> tuple[str, str]:
    """
    200 时的判定：limit_reached 为真、或 used_percent >= 100 → exhausted，否则 ok。

    注意 allowed=false **单独不判 exhausted**（可能是别的策略限制），与文档一致。
    used_percent 可能 >100（透支/统计延迟），一律按 >=100 处理。
    """
    used = u.get("used_percent")
    used_v = 0.0 if used is None else float(used)
    if u.get("limit_reached") is True or used_v >= 100:
        return VERDICT_EXHAUSTED, f"used={used_v:.0f}% limit_reached={u.get('limit_reached')}"
    return VERDICT_OK, f"used={used_v:.0f}%"


def check(
    access_token: str,
    *,
    account_id: str = "",
    proxy: str | None = None,
    timeout: float = 30.0,
    base: str = DEFAULT_BASE,
    allow_curl_fallback: bool = True,
) -> dict[str, Any]:
    """探活单个账号。永远返回结果 dict，不抛异常。"""
    at = (access_token or "").strip()
    res: dict[str, Any] = {
        "verdict": VERDICT_TRANSIENT, "http": None, "detail": "", "ms": 0,
        "plan_type": None, "email": None, "used_percent": None,
        "limit_reached": None, "allowed": None, "reset_at": None, "via": "urllib",
    }
    if not at:
        res.update(verdict=VERDICT_DEAD, detail="没有 accessToken")
        return res

    url = base.strip().rstrip("/") + USAGE_PATH
    headers = _headers(at, account_id)
    t0 = time.time()

    code, body, err = _via_urllib(url, headers, proxy, timeout)
    # 被 CF 挑战（TLS 指纹）→ 换 curl 再试一次
    if allow_curl_fallback and (code == 403 and body.startswith("__CF_CHALLENGE__")):
        code, body, err = _via_curl(url, headers, proxy, timeout)
        res["via"] = "curl"
    elif allow_curl_fallback and code is None:
        code, body, err = _via_curl(url, headers, proxy, timeout)
        res["via"] = "curl"
    body = body.replace("__CF_CHALLENGE__", "", 1)
    res["ms"] = int((time.time() - t0) * 1000)
    res["http"] = code

    if code is None:
        res.update(verdict=VERDICT_TRANSIENT, detail=err or "网络错误")
        return res

    if code == 200:
        u = parse_usage(body)
        if not body.strip():
            res.update(verdict=VERDICT_OK, detail="空 body，按 ok 处理")
            return res
        v, detail = verdict_from_usage(u)
        res.update(verdict=v, detail=detail, **{k: u.get(k) for k in
                   ("plan_type", "email", "used_percent", "limit_reached", "allowed", "reset_at")})
        return res

    if code == 401:
        res.update(verdict=VERDICT_DEAD, detail=f"401 鉴权失效: {body[:120]}")
        return res

    if code == 403:
        if PERMANENT_403.search(body):
            res.update(verdict=VERDICT_DEAD, detail=f"403 永久失效: {body[:120]}")
        else:
            # 数据中心 IP 常被 CF/风控干扰，这种一律当瞬时，绝不删号
            res.update(verdict=VERDICT_TRANSIENT, detail=f"403（非永久）: {body[:120]}")
        return res

    res.update(verdict=VERDICT_TRANSIENT, detail=f"HTTP {code}: {body[:140]}")
    return res


def check_many(
    items: Iterable[dict[str, Any]],
    *,
    proxy: str | None = None,
    workers: int = 6,
    timeout: float = 30.0,
    base: str = DEFAULT_BASE,
    on_done: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
) -> list[dict[str, Any]]:
    """
    并行探活。items 里每项需含 at，可选 account_id / id / email。
    返回与输入等长的结果列表（附带原 item 的 id / email 便于回写）。
    """
    rows = list(items)
    if not rows:
        return []

    def one(it: dict[str, Any]) -> dict[str, Any]:
        r = check(it.get("at") or "", account_id=it.get("account_id") or "",
                  proxy=proxy, timeout=timeout, base=base)
        r["id"] = it.get("id")
        r["stock_email"] = it.get("email")
        # 上游会回 email，和库存里的对不上说明这条数据有问题，单独标出来
        up = (r.get("email") or "").strip().lower()
        mine = (it.get("email") or "").strip().lower()
        r["email_match"] = None if not (up and mine) else (up == mine)
        if on_done:
            try:
                on_done(it, r)
            except Exception:  # noqa: BLE001
                pass
        return r

    with cf.ThreadPoolExecutor(max_workers=max(1, min(int(workers), 16))) as ex:
        return list(ex.map(one, rows))


def summarize(results: Iterable[dict[str, Any]]) -> dict[str, int]:
    c = {"total": 0, VERDICT_OK: 0, VERDICT_EXHAUSTED: 0,
         VERDICT_DEAD: 0, VERDICT_TRANSIENT: 0}
    for r in results:
        c["total"] += 1
        c[r.get("verdict", VERDICT_TRANSIENT)] = c.get(r.get("verdict", VERDICT_TRANSIENT), 0) + 1
    return c
