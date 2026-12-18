# vip-unlock-service —— 精华系列解锁服务（M3）

设计正本：`design/精华系列与付费解锁设计.md` §9。这是 M3「服务端锁」的
全部服务端代码：出题判分不再走前端 bundle，答案与内容密钥从此不上前端。

## 三件东西

| 文件 | 是什么 | 部署到哪 |
| --- | --- | --- |
| `service.py` | 服务本体（stdlib 零依赖） | `/var/www/blog/vip-service/service.py`（CI rsync） |
| `vip-unlock.service` | systemd 单元模板 | `/etc/systemd/system/`（**手动装一次**） |
| `nginx-vip-unlock.conf` | nginx 反代模板 | 并进 growdu.cn 的 server{}（**手动装一次**） |

数据文件由 CI 自动 rsync（见下），**首次安装只有三步手工活**。

## 首次安装（服务器上，需要 sudo）

这几步动的是 `/etc` 与 systemd/nginx，本来就要 root——用 sudo 正常执行；
**唯一的准备动作是把单元里的 `User=` 改成你的部署用户名**（CI rsync 用它
写文件。不要 chown 成 www-data：服务以谁跑就该让 CI 以谁写，否则下次
rsync 撞所有权，部署变红。服务只监听 127.0.0.1，nginx 走 TCP 连它，
以部署用户跑没有任何问题）。

```bash
# 0. 前提：CI 已跑过一次 Deploy（service.py 与 data/ 已被 rsync 到
#    /var/www/blog/vip-service/，属主是部署用户），或手动从仓库拷。

# 1. 改单元里的 User=/Group= 为你的部署用户名，然后：
sudo cp <仓库>/tools/vip-unlock-service/vip-unlock.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now vip-unlock
systemctl status vip-unlock          # active (running) 即可

# 2. nginx：把 nginx-vip-unlock.conf 的 location 块并进 growdu.cn 的
#    server{}（记得先在 http{} 里定义 limit_req_zone，见模板注释），
sudo nginx -t && sudo systemctl reload nginx
```

装好后的自检：

```bash
curl -s http://127.0.0.1:8761/healthz          # {"ok": true}
curl -s https://growdu.cn/_unlock/quiz | head  # 出题，无 answer 字段
```

## CI 自动化了什么

- **build 作业**：把 `vip/quiz.json`、`vip/content-key`、`service.py` 打进
  `vip-service-data` artifact（随构建产物走，retention 3 天，仓库私有）；
- **deploy 作业**：下载 artifact 后 rsync 到 `/var/www/blog/vip-service/`，若 systemd
  单元已安装则自动 restart——**之后改题库/换密钥只需正常推代码**，首次
  装单元之前这一步只发 warning 不拦部署。

## 日常运维

| 要做什么 | 怎么做 |
| --- | --- |
| 改题库 | 私有仓改 `quiz.json` → 推公开仓（CI 检出私有仓）→ 自动部署 |
| 吊销某个凭证 | 把它的 nonce 加进 `/var/www/blog/vip-service/data/revoked.json`（JSON 数组），即刻生效 |
| 吊销全部凭证 | 删掉 `data/secret`，重启服务（自动重新生成） |
| 换正文密钥 | 私有仓换 `content-key` → 推送（所有锁定页重加密，旧凭证拿旧密钥会解不开，需重新解锁） |
| **开启付费（M4）** | 私有仓建 `afdian.json`（见下节）→ 推送；关闭就把 `enabled` 改 false |
| 补发兑换码 | 服务器 `data/codes.json` 里按订单查码；人工补发 = 直接把码发给买家 |
| 调每轮题数 | 单元里 `Environment=VIP_QUIZ_N=`（3–5，拍板） |

## 收款码直付（M4'，主推模式——无兑换码，批准后当场可看）

用户拍板：不走爱发电，支付宝/微信收款码直收；**付款批准后当场解锁**，
凭证只活本次会话（sessionStorage + 12h TTL），会话失效重新付款重新批准。
无手续费，代价是每单人工对账。

**开启**：私有仓建 `vip/pay.json`：

```json
{"enabled": true}
```

推送后 CI 自动部署，服务的 `/answer` 切换为资格闸模式，解锁中心的支付屏
变成「收款码 + 申报表单」（收款码复用站上 `/medias/reward/` 的两张图）。

**买家流程**：扫码付款 → 支付屏提交「渠道 + 转账单号」→ 等批准 →
回页面输同一单号 → 当场解锁（本次会话内有效）。

**你的对账操作**（服务器上改一个文件，立刻生效——claims.json 是实时真相，
服务每次查询都从盘上读）：

```bash
ssh root@growdu.cn "python3 -c \"\
import json, pathlib\
p = pathlib.Path('/var/www/blog/vip-service/data/claims.json')\
d = json.loads(p.read_text())\
ref = '买家提交的单号'\
d['claims'][ref]['approved'] = True\
d['claims'][ref]['approved_at'] = int(__import__('time').time())\
p.write_text(json.dumps(d, ensure_ascii=False, indent=1))\
print('approved', ref)\""
```

对账口径：核对**你自己的收款记录**里有没有这个单号（金额+单号），有才批。
 fraudulent 申报（假单号）批不过你的对账，天然安全。

## 爱发电（可选的自动发码方案）

## 爱发电付费配置（可选，自动发码）

**定位**：收款码直付的对账是人工的；若单量大想要自动即时发码，
可启用爱发电（平台抽成换自动化）。

**前置**：爱发电账号 → 创建一个固定方案（如「精华系列解锁」），拿到
`user_id`（爱发电后台可见）与方案的 `plan_id`（方案页 URL 里）。

**私有仓建 `vip/afdian.json`**：

```json
{
  "enabled": true,
  "user_id": "你的爱发电 user_id",
  "plan_id": "你的方案 plan_id",
  "url": "https://afdian.net/a/<你的主页>"
}
```

**爱发电后台 → 开发者 → Webhook 地址填**：

```
https://growdu.cn/_unlock/afdian/webhook
```

推送后 CI 自动部署；服务的 `/answer` 立即切换为「资格闸」模式：答题全对
只发 10 分钟资格凭证，解锁中心展示支付步骤 → 买家支付 → 爱发电回调按订单
幂等发码（`codes.json`）→ 买家输入爱发电用户 ID 领码 → 兑换换全权凭证
（绑定兑换码，正文渲染时垫零宽水印，泄露文本可溯源到码）。

**关掉付费**：`enabled` 改 false → 推送；`/answer` 恢复 M3 行为（答题直接
发全权凭证），webhook 端点整体 404。

边界：签名校验用 md5(user_id + 订单紧凑 JSON)（爱发电文档口径，两种序列
化都试）；回调无用户身份，码按 `user_id` 关联——爱发电用户 ID 是随机串，
猜不中；限频与幂等照旧。

## 边界（诚实声明）

- 限频在内存（重启清零），答题爆破上限 ≈ 20 次/分/IP × 每轮命中率；要更紧在
  nginx 加 `limit_req`；
- 解锁后密钥存浏览器 localStorage——**拿到密钥的人可以一直本地解密**，吊销只
  对「服务端再取」有效；这是无注册系统的设计边界（设计 §10）；
- M4 支付 webhook 落在本服务（爱发电）：`afdian.json` 未配置时整体 404，
  配置后按订单幂等发码、码一次性、兑换绑 nonce 可溯源。
