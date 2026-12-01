---
description: "能跑不等于能上线。这一篇讲生产化的四件事：流式在真实部署里会遇到的缓冲、断连、重连问题；会话存储怎么选、怎么防越权；多租户怎么隔离与限额；以及流式失败时怎么降级兜底。"
---
# 生产化：流式、会话存储与多租户

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 进阶文。讲把模型接进产品之后会遇到的生产问题：SSE 流式在反向代理下的缓冲与断线重连语义、会话存储的选型与越权防护、多租户的隔离与限额、流式失败时的降级路径。文中引用的行为语义、字段名与官方文档明确写出的限制取自官方文档（核对时间 2026-12-01），未引用的性能数字一概不写。 | 2026-12-01 |

> 本文是「大模型开发」赛道 L7 阶段的进阶文。起步文见 [应用开发入门：把模型接进你的后端](./backend-integration/index.md)。

上一篇的后端能跑了。这一篇处理**上线之后才会暴露的问题**。

我把它归成四组：

| 组 | 问题 | 典型症状 |
| --- | --- | --- |
| **A 流式落地** | 代理缓冲、断线、重连 | 「流式失效了」——一次性蹦出全部文字 |
| **B 会话存储** | 存哪、怎么防越权 | 用户 A 看到了用户 B 的对话 |
| **C 多租户** | 隔离、限额 | 一个人刷爆全站额度 |
| **D 降级兜底** | 失败怎么办 | 上游 5xx 时用户看到白屏 |

这四组有一个共同点：**它们在本地开发时一个都不会出现。** 本地 `localhost` 没有代理、没有断线、没有邻居、没有上游故障。

---

## 一、第 A 组：流式落地

### 1.1 症状：流式变批式

用户报「流式没生效，憋了一会儿全出来了」。

根因几乎总是**反向代理的缓冲**。nginx 默认会缓冲上游响应，把上游的小块数据攒起来再一次性发给浏览器。你的 SSE 事件在服务端产生得很勤快，到达浏览器时却被攒成了一坨。

**排查顺序**（从最常见到最罕见）：

1. **反向代理缓冲** —— 绝大多数情况；
2. **应用层没 flush** —— 流式生成器里忘了 flush；
3. **CDN / 网关缓冲** —— 有些 CDN 默认缓冲响应体；
4. **浏览器缓冲** —— 可能性最低，但也存在。

### 1.2 nginx 侧要配什么

`proxy_buffering off` 是核心那一行。完整一点：

```nginx
location /api/ {
    proxy_pass         http://127.0.0.1:8000;
    proxy_http_version 1.1;

    proxy_buffering    off;        # 核心：不要缓冲
    proxy_cache        off;

    proxy_set_header   Connection '';   # 清掉 Connection 头，走 keep-alive
    proxy_set_header   Host $host;
    proxy_set_header   X-Real-IP $remote_addr;

    # 读超时要放宽——流式响应可能持续很久
    proxy_read_timeout 3600s;
}
```

几个点值得展开：

**`proxy_http_version 1.1`** —— HTTP/1.0 不支持流式，必须是 1.1。

**`proxy_set_header Connection ''`** —— 清空 `Connection` 头，让 nginx 与上游保持长连接。清掉之后 nginx 会自动用 keep-alive。

**`proxy_read_timeout`** —— 默认的读超时对流式响应可能不够。一个生成长回答的请求，中间如果超过读超时没有数据，nginx 会**主动断开**。表现是「流到一半断了」。

**顺带说一句**：这条 `proxy_buffering off` 也是你自己博客站流式的配置项（这个仓库的 `publish/` 流水线里有对应的配置）。它不是 LLM 特有的问题——任何 SSE 场景都要配。

### 1.3 应用层：生成器要 flush

如果你的后端框架是 ASGI（FastAPI / Starlette），返回 `StreamingResponse` 时，生成器里的 yield 会自动推给客户端。但如果你自己管理 socket 或用了缓冲的中间层，就得显式 flush：

```python
async def gen():
    async for event in upstream_stream:
        yield f"data: {event.to_json()}\n\n"
    # 结束由上游的结束事件或连接关闭表达

return StreamingResponse(gen(), media_type="text/event-stream")
```

> `[DONE]` 是 OpenAI 兼容惯例，**不在 SSE 规范里**；SSE 规范中流的结束靠连接关闭表达。透传时不要自己造这个标记。

