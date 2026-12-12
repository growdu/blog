---
description: "MCP 的规范本体和扩展是两回事。这一篇用官方扩展总览、2026-07-28 规范 changelog 与三个扩展的规范原文，讲清扩展的生命周期与协商机制、Skills over MCP 的完整性校验链、Tasks 的句柄语义、File Uploads 的实验状态，以及无状态化地基对实现方的影响。"
---
# MCP 的扩展体系：规范本体、Skills、Tasks 与 File Uploads

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 深挖文。讲 MCP 这一轮变更的骨架：规范本体与扩展的分层、扩展的生命周期与协商机制、Skills over MCP 的完整性与审批链、Tasks 的句柄语义、File Uploads 的实验状态，以及 `2026-07-28` 无状态化对实现方的影响。文中所有接口名、字段名、状态值与错误码取自 MCP 官方规范、扩展文档与 Anthropic 官方公告（核对时间 2026-12-03），官方未给出的口径一律标注为「官方未给出」。 | 2026-12-03 |

> 本文是「大模型开发」合集 L5 系列的第四篇。同系列前三篇：
>
> - [Agent、工具调用与推理服务：把能跑的东西变成能上线的服务](./agent-and-inference-serving/index.md)
> - [Agent 的可观测与护栏：多步任务怎么不跑飞](./agent-observability-and-guardrails/index.md)
> - [多智能体协作：supervisor、专家并行与 handoff](./multi-agent-collaboration/index.md)
>
> 第三篇的 §5 已经交代过 `2026-07-28` 规范本体的骨架（无状态化、`server/discover`、两种传输、授权）。
> 这一篇不重复那部分，只补上它没覆盖的另一半：**扩展体系**——Skills、Tasks、File Uploads
> 分别是什么、在协议里占什么位置、实现方要做什么。

「MCP 和 Skills 合体了」——这句话在产品层没错，在协议层是错的。

官方把这一轮拆成了三层，三层的稳定性完全不同。把它们混着讲，做出来的实现就会在半年后
遇到「官方说没变，但我们升不动了」的窘境。这一篇先把层次摆平，再逐个拆扩展。

---

## 一、地图：规范本体、扩展、客户端实现

### 1.1 三层结构

| 层 | 内容 | 谁改 | 稳定性 |
| --- | --- | --- | --- |
| **核心规范** | 原语、传输、生命周期、授权、错误码 | 规范修订 | 修订内行为固定，破坏性变更只在修订点 |
| **扩展** | 规范之外的可选能力，自带标识符与阶段 | 扩展维护者 | 见 §1.3 的三级规则 |
| **客户端实现** | 谁真的支持了哪些扩展 | 各家客户端 | 官方支持矩阵由社区维护，只反映实现覆盖 |

规范修订的历史序列是 `2024-11-05` → `2025-03-26` → `2025-06-18` → `2025-11-25` →
`2026-07-28`（当前最新）。这个序列本身就是一条判断线索：MCP 两年五改，
每一次都在动协议本体，而不是只加功能。

### 1.2 扩展是什么

官方扩展总览里的定义是「MCP extensions are optional additions to the specification that
define capabilities beyond the core protocol」——扩展是规范之外的**可选增量**，
不是规范的一个章节。

扩展用标识符识别，格式是 `{vendor-prefix}/{extension-name}`，官方扩展统一用
`io.modelcontextprotocol/` 前缀。第三方扩展要用自己拥有的反向域名做前缀，
格式与 Java 包名一致，避免撞名。

### 1.3 生命周期：三级，各有不同的承诺

扩展生命周期由 SEP-3392 定义，规则直接决定实现方该按什么强度依赖它。

