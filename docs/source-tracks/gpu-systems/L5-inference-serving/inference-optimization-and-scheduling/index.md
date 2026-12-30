---
description: "推理怎么省、怎么快：KV cache 的账、连续批处理与分页、PagedAttention、量化怎么选、Prefill/Decode 分离与投机解码，以及 TTFT / TPOT / Goodput 这几个指标怎么读。"
---

# 推理优化与调度：让模型答得快、答得起

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。这篇是「算力与系统」合集 L5 系列的起步文：先算清推理的显存账（权重 + KV cache + 激活），再讲 KV cache 的管理（PagedAttention、prefix caching）、批处理的三种形态（静态批、连续批处理、分块 prefill）、量化怎么选（AWQ/GPTQ/FP8 的口径），然后讲 Prefill/Decode 分离与投机解码，最后给指标口径（TTFT / TPOT / ITL / Goodput / 吞吐）与一句「先量哪三个数」的落地建议。框架能力口径取自 vLLM、SGLang、TensorRT-LLM、FlashAttention 官方文档；**本文没有实测吞吐**，数字是公式推导与官方口径，核对时间 2026-12-06。 | 2026-12-06 |

> **首字慢还是逐字慢？** 线上排查先看第七节的指标，再回到第三、五节检查批处理和请求阶段。
>
> 延伸阅读　[两种 Attention 分别省了什么？](../flashattention-and-pagedattention/index.md) · [训练显存花在哪？](../../L4-training-parallel/training-parallelism-and-memory/index.md)

训练的目标是「把模型训出来」，推理的目标是「**让模型答得快、答得起**」。
两者的优化方向常常相反：

- 训练要**吞吐**（一次处理大量样本，延迟不重要）；
- 推理要**延迟**（用户等着，且要能扛住流量波动）。

这一篇讲推理侧的四件事：**显存账**、**KV cache 管理**、**批处理**、
**减少搬运（量化）**，最后讲**指标怎么读**。

---

## 一、先算账：推理的显存账

### 1.1 三笔账

| 项目 | 是什么 | 怎么估 |
| --- | --- | --- |
| **权重** | 模型参数本身 | `参数量 × 精度字节数` |
| **KV cache** | 每个在生成的序列的注意力缓存 | `2 × 层数 × 头数 × head_dim × 序列长度 × batch × 精度字节` |
| **激活 / 临时缓冲** | 前向计算的中间结果、框架的预留空间 | 经验值，通常预留 10%–20% |

**权重是固定的**，KV cache **随并发数线性增长**。

### 1.2 算一个具体的例子

7B 模型，fp16 权重，2048 上下文，每层 32 个头、head_dim 128（这是 Llama-2-7B 的形状）：

**权重**：`7e9 × 2 B = 14 GB`

**KV cache，每 token 每层**：

```text
2（K 和 V） × 32 头 × 128 dim × 2 B = 16 KB / 层 / token
```

**32 层，一个 token**：`16 KB × 32 = 512 KB / token`

**2048 上下文一个序列**：`512 KB × 2048 = 1 GB`

**并发 32 个请求**：`1 GB × 32 = 32 GB`

**合计**：14 GB（权重）+ 32 GB（KV cache）= **46 GB**

**在一张 80 GB 的 H100 上**：能跑，但**几乎没有余量**了。
换成 4096 上下文、并发 64 —— KV cache 就变成 128 GB，**装不下**。

### 1.3 这张表说明三件事

1. **KV cache 不是「配角」，它可能比权重还大**。
   长上下文 + 高并发时，KV cache 是显存的主要消耗。
2. **所以推理优化的重点有两个**：
   **减少 KV cache 的字节数**（量化、压缩）、**减少搬运**（更好的注意力实现）。
3. **「能塞下多少并发」直接决定「服务能扛多少 QPS」**。
   显存账算不清，容量就估不准。

> **训练和推理的显存账结构完全不同**：
> 训练是「参数 + 梯度 + 优化器状态 + 激活」，
> 推理是「权重 + KV cache + 激活」。
> **没有优化器状态**（不用训了），
> **但有 KV cache**（训练时没有这个负担）。
> 这个差别是理解推理优化的起点。

---

## 二、KV cache 怎么管

### 2.1 为什么要有 KV cache

**朴素做法**：生成第 t 个 token 时，把前 t-1 个 token **全部重新跑一遍**。