**自检方法**：直接用 `curl -N` 打你自己的后端：

```bash
curl -N http://127.0.0.1:8000/api/chat
```

`-N` 关闭 curl 自己的缓冲。如果 `curl -N` 看到逐行蹦出来、但浏览器里是整块出现，那问题在代理层，不在应用层。

### 1.4 断线重连：`Last-Event-ID` 语义

SSE 规范定义了重连机制：客户端重连时会在请求里带上 `Last-Event-ID` 头，值为**它最后收到的那个带 `id:` 字段的事件的 id**。

```text
id: 42
data: {"text": "下一段"}

（断线）

（重连）
GET /api/chat
Last-Event-ID: 42
```

服务端收到 `Last-Event-ID: 42`，就应该**从 43 开始补发**。

这条语义有个前提：**服务端得能重放**。也就是你得给每个事件编号，并且留着已发出去的历史。

三种做法：

| 做法 | 实现 | 适用 |
| --- | --- | --- |
| **不实现重放** | 直接告诉客户端「断了就重发整条请求」 | 短回答、幂等任务 |
| **服务端重放** | 存已发事件，收到 `Last-Event-ID` 就补发 | 长回答、有状态流 |
| **客户端重试整条** | 前端捕获断流，重发整条请求 | 多数场景够用 |

**大多数应用选第三种。** 因为「重放半截回答」这个功能，实现成本不低，而收益有限——用户重发一次请求，通常也就多花一点 token。

但如果你要做第三种，有一件事必须知道：

> **流式消费不会被 SDK 自动重试。** OpenAI SDK 文档明确写了：stream 的消费不自动重试，因为重放请求可能把已经交付给应用的内容**重复一遍**。

所以流式的重试必须你自己做，而且你要能接受「可能重复一段内容」——所以**重发整条请求**比「重放半截」更安全。

### 1.5 心跳：防中间设备掐连接

很多反向代理、负载均衡器、云网关都有**空闲超时**：连接上一定时间没有数据就被关掉。

流式模型在「思考」阶段可能几秒到几十秒不出一个字（尤其推理模型），这就可能撞上空闲超时。

解法是定期发一个**注释行**（SSE 里以 `:` 开头的内容会被客户端忽略）：

```python
import asyncio

async def gen():
    async for event in upstream_stream:
        yield f"data: {event.to_json()}\n\n"
    # 结束标记由上游决定，不自己造

async def with_heartbeat(source, interval=15):
    """每 interval 秒发一个 SSE 注释行，防止中间设备掐掉空闲连接。"""
    it = source.__aiter__()
    while True:
        try:
            chunk = await asyncio.wait_for(it.__anext__(), timeout=interval)
        except asyncio.TimeoutError:
            yield ": keep-alive\n\n"     # 注释行，客户端忽略
            continue
        yield chunk
```

`": keep-alive\n\n"` 是标准的 SSE 注释形式，浏览器和 `EventSource` 会忽略它，但中间的代理设备看到有流量就不会掐连接。

**如果心跳由上游推理服务负责，就不用自己写。** 两家本地运行时都自带这个开关：

| 运行时 | 参数 | 默认值 |
| --- | --- | --- |
| vLLM | `--sse-keep-alive-interval` | **0（关闭）**，要显式开启 |
| llama.cpp | `--sse-ping-interval` | **30 秒**（`-1` 关闭） |

这跟 nginx 的 `proxy_read_timeout` 默认 **60 秒** 是一组需要一起看的数字：心跳间隔必须小于读超时，否则连接先被掐断，心跳还没发出去。

### 1.6 本组要点

| 症状 | 先查 |
| --- | --- |
| 一次性蹦出全部文字 | 反向代理 `proxy_buffering off` |
| 流到一半断了 | `proxy_read_timeout` |
| 长时间无输出后断 | 空闲超时 → 加心跳 |
| 应用层就卡住 | 生成器没 flush；用 `curl -N` 区分是应用还是代理 |

---

## 二、第 B 组：会话存储

### 2.1 存哪：三种选择

| 存储 | 适合 | 不适合 |
| --- | --- | --- |
| **关系库**（PostgreSQL / MySQL） | 会话要长期留、要查询、要审计 | 极高频、超短生命周期的会话 |
| **Redis** | 高频读写、会话有 TTL | 需要复杂查询、需要长期留存 |
| **对象存储**（S3 之类） | 归档、导出、审计留痕 | 需要频繁读改写 |