| 阶段 | 允许的变更 | 批准人 | 入口 | 实现方能指望什么 |
| --- | --- | --- | --- | --- |
| **Experimental** | 任何时候可改，不通知 | 扩展维护者 | 维护者添加，或新建 `experimental-ext-` 仓库 | **什么都指望不上**：设计可能变，可能消失 |
| **Beta** | 偏好增量变更，破坏性变更应罕见 | 扩展维护者 | Extensions Track SEP | 欢迎真实使用，破坏性变更要记进 changelog |
| **Stable** | 只随新的核心规范修订 | 扩展维护者 | 第二个 Extensions Track SEP | 修订内行为固定 |

三条要记住的细节：

1. 扩展**从 Experimental 起步**，除非核心维护者投票豁免，否则必须经过 Beta。
2. 每个 Beta 扩展都要声明自己的归宿——是转 Stable，还是被提升进核心规范；**在 Beta 期间这个归宿还可能改**。
3. 扩展标识符在阶段变化时**不变**。新旧行为需要在同一修订内共存时，才启用新标识符。

### 1.4 三个扩展的实际分级

这是全篇最该先记住的一张表——三个常被并列宣传的能力，成熟度差了三级。

| 能力 | 扩展标识符 | 阶段 | 归宿 | 协议状态 |
| --- | --- | --- | --- | --- |
| **Tasks** | `io.modelcontextprotocol/tasks` | Beta | to Core | 官方扩展，SEP-2663 从核心协议里搬出来 |
| **Skills over MCP** | `io.modelcontextprotocol/skills` | Beta | **官方未给出** | 官方扩展，SEP-2640 已 Final |
| **File Uploads** | `io.modelcontextprotocol/files` | **Experimental** | 未提交 SEP | 草案状态 Draft，仓库名带 `experimental-ext-` 前缀 |

再补一条对照：官方扩展仓库里还有 OAuth Client Credentials 与 Enterprise-Managed
Authorization（均 Stable）、MCP Apps（Stable）、Server Cards（Beta）、Events（Beta）。

**File Uploads 是唯一一个连 Beta 都没到的**——它的 README 明确写着「不属于 MCP 规范，
也未提议为 SEP，工作组迭代期间预期有破坏性变更」。

### 1.5 协商机制：能力放在每个请求的 `_meta` 里

`2026-07-28` 给 `ClientCapabilities` 和 `ServerCapabilities` 都加了 `extensions` 字段，
扩展协商由此成为规范的一部分。规则有两条：

- **客户端**在**每个请求**的 `_meta` 里声明扩展支持：

  ```json
  {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": {
      "name": "get_weather",
      "arguments": { "location": "New York" },
      "_meta": {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {
          "extensions": {
            "io.modelcontextprotocol/tasks": {}
          }
        },
        "io.modelcontextprotocol/clientInfo": { "name": "ExampleClient", "version": "1.0.0" }
      }
    }
  }
  ```

- **服务器**在 `server/discover` 的响应里声明：

  ```json
  {
    "jsonrpc": "2.0",
    "id": 1,
    "result": {
      "resultType": "complete",
      "supportedVersions": ["2026-07-28"],
      "capabilities": {
        "tools": {},
        "extensions": { "io.modelcontextprotocol/tasks": {} }
      },
      "_meta": {
        "io.modelcontextprotocol/serverInfo": { "name": "ExampleServer", "version": "1.0.0" }
      },
      "ttlMs": 3600000,
      "cacheScope": "public"
    }
  }
  ```

`2025-11-25` 及更早的版本没有这套机制，扩展是在 `initialize` 握手里用
`params.capabilities.extensions` 协商的。官方把这些旧写法标为「不是该版本发布 schema 的一部分，
支持它不是一致性要求」，但仍建议 SDK 能透传这个字段，让扩展在多个协议版本下行为一致。

**降级规则只有一句话**：一边支持一边不支持时，支持方要么退回核心协议行为，
要么在扩展是必需的情况下明确拒绝。官方给的正面例子是——提供 UI 增强工具的服务器，
仍应为不支持 UI 扩展的客户端返回有意义的文本内容。

---

## 二、Skills over MCP：把「怎么用」也放进协议

### 2.1 它解决的是什么问题

