---
description: "HF 拉模型、vLLM 起服务、Claude Code 连本地模型:一条链路里每个名词、命令、参数、环境变量逐个拆解。下载缓存目录结构、vLLM 显存账与启动参数、Anthropic 协议到 OpenAI 协议的翻译层,全部讲透。"
tldr: "hf download 拉模型进本地缓存,vllm serve 装显存开 OpenAI 兼容端口,中间垫协议翻译层,Claude Code 用 ANTHROPIC_BASE_URL 指过去。每个名词、命令、参数逐个解释,坑点逐个标注。"
difficulty: 2
---

# HF 下载模型、vLLM 启动服务、Claude 接入:一条链路的每个名词与参数

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。HF(huggingface_hub)与 vLLM 的命令、参数、环境变量逐项解释;vLLM 参数名与默认值核对本机 vLLM 源码树 v0.35.0rc0(2026-12-04);HF CLI 形态、Claude Code 环境变量名核对各自官方文档与 `--help`(核对时间 2026-12-11),版本可能漂移,以当时 `--help` 为准 | 2026-12-11 |

> 本文是「开发环境与本地推理」阶段的一篇全链路操作稿:把「下载模型 → 起服务 → 让 Claude 用上它」三段里出现的每一个名词、命令、参数都拆开讲。前置阅读:
>
> - [本地 GPU 栈落地:驱动、CUDA、vLLM 容器与工具链](./gpu-stack-deployment/index.html)——装机器;本文假设 GPU 栈已就绪
> - [本地推理与自托管:选型、部署与硬件账](./local-inference-and-self-hosting/index.html)——显存三笔账(权重/KV cache/量化)在那篇,本文 §4 只做落地换算
> - [开发环境搭建:从零到跑通第一次模型调用](./local-dev-setup/index.html)——起步文

> 本阶段的统一口径:版本要求与规格数字以官方文档为准,核对时间写在文中;推导出来的值一律标注「推导」,官方没给的写「官方未给出」。命令输出与默认值随版本漂移,动手前以你机器上的 `--help` 输出为准。

## 0. 一条链路,三段

先看全程。三个角色,各管一段:

```text
① HF(HuggingFace Hub)            ② vLLM                     ③ 翻译层 + Claude Code
┌────────────────────┐   磁盘上的   ┌──────────────────┐  HTTP   ┌─────────────────┐
│ hf download        │ → 权重文件 → │ vllm serve        │ ← HTTP ← │ Claude Code CLI │
│ 把仓库拉到本地缓存  │            │ 装进显存,开 API   │         │ ANTHROPIC_BASE_URL│
└────────────────────┘            └──────────────────┘         └─────────────────┘
        下载协议                          OpenAI 协议                Anthropic 协议
    (HTTPS + 环境变量)              /v1/chat/completions    →  /v1/messages(需翻译)
```

**一句话主旨**:三段各自只需要一条命令,真正的复杂度全在名词上——仓库里每个文件是什么、缓存目录为什么长那样、每个启动参数动的是显存的哪一块、Claude 说的协议和 vLLM 说的协议差在哪。本文就是这份名词词典。

**读者起点**:GPU 栈已装好(驱动/CUDA 可用,`nvidia-smi` 能看到卡);会用终端。不需要了解 HF 或 vLLM 的内部实现。读完你能拿到:一条能跑通的完整命令序列、每个参数的「动了什么」解释、一张故障对照表。

---

## 1. 名词底座:模型仓库里的每个文件是什么

在下载之前,先认得你要下载的东西。一个 HF 模型仓库(Hub 上的一个 repo,类似 GitHub 的仓库)里通常有这些文件:

