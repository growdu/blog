---
description: "把大模型的开发环境搭起来：依赖用什么管、密钥放哪、本地跑哪个运行时、第一次请求怎么发出去。本文按「装依赖 → 管密钥 → 选运行时 → 发第一请求」的顺序走一遍，把每一步的官方依据和常见坑都标出来。"
---
# 开发环境搭建：从零到跑通第一次模型调用

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。按「装依赖 → 管密钥 → 选运行时 → 发第一请求」四步走完环境搭建：uv 怎么管依赖与锁文件、`.env` 怎么存密钥、官方 SDK 的包名与客户端形态、Ollama 与 llama.cpp 与 vLLM 各自的定位与默认端口、以及第一次请求该看返回里的哪个字段。文中引用的包名、版本、端口、字段名取自 PyPI 与各项目官方文档（核对时间 2026-12-01），未引用的性能数字一概不写。 | 2026-12-01 |

> 本文是「大模型开发」赛道的第一篇。同赛道后文：
>
> - [一次 API 调用里发生了什么：从分词到采样的完整链路](../../L2-model-runtime/llm-request-lifecycle/index.md)
> - [提示词与上下文工程：把需求变成模型能稳定执行的任务](../../L3-prompt-context/prompt-and-context-engineering/index.md)
> - [本地推理与自托管：选型、部署与硬件账](./local-inference-and-self-hosting/index.md)

写大模型应用，第一件事不是调提示词，是**把环境跑通**。

但「跑通」这个词很虚。落到实处，它至少意味着四件事：

1. 依赖装得进来，且**版本锁得住**（同事拉下来能跑出一样的结果）；
2. 密钥**不躺在仓库里**，也不躺在前端代码里；
3. 你知道该用哪个运行时——调云端 API，还是在自己机器上跑模型；
4. 第一次请求发出去之后，你**看得懂返回了什么**。

本文就按这四步走一遍。每一步都给出官方依据，和这一步最容易踩的坑。

---

## 一、地图：环境是四层，不是一坨

```
┌─────────────────────────────────────────────────┐
│ ④ 调用层：你写的代码                             │
│    anthropic / openai SDK，httpx，或裸 HTTP      │
├─────────────────────────────────────────────────┤
│ ③ 运行时层：模型在哪跑                           │
│    云端 API  |  Ollama  |  llama.cpp  |  vLLM     │
├─────────────────────────────────────────────────┤
│ ② 依赖层：装什么、锁什么                         │
│    uv  /  pyproject.toml  /  uv.lock            │
├─────────────────────────────────────────────────┤
│ ① 凭据层：密钥怎么进来、怎么不外泄               │
│    环境变量  /  .env（进 .gitignore）            │
└─────────────────────────────────────────────────┘
```

这四层有一个共同点：**每一层都可以被单独替换**。

- 换模型厂商 → 只动 ④，③不变；
- 从云端 API 切到自托管 → 只动 ③ 的 `base_url`，②和④基本不动；
- 换包管理器 → 只动 ②；
- 密钥从本地文件换成云厂商的密钥服务 → 只动 ①。

如果你发现「改一处要动三处」，那是分层没做对，不是运气问题。本文后面每一个抓手，都是在讲**怎么让某一层能被单独替换**。

---

## 二、第 ① 层：依赖怎么管

### 2.1 为什么别再用 requirements.txt 当唯一真相

传统做法是 `pip install -r requirements.txt`。问题出在两处：

- `requirements.txt` 里写的是**范围**（`anthropic>=2.0`），不是**具体版本**。今天装出来的和同事三个月前装出来的，可能不是同一个版本；
- 范围一旦不锁，某个上游发一个小版本，你的构建就变了——而你根本不知道改了什么。

`uv` 的做法是把「声明」和「锁定」拆成两个文件：

| 文件 | 性质 | 谁维护 |
| --- | --- | --- |
| `pyproject.toml` | **人写**。声明「我依赖 anthropic，版本 ≥ 2.15」 | 你手改 |
| `uv.lock` | **工具写**。记录实际解析出的每个包的精确版本 | `uv lock` 自动生成，**入库** |

uv 官方文档对 `uv.lock` 的定位写得很明确：它包含精确的依赖版本信息，**应当提交到版本控制**，以保证不同机器上的安装一致。

