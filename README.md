# 卡密提取站

用户粘卡密 → 换出账号。一张卡密对应一个 `邮箱----邮件地址----AT`。

只用 Python 标准库，**没有任何第三方依赖**。

```
run.cmd                     或   python server.py --host 127.0.0.1 --port 8870
```

| | |
|---|---|
| 前台 | <http://127.0.0.1:8870> |
| 后台 | <http://127.0.0.1:8870/ggbo> |
| 管理员 | 环境变量 `ADMIN_USER` / `ADMIN_PASS`（不设则随机生成，启动日志里打印） |

## 用法

**后台补货**：一行一个，`邮箱----邮件地址----AT`。横杠 3 个以上都认（`----` 和 `-----` 都行），
邮箱重复自动跳过，格式错误的行会把行号报出来。AT 里含 `-` 不受影响（只按前两个分隔符切）。

**后台发卡**：填数量 → 生成 → 复制。也可以把发卡平台已有的卡密导进来。
卡密形如 `KM-A3F9-K2M7-P8QR-T5WX`，字符集去掉了 `0/O/1/I/L`。

**前台提取**：粘卡密（一行一个）→ 提取 → 一行一个结果，可整段复制或下载 txt。

## 部署（Docker + Cloudflare）

容器只绑 `127.0.0.1:8870`，公网流量一律经 nginx 反代进来 —— 这站会**明文返回
accessToken**，绝不能直接把端口暴露到公网。

```bash
git clone https://github.com/ySion/cardkey-site.git
cd cardkey-site
cp .env.example .env && vi .env      # 填 ADMIN_PASS / CARDKEY_API_KEY
docker compose up -d --build
docker compose logs -f               # 看启动日志
```

`.env` 至少要填这几项（不填会随机生成，重启就变）：

```
ADMIN_USER=你的用户名
ADMIN_PASS=强密码
ADMIN_PATH=换个隐蔽路径          # 可选，默认 ggbo
CARDKEY_API_KEY=ck_你的加货key
```

数据落在宿主机 `./data/`（volume 挂载），容器重建不丢。备份直接备份这个目录。

### 反代：和已有 Caddy 共存

如果机器上已经有 Caddy 占着 80/443（比如别的项目在跑），最干净的做法是让 cardkey
容器**加入 Caddy 的网络、完全不暴露端口到宿主机**，由 Caddy 用容器名反代。

`docker-compose.override.yml`（本机配置，不进仓库）：

```yaml
services:
  cardkey:
    ports: !override []          # 不暴露到宿主机，只有 Caddy 能访问
    networks: [caddy]

networks:
  caddy:
    external: true
    name: <caddy 所在的 docker 网络名>
```

Caddyfile 追加：

```caddy
cdk.example.com {
	reverse_proxy cardkey-site:8870 {
		transport http {
			read_timeout 300s      # 兑换要逐个探活，一批卡可能跑一分钟以上
			write_timeout 300s
		}
	}
}
```

改完 **先校验再热重载**，不要 restart（会中断同一个 Caddy 上的其他站点）：

```bash
docker exec <caddy> caddy validate --config /etc/caddy/Caddyfile
docker exec -w /etc/caddy <caddy> caddy reload --config /etc/caddy/Caddyfile
```

服务端限流按真实访客 IP 算：优先读 `CF-Connecting-IP`，其次 `X-Forwarded-For`。

### Cloudflare 设置

1. DNS 里加记录指向服务器 IP，**开橙云代理**
2. SSL/TLS 模式 **Full** 或 **Full (strict)**
3. **源站防火墙只放行 Cloudflare 回源 IP 段**，其余拒绝

第 3 条最容易漏也最致命：不做的话，别人拿到源站 IP 就能绕过 Cloudflare 直连，
HTTPS、WAF、限流全部失效，后台和加货 API 等于裸奔。

> 后台路径务必用 `ADMIN_PATH` 换成随机值，再在 Cloudflare 加一条只允许你自己 IP
> 访问该路径的规则。

## 部署时踩过的坑

**别给 Caddy 写 `tls internal`。** 直觉上会觉得「CF 橙云会拦截 ACME 挑战，所以只能自签」，
实际相反：HTTP-01 挑战能正常穿过 Cloudflare，Caddy 几秒就签下 Let's Encrypt 真证书。
写了 `tls internal` 反而用自签证书，Cloudflare 在 Full (strict) 下拒绝，返回 **526**。
去掉它让 Caddy 自动申请即可。

**`data/` 里的文件属主是 root。** 容器内进程以 root 运行，写出来的 `stock.json` /
`cards.json` 就是 `root:root 644`，宿主机上的普通用户改不动（重定向会静默失败）。
要清数据用容器身份：

```bash
docker compose stop
docker run --rm -v "$PWD/data:/d" alpine sh -c 'echo "{\"items\": []}" > /d/stock.json'
docker compose start
```

**清数据要等容器完全停止。** 服务退出时会把内存里的状态再落盘一次，
容器没停干净就改文件，启动后会被覆盖回去。

## 开放 API

给外部系统（发卡平台等）自动加货和查库存用。

### 加货（需静态 key）

```
POST /api/pub/stock
Header: X-API-Key: <你的 CARDKEY_API_KEY>
Body:   {"text": "邮箱----邮件地址----AT\n邮箱2----邮件地址2----AT2"}
```