| 文件 | 是什么 | 缺了会怎样 |
| --- | --- | --- |
| `config.json` | 模型架构说明书:多少层、多少注意力头、隐藏维度、词表大小、上下文上限(`max_position_embeddings`)。vLLM 靠它决定装多少显存、怎么切分 | 起不来 |
| `model-00001-of-00005.safetensors` | 权重本体,分片(shard)存储——一个 7B 模型 bf16 约 15GB,单个文件太大,切成 5 片 | 起不来 |
| `model.safetensors.index.json` | 分片索引:每个权重张量在哪一片、偏移多少。加载器按它拼回完整权重 | 分片模型起不来 |
| `model.safetensors` | 不分片的小模型(单文件)。与上面的分片形式二选一 | 同上 |
| `tokenizer.json` | 分词器的词表与编码规则(快速分词器的完整定义,加载最快) | 起不来 |
| `tokenizer_config.json` | 分词器的行为配置:特殊 token(`<|im_start|>` 这类)、是否加 BOS | 起不来 |
| `special_tokens_map.json` | 特殊 token 的名字映射 | 可能起不来 |
| `generation_config.json` | 生成默认值:temperature、top_p、top_k、repetition_penalty 的出厂推荐 | 能起,行为可能不对 |
| `chat_template.jinja` | 对话模板:多轮 messages 怎么拼成一条 prompt(Jinja2 模板)。聊天模型必备,vLLM 的 `/chat/completions` 端点靠它 | chat 端点报错 |
| `LICENSE` / `README.md` | 许可与说明。**gated 模型**(见 §2.4)的准入说明在这里 | — |

两个高频名词:

- safetensors:HuggingFace 的权重存储格式(相对旧格式 `.bin`/pickle)。卖点是安全(文件头声明形状、纯数据无代码,加载器不做反序列化)与零拷贝(mmap 直读)。今天新模型默认它,下载时全量拿即可。
- bf16 / fp16 / 量化:权重的数字精度。bf16(2 字节/参数)是当前训练与推理的主流;量化(4 bit/参数 ≈ 0.5 字节)用精度换显存,属于另一个话题(见自托管篇的量化账)。估算下载体积:参数量 × 每参数字节数——7B × 2 字节 ≈ 14GB,**推导值**,实际因分片对齐与词表略有出入。

---

## 2. 第一段:HF 下载

### 2.1 命令有两个名字

HF 的下载工具是 Python 包 huggingface_hub。装法:

```bash
pip install -U huggingface_hub
```

它的 CLI 经历过一次改名,今天两套名字都能用:

```bash
# 新写法(huggingface_hub 0.34 起,核对时间 2026-12-11,以 --help 为准)
hf download Qwen/Qwen2.5-7B-Instruct

# 旧写法(等价,大量老教程在用;部分版本会打印改名提示)
huggingface-cli download Qwen/Qwen2.5-7B-Instruct
```

`hf` 是包名(huggingface_hub)提供的入口;`download` 是子命令。两行做的是同一件事:把 `Qwen/Qwen2.5-7B-Instruct` 这个仓库(格式 = 组织名/模型名)的全部文件拉到本地缓存。逐词解释:第一个位置参数是 repo_id(仓库 ID);不跟任何选项时下载仓库全部文件;要挑着下,见 §2.2。

### 2.2 常用参数逐个

```bash
hf download Qwen/Qwen2.5-7B-Instruct \
    --include "*.json" "*.safetensors" "tokenizer*" \
    --exclude "*.md" "*.pdf" \
    --local-dir /data/models/qwen2.5-7b \
    --revision main \
    --token hf_xxxxxxxx
```

| 参数 | 解释 |
| --- | --- |
| `--include` / `--exclude` | glob 模式过滤,只下(或排除)匹配的文件。大仓库排除 `*.pdf`/`*.pth` 副产物是常规操作。注意模式要用引号包住,防止 shell 展开 |
| `--local-dir` | 下载到指定目录(普通文件,直接可用)。不给这个参数则进 §2.3 的缓存结构。给路径后文件是实体拷贝(不是软链),路径即 `vllm serve` 可直接指向的目录 |
| `--revision` | 下载哪个修订版——分支名(`main`)、tag 或 commit hash。模型仓库和代码仓库一样有版本历史;锁 revision = 锁行为 |
| `--token` | 访问令牌(HF 账号设置 → Access Tokens 生成)。两种情况必须给:①**gated 模型**(License 要先在网页上点同意,如 Llama 系列);②私有仓库。更推荐用环境变量 `HF_TOKEN`(§2.3),不把令牌写进命令历史 |

还有两个显存相关、但属于加载侧的名词提前放这里,避免混淆:`trust_remote_code` 与量化格式是 vLLM 的启动参数(§4),与下载无关——下载阶段拿到的永远是仓库里的原始文件。

### 2.3 缓存结构:不给 `--local-dir` 时文件去了哪

这是 HF 生态最容易被误解的一块。不给 `--local-dir`,文件进缓存目录,默认在 `~/.cache/huggingface/hub/`(根目录可用 `HF_HOME` 改,见 §2.4)。结构长这样(逐层解释):