### 2.2 最小可用流程

```bash
# 初始化项目
uv init my-llm-app
cd my-llm-app

# 加依赖（会同时更新 pyproject.toml、uv.lock 和环境）
uv add anthropic openai

# 加开发依赖（lint / 测试）
uv add --dev ruff pytest

# 跑命令 —— uv 会先校验锁文件与环境是否同步，再执行
uv run python main.py
uv run ruff check .
uv run ruff format .
uv run pytest
```

关键在 `uv run` 这个动作。官方文档说得很清楚：`uv run` 在执行前会**校验锁文件相对 `pyproject.toml` 是否最新、环境相对锁文件是否最新**，然后保证你的命令在**所有依赖都是锁定版本**的环境里跑。

这解决的是那个最常见的坑：**你本地跑得好好的，同事拉下来就报错**。原因通常不是代码，是他的环境里有某个包是旧版本。

### 2.3 .gitignore 里必须有这两行

`uv init` 生成的项目默认会带上 `.gitignore` 和 `.venv/`（虚拟环境目录）。你自己建项目时，至少要加上：

```gitignore
.venv/
.env
```

`.venv/` 是本地虚拟环境（uv 官方项目结构里它和 `uv.lock` 平级，但**只有 `uv.lock` 入库**）；`.env` 见下一节。

### 2.4 本节要点

- `pyproject.toml` 写范围，`uv.lock` 写精确版本，**两个都入库**；
- 用 `uv run` 而不是「先 activate 再跑」，把「环境是锁定的」这件事变成默认；
- lint 和 format 用 `ruff` 一个工具就够（`ruff check` 管规则、`ruff format` 管格式）。

---

## 三、第 ② 层：密钥怎么管

### 3.1 两个环境变量名

| 厂商 | 环境变量 | 官方 SDK 客户端 |
| --- | --- | --- |
| OpenAI | `OPENAI_API_KEY` | `OpenAI()` / `AsyncOpenAI()` |
| Anthropic | `ANTHROPIC_API_KEY` | `Anthropic()` / `AsyncAnthropic()` |

两个 SDK 的官方 README 都写了同一件事：**这个环境变量是默认值，可以省略不传**。

### 3.2 .env 的正确用法

OpenAI 的官方 README 给了一段专门的说明，推荐用 `python-dotenv` 把 `OPENAI_API_KEY="My API Key"` 放进 `.env` 文件，**这样你的 API key 就不会被存进源码管理**。

```bash
uv add python-dotenv
```

```python
from dotenv import load_dotenv
load_dotenv()   # 从 .env 读进 os.environ

from openai import OpenAI
client = OpenAI()   # 不传 api_key，自动读 OPENAI_API_KEY
```

`.env` 本身要进 `.gitignore`。仓库里应该提交的是 `.env.example`：

```dotenv
# .env.example —— 只写变量名，不写值
OPENAI_API_KEY=
ANTHROPIC_API_KEY=
```

### 3.3 一条不能破的规矩

> **API key 永远不进前端代码。**

前端产物（打包后的 JS）里的任何字符串，浏览器用户都能看到。把 key 放进去，等于公开。

正确形态是：**浏览器 → 你的后端 → 模型 API**。你的后端持 key，浏览器只跟你的后端说话。这条在 [应用开发入门：把模型接进你的后端](../../L7-app-development/backend-integration/index.md) 那一篇会展开讲。

### 3.4 更进一步：别用长期 key

OpenAI 的 Python SDK 文档里有一节叫 **Workload Identity Authentication**：在 Kubernetes、Azure、GCP 这类云环境里，可以用**云身份提供方的短期令牌**代替长期 API key。

```python
from openai import OpenAI
from openai.auth import k8s_service_account_token_provider

client = OpenAI(
    workload_identity={
        "identity_provider_id": "idp-123",
        "service_account_id": "sa-456",
        "provider": k8s_service_account_token_provider(
            "/var/run/secrets/kubernetes.io/serviceaccount/token"),
    },
)
```

要点是：**短期令牌会自动刷新**，不用人工轮换；泄露了也很快失效。

本地开发用环境变量就够；上了云、有多个服务共用同一份凭据时，才需要这一层。**不要一上来就上这套**——本地环境用它纯属增加复杂度。

### 3.5 本节要点