上传 N 行 → 加 N 条库存 + **生成 N 张卡密**（数量对等）。重复邮箱自动跳过、不生成卡密，
所以卡密数 = 真正新增的库存数。卡密**不预绑**到具体库存，兑换时才绑——这样某条货是死号时
仍能探活换别的。

响应：

```json
{
  "ok": true,
  "added": 2,            // 新增库存
  "skipped_dup": 1,      // 邮箱重复跳过
  "invalid": 1,          // 格式错误
  "card_count": 2,       // 生成的卡密数（= added）
  "cards": ["KM-XXXX-...", "KM-YYYY-..."],
  "batch": "api-20260802-124045",
  "stock": { ... }
}
```

curl：

```bash
curl -X POST http://127.0.0.1:8870/api/pub/stock \
  -H "X-API-Key: $CARDKEY_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"text":"a@icloud.com----https://mail/x----eyJ..."}'
```

可选参数：`prefix`（卡密前缀，默认 KM）、`note`、`batch`。
key 也可放在 body 的 `api_key` 字段（但更建议用 header，别写进 URL）。

### 查数量（公开，无需 key）

```
GET /api/pub/stats
```

```json
{
  "ok": true,
  "available": 128,                          // 可直接售卖的可用库存
  "stock": {"total":150,"available":128,"assigned":15,"dead":5,"exhausted":2,...},
  "cards": {"total":150,"unused":135,"used":15}
}
```

### key 管理

静态 key 从环境变量 `CARDKEY_API_KEY` 读。**没设时会随机生成一个并打印在启动日志里**
（重启就变），所以正式部署一定要设 env 固定下来。源码里不含任何可用密钥。

> 加货接口鉴权错误时会固定延迟 0.4s，减缓暴力猜 key。对外务必配合 HTTPS，
> 否则 key 会在链路上明文传输。

## 账号探活（防止发死号给顾客）

兑换时**每个账号在发出前都实时探活**，走 `GET /backend-api/wham/usage`
（协议见 `codex-usage-quota-http.md`）。四态判定：

| verdict | 含义 | 处理 |
|---|---|---|
| `ok` | 能用，未触顶 | 发给用户 |
| `exhausted` | 额度耗尽（`limit_reached` 或 used ≥ 100） | 默认不发，标记后换下一个 |
| `dead` | 401，或明确永久失效的 403（owner inactive 等） | 标死号，换下一个 |
| `transient` | 网络错误、非永久 403、5xx、JSON 解析失败 | **绝不标死号**，放回库存，换别的再试 |

最后一条是重点：把 transient 误判成 dead 会一片片毁掉好号，所以 403 只有 body
命中明确标记才判死，其余一律瞬时。

兑换一张卡时，若第一个候选号是死号/耗尽，会**自动跳过并换下一个**（一轮多备候选、
最多 4 轮），直到命中活号或库存耗尽。死号不会算到用户头上。

**后台「批量探活」**：主动巡检可用库存，提前把死号/耗尽号挑出来，这样兑换时
基本一次命中，用户少等。库存列表有「探活」列显示 verdict / 套餐 / 用量。

传输默认 urllib，被 Cloudflare 挑战（TLS 指纹）时自动切 curl 重试 —— 实测同一请求
urllib 被挡、curl 能过。

几个开关在 `server.py` 顶部：

```
VERIFY_ON_REDEEM   兑换时是否探活（环境变量 CARDKEY_VERIFY=0 可关）
ALLOW_EXHAUSTED    额度耗尽的号是否也发（默认 False）
CHECK_PROXY        探活走代理（默认直连；数据中心 IP 可能被风控，可填 http://127.0.0.1:7890）
CHECK_WORKERS      并行探活数（默认 6）
```

## 几个刻意的设计

**兑换时才绑库存。** 不预先把卡和号绑定，避免卡没卖出去而号被占着。

**兑换幂等。** 同一张卡再提交，返回的仍是当初那个号，不会二次扣库存 —— 用户丢了结果能自己找回，
你也不用手工补。前台会标「重复查询」。

**库存不足不扣卡。** 没有可用库存时卡密保持 `unused`，不会白扣。

**AT 在后台列表里脱敏**（只显示前 12 位 + 长度），避免整页明文 token 被截图带走。
兑换结果给用户的是完整明文 —— 那本来就是他买的东西。

**限流**：同一 IP 60 秒内最多 20 次兑换请求。

## 数据

```
data/stock.json    库存
data/cards.json    卡密
```

都是「写临时文件 + 原子替换」，进程被杀不会留半截 JSON。备份直接拷这两个文件。

库存条目里预留了探活字段，等接账号探活时直接填：

```json
"check": {"alive": null, "plan": null, "checked_at": null, "error": null}
```

`store.py` 里已经有 `stock_for_check()`（拿带 AT 的条目）和 `update_check()`（写回结果）两个钩子。

## 自测

```
python test_flow.py
```

对着已启动的服务跑，覆盖鉴权 / 补库存 / 发卡 / 兑换 / 幂等 / 库存耗尽 / 禁用卡 / 重复提交。
当前 **28 项全通过**。

## 安全须知

这个站会**明文返回 accessToken**，默认只绑 `127.0.0.1`。

要对外开放，至少得先做这三件事：

1. 前面加 HTTPS（Nginx/Caddy 反代），否则 AT 和卡密在链路上是明文
2. 换掉写死的管理员密码，并给 `/ggbo` 加一层 IP 白名单或 Basic Auth
3. 会话 token 现在存在内存里，重启即失效；多进程部署需要换成共享存储

`--host 0.0.0.0` 启动时程序会打印一条提醒。