```text
$HF_HOME/hub/
└── models--Qwen--Qwen2.5-7B-Instruct/     ← 仓库目录:org 名与模型名用 -- 连接
    ├── refs/                              ← 「指针」目录
    │   └── main                           ← 一个文本文件,内容是 main 分支当前
    │                                         指向的 commit hash(40 位十六进制)
    ├── snapshots/                         ← 「快照」目录:每个 commit 一份视图
    │   └── 3f2c...a1/                     ← 目录名 = commit hash
    │       ├── config.json       ─┐
    │       ├── model-00001-of-...─┼── 全是软链接(symlink)
    │       └── ...              ─┘
    └── blobs/                             ← 「实体」目录:真正的文件数据都在这,
        ├── 9a8b...                        ←   文件名 = 内容的 SHA256 哈希
        └── ...
```

为什么这么设计:去重。同一仓库的不同 revision 共享没变过的文件(blob 只存一份);重复下载前先校验哈希,断点续传与增量更新都是免费的。对 vLLM 的含义:起服务时给 repo id(`Qwen/Qwen2.5-7B-Instruct`)即可——加载器查 `refs/main` → `snapshots/<hash>/` → 顺着软链读 blob,全程不需要你碰这些目录。例外:想把模型拷到另一台机器/另一块盘时,别只拷 snapshots(里面是软链,离开缓存目录就是死链)——要么整个 `$HF_HOME/hub` 拷走,要么下载时就用 `--local-dir` 拿实体文件。

### 2.4 环境变量逐个

| 环境变量 | 解释 |
| --- | --- |
| `HF_ENDPOINT` | Hub 的接入点。国内网络必设:`export HF_ENDPOINT=https://hf-mirror.com`(镜像站的用法与官方完全一致,命令不用改)。**必须在运行任何下载/加载命令之前 export**——它是进程启动时读的,后设无效 |
| `HF_HOME` | HF 生态的根目录(默认 `~/.cache/huggingface`),缓存、令牌、数据集都在它底下。想放数据盘:`export HF_HOME=/data/hf` |
| `HF_HUB_ENABLE_HF_TRANSFER` | 设 `1` 启用高速下载通道(多连接分块,大模型显著提速)。前提:`pip install hf_transfer`(Rust 实现的独立包,不随主包装)。走镜像站时与 `HF_ENDPOINT` 可同用,若镜像站不支持分块协议会退回普通下载 |
| `HF_TOKEN` | 令牌的环境变量形态(等价于 `--token`,但不进 shell 历史) |
| `HF_HUB_OFFLINE` | 设 `1` = 离线模式:任何加载器不再联网查 revision,只用本地缓存。vLLM 起服务时常用(见 §4.4 的坑) |

---

## 3. 第二段:vLLM 启动

### 3.1 安装与两种运行方式

```bash
pip install vllm
```

vLLM 的 pip 包自带匹配好的 torch——不要先自己装 torch 再装 vllm,版本错配是第一大坑(详见 [GPU 栈落地篇](./gpu-stack-deployment/index.html) 的版本矩阵)。

启动方式有两种,效果完全等价:

```bash
# 方式一:专用入口(推荐,参数在模型名之后)
vllm serve Qwen/Qwen2.5-7B-Instruct --served-model-name qwen7b --port 8000

# 方式二:Python 模块入口(老文档/脚本里的写法,同一个服务)
python -m vllm.entrypoints.openai.api_server \
    --model Qwen/Qwen2.5-7B-Instruct --served-model-name qwen7b --port 8000
```

区别只在参数位置:方式一的模型名是位置参数(`vllm serve <model>`),方式二用 `--model` 传。本文用方式一。核对口径:参数名取自本机 vLLM 源码树 v0.35.0rc0(2026-12-04)的 `vllm/engine/arg_utils.py`,核对时间 2026-12-11;默认值跨版本漂移,以 `vllm serve --help` 输出为准。

### 3.2 参数逐个:模型与身份