- 密钥走环境变量，`.env` 进 `.gitignore`，仓库只留 `.env.example`；
- key 不进前端；
- 云上多服务场景再考虑短期身份令牌，本地别过度设计。

---

## 四、第 ③ 层：运行时怎么选

这是最容易选错的一层。**先问一句：你要跑的是 API 调用，还是模型推理？**

### 4.1 三类运行时，定位完全不同

| 运行时 | 跑什么 | 怎么接 | 适合谁 |
| --- | --- | --- | --- |
| **云端 API**（OpenAI / Anthropic / …） | 模型在厂商机房里 | HTTPS + SDK | 绝大多数应用 |
| **Ollama** | 开源模型在你本机 | 本地 HTTP，OpenAI 兼容 | 本地开发、离线、隐私敏感 |
| **llama.cpp** | GGUF 量化模型 | 本地 HTTP，OpenAI 兼容 | 资源受限、边缘设备 |
| **vLLM** | 开源模型在 GPU 服务器 | HTTP，OpenAI 兼容 | 生产自托管、并发服务 |

「OpenAI 兼容」这四个字是关键：这几个本地运行时都提供 OpenAI 风格的端点，你的代码换一个 `base_url` 就能切过去，不用改业务逻辑。

### 4.2 Ollama：开发期最省事的选择

Ollama 的官方 API 文档写明：本地推理用 `http://localhost:11434/api/chat`，配合已下载的模型，并且**不需要授权头**。

常用端点：

| 端点 | 作用 |
| --- | --- |
| `/api/chat` | 对话（本地原生接口） |
| `/api/generate` | 单轮生成 |
| `/api/tags` | 列出本地已下载的模型 |
| `/api/pull` | 拉取模型 |
| `/api/show` | 查看模型元信息（比如它支持哪些 reasoning effort） |

它还提供 OpenAI 兼容端点：`/v1/chat/completions`、`/v1/completions`、`/v1/models`、`/v1/embeddings`。Ollama 的兼容文档明确说，它支持的是 OpenAI API 的**一个子集**。

有一个限制值得单独记住：

> Ollama 的 `/v1/responses` **只支持非 stateful 形态** —— 没有 `previous_response_id`，也没有 `conversation`。

这条直接决定了应用层怎么做多轮会话（详见 [应用开发入门](../../L7-app-development/backend-integration/index.md)）。

Ollama 也有 Anthropic 兼容端点，文档写明「Anthropic 客户端会把 `/v1/messages` 追加到它的 base URL 上」。所以连 Anthropic SDK 都能指过去。

### 4.3 llama.cpp：资源受限时的选择

llama.cpp 的产物是 **GGUF** 格式的量化模型文件。官方也提供 `llama-server`，带 OpenAI 兼容端点 `/v1/chat/completions`，默认监听 **9931** 端口（`--host` 默认 `127.0.0.1`）。

> **端口号会变。** 网上大量教程写的 8080 是老版本的值（现在只在 Docker 示例里手动传参时出现）。用之前先跑 `llama-server --help` 看当前默认值。

llama.cpp 现在还提供 Anthropic 兼容端点 `/v1/messages` 和 `/v1/messages/count_tokens`，所以 Anthropic SDK 也能指过去。

它和 Ollama 的区别：**llama.cpp 是「你自己带模型文件」，Ollama 是「它帮你管模型」**。前者适合边缘设备、离线部署、或者你已经有一批 GGUF 模型；后者适合快速试用。

### 4.4 vLLM：生产自托管的选择

vLLM 的官方 quickstart 文档在 Prerequisites 里写得很直接：

> OS: Linux；Python: 3.8 – 3.12；GPU: compute capability 7.0 或更高。

**它要求 Linux。** vLLM 官方安装文档的原文是：vLLM 只能**完整运行在 Linux** 上，但在开发目的下，你仍然可以在其他系统（比如 macOS）上构建它。

macOS 上没有 CUDA，Apple Silicon 的路径是社区维护的 **vLLM-Metal** 硬件插件（走 MLX 后端，**不是** PyTorch MPS），CPU 后端则用 nightly 的 `cpu` 变体 wheel——性能完全是另一回事。

所以「Mac 上开发、Linux 上部署」是常态：本地用 Ollama 试逻辑，部署时换成 vLLM，代码几乎不用改。

