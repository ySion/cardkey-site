"""
卡密提取站的数据层：库存 + 卡密。

设计要点：
  - **一卡一号**，且在兑换那一刻才绑定库存，避免预绑导致的浪费
  - **兑换幂等**：同一张卡再查还是返回同一个号（用户丢了结果能找回，也防止重复扣库存）
  - 落盘用「写临时文件 + 原子替换」，避免进程被杀时留下半截 JSON
  - 库存条目预留探活字段（alive / plan / checked_at），后续接账号探活直接填

数据文件：
  data/stock.json   库存（邮箱 / 邮件url / AT）
  data/cards.json   卡密
"""

from __future__ import annotations

import json
import re
import secrets
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DATA.mkdir(parents=True, exist_ok=True)

STOCK_PATH = DATA / "stock.json"
CARDS_PATH = DATA / "cards.json"

# 卡密字符集：去掉容易看混的 0/O/1/I/L
ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
KEY_PREFIX = "KM"
KEY_GROUPS = 4
KEY_GROUP_LEN = 4

# 库存行分隔符：用户习惯写 5 个横杠，邮箱池里是 4 个，两种都收
SEP_RE = re.compile(r"\s*-{3,}\s*")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _now() -> float:
    return time.time()


def _atomic_write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _load(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.is_file():
        return dict(default)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else dict(default)
    except (OSError, json.JSONDecodeError):
        return dict(default)


def make_key(prefix: str = KEY_PREFIX) -> str:
    groups = ["".join(secrets.choice(ALPHABET) for _ in range(KEY_GROUP_LEN))
              for _ in range(KEY_GROUPS)]
    return "-".join([prefix.upper().strip() or KEY_PREFIX, *groups])


def normalize_key(raw: str) -> str:
    """用户可能粘进空格/小写/全角横杠，统一成大写标准形。"""
    s = str(raw or "").strip().upper()
    s = s.replace("—", "-").replace("－", "-").replace("_", "-")
    s = re.sub(r"\s+", "", s)
    s = re.sub(r"-{2,}", "-", s)
    return s


def parse_stock_line(line: str) -> dict[str, Any] | None:
    """
    解析一行库存：邮箱----邮件url----AT

    横杠 3 个以上都认（用户写 5 个、邮箱池里是 4 个）。
    AT 里可能带 '-'，所以按前两个分隔符切，剩下的整体当 AT。
    """
    raw = str(line or "").strip()
    if not raw or raw.startswith("#"):
        return None
    parts = SEP_RE.split(raw)
    parts = [p.strip() for p in parts if p.strip()]
    if len(parts) < 3:
        return None
    email, mail_url = parts[0], parts[1]
    at = SEP_RE.split(raw, maxsplit=2)[2].strip() if len(parts) > 3 else parts[2]
    if not EMAIL_RE.match(email):
        return None
    if not at:
        return None
    return {"email": email, "mail_url": mail_url, "at": at, "raw": raw}


class Store:
    def __init__(self, stock_path: Path | None = None, cards_path: Path | None = None):
        self.stock_path = Path(stock_path) if stock_path else STOCK_PATH
        self.cards_path = Path(cards_path) if cards_path else CARDS_PATH
        self._lock = threading.RLock()
        self._stock: dict[str, Any] = _load(self.stock_path, {"items": []})
        self._cards: dict[str, Any] = _load(self.cards_path, {"cards": []})
        self._stock.setdefault("items", [])
        self._cards.setdefault("cards", [])

    # ---------------- 落盘 ----------------

    def _save_stock(self) -> None:
        self._stock["updated_at"] = _now()
        _atomic_write(self.stock_path, self._stock)

    def _save_cards(self) -> None:
        self._cards["updated_at"] = _now()
        _atomic_write(self.cards_path, self._cards)

    # ---------------- 库存 ----------------

    def add_stock(self, text: str, *, provider: str = "") -> dict[str, Any]:
        """
        批量导入库存。返回 {added, skipped_dup, invalid, invalid_lines}。
        邮箱重复的直接跳过（同一个号不该进两次库存）。

        provider 是供应商标记，落在每条库存上，用来分供应商核算账单
        （谁供了多少、卖出多少、死了多少）。不填就是空字符串（未标记）。
        """
        provider = str(provider or "").strip()[:60]
        added, dup, invalid = 0, 0, []
        with self._lock:
            seen = {str(it.get("email") or "").lower() for it in self._stock["items"]}
            for i, line in enumerate((text or "").splitlines(), 1):
                if not line.strip() or line.strip().startswith("#"):
                    continue
                item = parse_stock_line(line)
                if not item:
                    invalid.append({"line": i, "text": line.strip()[:80]})
                    continue
                if item["email"].lower() in seen:
                    dup += 1
                    continue
                seen.add(item["email"].lower())
                self._stock["items"].append({
                    "id": uuid.uuid4().hex[:12],
                    "email": item["email"],
                    "mail_url": item["mail_url"],
                    "at": item["at"],
                    "provider": provider,        # 供应商标记，用于分账核算
                    "status": "available",       # available | checking | assigned | exhausted | dead | disabled
                    "added_at": _now(),
                    "assigned_card": None,
                    "assigned_at": None,
                    # 探活预留，后续接上账号探活直接填
                    "check": {"alive": None, "plan": None, "checked_at": None, "error": None},
                })
                added += 1
            if added:
                self._save_stock()
        return {"added": added, "skipped_dup": dup,
                "invalid": len(invalid), "invalid_lines": invalid[:20]}

    def stock_stats(self) -> dict[str, int]:
        with self._lock:
            c = {"total": 0, "available": 0, "checking": 0, "assigned": 0,
                 "exhausted": 0, "dead": 0, "disabled": 0}
            for it in self._stock["items"]:
                c["total"] += 1
                k = it.get("status", "available")
                c[k] = c.get(k, 0) + 1
            return c

    def provider_stats(self) -> list[dict[str, Any]]:
        """
        分供应商核算：谁供了多少、卖出多少、死了多少。

        账单口径：
          total     供货总数
          sold      已发给用户（assigned）—— 通常按这个结算
          dead      探活判定失效
          exhausted 额度耗尽
          available 还没卖的
          bad_rate  (dead + exhausted) / total，坏号率；这批货质量如何一眼看到
        """
        agg: dict[str, dict[str, Any]] = {}
        with self._lock:
            for it in self._stock["items"]:
                name = str(it.get("provider") or "")
                a = agg.setdefault(name, {
                    "provider": name, "total": 0, "available": 0, "checking": 0,
                    "assigned": 0, "exhausted": 0, "dead": 0, "disabled": 0,
                    "first_at": None, "last_at": None,
                })
                a["total"] += 1
                st = it.get("status", "available")
                a[st] = a.get(st, 0) + 1
                t = it.get("added_at") or 0
                if t:
                    a["first_at"] = t if a["first_at"] is None else min(a["first_at"], t)
                    a["last_at"] = t if a["last_at"] is None else max(a["last_at"], t)
        out = []
        for a in agg.values():
            bad = a["dead"] + a["exhausted"]
            a["sold"] = a["assigned"]
            a["bad"] = bad
            a["bad_rate"] = round(bad * 100.0 / a["total"], 1) if a["total"] else 0.0
            out.append(a)
        # 供货多的排前面
        return sorted(out, key=lambda x: (-x["total"], x["provider"]))

    def list_stock(self, *, status: str | None = None, limit: int = 100,
                   offset: int = 0, q: str | None = None,
                   provider: str | None = None) -> dict[str, Any]:
        with self._lock:
            rows = list(self._stock["items"])
        if status:
            rows = [r for r in rows if r.get("status") == status]
        if provider is not None:
            # 传空串 = 筛「未标记供应商」的老数据
            want = provider.strip()
            rows = [r for r in rows if str(r.get("provider") or "") == want]
        if q:
            qn = q.strip().lower()
            rows = [r for r in rows if qn in str(r.get("email", "")).lower()]
        rows = sorted(rows, key=lambda r: r.get("added_at") or 0, reverse=True)
        total = len(rows)
        return {"total": total, "offset": offset,
                "items": [_public_stock(r) for r in rows[offset:offset + max(1, min(limit, 500))]]}

    def set_stock_status(self, ids: Iterable[str], status: str) -> int:
        want = set(ids)
        n = 0
        with self._lock:
            for it in self._stock["items"]:
                if it["id"] in want and it.get("status") != status:
                    it["status"] = status
                    n += 1
            if n:
                self._save_stock()
        return n

    def delete_stock(self, ids: Iterable[str]) -> int:
        want = set(ids)
        with self._lock:
            before = len(self._stock["items"])
            # 已绑定的不删，否则卡密会指向空
            self._stock["items"] = [
                it for it in self._stock["items"]
                if not (it["id"] in want and it.get("status") != "assigned")
            ]
            removed = before - len(self._stock["items"])
            if removed:
                self._save_stock()
        return removed

    # ---------------- 卡密 ----------------

    def add_stock_with_cards(
        self,
        text: str,
        *,
        prefix: str = KEY_PREFIX,
        note: str = "api",
        batch: str = "",
        provider: str = "",
    ) -> dict[str, Any]:
        """
        加货 API 的核心：导入库存，并为**每条实际新增的库存**生成一张卡密。

        「一条货一张卡密」——数量对等，但卡密**不预绑**到具体库存条目，
        兑换时才绑（这样某条货是死号时还能探活换别的，不会因为预绑而卡死）。
        重复邮箱被跳过时不生成卡密，所以卡密数 = 真正新增的库存数。

        RLock 可重入，两步在同一把锁内完成，并发下卡密数与新增库存数保持一致。
        """
        batch = batch or ("api-" + time.strftime("%Y%m%d-%H%M%S"))
        provider = str(provider or "").strip()[:60]
        with self._lock:
            res = self.add_stock(text, provider=provider)
            cards: list[str] = []
            if res.get("added", 0) > 0:
                cards = self.generate_cards(
                    res["added"], prefix=prefix,
                    note=note or ("api:" + provider if provider else "api"),
                    batch=batch)
            res["cards"] = cards
            res["card_count"] = len(cards)
            res["batch"] = batch
            res["provider"] = provider
        return res

    def generate_cards(self, count: int, *, prefix: str = KEY_PREFIX,
                       note: str = "", batch: str = "") -> list[str]:
        count = max(1, min(int(count), 5000))
        batch = batch or time.strftime("%Y%m%d-%H%M%S")
        made: list[str] = []
        with self._lock:
            exist = {c["key"] for c in self._cards["cards"]}
            while len(made) < count:
                k = make_key(prefix)
                if k in exist:
                    continue
                exist.add(k)
                made.append(k)
                self._cards["cards"].append({
                    "key": k, "status": "unused",     # unused | used | disabled
                    "created_at": _now(), "note": note, "batch": batch,
                    "used_at": None, "used_ip": None, "stock_id": None,
                })
            self._save_cards()
        return made

    def import_cards(self, text: str, *, note: str = "", batch: str = "") -> dict[str, Any]:
        """导入外部已有的卡密（比如发卡平台生成的）。"""
        added, dup, bad = 0, 0, 0
        batch = batch or time.strftime("%Y%m%d-%H%M%S")
        with self._lock:
            exist = {c["key"] for c in self._cards["cards"]}
            for line in (text or "").splitlines():
                k = normalize_key(line)
                if not k or k.startswith("#"):
                    continue
                if len(k) < 6:
                    bad += 1
                    continue
                if k in exist:
                    dup += 1
                    continue
                exist.add(k)
                self._cards["cards"].append({
                    "key": k, "status": "unused",
                    "created_at": _now(), "note": note, "batch": batch,
                    "used_at": None, "used_ip": None, "stock_id": None,
                })
                added += 1
            if added:
                self._save_cards()
        return {"added": added, "skipped_dup": dup, "invalid": bad}

    def card_stats(self) -> dict[str, int]:
        with self._lock:
            c = {"total": 0, "unused": 0, "used": 0, "disabled": 0}
            for k in self._cards["cards"]:
                c["total"] += 1
                c[k.get("status", "unused")] = c.get(k.get("status", "unused"), 0) + 1
            return c

    def list_cards(self, *, status: str | None = None, batch: str | None = None,
                   limit: int = 100, offset: int = 0, q: str | None = None) -> dict[str, Any]:
        with self._lock:
            rows = list(self._cards["cards"])
            stock_by_id = {it["id"]: it for it in self._stock["items"]}
        if status:
            rows = [r for r in rows if r.get("status") == status]
        if batch:
            rows = [r for r in rows if r.get("batch") == batch]
        if q:
            qn = normalize_key(q)
            rows = [r for r in rows if qn in r.get("key", "")]
        rows = sorted(rows, key=lambda r: r.get("created_at") or 0, reverse=True)
        total = len(rows)
        page = rows[offset:offset + max(1, min(limit, 1000))]
        out = []
        for r in page:
            d = dict(r)
            st = stock_by_id.get(r.get("stock_id") or "")
            d["email"] = st.get("email") if st else None
            out.append(d)
        return {"total": total, "offset": offset, "items": out}

    def batches(self) -> list[dict[str, Any]]:
        with self._lock:
            agg: dict[str, dict[str, Any]] = {}
            for c in self._cards["cards"]:
                b = c.get("batch") or "-"
                a = agg.setdefault(b, {"batch": b, "total": 0, "unused": 0, "used": 0, "disabled": 0})
                a["total"] += 1
                a[c.get("status", "unused")] = a.get(c.get("status", "unused"), 0) + 1
            return sorted(agg.values(), key=lambda x: x["batch"], reverse=True)

    def set_card_status(self, keys: Iterable[str], status: str) -> int:
        want = {normalize_key(k) for k in keys}
        n = 0
        with self._lock:
            for c in self._cards["cards"]:
                if c["key"] in want and c.get("status") != status:
                    # 已用过的不允许改回 unused，否则会二次占库存
                    if status == "unused" and c.get("status") == "used":
                        continue
                    c["status"] = status
                    n += 1
            if n:
                self._save_cards()
        return n

    # ---------------- 兑换 ----------------

    def _reserve_unlocked(self, n: int) -> list[dict[str, Any]]:
        """把 n 个 available 标成 checking 并返回（供锁外探活用）。"""
        picked: list[dict[str, Any]] = []
        for it in self._stock["items"]:
            if len(picked) >= n:
                break
            if it.get("status") == "available":
                it["status"] = "checking"
                it["checking_at"] = _now()
                picked.append(it)
        return picked

    def release_stale_checking(self, older_than: float = 300.0) -> int:
        """
        把卡在 checking 超过 N 秒的条目放回 available。

        进程在探活中途被杀会留下 checking 僵尸，不回收库存会越用越少。
        每次兑换前都调一下。
        """
        n = 0
        cutoff = _now() - older_than
        with self._lock:
            for it in self._stock["items"]:
                if it.get("status") == "checking" and (it.get("checking_at") or 0) < cutoff:
                    it["status"] = "available"
                    it["checking_at"] = None
                    n += 1
            if n:
                self._save_stock()
        return n

    def redeem(
        self,
        keys: Iterable[str],
        *,
        ip: str = "",
        verify: Any = None,
        allow_exhausted: bool = False,
        max_rounds: int = 4,
    ) -> list[dict[str, Any]]:
        """
        批量兑换。一卡一号，兑换时才绑库存；**幂等**（已用的卡再查返回同一个号）。

        传了 `verify(items) -> {stock_id: {"verdict": ok|exhausted|dead|transient, ...}}`
        就先探活再交付：只把 ok（allow_exhausted 时含 exhausted）的号发出去，
        死号标 dead、耗尽标 exhausted，然后**换下一个继续找**，直到轮次用尽。

        transient（网络抖动、非永久 403 等）**绝不标死号** —— 条目放回 available，
        误判一次就是白白毁掉一个好号。

        锁不跨网络请求：锁内预留 → 锁外探活 → 锁内提交。
        """
        self.release_stale_checking()
        results: dict[str, dict[str, Any]] = {}
        pending: list[str] = []

        # --- 分类：不存在 / 禁用 / 已用（幂等） / 待分配 ---
        with self._lock:
            cards_by_key = {c["key"]: c for c in self._cards["cards"]}
            stock_by_id = {it["id"]: it for it in self._stock["items"]}
            seen: set[str] = set()
            for raw in keys:
                key = normalize_key(raw)
                if not key:
                    continue
                if key in seen:
                    results[key] = {"key": key, "ok": False, "reason": "duplicate",
                                    "message": "同一次提交里重复了"}
                    continue
                seen.add(key)
                card = cards_by_key.get(key)
                if not card:
                    results[key] = {"key": key, "ok": False, "reason": "not_found",
                                    "message": "卡密不存在"}
                    continue
                if card.get("status") == "disabled":
                    results[key] = {"key": key, "ok": False, "reason": "disabled",
                                    "message": "卡密已被禁用"}
                    continue
                if card.get("status") == "used" and card.get("stock_id"):
                    it = stock_by_id.get(card["stock_id"])
                    if it:
                        results[key] = {"key": key, "ok": True, "repeat": True,
                                        "used_at": card.get("used_at"), **_account_of(it)}
                    else:
                        results[key] = {"key": key, "ok": False, "reason": "stock_missing",
                                        "message": "卡密已用但库存条目丢失，请联系管理员"}
                    continue
                pending.append(key)

        rounds = max(1, int(max_rounds)) if verify else 1
        for _round in range(rounds):
            if not pending:
                break

            with self._lock:
                # 多预留一些候选：死号/耗尽会消耗候选但不消耗卡，
                # 候选池要比待办卡数大，才能在**一轮内**跳过坏号命中好号。
                want_n = len(pending) + max(len(pending), 4)
                reserved = self._reserve_unlocked(want_n)
                snap = [{"id": it["id"], "email": it.get("email"), "at": it.get("at"),
                         "account_id": (it.get("check") or {}).get("account_id") or ""}
                        for it in reserved]
                if reserved:
                    self._save_stock()
            if not snap:
                break

            checks: dict[str, dict[str, Any]] = {}
            if verify:
                try:
                    checks = verify(snap) or {}
                except Exception as exc:  # noqa: BLE001
                    # 探活整体炸了 → 全当 transient，条目原样放回，不误伤库存
                    checks = {x["id"]: {"verdict": "transient",
                                        "detail": f"探活异常: {str(exc)[:100]}"} for x in snap}

            with self._lock:
                by_id = {it["id"]: it for it in self._stock["items"]}
                cards_by_key = {c["key"]: c for c in self._cards["cards"]}

                # 先按探活结果给每个候选定状态；ok 的进"可发放"队列
                good_ids: list[str] = []
                for x in snap:
                    it = by_id.get(x["id"])
                    if not it or it.get("status") != "checking":
                        continue
                    r = checks.get(x["id"]) or {"verdict": "ok"}
                    v = r.get("verdict", "ok")
                    _write_check(it, r)
                    if v == "ok" or (v == "exhausted" and allow_exhausted):
                        it["checking_at"] = None
                        good_ids.append(x["id"])          # 先留 checking，认领时再转 assigned
                    elif v == "dead":
                        it["status"] = "dead"; it["checking_at"] = None
                    elif v == "exhausted":
                        it["status"] = "exhausted"; it["checking_at"] = None
                    else:
                        it["status"] = "available"; it["checking_at"] = None   # transient 放回

                # 逐张卡认领一个 ok 号
                still: list[str] = []
                gi = 0
                for key in pending:
                    card = cards_by_key.get(key)
                    if not card:
                        continue
                    # **并发保护（TOCTOU）**：分类阶段确认卡是 unused，但中间释放过锁跑探活，
                    # 期间可能被另一个并发请求抢先绑定。提交前必须重新确认卡仍 unused，
                    # 否则同一张卡会被两个请求各绑一个号 → 库存超扣。
                    if card.get("status") == "used" and card.get("stock_id"):
                        it0 = by_id.get(card["stock_id"])
                        if it0:
                            results[key] = {"key": key, "ok": True, "repeat": True,
                                            "used_at": card.get("used_at"), **_account_of(it0)}
                        # 已被抢绑：这张卡不再认领新号，本轮预留的 good 号后面会放回
                        continue
                    if card.get("status") == "disabled":
                        results[key] = {"key": key, "ok": False, "reason": "disabled",
                                        "message": "卡密已被禁用"}
                        continue
                    if gi >= len(good_ids):
                        still.append(key)
                        continue
                    sid = good_ids[gi]; gi += 1
                    it = by_id.get(sid)
                    it["status"] = "assigned"
                    it["checking_at"] = None
                    it["assigned_card"] = key
                    it["assigned_at"] = _now()
                    card["status"] = "used"; card["used_at"] = _now()
                    card["used_ip"] = ip; card["stock_id"] = sid
                    results[key] = {"key": key, "ok": True, "repeat": False,
                                    "checked": bool(verify),
                                    "verdict": (checks.get(sid) or {}).get("verdict", "ok"),
                                    **_account_of(it)}

                # 没被认领的 ok 号放回 available，下次还能用
                for sid in good_ids[gi:]:
                    it = by_id.get(sid)
                    if it and it.get("status") == "checking":
                        it["status"] = "available"; it["checking_at"] = None

                self._save_stock()
                self._save_cards()
                pending = still

        for key in pending:
            results[key] = {"key": key, "ok": False, "reason": "out_of_stock",
                            "message": "暂无可用账号（库存不足，或候选号均未通过探活），请稍后再试"}

        # 按输入顺序返回
        out: list[dict[str, Any]] = []
        emitted: set[str] = set()
        for raw in keys:
            k = normalize_key(raw)
            if k and k in results and k not in emitted:
                emitted.add(k)
                out.append(results[k])
        return out

    # ---------------- 探活（预留） ----------------

    def update_check(self, stock_id: str, *, alive: bool | None = None,
                     plan: str | None = None, error: str | None = None) -> bool:
        with self._lock:
            for it in self._stock["items"]:
                if it["id"] == stock_id:
                    it["check"] = {"alive": alive, "plan": plan,
                                   "checked_at": _now(), "error": error}
                    self._save_stock()
                    return True
        return False

    def stock_for_check(self, *, ids: Iterable[str] | None = None,
                        status: str | None = "available",
                        limit: int = 500) -> list[dict[str, Any]]:
        """
        给探活用：返回带**明文 AT** 的条目快照。

        返回的是拷贝而不是内部对象引用 —— 探活在锁外跑，直接给引用会有并发读写风险。
        """
        want = set(ids) if ids else None
        out: list[dict[str, Any]] = []
        with self._lock:
            for it in self._stock["items"]:
                if want is not None:
                    if it["id"] not in want:
                        continue
                elif status and it.get("status") != status:
                    continue
                out.append({
                    "id": it["id"],
                    "email": it.get("email"),
                    "at": it.get("at"),
                    "account_id": (it.get("check") or {}).get("account_id") or "",
                })
                if len(out) >= limit:
                    break
        return out

    def apply_check_results(self, results: Iterable[dict[str, Any]], *,
                            allow_exhausted: bool = False) -> dict[str, int]:
        """
        把批量探活结果写回库存并调整状态。

        只动 available / checking / exhausted / dead 这几种；**已发出（assigned）的不动**
        —— 那个号已经交付给用户了，改状态没意义还会搅乱统计。

        transient 一律不改状态，只写检查记录。
        """
        applied = {"ok": 0, "exhausted": 0, "dead": 0, "transient": 0, "skipped": 0}
        movable = {"available", "checking", "exhausted", "dead"}
        with self._lock:
            by_id = {it["id"]: it for it in self._stock["items"]}
            for r in results:
                it = by_id.get(r.get("id") or "")
                if not it:
                    applied["skipped"] += 1
                    continue
                v = r.get("verdict") or "transient"
                _write_check(it, r)
                if it.get("status") not in movable:
                    applied["skipped"] += 1
                    continue
                if v == "ok":
                    it["status"] = "available"
                elif v == "exhausted":
                    it["status"] = "available" if allow_exhausted else "exhausted"
                elif v == "dead":
                    it["status"] = "dead"
                # transient 不改状态
                it["checking_at"] = None
                applied[v] = applied.get(v, 0) + 1
            self._save_stock()
        return applied


def _write_check(it: dict[str, Any], r: dict[str, Any]) -> None:
    """把探活结果写进库存条目。account_id 留下来，下次探活能直接带上。"""
    prev = it.get("check") or {}
    it["check"] = {
        "verdict": r.get("verdict"),
        "alive": r.get("verdict") in ("ok", "exhausted"),
        "plan": r.get("plan_type"),
        "used_percent": r.get("used_percent"),
        "limit_reached": r.get("limit_reached"),
        "reset_at": r.get("reset_at"),
        "http": r.get("http"),
        "detail": r.get("detail"),
        "email_match": r.get("email_match"),
        "account_id": r.get("account_id") or prev.get("account_id"),
        "checked_at": _now(),
    }


def _mask_at(at: str) -> str:
    s = str(at or "")
    return f"{s[:12]}…({len(s)} 字符)" if len(s) > 24 else ("已填" if s else "")


def _public_stock(it: dict[str, Any]) -> dict[str, Any]:
    """后台列表用：AT 脱敏，避免整页明文токен被截图带走。"""
    return {
        "id": it.get("id"),
        "email": it.get("email"),
        "provider": it.get("provider") or "",
        "mail_url": it.get("mail_url"),
        "at_masked": _mask_at(it.get("at") or ""),
        "at_len": len(str(it.get("at") or "")),
        "status": it.get("status"),
        "added_at": it.get("added_at"),
        "assigned_card": it.get("assigned_card"),
        "assigned_at": it.get("assigned_at"),
        "check": it.get("check") or {},
        "checking_at": it.get("checking_at"),
    }


def _account_of(it: dict[str, Any]) -> dict[str, Any]:
    """兑换结果：完整明文，这就是用户买的东西。"""
    return {
        "email": it.get("email"),
        "mail_url": it.get("mail_url"),
        "at": it.get("at"),
        "line": f"{it.get('email')}----{it.get('mail_url')}----{it.get('at')}",
    }


_store: Store | None = None
_store_lock = threading.Lock()


def get_store() -> Store:
    global _store
    with _store_lock:
        if _store is None:
            _store = Store()
        return _store
