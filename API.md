# 卡密提取站 · API

对接发卡平台用。两个开放接口：**加货**（需 key）和**查数量**（公开）。

Base URL：`https://cdk.dstopology.com`

> ⚠ **请求要带一个正常的 `User-Agent`。** 站点在 Cloudflare 后面，
> **空 UA** 和 **Python 标准库的默认 UA（`Python-urllib/3.x`）** 会被判定成爬虫，
> 返回 **HTTP 403 + `error code: 1010`** —— 这是 Cloudflare 拦的，请求根本到不了后端。
>
> 带任意自己的标识即可，例如 `User-Agent: cardkey-client/1.0`。
> 实测 `curl`、`requests`、浏览器都不受影响，只有裸 `urllib` 需要手动加。

---

## 加货

给库存加账号，并按实际新增数量返回等量卡密。

```http
POST /api/pub/stock
X-API-Key: <你的 key>
Content-Type: application/json

{"text": "邮箱----邮件地址----AT\n邮箱2----邮件地址2----AT2"}
```

**请求字段**

| 字段 | 必填 | 说明 |
|---|---|---|
| `text` | 是 | 库存内容，一行一条。也接受数组 `["行1","行2"]` |
| `provider_name` | 否 | **供应商标记**，用于分供应商核算账单。也认 `provider` / `supplier` |
| `prefix` | 否 | 卡密前缀，默认 `KM` |
| `note` | 否 | 备注 |
| `batch` | 否 | 批次名，不填自动按时间生成 |

key 放请求头 `X-API-Key`（也支持 body 的 `api_key` 字段，但别放 URL —— 会进访问日志）。

**响应**

```json
{
  "ok": true,
  "added": 2,                              // 实际新增库存
  "skipped_dup": 1,                        // 邮箱重复，已跳过
  "invalid": 0,                            // 格式错误
  "invalid_lines": [],                     // 出错的行号
  "card_count": 2,                         // 生成的卡密数（== added）
  "cards": ["KM-VF86-M7AD-99HV-EKKW", "KM-EWYQ-BQW2-FT5F-GUBD"],
  "batch": "api-20260802-080544",
  "provider_name": "供应商甲",             // 回显，方便确认标对了
  "stock": { "total": 2, "available": 2, "...": 0 }
}
```

**上传 N 行 → 加 N 条库存 → 返回 N 张卡密**，一条货一张卡。重复邮箱会被跳过且不生成卡密，
所以 `card_count` 永远等于 `added`，不会出现卡密比货多。

> 卡密**不预绑**到具体某条库存，兑换时才绑。这样某条货是死号时还能探活换别的，
> 不会因为预绑死在一条坏数据上。

**供应商标记（对账用）**

有多个供货来源时，加货带上 `provider_name`，标记会落到**每一条库存**上：

```json
{"text": "...", "provider_name": "供应商甲"}
```

之后在后台「供应商核算」表里就能按供应商看到：供货多少、已售多少、
死号/耗尽多少、**坏号率**多少 —— 对账结算直接看这张表。

不填就是「未标记」，不影响使用；已有的老数据也归到「未标记」一组，不会丢。

**格式**

```
邮箱----邮件地址----AT
```

分隔符 3 个横杠以上都认（`----` 和 `-----` 都行）。只按前两个分隔符切，
所以 **AT 里含 `-` 不受影响**。

---

## 查数量

公开接口，不需要 key。

```http
GET /api/pub/stats
```

```json
{
  "ok": true,
  "available": 128,                        // 可直接售卖的库存
  "stock": {
    "total": 150, "available": 128, "checking": 0,
    "assigned": 15, "exhausted": 2, "dead": 5, "disabled": 0
  },
  "cards": { "total": 150, "unused": 135, "used": 15 }
}
```

只返回数量，不含任何账号或卡密明文。

---

## 兑换

前台在用，也可以直接调（比如你自己做发货机器人）。

```http
POST /api/redeem
Content-Type: application/json

{"keys": ["KM-XXXX-XXXX-XXXX-XXXX", "KM-YYYY-YYYY-YYYY-YYYY"]}
```