工具可用不等于会用。接一个 CRM 系统，查询客户、改销售状态都能做，
但什么时候该改状态、客户怎么分类、跟进前要查哪些资料，这些业务经验不在工具签名里。

官方给的解法是让 MCP 服务器**同时提供工作流说明与配套文件**。
客户端先看到技能的名字和描述，需要时再把正文加载进上下文。

### 2.2 文件格式不重新设计，扩展只管发现与传输

一个 Skill 是一个目录，里面有一个 `SKILL.md` 和若干支撑文件，遵循 Agent Skills 规范
（`agentskills.io/specification`）。`SKILL.md` 必须以 YAML frontmatter 开头，
至少含 `name` 与 `description`，且父目录名的最后一段必须与 `name` 一致。

扩展本身只负责两件事：**怎么发现**、**怎么取**。

### 2.3 能力协商与三个接口

服务器要支持 Skills，**必须**在 `server/discover` 里同时声明 `resources` 能力
与 `io.modelcontextprotocol/skills` 扩展，并且**必须**实现 `skills/list` 与 `skills/get`。

| 接口 | 作用 | 关键约束 |
| --- | --- | --- |
| `skills/list` | 列出服务器提供的技能 | 支持分页与缓存；每条 entry 是完整的 |
| `skills/get` | 按 URI 取单个技能 | 服务器列出过的必须能按 URI 查到；没列出过的也必须能查 |
| `resources/directory/read` | 列目录的直接子项 | **可选**，由 `directoryRead: true` 开启，默认 `false` |

两条容易踩的约束：**客户端 MUST NOT 在观察到服务器声明之前调用** `skills/list` /
`skills/get`；**客户端 MUST NOT 调用** `resources/directory/read`，除非服务器声明了
`directoryRead: true`。

`skills/list` 的每条 entry 有三个字段：

- `uri`——`SKILL.md` 的资源 URI，形如 `skill://code-review/SKILL.md`；
- `frontmatter`——原样保留的全部 YAML 字段，含 `name` 与 `description`；
- `resources`——**完整文件清单**，或字符串 `"dynamic"`（生成内容没有稳定摘要时用）。

清单里每一项都要带 URI、`digest`（`sha256:...`）与 `size`（字节数）。
声明为 `"dynamic"` 的技能，host 可以直接拒绝接受。

list 与 get 的结果**必须**带 `resultType: "complete"`、`ttlMs` 与 `cacheScope`。
官方特别注明：这两个缓存字段描述的是新鲜度与共享范围，**不提供内容完整性**。

### 2.4 完整性链：四步校验，缺一不可

这是整个扩展里最该抄进实现的部分。host 在技能激活期间保留它使用的 entry，
至少保留到该技能的 `SKILL.md` 离开模型上下文为止。对有清单的技能，host **必须**：

1. 把文件读取限制在保留清单内的 URI；
2. 使用前校验每个文件的**原始字节数**与 **SHA-256 摘要**；
3. 解析 `SKILL.md` 的 frontmatter，与 entry 里的 `frontmatter` **逐字段比对**；
4. **不得**使用校验失败的内容——发现过期元数据就用 `skills/get` 刷新 entry。

持久化的用户批准**必须**绑定完整的文件 URI 集合与摘要。文件有改动、新增或删除，
批准就失效，host 必须重新取得批准才能加载或执行。

官方对摘要的定性很克制，值得原样记住：

> Digests establish consistency with the server's manifest, not trust in its content.

摘要只保证「拿到的字节和清单对得上」，**不代表内容可信**。

### 2.5 审批与安全：六条硬要求

| 要求 | 官方口径 |
| --- | --- |
| 不得静默替换 | 同名技能不得互相悄悄顶替 |
| 来源必须带 | 加载的内容要打上来源服务器标签，资源读取绑定到该服务器 |
| 跨服务器要逐次批 | 跨服务器读取需要显式的逐次批准，且要写明是哪两个服务器 |
| 内容不可信 | 技能内容一律当作不可信输入 |
| 权限逐个批 | `allowed-tools` 这类权限授予需要按技能逐个取得用户批准 |
| 嵌套要重新批 | 激活嵌套技能前要拿到新的用户同意 |