**最常见的答案是关系库**：会话数据本身不大，但你要查「这个用户的所有会话」「上周的对话」，而且多半你已经有 Postgres 了。

> 这个仓库自己的内容就在 Postgres 里，存文章、存审校记录、存各种台账——会话表和它们是同一类东西。具体怎么建表、怎么防越权，可以看 [PostgreSQL 索引与查询](../../../postgresql/L3-index-and-query/_index.md) 那一阶段。

### 2.2 表结构：会话和消息分开

```sql
-- 会话
CREATE TABLE chat_session (
    id           UUID PRIMARY KEY,
    user_id      TEXT        NOT NULL,          -- 关键：会话归属谁
    title        TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 消息
CREATE TABLE chat_message (
    id            BIGSERIAL PRIMARY KEY,
    session_id    UUID        NOT NULL REFERENCES chat_session(id) ON DELETE CASCADE,
    role          TEXT        NOT NULL,          -- user / assistant / tool
    content       TEXT        NOT NULL,
    -- 可选：把 usage 存下来，成本才可追溯
    input_tokens       INTEGER,
    output_tokens      INTEGER,
    cached_tokens      INTEGER,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX ON chat_session (user_id, updated_at DESC);
CREATE INDEX ON chat_message (session_id, id);
```

三个要点：

1. **`user_id` 是必须的。** 没有归属的会话，等于全站共享一个抽屉。
2. **会话和消息分表。** 消息是追加的、会话是可变的，分开存才能高效地「加消息」而不必重写整行。
3. **usage 存进消息行。** 成本要能按会话、按用户、按天聚合出来，存的时候就得留。

### 2.3 防越权：最容易出事的三个地方

**这是本组最重要的一节。** 「用户 A 看到用户 B 的对话」这类事故，根源永远是**查询时没带 user_id**。

| 地方 | 错误写法 | 正确写法 |
| --- | --- | --- |
| 读会话 | `WHERE id = ?` | `WHERE id = ? AND user_id = ?` |
| 读消息 | `WHERE session_id = ?` | 先查出会话并校验归属，再取消息 |
| 删会话 | `WHERE id = ?` | `WHERE id = ? AND user_id = ?` |

第三种尤其隐蔽：**删除**越权一般不会立刻被发现，因为没人会去删别人的会话。

更稳的做法是**在数据访问层就强制带上 user_id**，而不是在每个调用点记得加。一个典型实现：

```python
def load_session(session_id: str, user_id: str) -> Session | None:
    row = db.query_one(
        "SELECT * FROM chat_session WHERE id = $1 AND user_id = $2",
        session_id, user_id,
    )
    return Session.from_row(row) if row else None
```

`user_id` 从**已验证的身份**里取，**永远不要从请求体或 query 参数里取**——那是攻击者能控制的地方。

### 2.4 上下文裁剪与会话存储的关系

会话存储存的是**全部历史**；发给模型的是**裁剪后的子集**。这两个是不同的东西，别混：

| | 存什么 | 给谁看 |
| --- | --- | --- |
| **完整历史** | 全部轮次 | 用户（历史记录）、审计 |
| **发给模型的上下文** | 裁剪后的（窗口 + 摘要） | 只有模型 |

裁剪策略见 [应用开发入门](./backend-integration/index.md) §2.7，和 [提示词与上下文工程](../../L3-prompt-context/prompt-and-context-engineering/index.md)。

**一条容易忽略的事**：裁剪之后，模型看到的历史和用户看到的历史**不一样**。如果用户问「我刚才说的那个叫什么」，模型可能答不上来（因为那轮被摘要掉了或裁掉了）。产品上要有预期，或者在裁剪时保留关键信息。

### 2.5 本组要点

- 会话和消息分两张表，`user_id` 必存；
- **每个查询都带 `user_id`**，最好在数据访问层强制；
- `user_id` 从已验证的身份取，不从请求参数取；
- 完整历史和发给模型的上下文是两回事，别混。

---

## 三、第 C 组：多租户

### 3.1 隔离的三个层次

| 层次 | 隔离什么 | 靠什么 |
| --- | --- | --- |
| **数据隔离** | 用户的会话、数据互相看不见 | `user_id` + 强制过滤（§2.3） |
| **配额隔离** | 一个用户不能刷爆全站的额度 | 按用户限流 + 按用户配额 |
| **成本隔离** | 能算出每个用户花了多少钱 | usage 落库 + 聚合 |