- 生成 1 个 token：跑 1 步
- 生成 100 个 token：总共跑 1+2+…+100 = 5050 步

**代价随长度平方增长**。而且每一步都在**重复计算同样的 K 和 V**。

**KV cache 的想法**：把每一层算出来的 K 和 V **缓存下来**，
生成新 token 时只算这一个 token 的 K 和 V，把新的追加进缓存。

```text
朴素：      [prompt] → 算 → [prompt+1] → 算 → ... 共 O(n²)
KV cache：  [prompt] → 算 → 缓存 K,V → 追加新 K,V → ...
```

**代价从 O(n²) 降到 O(n)**。这是推理能用的前提。

### 2.2 连续批处理：让 GPU 不空转

**静态批处理的问题**：一批请求一起进来、一起算完。
如果这批里有长请求也有短请求，**GPU 要等最长的那个** —— 短的算完了就在那儿空转。

**这就是「等待时间」（queueing delay）成为延迟主要来源**的原因：
一个服务 P99 延迟 10 秒，很可能不是因为计算要 10 秒，
而是因为**它在队列里等了 8 秒**。

**连续批处理（Continuous Batching）** 的做法：
**每个 step 重新组批** —— 这一步谁算完了就换下一个请求进来。

```text
静态批：     [请求1][请求2][请求3] 一起跑，快的等慢的
连续批处理：  step1: [1,2,3]  step2: [2,3,4]  step3: [3,5,6] ...
              每步的组批都不同
```

**效果**：GPU 利用率大幅提高，**吞吐上升、延迟下降**。

vLLM、SGLang 这类现代推理引擎的核心就是这个。

### 2.3 PagedAttention：把内存管理做成操作系统

**连续批处理引入了新问题**：每步组批的请求集合都在变，
KV cache 的长度也各不相同（每个请求生成的 token 数不一样）。

**朴素做法**：给每个请求预留一块**最大长度**的连续显存。

```text
请求1: [████░░░░░░] 预留 2048，实际用了 300 → 浪费 87%
```

**这是巨大的浪费**。7B 模型那个例子：按预留算 32 GB，
实际可能只需要 8 GB。

**PagedAttention 的做法**：借鉴操作系统的**虚拟内存分页**。

- KV cache 切成**固定大小的 block**（如 16 个 token 一块）；
- 逻辑上连续的序列，物理上**不连续**；
- 用一张**块表（block table）**记录映射。

```text
逻辑: 请求1 的 token 0..47   → 物理块 [7, 3, 22]
逻辑: 请求2 的 token 0..31   → 物理块 [9, 14]
```

**收益**：

- **几乎没有内部碎片**（浪费 ≤ 一个 block）；
- **几乎不需要预留**（序列变长时再分配块）；
- **可以共享**（见下）。

**代价**：多一层间接寻址（查块表），
以及 kernel 要处理「物理上不连续」的访存 —— 靠 FlashAttention 的分块实现来消化。

> **PagedAttention 是 vLLM 的标志性设计**，也是它能高吞吐地服务长上下文的关键。
> 论文：*Efficient Memory Management for Large Language Model Serving with PagedAttention*。

### 2.4 Prefix caching：前缀复用

**观察**：很多请求共享同一个前缀 —— 系统提示词、RAG 检索到的文档、
few-shot 示例、多轮对话的历史。

**如果每个请求都重新算前缀的 KV cache，那是纯浪费。**

**Prefix caching**：把前缀的 KV cache 块**缓存下来并复用**。
新请求的前缀如果命中缓存，直接挂上去接着算。

**前提**：前缀必须**逐 token 完全一致**。
所以引擎通常按**固定块大小**（如 16 token）做哈希，
这样即使前缀只差几个 token，也能复用前面完整的块。

**收益**：RAG 场景、agent 场景、多轮对话场景，**首 token 延迟（TTFT）只需为新增 token 那一段做 prefill**，而不是把整段前缀重算一遍。

**注意**：前缀缓存会占用显存，需要**淘汰策略**（LRU 之类）。

---

## 三、批处理的三个形态

### 3.1 静态批 vs 连续批 vs 分块 prefill

| 形态 | 做什么 | 问题 |
| --- | --- | --- |
| **静态批** | 一批请求同时进出 | 快的等慢的；GPU 空转；尾延迟差 |
| **连续批处理** | 每步重组批 | — |
| **分块 prefill**（chunked prefill） | 把长 prompt 的 prefill **切成块**，和 decode 混在同一步里 | — |