| 参数 | 解释 |
| --- | --- |
| `<model>`(位置参数) | 模型来源,三种写法:①Hub repo id(`Qwen/Qwen2.5-7B-Instruct`)——自动查 §2.3 缓存,没有则联网下载;②`--local-dir` 的实体目录(离线场景推荐,`HF_ENDPOINT` 不用设);③缓存里的 snapshot 目录(锁版本)。二/三两种都算「本地路径」,完全不碰网络 |
| `--served-model-name qwen7b` | 对外暴露的名字。API 请求里的 `model` 字段必须等于它(不设则默认为模型路径全名,长且带斜杠,配置客户端时容易写错)。这一格是 §6 最常见 404 的根源 |
| `--trust-remote-code` | 允许执行仓库自带的模型定义代码。只对「架构还没进 vLLM 主线的新模型」必要——标准架构(Qwen/Llama/Mistral 等)不需要也不该开:它等价于运行第三方 Python 代码,有供应链风险 |
| `--dtype auto` | 权重的计算精度。`auto`(默认)= 跟随 `config.json` 里的 `torch_dtype`(主流是 bfloat16);显式值:`bfloat16`/`float16`/`float32`。注意 fp16 在部分老卡上会溢出,拿不准就 `auto` |
| `--quantization awq` | 加载量化权重时声明的量化方案(awq/gptq/fp8 等)。多数情况可省略——量化模型的 `config.json` 自带声明,vLLM 会自动识别;显式给是排错时的强制手段 |

### 3.3 参数逐个:显存与吞吐

这一组动的是同一块账——显存怎么分。先给结构(GPU 显存 = 权重 + KV cache + 激活/开销),再逐参数:

```text
┌─────────────────── GPU 显存(如 24GB)───────────────────┐
│ 模型权重(固定,见自托管篇公式)                            │
│ KV cache(动态池,决定「能同时伺候多少上下文」)             │ ← gpu-memory-utilization
│ 激活与框架开销(小头)                                     │    划的是这条线
└──────────────────────────────────────────────────────┘
```

| 参数 | 解释 |
| --- | --- |
| `--gpu-memory-utilization 0.9` | vLLM 可用显存占比,0 到 1 之间。它划的是「整个 vLLM 实例」的预算线,权重装完后剩下的全部留给 KV cache。v0.35 的语义(源码核对):单实例限额——两个 vLLM 实例同卡各自 0.5 是支持的;未指定时默认 0.92(启用 extensible KV cache 时 1.0)。跑批/并发上不去时先看它:调大=更大 KV cache=更多并发,但别顶满,留余量给显示输出与其他进程,OOM 是这参数最常见的翻车形态 |
| `--max-model-len 32768` | 单请求上下文上限(token 数),不能超过模型 `config.json` 的 `max_position_embeddings`。默认取模型上限——而 KV cache 是按它预留的,所以「小显存跑大窗口模型」的解法就是主动调小它:上限减半,KV cache 需求近似减半(**推导**:KV 随上下文线性增长)。Claude Code 场景建议 ≥32k:一次会话的系统提示+工具定义就可能几千 token |
| `--max-num-seqs 256` | 同时处理的序列(请求)数上限。调度器按它组批;数值越大吞吐潜力越大,但每个序列都要在 KV cache 里占位,受 §3.3 的 cache 总量约束。个人单机用默认即可 |
| `--kv-cache-dtype auto` | KV cache 的存储精度,`auto` = 跟随模型 dtype;可设 `fp8` 让 cache 减半、同显存扛双倍上下文(**推导**:每 token 的 KV 字节数减半)。精度损失对对话场景通常可接受,对长文精读要实测 |
| `--swap-space 4` | KV cache 溢出到 CPU 内存的空间(GiB)。显存吃紧时把不活跃序列的 KV 换出去——防崩,但换入换出有延迟,是兜底不是优化。个人机默认即可 |
| `--enforce-eager` | 禁用 CUDA Graph,全部按即时编译(eager)执行。CUDA Graph 是 vLLM 的默认加速(把推理步骤录制成图,回放省启动开销);禁用它省下 Graph 捕获的显存、起服更快,代价是逐步推理变慢。显存极限紧张时的让路开关 |
| `--enable-prefix-caching` | 前缀缓存:相同开头的请求(system prompt、少轮对话历史)复用已算好的 KV,不必重算。Claude Code 这种「同一个大 system prompt 打一整天」的场景收益显著,今天多数版本默认开启,显式写出是为了明确依赖它 |

### 3.4 参数逐个:服务与网络