还有一条读文件的纪律：**host MUST NOT 提前取文件**——连接时不行、列举时不行、
批准时也不行。用户批准这一步只需要清单，不需要真把文件拉下来。

### 2.6 规模与错误码

服务器**不应该**让单个技能超过 **512 个文件或 16 MiB**（含 `SKILL.md`）；
host **必须**支持到这个上限，可以支持更大。

错误处理分两类：**协议层**错误只有两种——未知技能 / 未知文件 / 非法目录 URI 返回
`-32602`（Invalid params），内部失败返回 `-32603`（Internal error）；
**host 层**条件（摘要、大小、frontmatter、清单不匹配）不是协议错误，
处理方式是拒绝内容并刷新 entry。

---

## 三、Tasks：把长任务从「阻塞」改成「句柄」

### 3.1 解决三个具体问题

官方文档开头就说明了为什么不能一直阻塞：

| 问题 | 阻塞式调用的困境 | Tasks 的做法 |
| --- | --- | --- |
| 长连接 | 连接被整个占住，很多客户端与传输中间件几秒就超时 | 返回句柄，连接立刻释放 |
| 崩溃恢复 | 客户端挂了，正在跑的活没人接 | `taskId` 是持久句柄，重启后凭它继续轮询 |
| 进度可见 | 客户端只能干等 | 任务带状态与可选状态消息 |

### 3.2 生命周期五态

| 状态 | 含义 |
| --- | --- |
| `working` | 正在执行 |
| `input_required` | 服务器需要客户端输入，看 `inputRequests` |
| `completed` | 执行完成，`result` 字段是最终输出 |
| `failed` | 执行中出错，`error` 字段是 JSON-RPC 错误 |
| `cancelled` | 已取消（**不一定被采纳**） |

`completed`、`failed`、`cancelled` 是**终态**，到达后状态不再变化。

### 3.3 四个方法与多态结果

服务器判断某个请求会耗时，就返回任务句柄而不是最终结果：

1. **创建**——服务器返回 `CreateTaskResult`（由 `resultType: "task"` 标识），
   含 `taskId`、初始状态、`ttlMs` 与建议轮询间隔 `pollIntervalMs`。
   **任务必须在响应发出之前就持久化**，这是硬要求。
2. **轮询**——客户端调 `tasks/get` 带上 `taskId`，响应带当前状态；
   终态下带最终 `result` 或 `error`。
3. **回填**——状态是 `input_required` 时，`tasks/get` 的响应带 `inputRequests` 映射，
   客户端用 `tasks/update` 提交 `inputResponses`。
4. **取消**——客户端随时可发 `tasks/cancel`。**取消是协作式的**：服务器确认意图，
   但没有义务真的停下，任务仍可能走到非 `cancelled` 的终态。

服务器自主决定每个请求要不要变成任务，客户端只需要通过扩展能力**一次性 opt-in**，
不需要给每个工具做预热，也不需要每次请求带开关。

### 3.4 推送是可选的加速

服务器可以用 `notifications/tasks` 主动推状态，客户端通过 `subscriptions/listen` 订阅，
每条通知带完整任务状态，可以省掉一次轮询。**轮询是默认路径**，推送是可选优化。

### 3.5 它在规范里的位置变过

Tasks 不是新东西。`2025-11-25` 把它作为**实验性**特性放进了核心规范，
用阻塞式的 `tasks/result` 取结果。

`2026-07-28`（SEP-2663）把它**搬出核心协议**，变成官方扩展，同时改了语义：
阻塞式 `tasks/result` 换成 `tasks/get` 轮询加 `tasks/update` 回填，`tasks/list` 被移除，
服务器也**不必**逐请求 opt-in 就能返回任务句柄。

---

## 四、File Uploads：协议层的实验品