**为什么要分块 prefill**？

**问题**：一个 32K token 的长 prompt，它的 prefill 要一次算完，
**这一步会把所有 decode 请求都挡住**（它们在排队等这一步做完）。
这叫 **prefill 抢占 decode**。

**后果**：**所有**请求的 TPOT 都被拉长 —— 一个长请求进来，
其他所有请求的输出速度都掉下来了。

**分块 prefill 的解法**：把长 prefill 切成 16K / 4K 这样的块，
**每个 step 里既做一块 prefill、也做一批 decode**。

```text
没有分块:  [prefill 32K..............][decode][decode][decode]   ← decode 全在等
分块之后:  [P][P][P][D][P][D][P][D][P][D][D]...                  ← 混着跑
```

**代价**：prefill 的总计算量没变，但**单个请求的 TTFT 变长**
（它要排队等别人的 decode 插队）。

**这是一个明确的取舍**：**用 TTFT 换 TPOT**。
vLLM 与 SGLang 都提供了这个开关。

### 3.2 抢占与调度

请求的负载是波动的。**调度器**要决定：这一步给谁算？

两种基本策略：

- **FCFS（先来先服务）**：简单，可预测；
- **抢占式**：长请求可以被短请求插队（vLLM 支持**抢占 + 换出** ——
  把一个请求的 KV cache 换出到内存、稍后再换回来）。

**抢占的代价**：换出/换入要搬 KV cache，**很贵**。
所以调度器只在必要时才抢占。

---

## 四、量化：少搬字节

上一篇说过：**decode 阶段是访存受限**（算术强度约 1 FLOP/byte）。
所以推理优化最有效的手段只有一个：**减少要搬的字节数**。

### 4.1 量化的基本思路

把权重（和 KV cache）从高精度压到低精度：

| 精度 | 每参数字节 | 相对 fp16 | 质量损失 |
| --- | --- | --- | --- |
| FP32 | 4 | 2× | — |
| FP16 / BF16 | 2 | 1× | 几乎无 |
| **FP8 (E4M3/E5M2)** | 1 | 0.5× | 通常很小，特定层有损 |
| **INT8** | 1 | 0.5× | 需要校准，小模型上偶有退化 |
| **INT4** | 0.5 | 0.25× | 需要分组缩放因子，质量损失明显 |

**访存受限意味着：字节减半，速度接近翻倍**。

**但要注意**：量化**不总是**线性收益。
- 瓶颈在别处（比如通信、调度）时，量化收益有限；
- **batch 越大，decode 越批量，收益越接近理论值**；
- 有些实现为了反量化需要额外开销。

### 4.2 三种主流量化方法

| 方法 | 做法 | 特点 |
| --- | --- | --- |
| **GPTQ** | 基于 Hessian 信息逐层量化并**补偿误差** | 一次性离线量化，权重与其缩放因子存盘 |
| **AWQ** | 用**激活**统计找出「显著通道」，只量化不重要的通道 | 保护少数关键通道，端到端精度更好 |
| **FP8** | 直接用 Hopper 的原生 FP8 Tensor Core | **不需要校准**，硬件原生支持 |

**一句话区别**：

- **GPTQ / AWQ** 是**后训练量化（PTQ）** —— 用少量校准数据在已训好的模型上做，
  不需要重新训练；
- **FP8** 是**硬件原生格式** —— Hopper 的 Tensor Core 直接吃 FP8，
  没有反量化的开销。

**推理框架现在普遍默认 FP8**（在支持的卡上），
GPTQ/AWQ 主要用在更激进的 INT4 场景。

> **2025 年之后的一个新变化**：**FP4 / NVFP4**
> （Blackwell 架构引入的 4-bit 浮点格式，配合 NVFP4 的分组缩放）。
> 具体支持情况以各推理框架与硬件的官方文档为准。

### 4.3 KV cache 量化

**权重是静态的，KV cache 是动态的** —— 后者通常更难量化
（每个位置的值分布不同）。

但 KV cache 在长上下文场景下占显存很多，所以**值得量化**。

常见做法：把 K 和 V 存成 INT8 或 FP8，读取时反量化。
精度损失通常可以接受，但**要看评测**。

### 4.4 怎么选：先量再选