启动命令：

```bash
vllm serve meta-llama/Llama-2-7b-hf --dtype auto --api-key token-abc123
```

`vllm serve` 的官方 CLI 文档给的默认值：

| 参数 | 默认值 |
| --- | --- |
| `--port` | **8000** |
| `--host` | None |
| `--api-key` | None（不传则不校验） |
| `--enable-chunked-prefill` | False |

vLLM 官方文档也确认它支持 OpenAI 的多个 API：`/v1/completions`、`/v1/responses`、`/v1/chat/completions`、`/v1/embeddings` 等。

接法就是把 `base_url` 指过去：

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://localhost:8000/v1",
    api_key="token-abc123",     # vLLM 侧的 --api-key
)
```

### 4.5 一个必须提前知道的坑：本地运行时不是「免费的云端」

本地运行时有两个硬约束，和云端 API 完全不同：

1. **上下文窗口是要抢的**。本地运行时默认给的窗口往往远小于云端模型。Ollama 的 OpenAI 兼容文档专门讲了怎么改：`OpenAI API 没有设置上下文大小的方式`，得写 `Modelfile` 再 `ollama create`。
2. **能力集是子集**。OpenAI 兼容 ≠ 功能等价。Ollama 文档明说支持的是子集；vLLM 文档也标注了哪些参数不支持（比如 `suffix` 参数不支持、`user` 参数被忽略）。

所以**本地跑通 ≠ 生产可用**。本地验证的是「我的提示和解析逻辑对不对」，不是「上线后行为一致」。这件事在 [本地推理与自托管](./local-inference-and-self-hosting/index.md) 里有更细的拆法。

### 4.6 本节要点

| 你要做的事 | 选 |
| --- | --- |
| 写产品、接云端 | 云端 API，别自托管 |
| 本地开发、离线、隐私数据 | Ollama（省事）或 llama.cpp（带模型文件） |
| 生产自托管、要并发 | vLLM（Linux + NVIDIA GPU） |
| 只验证业务逻辑 | 任何本地运行时都行，但要记住能力是子集 |

---

## 五、第 ④ 层：第一次请求

### 5.1 同步：最小可运行

```python
import os
from anthropic import Anthropic

client = Anthropic(
    api_key=os.environ.get("ANTHROPIC_API_KEY"),  # 默认值，可以省略
)

message = client.messages.create(
    max_tokens=1024,
    messages=[{"role": "user", "content": "Hello, Claude"}],
    model="claude-opus-5-5",
)
print(message.content)
```

OpenAI 那边，官方 README 说**主要入口是 Responses API**：

```python
from openai import OpenAI

client = OpenAI(
    api_key=os.environ.get("OPENAI_API_KEY"),
)

response = client.responses.create(
    model="gpt-5.5",
    instructions="You are a coding assistant that talks like a pirate.",
    input="How do I check if a Python object is an instance of a class?",
)
print(response.output_text)
```

Chat Completions API 官方标注是「supported indefinitely」（无限期支持），但 README 明确说主要接口是 Responses API。新项目按 Responses API 写更合适。

### 5.2 异步：服务端迟早要用

两个 SDK 的设计是一样的：**换一个类名，接口完全相同**。

```python
from openai import AsyncOpenAI

client = AsyncOpenAI()

response = await client.responses.create(model="gpt-5.5", input="Hello")
```

Anthropic 那边对应 `AsyncAnthropic`。

### 5.3 流式：先跑通再优化

OpenAI 的流式写法（官方 README）：

```python
stream = client.responses.create(
    model="gpt-5.5",
    input="Write a one-sentence bedtime story about a unicorn.",
    stream=True,
)

for event in stream:
    print(event)