这一节要先把话说在前面：**这一层还没有进 Beta**。官方扩展总览把它列在
Experimental 扩展表里，仓库名是 `experimental-ext-file-uploads`，规范草案的状态写的是 Draft。

### 4.1 设计目标

字节**不进模型上下文，也不进 JSON-RPC 消息**。上传走 HTTP，因为存储 API 本来就收 HTTP——
走 MCP 方法就得先穿过 JSON-RPC 和服务器，服务器才有机会拒绝这次调用。

### 4.2 标记与形状

服务器在工具的 `inputSchema` 里用 `x-mcp-file` 关键字标记文件参数，
这个关键字可以出现在对象、数组元素以及 `anyOf` / `oneOf` 分支里。
被标记的 schema **必须**要求 `FileInput` 形状：

| 字段 | 约束 |
| --- | --- |
| `id` | 1–128 字符，同一次调用内唯一 |
| `name` | 可选 |
| `mimeType` | 未知时用 `application/octet-stream` |
| `size` | 非负整数，解码后的字节数 |
| `digest` | 可选，`algorithm: "sha-256"` + base64url 无填充的值 |
| `data` | 可选，RFC 4648 base64；缺省且 `size > 0` 表示要走带外上传 |

扩展标识符是 `io.modelcontextprotocol/files`。服务器在 `server/discover` 里声明的能力位有
`upload`、`download` 与 `maxInlineBytes`——后者是**单次请求内联总量**的上限，
为 `0` 或缺省表示不接内联。

### 4.3 上传流程：一次带外传输 + 一次重试

1. 客户端发 `tools/call`，文件参数只带元数据，不带 `data`；
2. 服务器返回 `UploadRequiredResult`（`resultType: "upload_required"`），
   含 `uploads[]` 与一个**对客户端不透明**的 `requestState`；
3. 客户端把字节 PUT 或 POST 到目标地址，成功响应是 2xx；
4. 客户端用**完全相同的参数**加上 `requestState` 重试这次调用。

服务器在处理重试时有五个必做步骤，顺序不能乱：校验 `requestState`（已被消费的直接失败）、
比对工具名与参数与认证主体、**与存储确认字节确实到达**（例如发 `HEAD`）、
必要时原子消费 `requestState` 以免工具跑两遍、然后才真正执行工具。

草案里有两句话是整篇最该贴出来的：

> A retry is not proof that the bytes arrived.

以及——重试不是幂等性的保证，**对可能执行两遍有副作用的工具，服务器必须让每个
`requestState` 最多被接受一次**，并在所有实例共享的存储里原子消费它。

### 4.4 下载流程

工具在结果的 `_meta` 里列出下载目标：

```json
{
  "resultType": "complete",
  "content": [{ "type": "text", "text": "Exported q3-orders.csv." }],
  "_meta": {
    "io.modelcontextprotocol/files": {
      "downloads": [
        {
          "name": "q3-orders.csv",
          "mimeType": "text/csv",
          "size": 209715200,
          "url": "https://download.example.com/d/01JD3V9P4Q?sig=...",
          "credentials": "omit",
          "expiresAt": "2026-11-04T18:30:00Z"
        }
      ]
    }
  }
}
```

服务器**必须**在 `content` 里同时描述这个结果，**不得**把目标写进 `content` 或
`structuredContent`。客户端拿到文件后**必须**校验 `size` 与可选的 `digest`，
不通过就丢弃。

### 4.5 目标校验：五条客户端 MUST 与一批 MUST NOT

客户端**必须**拒绝这样的目标：

1. 形状不对——`url` 与 `path` 恰好只能有其一，或缺必填字段；
2. `url` 不是绝对 `https`，或带 userinfo；`path` 不符合路径语法；
3. `headers` 里含 `Authorization`、`Cookie`、禁发请求头，或不合 RFC 9110 的头名头值；
4. 是 `path` 目标或带 `credentials: "include"`，却塞了 `Forwarded`、`X-Original-URL`、
   `X-HTTP-Method-Override`、`X-Forwarded-` 这类改写头；