第三层经常被忘：**没有 usage 落库，就没法做成本隔离**，因为你不知道钱花在哪。

### 3.2 限流：两层

**第一层：请求频率。** 按用户（不是按 IP——同一个公司可能共用一个出口 IP）限流。

```
令牌桶：rate = 每秒允许的请求数，burst = 允许的突发量
```

**第二层：token 配额。** 频率限流挡不住「一个用户每分钟发 10 个请求、每个请求 10 万 token」。

```
月度配额 = Σ(该用户所有请求的 total_tokens)
```

计数口径跟 OpenAI 兼容端点一致：总输入 = `input_tokens` + `cache_creation_input_tokens` + `cache_read_input_tokens`（Anthropic 侧），OpenAI 侧是 `prompt_tokens`。

**配额用在哪**：请求进来时先查这个用户的已用量，超了就拒绝或降级。竞态用数据库的原子操作处理（`UPDATE ... WHERE used + cost <= limit`），不要「先查后写」。

### 3.3 降级：超额了怎么办

超配额不一定要硬拒。更好的做法是**降级**：

| 降级档 | 做法 |
| --- | --- |
| **换小模型** | 简单任务路由到更便宜的模型（见 [算清大模型的账](../../L6-eval-and-cost/cost-model-and-routing/index.md)） |
| **减上下文** | 裁掉历史，只保留最近一轮 |
| **排队** | 进队列，等配额重置 |
| **拒绝** | 明确告诉用户「本月额度已用完」 |

### 3.4 密钥：多租户下最危险的一环

两种做法：

| 做法 | 说明 |
| --- | --- |
| **平台持一把 key** | 所有用户共用你的 provider 账号，靠配额和限流控制 |
| **用户带自己的 key（BYOK）** | 用户填自己的 API key，你只做转发 |

BYOK 的好处是**成本直接归用户**，你不出钱；坏处是**用户填的 key 在你的服务器上**，你得保护好它。

如果做 BYOK：

- key 必须**加密存储**（不能明文落库）；
- **永远不返回给前端**（哪怕是「显示一下我填的 key」这种需求也不行）；
- 日志里**不能出现**完整 key；
- 用户改 key 时要有**审计记录**。

第一点特别容易犯：为了「让用户确认自己填对了」，而在页面上把 key 明文回显。**回显等于泄露**——浏览器会缓存，截图会留存。

### 3.5 本组要点

- 隔离分三层：数据、配额、成本；第三层依赖 usage 落库；
- 限流按用户不按 IP；token 配额是第二道防线；
- 超额优先降级（换小模型 / 减上下文）而不是硬拒；
- BYOK 的 key：加密存、不回显、不进日志、改动有审计。

---

## 四、第 D 组：降级兜底

### 4.1 一个上游调用要处理几种失败

| 失败 | 表现 | 该怎么办 |
| --- | --- | --- |
| **限流** | 429 | 退避后重试；SDK 默认会重试 2 次 |
| **服务端错误** | ≥500 | 退避后重试；同上 |
| **连接失败** | 超时 / 连不上 | 重试；注意流式不自动重试 |
| **超时** | `APITimeoutError` | 视场景决定是否重试 |
| **请求非法** | 400 / 422 | **不要重试**，重试也是错 |
| **认证失败** | 401 / 403 | **不要重试**，去告警 |
| **内容被拒** | `stop_reason: refusal` | 不是错误，是模型的决定，要向用户解释 |

**最后两行是最容易搞错的**：

- **4xx 不要无脑重试。** 400 说明你的请求有问题，重试 100 次还是 400。OpenAI SDK 默认只重试连接错误、408、409、429 和 ≥500 —— 400/401/403/422 **不在默认重试列表里**。
- **`refusal` 不是错误。** 模型拒绝回答时，返回的是正常响应（HTTP 200），只是 `stop_reason` 是 `refusal`。

Anthropic 的 `stop_reason` 有 **7 个值**，官方文档列得很全：

| 值 | 含义 | 你的代码该怎么处理 |
| --- | --- | --- |
| `end_turn` | 模型自然结束 | 正常完成 |
| `max_tokens` | 撞到 `max_tokens` 上限 | **输出被截断**，可能不是完整答案 |
| `stop_sequence` | 命中了你给的停止序列 | 正常完成 |
| `tool_use` | 模型调了工具 | 走工具分支 |
| `pause_turn` | 长轮次被暂停 | **把响应原样带回下一次请求**让模型继续 |
| `refusal` | 流式分类器介入处理潜在违规 | 给用户一个体面的提示，不是 500 |
| `model_context_window_exceeded` | 超出模型上下文窗口 | 裁剪上下文后重试 |