```json
{
  "ok": true, "total": 2, "success": 1, "failed": 1, "verified": true,
  "results": [
    { "key": "KM-XXXX-...", "ok": true, "repeat": false, "checked": true,
      "verdict": "ok", "email": "a@icloud.com",
      "line": "a@icloud.com----https://mail/x----eyJ..." },
    { "key": "KM-YYYY-...", "ok": false, "reason": "not_found",
      "message": "卡密不存在" }
  ]
}
```

取 `results[].line` 就是要给用户的那行 `邮箱----邮件地址----AT`。

**发放前会实时探活**，死号/额度耗尽的自动跳过换下一个，不会把失效账号发出去。

**幂等**：同一张卡重复提交返回的仍是同一个账号（`repeat: true`），不会重复扣库存，
用户丢了结果可以再查一次。

失败时的 `reason`：

| reason | 含义 |
|---|---|
| `not_found` | 卡密不存在 |
| `disabled` | 卡密被禁用 |
| `duplicate` | 同一次提交里重复了 |
| `out_of_stock` | 没有可用库存，或候选号都没通过探活 |

一次最多 200 个卡密；同 IP 限流 20 次/分钟。

---

## curl

```bash
KEY=ck_live_你的key
BASE=https://cdk.dstopology.com

# 加货（带供应商标记，用于对账）
curl -X POST $BASE/api/pub/stock \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"text":"a@icloud.com----https://mail/x----eyJhbGciOi...","provider_name":"供应商甲"}'

# 查库存
curl $BASE/api/pub/stats

# 兑换
curl -X POST $BASE/api/redeem \
  -H "Content-Type: application/json" \
  -d '{"keys":["KM-XXXX-XXXX-XXXX-XXXX"]}'
```

## Python

```python
import json, urllib.request

BASE = "https://cdk.dstopology.com"
KEY  = "ck_live_你的key"

# 必须带 UA，否则 Cloudflare 会拦掉 Python 的默认 UA（403 / error code 1010）
UA = "cardkey-client/1.0"


def _post(path: str, payload: dict, key: str | None = None) -> dict:
    headers = {"Content-Type": "application/json", "User-Agent": UA}
    if key:
        headers["X-API-Key"] = key
    req = urllib.request.Request(
        BASE + path, data=json.dumps(payload).encode(), headers=headers)
    return json.load(urllib.request.urlopen(req, timeout=120))


def add_stock(lines: list[str], provider: str = "") -> dict:
    """加货，返回等量卡密。provider 是供应商标记，用于对账核算。"""
    return _post("/api/pub/stock",
                 {"text": "\n".join(lines), "provider_name": provider}, KEY)


def redeem(keys: list[str]) -> list[dict]:
    """兑换，返回每张卡的结果；成功项的 line 就是要发给用户的那行。"""
    return _post("/api/redeem", {"keys": keys})["results"]


def stock_count() -> int:
    req = urllib.request.Request(BASE + "/api/pub/stats", headers={"User-Agent": UA})
    return json.load(urllib.request.urlopen(req, timeout=15))["available"]


r = add_stock(["a@icloud.com----https://mail/x----eyJ..."], provider="供应商甲")
print(r["cards"], "剩余", stock_count())
```

---

## 状态码

| 码 | 情况 |
|---|---|
| 200 | 成功（业务失败看 body 里的 `ok` 和 `reason`） |
| 400 | 参数问题（缺 `text`、`keys` 不是数组、超过 200 个） |
| 401 | API key 错误或缺失 |
| 403 + `error code: 1010` | **不是本站返回的**，是 Cloudflare 拦了你的 UA，见开头的说明 |
| 429 | 兑换限流（同 IP 20 次/分钟） |
| 500 | 服务端错误（不返回内部细节，详情在服务端日志） |

加货接口鉴权失败时固定延迟 0.4s，减缓暴力猜 key。

## 换 key

key 从服务器上的环境变量 `CARDKEY_API_KEY` 读（在 `~/cardkey-site/.env`）。改完重启容器：

```bash
cd ~/cardkey-site && vi .env && docker compose up -d
```