5. 带 `form` 但 `method` 不是 `POST`，或 `form` 的字段名非法。

另有几条硬规则：客户端**不得跟随重定向**，3xx 一律算失败；
带凭据的目标只允许 `path` 目标或与服务端 canonical URI 同源的 `url`；
连向 IANA 特殊用途地址（不可全局可达）的目标**必须**拒绝，除非运维允许列表放行。

### 4.6 还没定下来的七件事

草案末尾列了七个开放问题，每一个都直接影响实现方要不要现在就用它。

| 开放问题 | 卡在哪 |
| --- | --- |
| 最终提交语义 | 有些存储后端在 HTTP 响应里返回 commit handle，重试时没有字段可放 |
| 网关后面的工具 | 网关只暴露一个通用工具时，内层 schema 被遮蔽，`x-mcp-file` 到不了模型 |
| 要不要覆盖 resource | 当前草案只作用于工具，资源侧行为保持不变 |
| `omit` 目标是否绑定来源 | 允许列表是不是强制、通配主机是否允许，都还没定 |
| 失败信号 | 客户端放弃后，服务器只靠「没有重试」来感知，配额与临时文件的清理会滞后 |
| 下载形状 | 是否改用 `resource_link`，以及要生成很久的文件怎么办 |
| `digest` 是否必填 | 必填能发现同尺寸替换，但客户端要把文件读两遍，浏览器也无法原生哈希大文件 |

**结论是：现在别拿它写生产代码。** 官方自己都建议实现方把扩展 pin 到某个 tag 或 commit，
因为两个修订之间不保证兼容。

---

## 五、地基：`2026-07-28` 把扩展托在什么上面

扩展不是悬空的。这一轮规范本体的改动，恰好决定了扩展怎么被协商、怎么被承载。

### 5.1 无状态化

会话状态被整体拿掉：`initialize` / `notifications/initialized` 握手取消，
`Mcp-Session-Id` 头取消，Streamable HTTP 的列表端点不再随连接变化。

每个请求自带协议版本与客户端能力（放在 `_meta`），跨调用状态改由**服务器自己铸造的句柄**
作为普通工具参数传递。`server/discover` 成为服务器**必须**实现的 RPC。

SSE 的断线续传与消息重投也被移除：`Last-Event-ID` 头与 SSE event id 没有了，
流断了这次请求就丢，客户端必须用新的 request ID 重发。

### 5.2 结果多态：所有结果都要带 `resultType`

普通结果是 `"complete"`，MRTR（多轮往返请求）的中间态是 `"input_required"`。
客户端**必须**把省略该字段的老服务器结果当作 `"complete"`。

这条规则是 Skills、Tasks、File Uploads 三个扩展能共存的技术前提——
它们各自引入自己的结果类型（`"task"`、`"upload_required"`），全靠这一层做多态分发。

### 5.3 Elicitation 换了机制

`2025-06-18` 首次引入 elicitation，`2025-11-25` 加上 URL 模式。

`2026-07-28` 把 `notifications/elicitation/complete` 通知与 URL 模式请求里的
`elicitationId` 字段**删掉**了，改用 MRTR 模式。

服务器返回 `InputRequiredResult`（`resultType: "input_required"`），
`inputRequests` 字段带上它要的东西，客户端用 `inputResponses` 重试原请求。

服务器要跨重试关联，就自己把标识符编码进 `requestState`。

**如果按旧机制实现，升级后必然对不上。**

### 5.4 被弃用与被移除的