```

SDK 用的是 **SSE（Server-Sent Events）**。异步客户端接口完全一致，`async for event in stream`。

### 5.4 第一次请求，重点看这几个字段

不要只看「答得好不好」。第一次请求的**主要价值是读懂返回结构**。

OpenAI 的 `usage`：

```json
{
  "usage": {
    "prompt_tokens": 19,
    "completion_tokens": 10,
    "total_tokens": 29,
    "prompt_tokens_details": {"cached_tokens": 0},
    "completion_tokens_details": {"reasoning_tokens": 0}
  }
}
```

Anthropic 的 `usage` 拆成三段（输入侧）：

```json
{
  "usage": {
    "input_tokens": 50,
    "cache_creation_input_tokens": 100000,
    "cache_read_input_tokens": 0,
    "output_tokens": 393
  }
}
```

三个字段必须分清（含义详见 [一次 API 调用里发生了什么](../../L2-model-runtime/llm-request-lifecycle/index.md)）：

- `input_tokens`：完全没缓存住、按全价算的部分；
- `cache_creation_input_tokens`：这次写进缓存的部分；
- `cache_read_input_tokens`：这次从缓存读到的部分。

**第一次请求就该把 usage 打出来。** 成本和缓存命中率是从这里读出来的，不是从账单里猜的。

### 5.5 错误处理：SDK 已经分好类了

OpenAI SDK 的错误层级（官方 README）：

| 状态码 | 异常类型 |
| --- | --- |
| 400 | `BadRequestError` |
| 401 | `AuthenticationError` |
| 403 | `PermissionDeniedError` |
| 404 | `NotFoundError` |
| 422 | `UnprocessableEntityError` |
| 429 | `RateLimitError` |
| ≥500 | `InternalServerError` |
| 连接失败 | `APIConnectionError` |
| 超时 | `APITimeoutError` |

全部继承自 `openai.APIError`。

两个默认值要记住：

- **重试**：默认自动重试 **2 次**，带短暂指数退避。默认会重试的是：连接错误、408、409、429、以及 ≥500 的服务端错误。
- **超时**：默认 **10 分钟**。

对流式请求要特别小心：OpenAI SDK 文档明确说，**流式消费不会被自动重试**，因为重放请求可能把已经交付给应用的内容重复一遍。

第一次请求就写好错误处理：

```python
import openai

try:
    response = client.responses.create(model="gpt-5.5", input="Hello")
except openai.RateLimitError:
    ...   # 退避后重试
except openai.APIConnectionError as e:
    print("连不上：", e.__cause__)   # 底层 HTTPX 异常
except openai.APIStatusError as e:
    print("状态码：", e.status_code, "request id：", e.request_id)
```

### 5.6 排障：留好 request id

OpenAI SDK 的所有响应对象都有 `_request_id` 属性，它来自 `x-request-id` 响应头。

```python
print(response._request_id)   # req_123
```

失败的请求要从异常上取：

```python
except openai.APIStatusError as exc:
    print(exc.request_id)     # req_123
    raise exc
```

官方文档说得很清楚：这个 id 用来**快速记录失败的请求并回报给 OpenAI**。排障时没有它，等于蒙着眼睛。

（Anthropic 侧对应的是 `request-id` 响应头，思路一样。）

### 5.7 本节要点

- 第一次请求把 `usage` 和 `request_id` 都打出来；
- 错误按 SDK 的异常类型分类处理，不要 `except Exception`；
- 记住默认重试 2 次、默认超时 10 分钟——这两个数会随 SDK 升级变，以你装的版本的 README 为准；
- 流式不会自动重试，得自己处理。

---

## 六、四层装完之后：自检清单

跑一遍这个清单，全绿就可以进下一阶段了：

| 检查项 | 怎么验 | 通过标准 |
| --- | --- | --- |
| 依赖锁得住 | 换台机器 `uv sync && uv run pytest` | 结果一致 |
| 密钥没进仓库 | `git grep -i "sk-\|api_key.*=.*['\"]"` | 查不到真 key |
| `.env` 被忽略 | `git check-ignore .env` | 有输出 |
| 运行时能连 | `curl http://localhost:11434/api/tags` | 返回模型列表 |
| 第一次请求成功 | 跑 §5.1 的脚本 | 打印出内容 + usage |
| 能拿到 request id | 打印 `response._request_id` | 非空 |
| 错误能分类 | 故意用错 key 跑一次 | 抛 `AuthenticationError` |

最后一行值得单独强调：**故意制造一次错误**。很多线上事故的根因是「错误处理路径从来没被执行过」。

---

## 七、边界与小结

本文只讲**把环境跑通**。它没讲：