| 参数 | 解释 |
| --- | --- |
| `--host 0.0.0.0` | 监听地址。`0.0.0.0` = 对局域网开放(默认 `127.0.0.0.1` 只听本机)。开放前想清楚:谁都能打的推理端口,公网机器务必配 `--api-key` 或防火墙 |
| `--port 8000` | 端口,默认 8000(源码核对:客户端默认 `http://localhost:8000/v1`)。改端口后下游所有配置跟着改(§6 的坑) |
| `--api-key sk-local-123` | 给 API 加鉴权:客户端必须带 `Authorization: Bearer sk-local-123`。源码 help 原文要点:它**只保护 OpenAI 兼容端点**,vLLM 的其他端点(如 metrics)不受它管——别把它当完整的安全边界 |
| `--download-dir /data/hf/hub` | 覆盖 HF 缓存位置(等价于给 vLLM 设 `HF_HOME` 的 hub 子目录)。与 §2.4 的 `HF_HOME` 二选一保持一致即可,两边不一致 = 重复下载一份 |
| `-tp 2` / `--tensor-parallel-size 2` | 张量并行:把权重切到 N 张卡上并排算。约束:注意力头数要能被 N 整除(7B 级模型 2 几乎总行,4 不一定);单卡装得下的模型不要开它——通信开销是纯亏 |

### 3.5 启动日志怎么读

起服后日志是一份显存账单,按出现顺序读三行:

1. 权重加载行:`Loading safetensors checkpoint shards: 100%|...| 5/5` ——分片索引生效的标志;
2. 显存预算行:`Available KV cache memory: X GiB` ——权重装完后剩下的钱;
3. 并发能力行:`Maximum concurrency for ... tokens per request: Y` ——按 `max-model-len` 推导的**推导值**:同时伺候多少条满长度请求。想让并发翻倍?减半 `--max-model-len`,或上量化 KV cache,或加大卡。

日志最后一行 `Uvicorn running on http://0.0.0.0:8000` = 服务就绪。

### 3.6 验证:OpenAI 兼容端点逐个

vLLM 暴露的是 OpenAI 兼容 API——「兼容」的意思是:所有为 OpenAI API 写的客户端代码/SDK,改一个 `base_url` 就能对它工作。逐个端点:

```bash
# ① /v1/models:列出服务在伺候的模型——验证 served-model-name 的地方
curl -s http://localhost:8000/v1/models
# 返回 {"object":"list","data":[{"id":"qwen7b",...}]} —— 这个 "id" 就是 §3.2 说的对外名字

# ② /v1/chat/completions:对话端点(主力)
curl -s http://localhost:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer sk-local-123" \
  -d '{
    "model": "qwen7b",
    "messages": [
      {"role": "system", "content": "你是一个简洁的技术助手"},
      {"role": "user", "content": "用一句话解释 KV cache"}
    ],
    "temperature": 0.7,
    "max_tokens": 200,
    "stream": false
  }'
```

请求体逐字段:`model` = `--served-model-name` 的值;`messages` 数组按 `role`(system/user/assistant)给对话历史,顺序即语义;`temperature` 采样温度(0≈确定输出,1≈发散);`max_tokens` 本次回复的生成长度上限(注意:它与 `--max-model-len` 是两回事,后者管输入+输出总和);`stream: true` 则按 SSE 流式逐 token 返回——Claude Code 全程用流式,能提早看到首字也能在超时上更宽容。带 `--api-key` 起服时,所有请求都要 `Authorization: Bearer <key>` 头,漏了是 401。

---

## 4. 第三段:Claude Code 连接 vLLM

### 4.1 协议鸿沟:为什么不能直连

Claude Code 是 Anthropic 的 CLI,它向Anthropic 协议的端点(`/v1/messages`,请求/响应的字段都是 Anthropic 形状)发请求;vLLM 只讲 OpenAI 协议(`/v1/chat/completions`)。两边字段名、流式格式、工具调用语法都不同——**中间必须垫一个翻译层**。三条路:

| 路线 | 是什么 | 适合 |
| --- | --- | --- |
| LiteLLM 代理(推荐起步) | 一个本地 Python 服务:对上讲 Anthropic 协议,对下把请求翻成 OpenAI 协议发给 vLLM | 想完全本地闭环 |
| claude-code-proxy 等社区网关 | 同样的翻译,不同实现 | 已有偏好 |
| 云中转站 | 第三方托管的中转(把 Claude 协议翻成任意上游) | 不想本地跑翻译层;本机现网即此形态(`ANTHROPIC_BASE_URL` 指向中转域名) |

LiteLLM 起法(逐词解释):

```bash
pip install "litellm[proxy]"
litellm --model openai/qwen7b \
        --api-base http://localhost:8000/v1 \
        --port 4000 \
        --master-key sk-litellm-1
```