| 类别 | 具体项 | 官方给的迁移方向 |
| --- | --- | --- |
| 弃用（仍在期内可用，新实现别用） | Roots | 目录或文件走工具参数、资源 URI 或服务器配置 |
| 弃用 | Sampling | 直接对接模型厂商 API |
| 弃用 | Logging | 写 `stderr`（stdio）或用 OpenTelemetry |
| 弃用 | HTTP+SSE 传输 | 迁到 Streamable HTTP |
| 弃用 | OAuth 动态客户端注册（RFC 7591） | 改用 Client ID Metadata Documents |
| 移除 | `ping`、`logging/setLevel`、`notifications/roots/list_changed` | 日志级别改为每请求在 `_meta` 里用 `io.modelcontextprotocol/logLevel` 指定 |
| 替换 | `resources/subscribe` / `resources/unsubscribe` | 换成 `subscriptions/listen` |

弃用有制度兜底：规范采纳了功能生命周期与弃用政策，规定 Active / Deprecated / Removed
三个状态与**至少十二个月的弃用窗口**，并维护一份弃用特性登记表。

### 5.5 两条对工程实践有直接用的规则

**缓存字段。** `server/discover`、`tools/list`、`prompts/list`、`resources/list`、
`resources/read`、`resources/templates/list` 的结果，现在必须带 `ttlMs`（新鲜度提示，
毫秒）与 `cacheScope`（`"public"` 或 `"private"`，决定共享中间件能不能缓存）。

**确定性排序。** 官方要求 `tools/list` 返回的工具**应当**是确定性顺序，
理由写得很直白：为了支持客户端缓存、提升 LLM 的 prompt cache 命中率。
工具顺序一变，前缀缓存就废了。

---

## 六、落地清单

### 6.1 服务端

| 目标 | 具体要做什么 |
| --- | --- |
| 跟上 `2026-07-28` | 实现 `server/discover`；每请求处理 `_meta` 里的协议版本与能力；结果带 `resultType`；列表接口带 `ttlMs` + `cacheScope`；`tools/list` 排序确定 |
| 清理旧写法 | 去掉 `initialize` 握手与 `Mcp-Session-Id` 依赖；用不到 roots / sampling / logging 就别声明 |
| 支持 Skills | `server/discover` 同时声明 `resources` 与 `io.modelcontextprotocol/skills`；实现 `skills/list` 与 `skills/get`；清单由**实际服务的字节**算出摘要与大小；清单不得跨页拆分；无论列举与否都能按 URI 查到 |
| 支持 Tasks | 声明 `io.modelcontextprotocol/tasks`；**先持久化再返回** `CreateTaskResult`；实现 `tasks/get` / `tasks/update` / `tasks/cancel` |
| 支持 Elicitation | 改用 `InputRequiredResult` + `inputRequests`，客户端重试时带 `inputResponses` |

### 6.2 客户端

| 目标 | 具体要做什么 |
| --- | --- |
| 能力协商 | 每个请求的 `_meta` 声明支持的扩展；先调 `server/discover` 看对方支持什么 |
| 结果多态 | 能分辨 `complete` / `input_required` / `task` / `upload_required`；老服务器省略 `resultType` 时按 `complete` 处理 |
| Skills 完整性 | 保留清单 → 限制读取范围 → 校验字节数与 SHA-256 → 逐字段比对 frontmatter → 批准绑定全部 URI 与摘要 |
| Skills 审批 | 同名不静默替换；内容当不可信输入；`allowed-tools` 逐个批；嵌套激活重新批；**不提前取文件** |
| 缓存 | 消费 `ttlMs` 与 `cacheScope`；`tools/list` 顺序变化会打掉前缀缓存，注意别乱排序 |

### 6.3 现在别做的事

- 别基于 `io.modelcontextprotocol/files` 写生产代码——它还是 Experimental，草案 Draft；
- 别把「Claude 已上线」当成「协议已稳定」——前者是产品侧发布节奏，后者由扩展阶段决定；
- 别在 `2026-07-28` 之后继续依赖 `initialize` 握手、`Mcp-Session-Id`、
  `notifications/elicitation/complete` 与 URL 模式 elicitation 的 `elicitationId`。

---

## 七、边界

这一篇讲的是**协议怎么定的**，不是**哪个客户端好用**。三点边界要摆清：