- 一次调用内部发生了什么 → [模型运行时与能力边界](../../L2-model-runtime/llm-request-lifecycle/index.md)
- 提示怎么写 → [提示词与上下文工程](../../L3-prompt-context/prompt-and-context-engineering/index.md)
- 自托管的硬件账、显存怎么算、模型怎么选 → [本地推理与自托管](./local-inference-and-self-hosting/index.md)
- 怎么把模型接进真实产品 → [应用开发入门：把模型接进你的后端](../../L7-app-development/backend-integration/index.md)

四条带走的：

1. **依赖要锁**：`pyproject.toml` 写范围、`uv.lock` 写精确版本，两个都入库，用 `uv run` 保证执行环境一致。
2. **密钥三层防线**：环境变量 + `.env` 进 gitignore + 绝不进前端；上了云再用短期身份令牌。
3. **运行时分清定位**：云端 API 是产品默认选，Ollama/llama.cpp 是本地开发，vLLM 是 Linux 上的生产自托管。OpenAI 兼容 ≠ 能力等价。
4. **第一次请求要读 usage 和 request_id**：成本从 usage 读，排障从 request id 读。

---

## 引用

本文涉及的包名、版本、端口、端点、字段与默认值，取自以下官方文档（核对时间：2026-12-01）：

| 事实 | 出处 |
| --- | --- |
| `anthropic` 包名、安装方式、`Anthropic()` 客户端、`ANTHROPIC_API_KEY` 为默认值、Python 3.10+ | [Anthropic Python SDK — PyPI](https://pypi.org/project/anthropic/) |
| `openai` 包名、`OpenAI()` / `AsyncOpenAI()`、`OPENAI_API_KEY` 为默认值、Responses API 为主要入口、Chat Completions 无限期支持、Python 3.10+ | [OpenAI Python API library — PyPI](https://pypi.org/project/openai/) |
| `uv init` / `uv add` / `uv run` / `uv lock` 命令；`uv.lock` 记录精确版本且应提交版本控制；`uv run` 执行前校验锁文件与环境；项目结构含 `.venv/` | [uv — Working with projects](https://docs.astral.sh/uv/guides/projects/) |
| `ruff` 的 lint 与 format 职责 | [Ruff — PyPI](https://pypi.org/project/ruff/) |
| `python-dotenv` + `.env` 让 API key 不进源码管理 | [OpenAI Python API library — PyPI（README）](https://pypi.org/project/openai/) |
| Workload Identity Authentication、短期令牌自动刷新、Kubernetes service account 令牌用法 | [OpenAI Python API library — PyPI（README）](https://pypi.org/project/openai/) |
| Ollama 本地端口 11434、`/api/chat`、`/api/tags`、`/api/pull`、`/api/show`；OpenAI 兼容端点 `/v1/chat/completions` 等；`/v1/responses` 只支持非 stateful；OpenAI API 无法设置上下文大小（需 Modelfile）；支持的是 OpenAI API 子集 | [Ollama — API Introduction](https://docs.ollama.com/api/introduction)、[Ollama — OpenAI compatibility](https://docs.ollama.com/api/openai-compatibility) |
| Ollama 的 Anthropic 兼容端点（客户端追加 `/v1/messages`） | [Ollama — API Introduction](https://docs.ollama.com/api/introduction) |
| llama.cpp 的 GGUF 量化模型；`llama-server` 的 OpenAI 兼容端点与 Anthropic 兼容端点 `/v1/messages`；`--port` 默认 **9931**、`--host` 默认 `127.0.0.1`；`--sse-ping-interval` 默认 30 秒 | [llama.cpp — Server README](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md) |
| vLLM 要求 Linux / Python 3.8–3.12 / GPU compute capability 7.0+；`vllm serve` 启动；`--port` 默认 8000、`--api-key` 默认 None、`--enable-chunked-prefill` 默认 False；支持的 OpenAI API 端点 | [vLLM — Quickstart](https://docs.vllm.ai/en/latest/getting_started/quickstart.html)、[vLLM — CLI Guide](https://docs.vllm.cc/en/latest/cli/index.html)、[vLLM — OpenAI-Compatible Server](https://docs.vllm.ai/en/latest/serving/openai_compatible_server.html) |
| 错误类型与状态码映射、`RateLimitError`、默认重试 2 次、默认超时 10 分钟、流式不自动重试、`_request_id` 与 `x-request-id` | [OpenAI Python API library — PyPI（README）](https://pypi.org/project/openai/) |