- `--model openai/qwen7b`:前缀是路由协议,`openai/` 表示「用 OpenAI 客户端语义与上游对话」,后面的名字必须与 vLLM 的 `--served-model-name` 一致;
- `--api-base`:上游 vLLM 的地址(注意带 `/v1`);
- `--port 4000`:翻译层自己的端口;
- `--master-key`:翻译层的鉴权键,Claude Code 那边要带的就是它。

此时 `http://localhost:4000/v1/messages` 就是一个说 Anthropic 协议的端点了。

### 4.2 Claude Code 侧:环境变量逐个

Claude Code 靠一组 `ANTHROPIC_*` 环境变量决定「把请求发去哪、带什么凭证、报什么模型名」:

| 环境变量 | 解释 |
| --- | --- |
| `ANTHROPIC_BASE_URL` | API 根地址,默认 Anthropic 官方。指到翻译层:`http://localhost:4000`。不带路径——端点路径由 Claude Code 自己拼 |
| `ANTHROPIC_AUTH_TOKEN` | 鉴权令牌,会以 `Authorization: Bearer <值>` 发出——LiteLLM 场景填 `--master-key` 的值。与 `ANTHROPIC_API_KEY` 是两个变量:后者按 Anthropic 的 `x-api-key` 头发,对中转/LiteLLM 通常应该用前者;拿不准时看翻译层日志收到的头 |
| `ANTHROPIC_MODEL` | 主模型名——这个字符串会原样出现在 Anthropic 请求的 `model` 字段里,由翻译层路由到 vLLM。LiteLLM 场景填 `openai/qwen7b` 或直接 `qwen7b`(取决于路由配置);它与 vLLM 的 `--served-model-name` 对不上,就是 404 model not found |
| `ANTHROPIC_SMALL_FAST_MODEL` | 辅助小模型名(后台小任务:标题生成、摘要等;新版 Claude Code 改名为 `ANTHROPIC_DEFAULT_HAIKU_MODEL`,新旧名以 `claude --help` / 官方文档为准,核对时间 2026-12-11)。不设的话某些版本会把主模型名也用于小任务——本地单模型场景通常设成同一个即可 |
| `API_TIMEOUT_MS` | 单请求超时(毫秒)。本地模型首 token 比云 API 慢(前缀缓存未热时更明显),默认超时可能不够,建议显式给大些 |
| `CLAUDE_CODE_MAX_OUTPUT_TOKENS` | 单次回复的输出上限。vLLM 侧还有 `max_tokens`/`--max-model-len` 两道闸,三层取最小——排查「回答莫名截断」时按这个顺序查 |

设置方式二选一:

```bash
# 方式一:shell 导出(临时,当前会话有效)
export ANTHROPIC_BASE_URL="http://localhost:4000"
export ANTHROPIC_AUTH_TOKEN="sk-litellm-1"
export ANTHROPIC_MODEL="openai/qwen7b"
export ANTHROPIC_SMALL_FAST_MODEL="openai/qwen7b"
export API_TIMEOUT_MS="600000"
claude

# 方式二:settings.json 的 env 块(持久,对该项目/全局生效)
# ~/.claude/settings.json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://localhost:4000",
    "ANTHROPIC_AUTH_TOKEN": "sk-litellm-1",
    "ANTHROPIC_MODEL": "openai/qwen7b"
  }
}
```

两种方式的优先级与生效范围见 Claude Code 的配置文档;env 块与 shell 导出同时存在时,shell 导出覆盖 json(核对口径:官方文档,2026-12-11)。

### 4.3 端到端验证清单

按依赖顺序,每一环都验证过再进下一环:

```bash
# ① vLLM 活着?
curl -s http://localhost:8000/v1/models | grep -o '"id":"[^"]*"'

# ② 直接打 vLLM 能对话?(排除 vLLM 问题再查翻译层)
curl -s http://localhost:8000/v1/chat/completions -H "Content-Type: application/json" \
  -d '{"model":"qwen7b","messages":[{"role":"user","content":"ping"}],"max_tokens":10}'

# ③ 翻译层的 Anthropic 端点活着?(Claude 发的就是这个形状)
curl -s http://localhost:4000/v1/messages -H "Content-Type: application/json" \
  -H "x-api-key: sk-litellm-1" -H "anthropic-version: 2023-06-01" \
  -d '{"model":"openai/qwen7b","max_tokens":32,"messages":[{"role":"user","content":"ping"}]}'

# ④ Claude Code 自检:会话里跑 /status 看 API 配置,跑 /model 看模型名
claude
```