**扩展的成熟度不由热度决定。** Skills over MCP 讨论得最多，但官方没写它的归宿；
Tasks 讨论得少一些，却已经写明 to Core。判断依赖强度应该看阶段，而不是看相关文章的数量。

**协议保证的是形状，不是质量。** 摘要能验证字节与清单一致，不能验证内容对；
`ttlMs` 能告诉你缓存多久过期，不能告诉你返回的工具描述写没写好。
工具描述质量对成败的影响，[第三篇 §8.3](./multi-agent-collaboration/index.md) 已经单独讲过。

**Anthropic 公告里的产品结论不能直接推协议结论。** 官方公告说 Tasks 与 Elicitation
在 Claude 上「generally available」，说的是**客户端**上线的状态；
协议侧 Tasks 仍是 Beta 扩展。两件事都对，但适用面不同——同一台服务器换一个不支持该扩展的
客户端，能力就不在了。

**还有一个取舍问题值得摆出来：现在就用扩展，还是等它进核心规范？**

代价是清楚的——Experimental 阶段任何时候可改，扩展标识符不变但行为可能变，
按 tag pin 住版本只解决「不被动跟着变」，解决不了「你想要的能力还没有」。
适用场景的分界其实很清楚：

| 你的处境 | 建议 |
| --- | --- |
| 只在 Claude 里用，官方已经上线 | 直接用，别等协议 |
| 要做自己的客户端或服务器，还要跨多个客户端 | 按扩展阶段决定依赖强度，Experimental 的别进生产 |
| 已经在 `2025-11-25` 上跑着 | 先评估升级成本：握手、elicitation 机制、tasks 语义三处都要改 |

真正值得记住的一句：**这一轮变的是「谁来承载状态」**。
握手没了，会话头没了，服务器改用自己铸造的句柄；
任务用 `taskId`，上传重试用 `requestState`，技能用 URI + 摘要。
协议在往「每个东西都有自己明确的标识和校验规则」这个方向走，
而不是往「多塞几个功能进去」走。

---

## 引用

| 来源 | 用途 | 链接 |
| --- | --- | --- |
| MCP 扩展总览（Extensions Overview） | 扩展定义、标识符规则、三级生命周期、协商机制、各扩展阶段 | https://modelcontextprotocol.io/extensions/overview.md |
| MCP 规范 `2026-07-28` changelog | 无状态化、`server/discover`、`resultType`、MRTR、弃用与移除项、缓存字段、错误码分区 | https://modelcontextprotocol.io/specification/2026-07-28/changelog.md |
| MCP 规范 `2025-11-25` changelog | elicitation URL 模式、实验性 tasks 的引入 | https://modelcontextprotocol.io/specification/2025-11-25/changelog.md |
| MCP 规范 `2025-06-18` changelog | elicitation 首次引入、结构化工具输出 | https://modelcontextprotocol.io/specification/2025-06-18/changelog.md |
| MCP Skills 扩展文档 | 能力协商、三个接口、清单与摘要、完整性与审批、安全要求、规模上限、错误码 | https://modelcontextprotocol.io/extensions/skills/overview.md |
| MCP Tasks 扩展文档 | 任务生命周期、四个方法、多态结果、持久化要求、推送机制 | https://modelcontextprotocol.io/extensions/tasks/overview.md |
| File Uploads 扩展草案（Experimental） | `x-mcp-file`、`FileInput`、上传与下载流程、目标校验、开放问题 | https://github.com/modelcontextprotocol/experimental-ext-file-uploads/blob/main/specification/draft/file-uploads.md |
| MCP 客户端扩展支持矩阵 | 各客户端的扩展覆盖情况（社区维护） | https://modelcontextprotocol.io/extensions/client-matrix.md |
| Anthropic 官方公告《Skills over MCP, Tasks, and more》 | 产品侧上线状态、可用性分档、厂商案例、SDK 下载量数据 | https://claude.com/resources/articles/skills-over-mcp-tasks-and-more |