```
1. 先确认瓶颈是访存受限
   → 算 decode 阶段的算术强度（大概率是 1 上下）
   → 或者直接看 ncu：DRAM 吞吐高不高

2. 如果不是访存受限 → 量化收益有限，先去解决别的
   （比如调 batch、换 kernel、减少层）

3. 如果是访存受限：
   → 先试 FP8（无损小、零校准成本、硬件原生）
   → 不够再试 INT8
   → 显存还不够、且质量可接受 → INT4（GPTQ/AWQ）
   → 每一步都必须过评测集
```

**一条铁律**：**任何量化都必须过评测集**。
「快了多少」是容易测的，「答案变没变」才是关键 ——
用 [大模型评测那一条线](/learning/llm-dev/)的评测集。

---

## 五、Prefill / Decode 分离

### 5.1 为什么它们该分开

Prefill 和 decode 是**两种完全不同的负载**：

| | Prefill | Decode |
| --- | --- | --- |
| 计算形态 | 大 GEMM | 矩阵向量乘 |
| 算术强度 | 高（计算受限） | 极低（访存受限） |
| 瓶颈 | 算力 | 显存带宽 |
| 对延迟的敏感度 | 影响 TTFT | 影响 TPOT |
| 特点 | 一段密集计算 | 一长串小步 |

把它们放在同一张卡上，**两个阶段会互相抢资源**：
prefill 抢走了 decode 的带宽，decode 的 TPOT 就飙了。

### 5.2 PD 分离怎么做

**Prefill 节点**只做 prefill，**Decode 节点**只做 decode。
中间的 KV cache 通过高速网络传输。

```text
客户端 → [Prefill 池] → KV cache 传输 → [Decode 池] → 客户端
```

**收益**：

- **各自可以独立扩缩容**（prefill 负载和 decode 负载的比例随请求变化）；
- **互相不干扰**；
- **可以给两个池配不同的并行策略**（prefill 偏 TP 保 TTFT，decode 偏批处理保吞吐）。

**代价**：

- **KV cache 跨节点传输很贵** —— 这是这个方案的核心成本；
- 延迟增加一跳；
- 调度变复杂（两个池要协调）。

**收益到底值不值**：取决于
**GPU 互联带宽 vs KV cache 大小**这个比值。
**机内 NVLink 域内做 PD 分离通常划算；跨机做要看具体网络。**

---

## 六、投机解码：用小模型给大模型打草稿

### 6.1 思路

Decode 阶段每生成一个 token 都要把整个模型读一遍 —— **但其实只有最后一个 token
真正被用上了**，前面算出来的 logits 99% 被丢弃。

**投机解码（Speculative Decoding）** 的做法：

1. 一个**小模型**（draft model）快速生成 **k 个候选 token**（比如 4–8 个）；
2. 大模型**一次前向**并行验证这 k 个 token；
3. 接受其中通过验证的前缀，剩下的用大模型自己采样补上。

**关键点**：**验证是一次前向算 k+1 个位置**，而不是 k+1 次前向。

**为什么这能省时间**：decode 是访存受限的，
**一次读模型算 1 个 token 和算 8 个 token，耗时几乎一样**（读权重的时间不变，
计算量增加了但不是瓶颈）。

**于是：同样的显存带宽，换来了好几个 token。**

### 6.2 它为什么不改变输出分布

投机解码的关键性质：**接受/拒绝机制保证了最终采样分布与
「直接用大模型逐 token 采样」完全一致**。

具体做法是**修改采样规则**：不是「全接受或全拒绝」，
而是构造一个修正后的接受概率，让整体分布不变。

**这一点很重要**：投机解码是**无损加速**，不像量化那样改变模型输出。

### 6.3 什么时候值得

| 情况 | 效果 |
| --- | --- |
| 小模型和大模型「比较像」（同系列、同蒸馏） | 好，命中率高 |
| 小模型和大模型差得远 | 差，接受率低，浪费 |
| decode 是瓶颈 | 好 —— 这正是它的目标场景 |
| prefill 是瓶颈 | 没用 |
| 小模型的额外显存与算力开销 | 要算进账 |

**收益的度量**：**接受长度（acceptance length）** —— 每轮平均接受几个 token。
典型值 2–4 就已经不错。

---

## 七、指标：怎么读推理的性能

```mermaid
flowchart TD
    Q{"慢在首个 token 之前吗"} -->|是| A["拆出排队和预填充时间"]
    Q -->|否| B["按请求统计相邻输出间隔"]
    A --> C["对照队列长度与输入长度"]
    B --> D["对照解码批量与缓存占用"]
    style Q fill:#164465,color:#fff,stroke:#164465
    style C fill:#d4f5ee,color:#10463e,stroke:#349889
    style D fill:#e0edff,color:#16365d,stroke:#608ac4
```