后三个是最容易漏处理的：`max_tokens` 意味着答案可能是**半截的**（JSON 也会截断到非法）；`pause_turn` 要求你把响应带回去继续；`model_context_window_exceeded` 说明该裁历史了。

另外 OpenAI 侧没有 `finish_reason` 这个字段——Responses API 用 `status` 加 `incomplete_details.reason`，Chat Completions 才有 `finish_reason`（`stop` / `length` / `tool_calls` / `content_filter` / `function_call`，最后一个已标 deprecated）。

### 4.2 兜底链条

一条实用的降级链：

```
用户请求
   ↓
你的后端
   ↓ 失败？
云端 API（首选）
   ↓ 失败？
自托管实例（vLLM / Ollama）
   ↓ 失败？
小模型 / 缓存结果 / 明确报错
```

**最后一档很重要**：兜底链的终点不能是「白屏」。即使全挂了，也要给用户一个明确的、能理解的提示，并记一条告警。

### 4.3 熔断：别把上游打挂

上游已经出问题时，你继续重试只会加剧问题（经典的 retry storm）。

**熔断器**的逻辑：

```
连续失败 N 次 → 打开熔断（直接失败，不再打上游）→ 等待 T 秒 → 半开（放一个请求试探）→ 成功则关闭
```

状态机很简单，但能避免「上游挂了之后，你的服务把上游的恢复也拖垮」。

三个参数：

| 参数 | 作用 |
| --- | --- |
| 失败阈值 N | 连续失败多少次就熔断 |
| 冷却时间 T | 熔断后等多久试探 |
| 半开请求数 | 试探时放几个请求过去 |

**熔断期间怎么办**：走降级链（§4.2），或者直接返回一个明确的错误。

### 4.4 告警：什么时候叫人

熔断打开的时候**必须有人知道**，否则你的服务会安静地降级一整天。

告警条件建议：

| 条件 | 含义 |
| --- | --- |
| 熔断打开 | 上游出问题了 |
| 降级比例突增 | 上游变慢或部分失败 |
| P95 延迟突破阈值 | 容量或上游问题 |
| 单用户 token 用量异常 | 可能是滥用或泄漏 |

告警要带**排障信息**：时间段、错误率、受影响的请求 ID。request_id 是你向上游对账的唯一凭据（见 [应用开发入门](./backend-integration/index.md) §5.1）。

### 4.5 本组要点

- 4xx 不重试，429/5xx/连接错误才重试；`refusal` 不是错误；
- 兜底链的终点是「明确报错 + 告警」，不是白屏；
- 熔断防 retry storm，熔断打开必须告警；
- 告警要带 request_id。

---

## 五、一份上线前自检清单

| 组 | 检查项 | 怎么验 | 通过标准 |
| --- | --- | --- | --- |
| A | 流式没被缓冲 | `curl -N` 打后端，再从浏览器访问 | 两者表现一致 |
| A | 空闲不掐连接 | 构造一个思考 60 秒的请求 | 流不断 |
| A | 断线能恢复 | 中途断网 | 前端有明确提示并能重试 |
| B | 越权读不到 | 用用户 A 的 token 查用户 B 的会话 | 404 / 403，不是数据 |
| B | 删除也带 user_id | 审查删除路径的 SQL | 每条 WHERE 都有归属条件 |
| B | 上下文有裁剪 | 模拟 50 轮对话 | 发给模型的 token 数有上限 |
| C | 能限流 | 同一用户连发 | 超阈值返回 429 |
| C | 有 token 配额 | 查某用户的累计 token | 能查到，且超了会拦 |
| C | BYOK 的 key 不回显 | 抓包看响应体 | 里面没有 key |
| D | 4xx 不重试 | 故意发非法请求 | 只打一次上游 |
| D | 熔断能开 | 指向一个假上游 | 连续失败后打开 |
| D | 熔断有告警 | 打开熔断 | 收到通知 |
| D | 全挂有提示 | 上游全断 | 用户看到明确错误，不是白屏 |

**每一项都该「故意制造一次失败」来验。** 这是本文反复出现的一句话：本地开发时，这些路径一个都不会被执行到。

