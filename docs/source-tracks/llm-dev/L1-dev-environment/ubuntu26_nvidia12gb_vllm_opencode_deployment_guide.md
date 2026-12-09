# Ubuntu 26.04 + NVIDIA 12GB：个人 AI Coding 环境部署手册

> 目标：在一台安装 Ubuntu 26.04、配备 12GB NVIDIA GPU
> 的电脑上，部署本地代码大模型服务，并通过 OpenCode
> 对本地代码仓库进行问答、代码理解、修改和测试；后续可接入自研 `dbk`
> CLI。
>
> 适用定位：个人开发、单用户或低并发。12GB 显存的核心限制是模型权重、KV
> Cache、运行时缓冲区需要共享同一块显存，因此本手册以 7B
> 级量化模型、单并发、先稳定后提速为基线。
>
> **重要说明**：显卡具体型号尚未确认。文中所有显存参数都是起步值，不是对所有
> 12GB 显卡的保证。开始前先运行 `nvidia-smi`，记录 GPU
> 型号、驱动版本和显存容量。

------------------------------------------------------------------------

## 目录

1.  [最终部署目标](#1-最终部署目标)
2.  [组件职责与选择理由](#2-组件职责与选择理由)
3.  [部署前检查](#3-部署前检查)
4.  [安装 NVIDIA 驱动并验证](#4-安装-nvidia-驱动并验证)
5.  [安装 Docker 与 NVIDIA Container
    Toolkit](#5-安装-docker-与-nvidia-container-toolkit)
6.  [部署 vLLM 推理服务](#6-部署-vllm-推理服务)
7.  [验证模型 API](#7-验证模型-api)
8.  [部署 OpenCode 并连接 vLLM](#8-部署-opencode-并连接-vllm)
9.  [在 PostgreSQL 源码仓库中使用](#9-在-postgresql-源码仓库中使用)
10. [构建源码检索能力](#10-构建源码检索能力)
11. [接入云端模型的策略](#11-接入云端模型的策略)
12. [dbk CLI 的后续集成设计](#12-dbk-cli-的后续集成设计)
13. [性能测试与显存调优](#13-性能测试与显存调优)
14. [日常运维命令](#14-日常运维命令)
15. [常见故障排查](#15-常见故障排查)
16. [安全基线](#16-安全基线)
17. [建议实施顺序与验收清单](#17-建议实施顺序与验收清单)
18. [后续学习路线](#18-后续学习路线)
19. [官方文档](#19-官方文档)

------------------------------------------------------------------------

## 1. 最终部署目标

部署完成后，组件关系如下：

``` mermaid
flowchart TB
    U[开发者 / VS Code 终端] --> A[OpenCode Coding Agent]
    A -->|OpenAI-compatible API| V[vLLM 服务]
    V --> M[本地量化代码模型]
    A --> T[工具层：文件 / Git / 终端 / 测试]
    T --> R[本地源码仓库]
    R --> I[rg / ctags / clangd / Tree-sitter]
    D[未来：dbk CLI] --> G[模型路由与策略]
    G --> V
    G --> C[云端模型 API]
    A --> C
```

### 1.1 交付后的能力

-   本地运行一个兼容 OpenAI Chat Completions API 的模型服务。
-   OpenCode 通过该 API 调用本地模型。
-   Agent 可以在用户授权下检索文件、解释代码、提出修改、运行测试。
-   能通过 `rg`、ctags、clangd 等工具定位 PostgreSQL
    函数、结构体和调用点。
-   后续可由 `dbk` 统一管理本地 vLLM 和云端模型。

### 1.2 不在第一阶段解决的事情

-   不把 12GB GPU 当作高并发推理服务器。
-   不一开始就部署复杂的向量数据库、RAG 服务、分布式推理集群。
-   不默认开放 Agent 对整个系统的任意写权限或 root 权限。
-   不假设模型一定能正确完成所有 Function Calling /
    工具调用。必须通过实际测试确认。

------------------------------------------------------------------------

## 2. 组件职责与选择理由

  ----------------------------------------------------------------------------------
  组件                    本手册中的职责                     是否必需
  ----------------------- ---------------------------------- -----------------------
  NVIDIA Driver           让 Linux 使用 GPU                  必需

  Docker Engine           隔离和运行 vLLM 服务               推荐

  NVIDIA Container        将 GPU 暴露给 Docker 容器          使用 Docker GPU 时必需
  Toolkit                                                    

  vLLM                    模型推理、批处理、KV Cache         本方案必需
                          管理、API 服务                     

  Qwen Coder 7B AWQ       本地代码模型起步基线               推荐起点

  OpenCode                Coding                             推荐
                          Agent，负责上下文和工具工作流      

  ripgrep (`rg`)          快速文本检索                       推荐

  Universal Ctags         生成符号索引                       推荐

  clangd / Bear           C/C++ 代码导航和编译数据库         PostgreSQL C 源码推荐

  Tree-sitter             语法结构解析，可用于自建代码索引   后续增强

  PostgreSQL + pgvector   存储向量检索数据                   可选，后置

  dbk                     统一模型路由、工具、审计和遥测     后续自研
  ----------------------------------------------------------------------------------

### 2.1 为什么本方案使用 vLLM

vLLM 是推理服务引擎，不是 Coding Agent。它主要解决：

-   加载模型并在 GPU 上执行推理；
-   管理 KV Cache；
-   调度请求、支持连续批处理；
-   提供 OpenAI 兼容 API；
-   提供服务指标，便于后续接入 Prometheus 等监控系统。

OpenCode / dbk 才负责 Agent
层面的任务规划、文件检索、工具调用和代码修改。

### 2.2 vLLM 与 Ollama 的关系

  对比项     vLLM                           Ollama
  ---------- ------------------------------ --------------------------------------------
  核心定位   推理服务与请求调度             简化模型下载和运行
  API        OpenAI 兼容 API                提供自己的 API，也支持部分 OpenAI 兼容方式
  并发调度   面向服务场景，支持连续批处理   更偏简单本地运行
  参数控制   更细，适合研究推理引擎         更简单
  本方案     主推理服务                     可选实验工具

不要在 12GB 显存上同时加载两个大模型服务。若 vLLM 已占用显存，Ollama
再加载模型可能导致 OOM。

------------------------------------------------------------------------

## 3. 部署前检查

### 3.1 确认系统和硬件

``` bash
cat /etc/os-release
uname -a
lscpu
free -h
df -h
lspci | grep -i -E 'nvidia|vga|3d'
```

### 3.2 确认 GPU

``` bash
nvidia-smi
nvidia-smi -L
nvidia-smi --query-gpu=name,memory.total,driver_version,pci.bus_id --format=csv
```

保存输出：

``` bash
mkdir -p "$HOME/ai-platform/logs"
nvidia-smi -q > "$HOME/ai-platform/logs/nvidia-smi-before.txt"
```

重点记录：

-   GPU 完整型号；
-   显存总量；
-   Driver Version；
-   是否有其他进程占用显存；
-   GPU 是否能正常被系统识别。

### 3.3 `nvcc` 是否必须安装

本方案使用 vLLM 官方容器时，通常不需要为了运行推理服务而在宿主机安装完整
CUDA Toolkit，也不要求 `nvcc` 命令存在。

``` bash
command -v nvcc || echo "宿主机未安装 nvcc；Docker 运行 vLLM 不代表必须安装它"
```

`nvidia-smi` 显示的 CUDA Version 表示驱动可支持的 CUDA
运行时兼容级别，不等同于宿主机已经安装了对应版本的 CUDA Toolkit。

------------------------------------------------------------------------

## 4. 安装 NVIDIA 驱动并验证

### 4.1 检查系统推荐驱动

先更新软件包索引：

``` bash
sudo apt update
sudo apt upgrade -y
```

查看 Ubuntu 推荐驱动：

``` bash
ubuntu-drivers devices
```

如果系统提供推荐驱动，可安装：

``` bash
sudo ubuntu-drivers install
```

完成后重启：

``` bash
sudo reboot
```

> 如果机器已经安装了可用的 NVIDIA
> 驱动，不要为了照抄命令而重复安装。远程机器升级驱动前，应确保有本地控制台或恢复方式。

### 4.2 验证驱动

重启后：

``` bash
nvidia-smi
```

预期能看到 GPU 型号、驱动版本、显存总量和使用情况。

如果提示 `NVIDIA-SMI has failed`，先检查：

``` bash
lsmod | grep nvidia
modinfo nvidia | head
dkms status
journalctl -k -b | grep -i nvidia | tail -100
```

Secure Boot
可能阻止未正确签名的内核模块加载；遇到这种情况，按发行版和设备的 Secure
Boot 流程处理，不要直接删除系统模块。

------------------------------------------------------------------------

## 5. 安装 Docker 与 NVIDIA Container Toolkit

### 5.1 安装 Docker Engine

优先使用 Docker 官方 Ubuntu 安装文档中的当前仓库配置流程。安装后验证：

``` bash
docker --version
sudo docker run --rm hello-world
```

如果希望普通用户执行 Docker 命令，可以将用户加入 `docker` 组：

``` bash
sudo usermod -aG docker "$USER"
```

然后退出当前登录会话并重新登录，再执行：

``` bash
docker run --rm hello-world
```

**安全提示：** `docker` 组成员通常拥有近似 root
级别的主机控制能力。只将可信用户加入该组。

### 5.2 安装 NVIDIA Container Toolkit

按照 NVIDIA 官方 Container Toolkit 安装指南，为当前 Ubuntu
版本配置软件源并安装工具包。不要从不明来源下载 `.deb` 包。

安装后配置 Docker runtime：

``` bash
sudo nvidia-ctk runtime configure --runtime=docker
sudo systemctl restart docker
```

### 5.3 验证容器是否能看到 GPU

先从 NVIDIA 官方容器仓库选择与当前驱动兼容的 CUDA
基础镜像。以下命令是示例，镜像标签可根据官方支持情况调整：

``` bash
sudo docker run --rm --gpus all \
  nvidia/cuda:12.8.1-base-ubuntu24.04 \
  nvidia-smi
```

如果容器内能显示与宿主机一致的 GPU，说明 Docker GPU 透传基本正常。

如果镜像拉取失败，先检查网络、镜像标签和 Docker daemon；如果容器内看不到
GPU，检查 Toolkit 安装、runtime 配置和驱动状态。

------------------------------------------------------------------------

## 6. 部署 vLLM 推理服务

### 6.1 建立目录

``` bash
mkdir -p "$HOME/ai-platform"/{hf-cache,logs,scripts,config}
cd "$HOME/ai-platform"
```

目录说明：

``` text
~/ai-platform/
├── hf-cache/     # Hugging Face 模型缓存
├── logs/         # 服务日志和检查记录
├── scripts/      # 启停与维护脚本
└── config/       # 服务配置
```

### 6.2 选择起步模型

推荐先使用：

``` text
Qwen/Qwen2.5-Coder-7B-Instruct-AWQ
```

它是一个 7B 级代码模型的 AWQ 量化版本，适合作为 12GB
显存机器的实验起点。模型是否仍是当前最佳选择，应结合实际代码任务、许可证、模型维护状态和
vLLM 版本重新评估。

**不要把"12GB"直接等同于"任何 7B 模型都能以任意上下文长度运行"。**
显存还要留给 KV Cache、CUDA / 推理运行时和临时缓冲区。

### 6.3 配置 Hugging Face Token（仅在需要时）

部分模型或下载场景需要 Hugging Face Token。不要把 Token 写进脚本、Git
仓库或命令历史。

可以在当前 shell 临时设置：

``` bash
read -rsp "Hugging Face token: " HF_TOKEN
echo
export HF_TOKEN
```

如果模型是公开可下载的，通常不需要 Token。不要把 Token 贴到聊天、日志或
issue 中。

### 6.4 先拉取并固定镜像版本

先查看 vLLM 官方安装文档和 Docker 镜像说明，选择与你的
GPU、驱动和模型兼容的版本。首次验证可以使用官方示例标签；确认稳定后，将镜像固定到明确版本或
digest，避免生产环境依赖会变化的 `latest`。

``` bash
docker pull vllm/vllm-openai:latest
docker image inspect vllm/vllm-openai:latest \
  --format '{{index .RepoDigests 0}}'
```

记录镜像 digest：

``` bash
docker image inspect vllm/vllm-openai:latest \
  > "$HOME/ai-platform/logs/vllm-image-inspect.json"
```

> `latest`
> 仅用于首次快速验证。稳定后应将脚本中的镜像名替换为已验证的版本标签或
> digest。

### 6.5 创建启动脚本

创建文件：

``` bash
nano "$HOME/ai-platform/scripts/start-vllm.sh"
```

写入：

``` bash
#!/usr/bin/env bash
set -Eeuo pipefail

MODEL="${MODEL:-Qwen/Qwen2.5-Coder-7B-Instruct-AWQ}"
SERVED_NAME="${SERVED_NAME:-local-coder}"
IMAGE="${VLLM_IMAGE:-vllm/vllm-openai:latest}"
BASE_DIR="${HOME}/ai-platform"
CACHE_DIR="${BASE_DIR}/hf-cache"
LOG_DIR="${BASE_DIR}/logs"

mkdir -p "$CACHE_DIR" "$LOG_DIR"

if ! command -v nvidia-smi >/dev/null 2>&1; then
  echo "ERROR: nvidia-smi not found; check NVIDIA driver" >&2
  exit 1
fi

if ! nvidia-smi >/dev/null 2>&1; then
  echo "ERROR: NVIDIA GPU is not available" >&2
  exit 1
fi

if docker ps -a --format '{{.Names}}' | grep -qx 'vllm-coder'; then
  echo "Container vllm-coder already exists. Stop/remove it first:"
  echo "  docker rm -f vllm-coder"
  exit 1
fi

AUTH_ARGS=()
if [[ -n "${HF_TOKEN:-}" ]]; then
  AUTH_ARGS+=( -e "HF_TOKEN=${HF_TOKEN}" )
fi

docker run -d \
  --name vllm-coder \
  --restart unless-stopped \
  --gpus all \
  --ipc=host \
  -p 127.0.0.1:8000:8000 \
  -v "${CACHE_DIR}:/root/.cache/huggingface" \
  "${AUTH_ARGS[@]}" \
  "$IMAGE" \
  --model "$MODEL" \
  --served-model-name "$SERVED_NAME" \
  --quantization awq \
  --dtype half \
  --max-model-len 4096 \
  --max-num-seqs 1 \
  --max-num-batched-tokens 1024 \
  --gpu-memory-utilization 0.85 \
  --enforce-eager \
  --api-key "${VLLM_API_KEY:-local-dev-key}"

echo "vLLM container started."
echo "Logs: docker logs -f vllm-coder"
echo "API:  http://127.0.0.1:8000/v1"
```

保存后赋予执行权限：

``` bash
chmod +x "$HOME/ai-platform/scripts/start-vllm.sh"
```

### 6.6 启动服务

``` bash
"$HOME/ai-platform/scripts/start-vllm.sh"
```

观察日志：

``` bash
docker logs -f vllm-coder
```

首次启动会下载模型，耗时取决于网络和模型仓库访问情况。等到日志显示 API
server 已启动后，再进行 API 测试。

### 6.7 为什么默认使用 4K 上下文

在 12GB 显存上，先用 4K context 建立稳定基线。确认没有 OOM
后，再逐步尝试 8K。不要一开始就把 `--max-model-len` 设置为 16K 或更高。

建议调优顺序：

1.  `--max-model-len 4096`；
2.  稳定后尝试 `8192`；
3.  再尝试增加 `--max-num-seqs`；
4.  每次只改一个变量并记录结果。

如果启动时报 CUDA OOM，先降低上下文长度和批处理 token 数，确认没有其他
GPU 进程，再考虑模型或量化格式调整。

### 6.8 API Key 与网络监听

本脚本将服务绑定到
`127.0.0.1`，只允许本机访问。这是个人机器的安全默认值。

如果要让局域网其他机器访问，不要直接将服务暴露到公网。应先配置防火墙、访问控制、强
Token 和可信网络，再将监听地址调整为所需地址，并验证端口没有被公网转发。

------------------------------------------------------------------------

## 7. 验证模型 API

### 7.1 查看容器状态

``` bash
docker ps --filter name=vllm-coder
docker logs --tail 100 vllm-coder
```

### 7.2 查看模型列表

``` bash
curl -sS http://127.0.0.1:8000/v1/models \
  -H "Authorization: Bearer local-dev-key" | jq
```

预期模型 ID 包含：

``` text
local-coder
```

### 7.3 发送一次代码理解请求

``` bash
curl -sS http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer local-dev-key" \
  -d '{
    "model": "local-coder",
    "messages": [
      {
        "role": "user",
        "content": "Explain the responsibilities of PostgreSQL LogicalDecodingProcessRecord, SnapBuild and ReorderBuffer. Distinguish facts from assumptions."
      }
    ],
    "temperature": 0.2,
    "max_tokens": 800
  }' | jq
```

如果能收到 JSON 响应和模型生成内容，说明推理 API 已经工作。

### 7.4 验证失败时先检查

``` bash
docker logs --tail 200 vllm-coder
nvidia-smi
curl -v http://127.0.0.1:8000/v1/models
```

------------------------------------------------------------------------

## 8. 部署 OpenCode 并连接 vLLM

### 8.1 安装 OpenCode

按照 OpenCode 官方安装说明安装。Linux
常见安装方式如下，执行前应核对官方文档中的当前命令：

``` bash
curl -fsSL https://opencode.ai/install | bash
```

验证：

``` bash
opencode --version
```

### 8.2 创建 OpenCode 配置

先阅读 OpenCode 当前版本的模型配置文档。可以在项目目录创建
`opencode.json`，示例：

``` json
{
  "$schema": "https://opencode.ai/config.json",
  "model": "vllm/local-coder",
  "provider": {
    "vllm": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "Local vLLM",
      "options": {
        "baseURL": "http://127.0.0.1:8000/v1",
        "apiKey": "local-dev-key"
      },
      "models": {
        "local-coder": {
          "name": "Qwen Coder 7B Local",
          "limit": {
            "context": 4096,
            "output": 1024
          }
        }
      }
    }
  }
}
```

> 配置 schema 会随 OpenCode 版本演进。若当前版本能自动发现 vLLM
> provider，也可以使用自动发现方式。若配置校验失败，以当前 OpenCode
> 官方文档为准，不要盲目复制旧配置。

### 8.3 启动 OpenCode

进入一个测试仓库：

``` bash
cd /path/to/your/repository
opencode
```

先执行只读任务，例如：

-   总结当前目录结构；
-   找到指定函数定义；
-   解释函数调用关系；
-   找出某个结构体在哪些函数中被访问；
-   分析一段代码的潜在风险。

### 8.4 工具调用能力验证

本地模型可以完成文本生成，并不代表它一定能稳定完成 Agent
工具调用。按以下顺序验证：

1.  只让模型回答问题，不开放写操作；
2.  让 Agent 调用文件搜索工具；
3.  让 Agent读取一个小文件并总结；
4.  在测试分支中让 Agent 修改一个简单文件；
5.  人工检查 diff；
6.  最后才允许它运行构建和测试命令。

如果模型不能稳定选择工具、参数格式错误或反复调用工具，应将复杂 Agent
任务路由到更擅长工具调用的云端模型，或换用经验证支持工具调用的本地模型。

------------------------------------------------------------------------

## 9. 在 PostgreSQL 源码仓库中使用

### 9.1 准备独立测试工作区

不要直接在正在开发或交付的工作分支上首次试验 Agent 修改。创建独立
worktree 或测试分支：

``` bash
git worktree add ../postgres-ai-lab -b ai-lab
cd ../postgres-ai-lab
```

如果仓库尚未克隆，先按 PostgreSQL 官方仓库说明克隆源码。

### 9.2 先从只读问题开始

示例提示词：

``` text
请只分析，不要修改文件。

分析 PostgreSQL 18 中 LogicalDecodingProcessRecord 的执行路径：
1. 入口函数和调用链；
2. SnapBuild 状态如何影响 WAL record 处理；
3. ReorderBuffer 如何关联 top-level xid 和 subxid；
4. 哪些结论能从当前源码直接证明；
5. 对源码中没有明确说明的部分标注“待验证”。

请给出文件路径、函数名和行号，不要凭经验补全。
```

### 9.3 让 Agent 输出可审查的修改

``` text
先阅读相关源码和测试，不要立即修改。

目标：为指定函数增加一个边界条件检查。
请先给出：
1. 相关调用链；
2. 现有行为；
3. 建议修改点；
4. 可能影响的并发和错误路径；
5. 需要增加的测试。

等我确认后再修改。
```

### 9.4 修改后必须检查

``` bash
git status --short
git diff --check
git diff
```

根据项目构建系统执行相应的 configure、make、check 测试。不要让 Agent
在没有审查的情况下直接提交或推送代码。

------------------------------------------------------------------------

## 10. 构建源码检索能力

本地模型的上下文有限。对大型 PostgreSQL
仓库，先用确定性的代码检索工具缩小范围，再让模型分析，通常比把整个仓库塞进上下文更可靠。

### 10.1 安装基础工具

``` bash
sudo apt update
sudo apt install -y \
  git ripgrep universal-ctags \
  build-essential clang clangd bear \
  jq python3 python3-venv
```

### 10.2 使用 ripgrep 查找符号

``` bash
rg -n --glob '*.[ch]' \
  'LogicalDecodingProcessRecord|SnapBuildProcessChange|ReorderBufferQueueChange' \
  src/
```

查找结构体：

``` bash
rg -n --glob '*.[ch]' \
  'typedef struct (SnapBuild|ReorderBuffer|ReorderBufferTXN)' \
  src/
```

### 10.3 使用 Universal Ctags

在 PostgreSQL 源码根目录：

``` bash
ctags -R \
  --languages=C \
  --kinds-C=+fpst \
  -f .tags \
  src
```

生成后可以用支持 tags 的编辑器跳转符号。若 ctags
版本对参数支持不同，查看 `ctags --help` 并调整。

### 10.4 使用 clangd

clangd 对 C 项目的跳转、引用和类型分析依赖准确的编译参数。可通过 Bear
捕获构建命令生成 `compile_commands.json`：

``` bash
bear -- make -j"$(nproc)"
```

实际命令应在 PostgreSQL 已完成 configure
后、源码构建目录中执行。若构建系统或 Bear 版本不兼容，按工具文档生成
compilation database。

### 10.5 建议建立 PostgreSQL 专题索引

先建立轻量元数据，不急于引入 Embedding：

  索引对象        建议字段
  --------------- ----------------------------------------------
  Function        name、file、start_line、end_line、parameters
  Call            caller、callee、file、line
  Structure       name、file、fields
  WAL Record      rmgr、record type、decode function
  Transaction     xid、subxid、commit/abort path
  Snapshot        state、creation path、visibility consumer
  ReorderBuffer   queue、change、txn lifecycle
  MemoryContext   context、allocation path、reset/delete
  Lock            lock type、acquire/release site

数据来源优先是源码解析和编译数据库。模型生成的关系必须能回溯到文件和行号，不能把模型推测直接写入事实索引。

### 10.6 何时引入 pgvector

只有当 `rg + ctags + clangd + 结构化索引`
已经无法满足跨文件语义检索时，再增加 Embedding 和
pgvector。向量检索是补充，不应替代符号搜索、调用关系和源码定位。

------------------------------------------------------------------------

## 11. 接入云端模型的策略

本地 7B
模型适合低成本、低延迟、隐私优先的常规任务，但复杂跨文件推理、长上下文和高可靠工具调用可能需要更强模型。

建议按任务分级：

  任务                              优先模型
  --------------------------------- ----------------------------------
  单函数解释、注释、简单 SQL 分析   本地 vLLM
  符号检索结果归纳                  本地 vLLM
  小范围代码修改                    本地模型先提案，人工审查
  多文件重构                        能力更强的云端模型或更大本地模型
  复杂架构设计、源码交叉评审        高能力云端模型
  含敏感代码或不能外传的数据        本地模型，或经过脱敏后再使用云端

云端接入时应把 API Key 放在环境变量或专用密钥管理机制中，不写入
Git。发送代码前确认组织和项目的数据外发政策。

------------------------------------------------------------------------

## 12. dbk CLI 的后续集成设计

建议把 `dbk` 设计成统一入口，而不是让每个 Agent 直接绑定某一家模型。

### 12.1 推荐目录

``` text
dbk/
├── src/
│   ├── model/
│   │   ├── provider.rs
│   │   ├── openai.rs
│   │   ├── vllm.rs
│   │   ├── minimax.rs
│   │   └── qiniu.rs
│   ├── router/
│   │   ├── router.rs
│   │   ├── policy.rs
│   │   └── fallback.rs
│   ├── agent/
│   │   ├── planner.rs
│   │   ├── executor.rs
│   │   └── context.rs
│   ├── tools/
│   │   ├── filesystem.rs
│   │   ├── terminal.rs
│   │   ├── git.rs
│   │   └── source_search.rs
│   └── telemetry/
│       ├── token.rs
│       ├── latency.rs
│       └── metrics.rs
└── Cargo.toml
```

### 12.2 Provider 抽象

``` rust
use async_trait::async_trait;

#[derive(Debug, Clone)]
pub struct ChatRequest {
    pub model: String,
    pub prompt: String,
}

#[derive(Debug, Clone)]
pub struct ChatResponse {
    pub content: String,
    pub input_tokens: Option<u64>,
    pub output_tokens: Option<u64>,
}

#[async_trait]
pub trait ModelProvider: Send + Sync {
    async fn chat(&self, request: ChatRequest)
        -> anyhow::Result<ChatResponse>;

    fn provider_name(&self) -> &'static str;
}
```

vLLM 因为提供 OpenAI-compatible API，可以先复用 OpenAI-compatible
Provider，再通过配置指定 `base_url` 和 API Key。后续再实现专用 vLLM
Provider，以便采集额外指标。

### 12.3 路由策略

-   `local-coder`：常规代码问答、简单解释、检索结果总结。
-   云端模型：复杂重构、长上下文、疑难问题交叉评审。
-   fallback：本地服务不可用或模型能力不足时，提示用户并按策略切换。
-   telemetry：记录模型名、输入/输出 Token、首 Token
    延迟、总耗时、错误率和费用。

------------------------------------------------------------------------

## 13. 性能测试与显存调优

### 13.1 基线测试

先确认服务稳定，再测吞吐。至少记录：

-   模型加载是否成功；
-   请求是否成功；
-   首 Token 延迟（TTFT）；
-   输出 Token 速度（TPOT 或 tokens/s）；
-   GPU 显存使用量；
-   请求错误率；
-   长上下文是否 OOM。

### 13.2 监控 GPU

``` bash
watch -n 1 nvidia-smi
```

或：

``` bash
nvidia-smi dmon -s pucm
nvidia-smi pmon
```

### 13.3 逐步测试矩阵

  测试轮次     max-model-len   max-num-seqs 目的
  ---------- --------------- -------------- ------------------------
  基线                  4096              1 先确认稳定
  第二轮                8192              1 测长上下文
  第三轮                4096              2 测低并发
  第四轮                8192              2 仅在显存余量充分时尝试

每轮只修改一个参数，并记录：

``` text
日期：
GPU 型号：
Driver：
vLLM 镜像版本 / digest：
模型：
max-model-len：
max-num-seqs：
GPU memory utilization：
请求输入长度：
输出长度：
TTFT：
生成速度：
峰值显存：
是否 OOM：
```

### 13.4 调参顺序

遇到 OOM：

1.  `nvidia-smi` 检查是否有其他进程；
2.  将 `max-model-len` 降到 4096 或更低；
3.  将 `max-num-seqs` 保持为 1；
4.  降低 `max-num-batched-tokens`；
5.  检查量化配置是否与模型和 vLLM 版本匹配；
6.  再评估更小模型或其他量化格式。

`gpu-memory-utilization` 不是可凭空增加显存的开关。调高它可能让 vLLM
预留更多显存，但也可能减少其他运行时空间；应结合实际启动日志和显存占用调整。

------------------------------------------------------------------------

## 14. 日常运维命令

### 14.1 查看状态

``` bash
docker ps --filter name=vllm-coder
nvidia-smi
```

### 14.2 查看日志

``` bash
docker logs --tail 200 vllm-coder
docker logs -f vllm-coder
```

### 14.3 停止和启动

``` bash
docker stop vllm-coder
docker start vllm-coder
```

### 14.4 删除容器（不会自动删除宿主机模型缓存）

``` bash
docker rm -f vllm-coder
```

### 14.5 更新镜像

更新前记录当前镜像版本和
digest，拉取新版本后在测试环境验证。不要在正在使用的容器上盲目执行自动升级。

------------------------------------------------------------------------

## 15. 常见故障排查

### 15.1 宿主机 `nvidia-smi` 失败

检查驱动模块、内核日志、DKMS 和 Secure Boot。先让宿主机 GPU
正常工作，再排查 Docker。

### 15.2 宿主机正常，容器内没有 GPU

检查：

``` bash
nvidia-ctk --version
docker info | grep -i runtime -A5
sudo systemctl status docker
```

重新配置 Toolkit 后重启 Docker：

``` bash
sudo nvidia-ctk runtime configure --runtime=docker
sudo systemctl restart docker
```

### 15.3 vLLM 启动 OOM

-   关闭其他占用 GPU 的程序；
-   降低 `--max-model-len`；
-   保持 `--max-num-seqs 1`；
-   降低批处理 token 数；
-   检查模型量化类型和 vLLM 支持矩阵；
-   查看容器日志中的实际 OOM 阶段。

### 15.4 API 连接失败

``` bash
docker ps -a --filter name=vllm-coder
docker logs --tail 200 vllm-coder
ss -lntp | grep 8000
curl -v http://127.0.0.1:8000/v1/models
```

确认服务已经完成模型加载，而不只是容器处于 running 状态。

### 15.5 OpenCode 无法连接模型

逐项确认：

-   `baseURL` 是 `http://127.0.0.1:8000/v1`；
-   模型名与 `/v1/models` 返回的 served model name 一致；
-   API Key 与 vLLM 启动参数一致；
-   OpenCode 配置符合当前版本 schema；
-   OpenCode 和 vLLM 是否运行在同一台主机 / 同一网络命名空间。

如果 OpenCode 在另一台机器或容器里，`127.0.0.1` 指向的是 OpenCode
自己，而不是 vLLM 主机，需要使用可达的服务地址并配置安全访问。

### 15.6 模型回答质量不稳定

-   缩小每次任务范围；
-   先用 `rg` 定位相关源码；
-   提示模型引用文件路径和行号；
-   要求区分源码事实、推断和待验证事项；
-   对工具调用能力不足的任务切换到经验证的模型；
-   不要只靠增大上下文解决检索质量问题。

------------------------------------------------------------------------

## 16. 安全基线

1.  vLLM 默认只绑定 `127.0.0.1`。
2.  不把服务端口直接暴露到公网。
3.  不把 Hugging Face Token、云模型 API Key 提交到 Git。
4.  OpenCode 初期只做只读分析。
5.  代码修改放在独立分支或 worktree。
6.  执行 Shell 命令前检查命令内容，尤其是删除、覆盖、安装和网络操作。
7.  不允许 Agent 默认使用 root 权限。
8.  使用云端模型前，确认源码和日志是否允许外发。
9.  重要仓库先备份，所有修改通过 `git diff` 审查。

------------------------------------------------------------------------

## 17. 建议实施顺序与验收清单

按顺序完成，不要一次性部署所有组件。

### 阶段 A：GPU 基础

-   [ ] `nvidia-smi` 能正常输出 GPU 信息
-   [ ] 记录 GPU 型号、显存和 Driver Version
-   [ ] Docker 安装成功
-   [ ] NVIDIA Container Toolkit 安装成功
-   [ ] Docker 容器内 `nvidia-smi` 正常

### 阶段 B：vLLM

-   [ ] 模型下载成功
-   [ ] vLLM 容器正常启动
-   [ ] `/v1/models` 能返回 `local-coder`
-   [ ] `/v1/chat/completions` 能成功生成文本
-   [ ] 连续进行多次请求没有 OOM

### 阶段 C：Coding Agent

-   [ ] OpenCode 安装成功
-   [ ] OpenCode 能连接本地 vLLM
-   [ ] 能检索和读取项目文件
-   [ ] 能解释一个指定函数
-   [ ] 在测试分支中完成一次可审查的简单修改

### 阶段 D：源码工程化

-   [ ] `rg` 检索正常
-   [ ] ctags 索引生成成功
-   [ ] clangd 能跳转 C 函数和结构体
-   [ ] 建立 PostgreSQL 函数 / 结构体索引
-   [ ] 记录模型回答的源码依据

### 阶段 E：性能与扩展

-   [ ] 完成 4K context 基线
-   [ ] 测试 8K context
-   [ ] 测试并发 1 和 2（显存允许时）
-   [ ] 记录 TTFT、生成速度、显存和错误率
-   [ ] 设计 dbk Provider 和模型路由
-   [ ] 再决定是否接入 pgvector、Prometheus 和云端模型

------------------------------------------------------------------------

## 18. 后续学习路线

### 18.1 vLLM 源码阅读顺序

建议从请求入口到调度，再到 KV Cache 和 GPU 执行：

1.  `vllm/entrypoints/`：API 服务入口；
2.  `vllm/v1/engine/`：Engine 与请求执行；
3.  `vllm/v1/core/sched/`：Scheduler、等待队列和运行队列；
4.  `vllm/v1/core/kv_cache_manager.py`、`kv_cache_utils.py`：KV Cache
    管理；
5.  `vllm/v1/worker/`：Worker；
6.  `vllm/model_executor/`：模型执行；
7.  Attention backend、CUDA Graph、Triton 等执行路径。

阅读时重点回答：

-   请求如何进入 Engine？
-   Scheduler 如何决定本轮执行哪些请求？
-   KV Cache block 如何分配、回收和复用？
-   Prefix Cache 如何判断可复用前缀？
-   显存不足时如何处理请求？
-   GPU Model Runner 如何执行模型计算？

### 18.2 与 PostgreSQL 内核的对照学习

可以用以下概念建立直觉，但它们只是学习类比，不是实现上的一一对应：

  推理系统概念     PostgreSQL 中可类比理解的概念
  ---------------- -------------------------------
  KV Cache         缓存 / 内存驻留数据
  KV Cache Block   固定粒度的缓存管理单元
  Scheduler        请求执行调度
  Worker           执行任务的工作进程
  Prefix Cache     可复用前缀结果
  显存资源管理     受限共享资源管理

### 18.3 推荐学习顺序

1.  先会部署和运维 vLLM；
2.  理解模型权重、量化、上下文和 KV Cache；
3.  理解 OpenAI-compatible API；
4.  理解 OpenCode Agent、工具调用和上下文组装；
5.  阅读 vLLM Scheduler 和 KV Cache 源码；
6.  实现 dbk 的 Provider、Router、Telemetry；
7.  最后增加代码结构索引、Embedding 和更复杂的 Agent 工作流。

------------------------------------------------------------------------

## 19. 官方文档

安装前和升级前，请以官方最新文档为准：

-   vLLM 文档：https://docs.vllm.ai/
-   vLLM GPU
    安装：https://docs.vllm.ai/en/latest/getting_started/installation/gpu/
-   vLLM 量化支持：https://docs.vllm.ai/en/latest/features/quantization/
-   vLLM GitHub：https://github.com/vllm-project/vllm
-   Qwen2.5-Coder 7B
    AWQ：https://huggingface.co/Qwen/Qwen2.5-Coder-7B-Instruct-AWQ
-   OpenCode 模型配置：https://opencode.ai/docs/models
-   OpenCode 安装：https://opencode.ai/
-   Docker Engine Ubuntu
    安装：https://docs.docker.com/engine/install/ubuntu/
-   NVIDIA Container
    Toolkit：https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html
-   PostgreSQL 源码：https://github.com/postgres/postgres

------------------------------------------------------------------------

## 附录 A：首次部署命令速查

按顺序执行，遇到错误先停下来排查，不要跳过验证。

``` bash
# 1. 检查 GPU
nvidia-smi

# 2. 检查系统
cat /etc/os-release
free -h
df -h

# 3. Docker 验证
docker --version
docker run --rm hello-world

# 4. GPU 容器验证（前提是 NVIDIA Container Toolkit 已安装）
docker run --rm --gpus all \
  nvidia/cuda:12.8.1-base-ubuntu24.04 nvidia-smi

# 5. 建立目录
mkdir -p "$HOME/ai-platform"/{hf-cache,logs,scripts,config}

# 6. 启动 vLLM
"$HOME/ai-platform/scripts/start-vllm.sh"

# 7. 查看日志
docker logs -f vllm-coder

# 8. 验证 API
curl -sS http://127.0.0.1:8000/v1/models \
  -H "Authorization: Bearer local-dev-key" | jq

# 9. 安装并启动 OpenCode
opencode --version
cd /path/to/your/repository
opencode
```

## 附录 B：部署前需要确认的硬件信息

请保留以下命令输出，后续才能针对具体显卡优化模型、上下文和并发：

``` bash
nvidia-smi
nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv
```

**建议先完成阶段 A 和阶段 B。** 只要本地 API 稳定可用，再接入
OpenCode；不要在推理服务还不稳定时同时引入多个
Agent、向量数据库和监控组件。