这是**最容易被糊弄**的部分。**同一个「快」，可以指完全不同的东西。**

### 7.1 四个核心指标

| 指标 | 定义 | 谁关心 |
| --- | --- | --- |
| **TTFT**（Time To First Token） | 从请求到第一个 token 返回 | 交互式体验 —— 用户等多久看到字 |
| **TPOT**（Time Per Output Token） | 相邻两个输出 token 之间的间隔 | 流式阅读的「顺滑度」 |
| **ITL**（Inter-Token Latency） | 逐 token 的延迟分布 | 和 TPOT 类似，但看分布（方差） |
| **吞吐** | 每秒处理的 token 数 / 每秒处理的请求数 | 成本与容量 |

**一条经验关系**：

```text
端到端延迟 ≈ TTFT + (输出 token 数 - 1) × TPOT
```

**这个公式很重要**：同样是 2 秒的端到端延迟，

- TTFT=1.9s、TPOT=0.003s（输出 30 token）—— **首字很慢，但读起来很顺**；
- TTFT=0.1s、TPOT=0.065s（输出 30 token）—— **首字快，但读起来一顿一顿**。

**这两种体验完全不同。** 报性能时**只报一个数是不够的**。

### 7.2 百分位比平均值重要

**平均值会骗人。**

一个服务平均 TTFT 是 200 ms，听起来很好。但如果是
「50% 的请求 50 ms，1% 的请求 5 秒」，那平均是 99 ms —— 用户体验是灾难。

**必须报 P50 / P95 / P99**。

**原因**：排队是**长尾问题**。服务在接近饱和时，
延迟不是线性涨，而是**急剧涨**（排队论里的那个拐点）。

**容量规划看 P99，不看平均值。**

### 7.3 Goodput：把「达标」算进去

**Goodput** = **满足服务质量要求**（比如 TTFT < 500 ms）的请求数 / 秒。

**为什么需要它**：吞吐高但一半请求超时，**那不叫高吞吐，叫高拒答率**。

**Goodput 是最接近业务价值的指标**。

### 7.4 一个自测用的指标清单

要评估一套推理方案，**先量这三个数**：

| 指标 | 怎么量 | 说明什么 |
| --- | --- | --- |
| **TTFT 的 P50 / P99** | 端到端压测 | 首字体验与排队 |
| **TPOT 的 P50 / P99** | 端到端压测 | 输出顺滑度 |
| **每美元每百万 token** | 吞吐 ÷ 成本 | 业务价值 |

**加上两个诊断量**：

| 指标 | 从哪看 | 说明什么 |
| --- | --- | --- |
| **GPU 利用率** | nvidia-smi / DCGM | 是算力不够还是调度有空隙 |
| **KV cache 使用率 / 缓存命中率** | 引擎指标 | 显存是不是浪费在预留上 |

---

## 八、自测

1. 一个 7B 模型 fp16、32 层、32 头、head_dim 128、单请求 2048 token，
   KV cache 大约多大？并发 32 时呢？
2. 为什么「连续批处理」能同时提升吞吐和降低延迟？
3. PagedAttention 解决的是哪个问题？它借鉴了操作系统的什么设计？
4. 一个 32K token 的长请求进来，为什么所有其他请求的 TPOT 都会变差？
   分块 prefill 怎么缓解？代价是什么？
5. 投机解码为什么能加速？它的接受长度是什么意思？
   为什么说它是无损的？
6. 一个服务平均 TTFT 200 ms、P99 3 秒 —— 报哪个数？为什么？
7. 量化把权重从 fp16 压到 int8，为什么通常能拿到接近 2 倍的 decode 加速？
   什么情况下拿不到？
8. TTFT=1.9s/TPOT=3ms 与 TTFT=0.1s/TPOT=65ms，用户体验有什么不同？

---

## 九、边界与未核实项

- **本文没有实测吞吐**。所有数字都是
  「参数量 × 字节数」「层数 × 头数 × dim × 序列长度」这类公式推导，
  以及各框架官方文档里的口径。**真实吞吐与你的模型、硬件、并发、
  输入输出长度分布强相关**，请自己压测。