---

## 六、边界与小结

本文只讲**生产化**。它没讲：

- 成本怎么按业务口径算、模型怎么分流 → [算清大模型的账](../../L6-eval-and-cost/cost-model-and-routing/index.md)
- 上线后怎么观测、怎么配告警 → [Agent 的可观测与护栏](../../L5-agent-serving/agent-observability-and-guardrails/index.md)
- 提示怎么写才能让输出稳定可解析 → [提示即代码](../../L3-prompt-context/prompt-as-code/index.md)
- 检索内容怎么防越权泄漏 → [检索增强实战](../../L4-rag/rag-in-practice/index.md)

四条带走的：

1. **流式落地的三个坑**：代理缓冲（`proxy_buffering off`）、空闲掐连接（心跳）、断线（`Last-Event-ID` 语义 + 客户端重发整条）。`curl -N` 是区分应用层还是代理层的关键工具。
2. **会话存储的核心是「每个查询都带 `user_id`」**，而且要在数据访问层强制。删除路径最容易漏。
3. **多租户隔离分三层**：数据、配额、成本。第三层依赖 usage 落库。BYOK 的 key 不回显、不进日志。
4. **失败要分类**：4xx 不重试，`refusal` 不是错误，熔断打开必须告警，兜底链终点是明确提示而不是白屏。

---

## 引用

本文涉及的行为语义与官方文档明确写出的限制，取自以下官方文档（核对时间：2026-12-01）：

| 事实 | 出处 |
| --- | --- |
| 默认重试 2 次，且默认重试的是连接错误、408、409、429、≥500（400/401/403/422 不在其中） | [OpenAI Python API library — PyPI（README）](https://pypi.org/project/openai/) |
| 错误类型分层：`RateLimitError` / `APIStatusError` / `APIConnectionError` / `APITimeoutError` 等 | 同上 |
| **流式消费不自动重试**（重放可能重复已交付内容） | 同上 |
| `_request_id` 来自 `x-request-id` 响应头，失败请求从 `APIStatusError.request_id` 取 | 同上 |
| Anthropic 侧输入 token 三段拆分（`input_tokens` / `cache_creation_input_tokens` / `cache_read_input_tokens`），总输入为三者之和 | [Anthropic — Prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching) |
| `stop_reason` 的 7 个枚举值（`end_turn` / `max_tokens` / `stop_sequence` / `tool_use` / `pause_turn` / `refusal` / `model_context_window_exceeded`）及其语义；流式下 `message_start` 事件中为 `null` | [Anthropic — Messages API](https://platform.claude.com/docs/en/api/messages) |
| OpenAI Chat Completions 的 `finish_reason` 枚举（`stop` / `length` / `tool_calls` / `content_filter` / `function_call`，后者已 deprecated） | [openai-python — ChatCompletion 类型定义](https://github.com/openai/openai-python/blob/main/src/openai/types/chat/chat_completion.py) |
| OpenAI Responses API 用 `status` + `incomplete_details.reason`（无 `finish_reason` 字段） | [openai-python — ResponseStatus 类型定义](https://github.com/openai/openai-python/blob/main/src/openai/types/responses/response_status.py) |
| OpenAI 侧 `usage.prompt_tokens` / `prompt_tokens_details.cached_tokens` | [OpenAI — Create chat completion](https://developers.openai.com/api/reference/chat/subresources/completions/methods/create/) |
| SSE 的 `Last-Event-ID` 重连语义与 `:` 注释行（心跳） | [HTML Living Standard — Server-sent events](https://html.spec.whatwg.org/multipage/server-sent-events.html) |
| nginx `proxy_buffering`、`proxy_http_version`、`proxy_read_timeout` 的语义 | [nginx — proxy_buffering](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_buffering) |
| nginx `proxy_buffering` 默认 on、`proxy_read_timeout` 默认 60s；`X-Accel-Buffering: no` 响应头 | [nginx — proxy_buffering](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_buffering)、[MDN — Using server-sent events](https://developer.mozilla.org/en-US/docs/Web/API/Server-sent_events/Using_server-sent_events) |
| vLLM `--sse-keep-alive-interval` 默认 0（关闭）；llama.cpp `--sse-ping-interval` 默认 30 秒 | [vLLM — CLI Guide](https://docs.vllm.cc/en/latest/cli/index.html)、[llama.cpp — Server README](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md) |