---

## 5. 全链路故障对照表

| 症状 | 出在哪一段 | 原因与解法 |
| --- | --- | --- |
| 下载卡在 0% / 连接超时 | HF | 网络到 huggingface.co 不通:`HF_ENDPOINT=https://hf-mirror.com` 先 export 再跑(§2.4) |
| 下载慢 | HF | 开 `HF_HUB_ENABLE_HF_TRANSFER=1` + 装 `hf_transfer` |
| 401/403(下载) | HF | gated 模型没在网页点同意,或 token 权限不够(fine-grained token 要勾选对应仓库权限) |
| `vllm serve` 起服即 OOM | vLLM | 显存不够:降 `--gpu-memory-utilization` 不解决根本——换量化模型、减 `--max-model-len`、或 `--enforce-eager` 让路 |
| 启动报 `max seq len` 相关错误 | vLLM | 模型 `max_position_embeddings` 超过显存能扛的 KV cache:显式 `--max-model-len` 调小 |
| Claude 报 401/403 | 翻译层 | `ANTHROPIC_AUTH_TOKEN` 与 `--master-key` 不一致;或填成了 `ANTHROPIC_API_KEY`(头不同,§4.2) |
| Claude 报 404 model not found | 名字对齐 | `ANTHROPIC_MODEL` ≠ `--served-model-name`(经 LiteLLM 时还要带上 `openai/` 前缀或不带,以路由配置为准) |
| 回复中途截断 | 三层取最小 | `CLAUDE_CODE_MAX_OUTPUT_TOKENS` / 请求 `max_tokens` / vLLM `--max-model-len`,按 §4.2 的顺序查 |
| 首 token 特别慢 | vLLM | 前缀缓存未热(第一条请求必然慢);确认 `--enable-prefix-caching` 生效,预热一次 |
| 本地明明有模型还要联网 | HF 离线 | vLLM 每次起服默认查 Hub 对 revision:`HF_HUB_OFFLINE=1` 强制只用缓存(§2.4) |

---

## 6. 实践清单

1. **先 export 再下载**:`HF_ENDPOINT` / `HF_HOME` / `HF_TOKEN` 是进程启动时读的,写进 `~/.bashrc` 或 venv 激活脚本,不要靠记忆敲;
2. 磁盘算账:bf16 模型体积 ≈ 参数量 × 2 字节(**推导**),缓存根目录放数据盘(`HF_HOME`),`--local-dir` 与缓存二选一,别两份都留;
3. 离线起服:模型下载完后,`vllm serve /data/models/xxx` 直接指实体目录 + `HF_HUB_OFFLINE=1`,整条链路零外网依赖;
4. 名字三处对齐:`--served-model-name` → LiteLLM `--model` → `ANTHROPIC_MODEL`,一处不一致就是 404;
5. 显存三道闸:OOM 按 `--gpu-memory-utilization` → `--max-model-len` → `--enforce-eager` 的顺序让路;
6. 逐环验证:§4.3 的四步 curl 一环一环过,不要直接起 Claude 再排错;
7. 安全:开 `--host 0.0.0.0` 必配 `--api-key`;`--trust-remote-code` 只对信任的仓库开。

---

## 7. 结尾:带走的产物与下一篇

带走三样:一张仓库文件表(§1,认得每个文件才知道哪些必须下)、一张参数词典(§3,每个参数动了显存或网络的哪一块)、一条验证链(§4.3,四步 curl 定位故障在哪一段)。

回头看整条链路,其实只有三份配置在互相咬合:HF 的环境变量(决定文件从哪来)、vLLM 的启动参数(决定显存怎么分、服务开在哪、叫什么名)、Claude 的环境变量(决定请求发去哪、带什么凭证、报什么名)——每一份本文都逐项拆过了。故障排查也只有一个主轴:名字与地址的三处对齐(§5)。

顺着读:显存三笔账(权重/KV cache/量化)的完整推导在[本地推理与自托管](./local-inference-and-self-hosting/index.html);GPU 栈没装好的先回[本地 GPU 栈落地](./gpu-stack-deployment/index.html);服务跑稳之后想把它变成真正的产品后端,去[Agent、工具调用与推理服务](../../L5-agent-serving/agent-and-inference-serving/index.html)。