- **KV cache 的公式依赖具体的注意力实现**。
  GQA / MQA（分组查询注意力、多查询注意力）会显著减少 KV cache ——
  **Llama-2-7B 是 MHA（每个头独立 K/V）**，
  而 Llama-3、Qwen2 等用 GQA（多个查询头共享一组 K/V），
  **KV cache 可以降到 1/4 到 1/16**。用哪个模型的数字，结论差很多。
- **框架的功能与默认值在快速演进**。
  连续批处理、分块 prefill、prefix caching、投机解码的支持程度与配置项，
  以 vLLM / SGLang / TensorRT-LLM **当前版本的官方文档**为准。
- **量化方法的质量结论依赖具体模型与任务**。
  「INT4 掉点很小」这类说法在某些模型上不成立 —— **必须用你自己的评测集**。
- **本文没有讲**：具体引擎的调度器实现细节、
  LoRA / 多 LoRA 的服务化、投机解码的模型选择策略、
  以及生产环境的可观测性体系。
  可观测性那条线在[大模型开发](/learning/llm-dev/)里有。
- **硬件代际差异很大**。Hopper 的 FP8、Blackwell 的 FP4，
  在消费级卡（Ada / Blackwell 消费版）上并不等价 ——
  **务必确认你的卡到底原生支持什么**。

---

## 参考资料

本文涉及的框架能力与算法口径，取自以下官方来源（核对时间：2026-12-06）：

| 事实 | 出处 |
| --- | --- |
| vLLM 的 PagedAttention：KV cache 分块、块表、显存碎片与共享机制 | [vLLM 文档](https://docs.vllm.ai/)、*Efficient Memory Management for Large Language Model Serving with PagedAttention*（arXiv:2309.06180） |
| 连续批处理（continuous batching）的机制与对吞吐/延迟的影响 | [vLLM 文档 — 调度与批处理](https://docs.vllm.ai/) |
| vLLM 的 chunked prefill（分块 prefill）、prefix caching、抢占与换出机制 | [vLLM 文档](https://docs.vllm.ai/) |
| SGLang 的连续批处理与 RadixAttention（前缀复用） | [SGLang 文档](https://docs.sglang.ai/) |
| TensorRT-LLM 的 in-flight batching、paged KV cache、FP8 量化、投机解码 | [TensorRT-LLM 文档](https://nvidia.github.io/TensorRT-LLM/) |
| 投机解码的算法与「输出分布不变」的无损性质 | *Fast Inference from Transformers via Speculative Decoding*（arXiv:2211.17192）、[vLLM 投机解码文档](https://docs.vllm.ai/) |
| GPTQ 的逐层误差补偿量化方法 | *GPTQ: Accurate Post-Training Quantization for Generative Pre-trained Transformers*（arXiv:2210.17323） |
| AWQ 的激活感知通道选择与保护显著通道的做法 | *AWQ: Activation-aware Weight Quantization for LLM Compression and Acceleration*（arXiv:2306.00978） |
| FP8 的 E4M3 / E5M2 格式、Hopper 原生 FP8 Tensor Core、Blackwell 的 FP4 / NVFP4 | [NVIDIA H100 产品页规格表](https://www.nvidia.com/en-us/data-center/h100/)、[NVIDIA Blackwell 架构白皮书](https://www.nvidia.com/en-us/data-center/technologies/blackwell-architecture/) |
| FlashAttention 的分块与在线 softmax（KV cache 相关的注意力计算基础） | *FlashAttention: Fast and Memory-Efficient Exact Attention with IO-Awareness*（arXiv:2205.14135） |
| GQA / MQA 对 KV cache 大小的影响 | *GQA: Training Generalized Multi-Query Transformer Models from Multi-Head Checkpoints*（arXiv:2305.13245） |
| PyTorch 的 `torch.compile` 与模式优化、CUDA Graph 降低启动开销 | [PyTorch — torch.compile 文档](https://pytorch.org/docs/stable/generated/torch.compile.html) |
| 上一篇讲的访存受限判定（decode 阶段为什么是访存受限、量化为什么有效） | [性能分析与算子调优](../../L3-perf-tuning/perf-analysis-and-kernel-tuning/index.md) |
| 训练侧的显存账（与推理侧的差异） | [训练并行与显存优化](../../L4-training-parallel/training-parallelism-and-memory/index.md) |
| 评测方法与评测集（量化必须过评测） | [给大模型系统做评测：离线评测集、判官与回归](../../../llm-dev/L6-eval-and-cost/eval-harness/index.md) |
