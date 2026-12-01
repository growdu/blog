---
description: "向量库和嵌入模型怎么选？这一篇讲三件事：嵌入模型的维度与降维怎么算、pgvector 的四种类型与两个索引的默认值和取舍、以及混合检索与重排到底该放在哪一层。"
---
# 向量库与嵌入模型选型：索引类型、维度、距离与重建

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 深挖文。讲向量检索这一层的选型细节：嵌入模型的维度与降维口径、pgvector 四种类型的存储开销与维度上限、HNSW 与 IVFFlat 的官方对比与参数默认值、过滤与近似索引的先后顺序、以及混合检索（RRF）和重排该放在哪一层。文中所有参数默认值、维度上限、公式与模型名取自官方文档与官方源码（核对时间 2026-12-01）；第三方基准分数一律标明是厂商自报，未实测的性能一概不写。 | 2026-12-01 |

> 本文是「大模型开发」赛道 L4 阶段的第三篇。同阶段前两篇：
>
> - [检索增强实战：分块、嵌入、重排，与「检索到什么就答什么」](./rag-in-practice/index.md)
> - [检索质量工程：用评测集把召回率拉到九成](./retrieval-quality-engineering/index.md)

前两篇讲的是**怎么把检索做准**。这一篇讲**选型**——具体说三个问题：

1. 用**哪个嵌入模型**、**多少维**；
2. 向量**存在哪**、**建什么索引**；
3. 混合检索和重排**放在哪一层**。

这一篇的立场很明确：**90% 的团队不需要专用向量库，但 100% 的团队需要想清楚维度。**

---

## 一、地图：三个决策点

```
 ① 嵌入模型          ② 存储与索引          ③ 检索层
 ┌──────────┐      ┌──────────┐        ┌──────────┐
 │ 维度     │ ──▶  │ 类型     │ ──▶    │ 纯向量   │
 │ 降维     │      │ 索引     │        │ +BM25    │
 │ 前缀     │      │ 过滤顺序 │        │ +重排    │
 └──────────┘      └──────────┘        └──────────┘
```

每个决策点都有一个**容易写错的默认值**和一个**容易误判的取舍**。

先把结论摆出来，后面展开：

| 决策 | 一句话结论 |
| --- | --- |
| **嵌入模型** | Anthropic **没有**嵌入模型，OpenAI 只有两个第三代模型；选型的主要变量是**维度**和**前缀** |
| **存储** | pgvector 官方定位就是「Postgres 的向量搜索」；**类型上限 ≠ 索引上限**是最常见的错 |
| **索引** | HNSW 查得快、构建慢、占内存；IVFFlat 反之；**默认参数几乎必然要调** |
| **检索层** | 过滤在近似索引**之后**生效；RRF 不需要调权重；重排只治排序不治召回 |

---

## 二、决策一：嵌入模型

### 2.1 Anthropic 没有嵌入模型

先说一个能省很多事的结论。

Anthropic 官方嵌入指南的原话：

> **Anthropic does not offer its own embedding model.**

官方在同一页推荐第三方供应商，点名 **Voyage AI**（"Voyage AI makes embedding models **and
rerankers**"），并强调「你应当评估多家嵌入厂商」。

Anthropic 官方 API 总览列出的全部 API 是：Messages、Message Batches、Token Counting、
Models、Files、Skills，以及 beta 的 Agents、Sessions、Environments。
**清单里没有 embeddings，也没有 rerank。**

> 所以「用哪家嵌入」在 Anthropic 生态里不是「Anthropic 还是 OpenAI」的选择题，
> 而是「选哪家第三方嵌入供应商」。

### 2.2 OpenAI 的两个第三代模型

官方指南的措辞是 "OpenAI offers **two** powerful third-generation embedding model"：

| 模型 | 默认维度 | 最大输入 | `dimensions` 参数 |
| --- | --- | --- | --- |
| `text-embedding-3-small` | **1536** | **8192 tokens** | 支持 |
| `text-embedding-3-large` | **3072** | **8192 tokens** | 支持 |
| `text-embedding-ada-002`（上一代） | 1536 | 8192 | **不支持** |

注意官方说的是「**两个**」——ada-002 是上一代，只出现在对比表里。

### 2.3 降维：最有价值的一个参数

`dimensions` 参数可以**缩短向量长度**，但**只对 `text-embedding-3` 及更新模型生效**
（API 参考原文："Only supported in `text-embedding-3` and later models"，类型 integer，`minimum: 1`）。

官方给的降维口径是「去掉向量末尾若干数值」（Matryoshka 式），并明确要求：

> **优先在生成时传 `dimensions`；若事后手工截断，必须自己重新 L2 归一化。**

第二条是实操上的坑：**自己截断但不重新归一化，向量长度就不对了**，
相似度计算会失真。

官方举了个具体例子：向量库只支持 1024 维时，
仍然可以用 `text-embedding-3-large` 传 `dimensions=1024`（从 3072 缩短），以精度换存储。

官方给的降维后口径（**OpenAI 自报，属厂商数据**）：
在 MTEB 上，`text-embedding-3-large` 缩短到 **256 维**仍优于 1536 维的完整
`text-embedding-ada-002`。

> 一个现实提醒：**换了嵌入模型，向量库里的旧向量就全废了。**
> 换模型 = 重新嵌入全库 + 重建索引。这是「嵌入模型选型」最贵的成本，
> 比模型本身的分数差异重要得多。

### 2.4 距离函数：余弦与点积等价

官方推荐**余弦相似度**，并说明 OpenAI 嵌入向量**已归一化到长度 1**，
因此点积即可算余弦，**余弦与欧氏距离的排序完全相同**。

这条对选型有用：**如果你的库只支持内积或只支持 L2，检索结果排序是一样的**，
所以选索引时不必为这个纠结——但**向量库必须和嵌入模型的距离度量匹配**。

### 2.5 开源模型：三个必须知道的事实

| 模型 | 维度 | 序列长度 | 许可 | 必须加前缀？ |
| --- | --- | --- | --- | --- |
| `BAAI/bge-m3` | **1024** | 8192 | **MIT** | **不需要** |
| `nomic-ai/nomic-embed-text-v1.5` | **768** | 8192 | Apache-2.0 | **必须** |
| `intfloat/multilingual-e5-large` | **1024** | **512** | MIT | **必须** |

三种前缀写法：

| 模型 | 前缀 |
| --- | --- |
| `nomic-embed-text-v1.5` | `search_document:` / `search_query:` / `clustering:` / `classification:` |
| `multilingual-e5-large` | `query: ` / `passage: `（带空格） |
| `bge-m3` | **不用加**（官方模型卡明确说这是它与 BGE 系列的唯一差别） |

**漏掉前缀不会报错，只会静默掉点。** 这是开源嵌入最常见的「效果不好但不知道为什么」。

另外 `nomic-embed-text-v1.5` 是 Matryoshka 可截断的，官方维度表给到 768 / 512 / 256 / 128 / 64。

`multilingual-e5-large` 的 **512 token 上限**要特别注意：
它虽然输出 1024 维，但长文本会被截断——做长文档检索时这几乎是致命的。

`bge-m3` 的特点是**一个模型同时输出 dense / sparse / multi-vector(ColBERT) 三种表示**，
支持 100+ 语言，官方推荐的流水线是「混合检索 + 重排」，重排点名用 `bge-reranker`。

### 2.6 选型表

| 你的约束 | 选择 |
| --- | --- |
| 不想运维、要省事 | OpenAI `text-embedding-3-small`（1536 维） |
| 存储吃紧 | `text-embedding-3-large` + `dimensions` 降到 256/512 |
| 数据不能出网 / 要自托管 | `bge-m3`（MIT，多语言，不用前缀） |
| 要稠密 + 稀疏混合 | `bge-m3`（一个模型出两种表示） |
| 英文为主、预算紧 | `nomic-embed-text-v1.5`（768 维，**记得前缀**） |
| 多语言且文本短 | `multilingual-e5-large`（**但只有 512 token**） |

---

## 三、决策二：pgvector 的类型与索引

站内已有 [《pgvector 深度解析》](../../../postgresql/L8-extensions-perf/pgvector-deep-dive/index.md)
讲的是原理与 SQL。这一篇只讲**选型时要拍板的那些数字**。

### 3.1 四种类型：存储开销与维度上限

官方 Reference 表格里的两套数字，**必须分开看**：

| 类型 | 存储开销（官方公式） | **类型本身**的维度上限 | **建索引时**支持的上限 |
| --- | --- | --- | --- |
| `vector`（float4） | `4 × 维度 + 8` 字节 | 16,000 维 | **2,000 维** |
| `halfvec`（float2） | `2 × 维度 + 8` 字节 | 16,000 维 | **4,000 维** |
| `bit`（二值） | `维度 / 8 + 8` 字节 | — | **64,000 维** |
| `sparsevec` | `8 × 非零元素数 + 16` 字节 | 16,000 个非零元素 | **1,000 个非零元素**（HNSW） |

> **「pgvector 支持 16,000 维」是错的**——那是**存储**上限。
> `vector` **索引**只能到 **2,000 维**。

要索引超过 2,000 维，官方给了四条路：
**`halfvec`（到 4,000 维）/ 半精度表达式索引 / 二值量化（到 64,000 维）/ 子向量索引 / 降维**。

### 3.2 距离运算符与索引必须配套

| 运算符 | 度量 | 索引操作符类 |
| --- | --- | --- |
| `<->` | 欧氏（L2） | `vector_l2_ops` |
| `<#>` | 负内积 | `vector_ip_ops` |
| `<=>` | 余弦 | `vector_cosine_ops` |
| `<+>` | L1 / 曼哈顿 | `vector_l1_ops` |
| `<~>` | 汉明（bit） | `bit_hamming_ops` |
| `<%>` | 杰卡德（bit） | `bit_jaccard_ops` |

**每种距离度量要建各自的索引。** 用 `<=>` 查却建了 `vector_l2_ops` 的索引，是不会命中的。

`sparsevec` 的字面量格式是 `{index1:value1,index2:value2}/dimensions`，
**索引从 1 开始**——跟 SQL 数组下标习惯相反，写错会直接报错。

另外两条行为：**`NULL` 向量与零向量（余弦距离）不入索引。**

### 3.3 HNSW vs IVFFlat：官方对比

官方 README 的逐字对比：

> **HNSW**：「它的查询性能**优于 IVFFlat**（就速度-召回权衡而言），
> 但**构建更慢、占用更多内存**。而且索引可以在**表里没有数据时创建**，
> 因为它不像 IVFFlat 那样有训练步骤。」
>
> **IVFFlat**：「它比 HNSW **构建更快、占用更少内存**，但**查询性能更低**（就速度-召回权衡而言）。」

| | HNSW | IVFFlat |
| --- | --- | --- |
| 查询性能 | 更好 | 更低 |
| 构建速度 | 慢 | 快 |
| 内存 | 多 | 少 |
| 能否空表建索引 | **能** | **不能**（有训练步骤） |

**IVFFlat 空表建索引是灾难性的**：官方说召回会极差，解法是先 `DROP INDEX`，
等数据多了再重建。

### 3.4 参数默认值：这张表要背下来

| 参数 | 默认值 | 官方范围 |
| --- | --- | --- |
| `hnsw.m` | **16** | — |
| `hnsw.ef_construction` | **64** | 4..1000 |
| `hnsw.ef_search` | **40** | **1..1000** |
| `hnsw.max_scan_tuples` | **20000** | 1..INT_MAX |
| `hnsw.scan_mem_multiplier` | **1** | 1..1000 |
| `hnsw.iterative_scan` | `off` | 枚举：`off` / `strict_order` / `relaxed_order` |
| `ivfflat.probes` | **1** | 1..lists |
| `ivfflat.max_probes` | README **未给默认值**；源码默认 = `IVFFLAT_MAX_LISTS` = **32768** | 1..32768 |
| `ivfflat.iterative_scan` | `off` | 同上三个枚举值 |

几条容易写错的：

- `hnsw.ef_search` 默认是 **40**（不是 50 或 100）；
- `ivfflat.probes` 默认是 **1**（不是 10）——**这意味着默认几乎只扫一个 list**；
- `hnsw.scan_mem_multiplier` 是 `work_mem` 的**倍数**，不是绝对字节数；
- `ivfflat.max_probes` 若低于 `ivfflat.probes`，用 `probes` 的值；
- `ivfflat.probes` 设成等于 lists 数就等价精确最近邻，此时 planner 不会用索引。

枚举值是**小写下划线**：`off` / `strict_order` / `relaxed_order`（不是 `strict` / `relaxed`）。

`hnsw.ef_search` 和 `hnsw.max_scan_tuples` 都可以 `SET LOCAL` 单查询生效——
这意味着**你可以为不同查询用不同参数**，而不必重建索引。

### 3.5 版本

| 项 | 值 |
| --- | --- |
| 当前稳定版 | **v0.8.7**（2026-10-01） |
| 下一个版本 | **0.9.0（未发布）**，CHANGELOG 顶部标 `unreleased` |
| 0.9.0 的计划变更 | **移除 Postgres 13 和 14 的支持** → 最低要求 Postgres **15** |
| 当前 0.8.x 支持 | Postgres **13+** |

历史：0.8.0（2024-10-30）引入迭代索引扫描并移除 Postgres 12；
0.7.0（2024-04-29）引入 `halfvec` / `sparsevec` / `binary_quantize`。

### 3.6 二值量化：必须回排

官方用法是**表达式索引**：

```sql
CREATE INDEX ON items USING hnsw ((binary_quantize(embedding)::bit(3)) bit_hamming_ops);
```

官方要求**必须回排（re-rank）**。README 原话：
"Re-rank by the original vectors for better recall"——
示例是先用二值索引取 top 20，再用原始 `vector` 的余弦距离排 top 5。

官方对它的定位是：「用于**更小的索引和大规模下更快的构建**」，
配合回排「让索引在规模化时保持在内存内」。

> ⚠️ **官方 README 里没有任何压缩比数字**（没有 32×、90% 这类），
> 也没有给量化后的召回损失百分比。
> 如果要写「压缩 32 倍」，那是**按官方存储公式推算**
> （float4 = 32 bit/维 → bit = 1 bit/维），**必须标注为推算**。

`halfvec` 的官方定位类似：「用 `halfvec` 类型代替 `vector` 以获得更小的工作集」。

---

## 四、决策三：过滤、混合检索与重排

### 4.1 过滤在近似索引之后

这是官方 README 里最有用的一段：

> **用近似索引时，过滤是在索引扫描之后应用的。**
> 如果条件匹配 10% 的行，用 HNSW 和默认的 `hnsw.ef_search` 40，
> **平均只有 4 行会匹配。**

算一下就知道：10% × 40 = 4。

官方给的应对路径（按顺序）：

| 情况 | 做法 |
| --- | --- |
| 条件命中比例低 | **对过滤列建普通索引**（B-tree / hash / GiST / SP-GiST / GIN / BRIN），甚至多列索引——**常能拿到精确且很快的结果** |
| 命中比例高 | 近似索引 + **迭代扫描** |
| 过滤值种类少 | **部分索引**（`WHERE category_id = 123`） |
| 过滤值种类多 | **分区** |
| 多租户 | 官方提醒：**多租户共享一个近似索引时，一个租户的向量会影响其他租户的召回（和速度）**，建议按 list 分区或独立表 |

第一条最反直觉但最有用：**很多「向量检索加个过滤条件慢」的问题，
解法不是调 ANN 参数，而是给过滤列建个普通索引。**

### 4.2 迭代扫描

`iterative_scan` 从 **0.8.0** 起可用，会「自动扫描索引的更多部分，
直到找到足够结果（或达到 `hnsw.max_scan_tuples` / `ivfflat.max_probes`）」。

两个取值：

| 值 | 行为 |
| --- | --- |
| `strict_order` | 结果严格按距离排序 |
| `relaxed_order` | 允许结果略微乱序，但**召回更好** |

`relaxed_order` 下想拿严格顺序，需要用 `WITH ... AS MATERIALIZED` CTE 包裹后二次排序
（Postgres 17+ 需 `ORDER BY distance + 0`）。

**默认值是 `off`**——也就是说默认不开迭代扫描。

### 4.3 混合检索：RRF

RRF 的官方定义（Elastic 文档）：

> Reciprocal rank fusion (RRF) 是把多个带有不同相关性指标的结果集合并成一个结果集的方法。
> **RRF 不需要调参**，而且这些不同的相关性指标**不必彼此相关**也能得到高质量结果。

官方公式：

```
score = 0.0
for q in queries:
    if d in result(q):
        score += 1.0 / ( k + rank( result(q), d ) )
return score
# k 是 ranking constant
# rank(result(q), d) 是 d 在 result(q) 中从 1 开始的排名
```

参数化的默认值：

| 参数 | 默认 | 约束 |
| --- | --- | --- |
| `rank_constant`（公式里的 k） | **60** | 必须 ≥ 1；值越大，低排名文档影响越大 |
| `rank_window_size` | 默认等于请求的 `size` | 必须 ≥ `size` 且 ≥ 1 |

**至少需要两个子检索器**才能做 RRF 排序。

原始论文出处（官方文档直接链接）：Cormack et al., SIGIR'09。

> 术语坑：公式里叫 **k**，Elastic 的参数名叫 **`rank_constant`**，
> 原始论文里 k 常被写成 60。三者是同一个东西，但名字不同。

**RRF 的最大价值是「不需要调权重」。** 传统做法是把 BM25 分数和向量分数加权求和，
而这两种分数的量纲根本不一样——权重怎么调都是拍脑袋。RRF 只用**排名**，绕开了这个问题。

站内 [《pgvector 深度解析》](../../../postgresql/L8-extensions-perf/pgvector-deep-dive/index.md)
的 8.2 / 8.3 节有 BM25 + 向量的混合检索与 RRF 融合 SQL 实现。

### 4.4 OpenAI 的 file_search 是混合检索

OpenAI 官方指南第一段：

> File search 是 Responses API 里的一个工具。它让模型通过**语义和关键词搜索**
> 从知识库（先前上传的文件）里检索信息。

**是混合检索（语义 + 关键词），不是纯向量。**

| 项 | 值 |
| --- | --- |
| 定位 | **OpenAI 托管的工具**，你不用实现执行逻辑 |
| 前置 | 先建 **vector store** 并上传文件 |
| 结果返回 | **默认不返回**，要 `include: ["file_search_call.results"]` |
| `max_num_results` | 限制结果数，权衡 token 与质量 |
| `filters` | 按文件 metadata 过滤 |
| `ranker` | 枚举只有 **`auto`** 与 **`default-2024-11-15`** |
| `score_threshold` | 0..1；不指定时 `auto` ranker 且阈值为 **0** |

**官方规范里确实有 RRF 权重旋钮**：`RankingOptions.hybrid_search` → `HybridSearchOptions`，
含 **`embedding_weight`** 与 **`text_weight`**（两者 required），官方描述为
"Weights that control how **reciprocal rank fusion** balances semantic embedding matches
versus sparse keyword matches when hybrid search is enabled."

**这跟 Elastic 的 RRF 不一样**：OpenAI 让你直接调两个权重，
RRF 的「免调参」优势在这条路径上被部分抵消了。

另外还有 `POST /vector_stores/{id}/search`，参数含 `query`、`filters`、
`max_num_results`（1..50）、`ranking_options`、`rewrite_query`（是否对自然语言查询做改写以适配向量检索）。

速率限制：file_search 工具调用 Build **500 RPM** / Launch 与 Grow **1000 RPM**。

### 4.5 重排：OpenAI 和 Anthropic 都没有

这条结论有点反直觉，但很实用：

| 厂商 | 有独立 rerank 端点吗 | 依据 |
| --- | --- | --- |
| **OpenAI** | **没有** | 官方 OpenAPI 规范全部 245 个 path 中检索 `rerank` **零命中** |
| **Anthropic** | **没有** | API 总览无 embeddings、无 rerank；嵌入指南明确说没有自己的嵌入模型 |
| **Cohere** | **有** | `POST https://api.cohere.com/v2/rerank` |

**OpenAI 的「重排」只存在于 `file_search` 内部**（`ranker` / `hybrid_search` 权重），
不是可单独调用的 API。

Cohere 的当前在售模型：

| 模型 | 上下文 |
| --- | --- |
| **`rerank-v5.0-pro`**、**`rerank-v5.0-fast`** | 32k（最新一代，支持 Context Focus 与校准相关性分数） |
| `rerank-v4.0-pro`、`rerank-v4.0-fast` | 32k |
| `rerank-v3.5` | 4k（**已不是最新版**） |
| `rerank-english-v3.0`、`rerank-multilingual-v3.0` | — |

关键参数：

| 参数 | 值 |
| --- | --- |
| `documents` | 单请求建议不超过 **1000** 篇 |
| `max_tokens_per_doc` | **默认 4096**；超长文档自动截断，超长则分块多次推理 |
| `top_n` | 默认返回全部 |
| `relevant_spans` | **仅 Rerank 5+ 支持** |

Cohere 官方的一句定位很好用：

> Rerank 是把语言模型的智能注入既有检索系统的最快方式。

**开源 cross-encoder 重排模型**（模型名与链接）：

| 模型 | 许可 |
| --- | --- |
| `BAAI/bge-reranker-v2-m3` | Apache-2.0（多语言，基座 bge-m3） |
| `BAAI/bge-reranker-v2-gemma` | 多语言，LLM 式重排 |
| `BAAI/bge-reranker-v2-minicpm-layerwise` | 多语言，可选层数加速 |
| `BAAI/bge-reranker-large` / `-base` | 中英 |

官方模型卡对重排器的一句定义：

> **重排器与嵌入模型不同**：重排器把问题和文档一起作为输入，**直接输出相似度**而不是嵌入。

（`mixedbread-ai/mxbai-rerank-large-v1`、`cross-encoder/ms-marco-MiniLM-L-6-v2`、
`jinaai/jina-reranker-v2-base-multilingual` 也是主流选择，但本次未逐一核对各自许可，
要用请自己再核一次。）

### 4.6 重排放在哪一层

用 [检索质量工程](./retrieval-quality-engineering/index.md) 的判据：

| 重排能治 | 重排治不了 |
| --- | --- |
| **内容对，位置不对**（正确文档在候选里但排在第 20 位） | **召回就没召回**（正确文档不在候选里） |

所以：

```
召回（ANN + BM25 + 过滤）→ 重排 → 生成
   └─ 治「没找到」        └─ 治「排错了」  └─ 治「没接地」
```

**重排的输入是召回的输出。** 召回 top-50 里没有正确答案，重排再准也没用。

---

## 五、专用向量库：只讲差异化，不讲跑分

这一节**刻意不给 QPS / 延迟对比数字**。原因是这类数字高度依赖硬件、数据量与调参，
二手对比几乎没有参考价值。**要选就自己建基准测。**

各家的官方定位（逐字取自官方文档）：

| 库 | 官方定位 | 差异化能力 |
| --- | --- | --- |
| **Qdrant** | "a vector similarity search engine that provides a production-ready service with a convenient API to store, search, and manage points (i.e. vectors) **with an additional payload**" | **payload 过滤** + HNSW；文档里 Filtering / Hybrid Queries / Quantization / Multitenancy / Sparse Vector / Hybrid Search 各成体系 |
| **Milvus** | "a **high-performance, highly scalable vector database** that runs efficiently across a wide range of environments, **from a laptop to large-scale distributed systems**" | **横向扩展**：Milvus Lite → Standalone → Distributed → Zilliz Cloud；稠密+稀疏混合检索、多向量 |
| **Weaviate** | "an **open-source vector database** designed to store and index both data objects and their vector embeddings" | **Semantic and hybrid search** 是核心能力 |
| **Vespa** | "a platform for applications which need **low-latency computation over large data sets**" | **Ranking** 是级章节（cross-encoder transformer ranking、BM25 rank feature、nativeRank）+ 托管服务 |
| **Elasticsearch** | 同一引擎内同时做词法与向量检索，默认文本相似度 BM25，`dense_vector` 做 kNN | **RRF retriever** 组合；原生 filters / facets / geo 约束 |
| **pgvector** | "Open-source vector similarity search **for Postgres**" | **ACID 兼容、point-in-time recovery、JOIN**——以及 Postgres 的一切 |

### 5.1 pgvector 什么时候够用

官方 README 首段列了它带来的东西：
精确与近似最近邻搜索、单精度/半精度/二值/稀疏四种向量、六种距离度量，
"Plus **ACID compliance, point-in-time recovery, JOINs**, and all of the other great features of Postgres"。

官方还写了一句 "Have a lot of vectors? Use quantization to scale"。

**pgvector 官方 README 里没有「什么时候不该用 pgvector」这样的章节**，
也没有给规模阈值。Scaling 章节只给了「垂直扩展 + 只读副本 / Citus / PgDog 分片」两条路。

唯一的官方规模信号在 FAQ：非分区表在 Postgres 里默认上限 **32 TB**；
分区表可以有「数千个该大小的分区」。

> 所以「什么时候该换专用库」只能按通用做法判断：
> 数据量或写入并发超出单机 Postgres 承载、需要跨库聚合、
> 需要多租户强隔离、需要云托管——这几条出现时才值得动。
> **别把它写成 pgvector 官方说法。**

### 5.2 一个被低估的选项：Elasticsearch

如果你的系统**已经有 Elasticsearch**（日志、搜索、BI 都在上面），
那 RRF 混合检索是白送的——BM25 和 kNN 在同一个引擎里，
官方明确说 "Hybrid search combines multiple retrieval methods, such as lexical, semantic, geo, and more"，
并且「在近似 kNN 向量检索之上支持原生 filters、facets 和 geo 约束」。

**加一个专用向量库意味着多一套运维、多一份数据同步。**
先看看现有栈能不能扛。

---

## 六、一份选型清单

**嵌入**

- [ ] 先确认：**Anthropic 没有嵌入模型**，要在第三方里选
- [ ] 记住 OpenAI 的 `dimensions` **只对 3 代及以后生效**，且**优先在生成时传**
- [ ] 手工截断向量后**必须重新 L2 归一化**
- [ ] 开源模型**先确认前缀**（nomic / e5 要，bge-m3 不要）——漏了不报错，只是静默掉点
- [ ] 换嵌入模型 = **全库重新嵌入 + 重建索引**，这个成本要提前算
- [ ] 确认长文本场景：**`multilingual-e5-large` 只有 512 token**

**存储与索引**

- [ ] 区分**类型上限**（16,000 维）与**索引上限**（`vector` 只有 2,000 维）
- [ ] 索引操作符类**必须和查询运算符配套**（`<=>` ↔ `vector_cosine_ops`）
- [ ] 记住 `sparsevec` 的索引**从 1 开始**
- [ ] HNSW vs IVFFlat：表空 → HNSW；**数据反复重建** → IVFFlat
- [ ] 参数默认值：**`ef_search` 40 / `probes` 1** —— 几乎必然要调
- [ ] `iterative_scan` 默认 `off`，过滤命中低时**先开它**
- [ ] `ivfflat.max_probes` 默认值 README 没写（源码是 32768），别引用二手数字
- [ ] 版本：当前 **0.8.7**；0.9.0 会**移除 Postgres 13/14**，最低要 15

**检索层**

- [ ] 过滤在近似索引**之后**——命中比例低时**给过滤列建普通索引**
- [ ] 混合检索用 **RRF**（不需要调权重）
- [ ] 重排只治**排序**不治**召回**，候选里没有正确答案是重排救不了的
- [ ] OpenAI / Anthropic **都没有独立 rerank 端点**；第三方用 Cohere
- [ ] 换 Cohere 模型别写 `rerank-v3.5`，当前是 **v5.0 系列**

---

## 七、边界与小结

1. **维度是选型的第一变量，而且是最贵的那个。**
   `vector` 索引上限 2,000 维、3072 维的模型配 2,000 维索引直接建不上；
   而**降维要在嵌入时就做**（`dimensions` 参数），事后手工截断还得重新归一化。

2. **类型上限 ≠ 索引上限。** `vector` 能存 16,000 维，索引只能到 2,000 维。
   这是本文最容易写错、也最容易在评审时被问住的一条。

3. **默认参数几乎必然要调。** `ef_search` 40 和 `probes` 1 是「能跑」的值，
   不是「能用」的值。但**先开 `iterative_scan` 和给过滤列建普通索引**，
   这两步的收益通常远大于调 `ef_search`。

4. **过滤在近似索引之后。** 10% 命中率 × 40 候选 ≈ 4 条结果——
   这就是「加了过滤就搜不到」的原因。

5. **RRF 的价值在于不需要调权重。** BM25 分数和向量分数量纲不同，
   加权求和的权重怎么定都是拍脑袋；RRF 只用排名。
   （OpenAI 的 `file_search` 让你直接调 `embedding_weight` / `text_weight`，
   反而把这优势抵消了一半。）

6. **重排治排序不治召回。** 它的输入是召回的输出。

7. **专用向量库不一定要上。** 先看你现有栈能不能扛：
   已有 Elasticsearch 的，RRF 混合检索是白送的。

---

## 引用

本文涉及的参数默认值、维度上限、公式与模型名，取自以下官方文档与官方源码
（核对时间：2026-12-01）：

| 事实 | 出处 |
| --- | --- |
| 两个第三代嵌入模型、`dimensions` 的适用范围与最小值、Matryoshka 截断口径与重新归一化要求、向量已归一化故余弦与欧氏排序相同、官方 MTEB 表 | [OpenAI — Embeddings](https://developers.openai.com/api/docs/guides/embeddings)、[Create embedding（API 参考）](https://developers.openai.com/api/reference/resources/embeddings/methods/create/) |
| 发布时未弃用 ada-002、MIRACL 分数、256 维仍优于 ada-002 1536 维 | [OpenAI — New embedding models and API updates](https://openai.com/blog/new-embedding-models-and-api-updates) |
| `text-embedding-3-small` / `-large` / `ada-002` 的维度、最大输入 | [OpenAI — text-embedding-3-large](https://developers.openai.com/api/docs/models/text-embedding-3-large) |
| Anthropic 不提供自己的嵌入模型、推荐评估多家供应商并点名 Voyage AI | [Anthropic — Embeddings](https://platform.claude.com/docs/en/build-with-claude/embeddings) |
| Anthropic API 端点清单（无 embeddings、无 rerank） | [Anthropic — API overview](https://platform.claude.com/docs/en/api/overview) |
| bge-m3 的三种表示与不加指令前缀 | [BAAI/bge-m3 模型卡](https://huggingface.co/BAAI/bge-m3) |
| nomic-embed-text-v1.5 的维度表与任务前缀 | [nomic-ai/nomic-embed-text-v1.5 模型卡](https://huggingface.co/nomic-ai/nomic-embed-text-v1.5) |
| multilingual-e5-large 的 1024 维、512 token 截断、`query: ` / `passage: ` 前缀必需 | [intfloat/multilingual-e5-large 模型卡](https://huggingface.co/intfloat/multilingual-e5-large) |
| pgvector 四种类型的存储公式、类型上限与索引上限、距离运算符与索引操作符类、`sparsevec` 格式与 1 起始索引、NULL/零向量不入索引 | [pgvector — README（Reference / HNSW / IVFFlat）](https://github.com/pgvector/pgvector) |
| `hnsw.ef_search` 40、`ef_construction` 64、`m` 16、`max_scan_tuples` 20000、`scan_mem_multiplier` 1、`ivfflat.probes` 1、`ivfflat.max_probes` 32768（源码）、`iterative_scan` 枚举值、`SET LOCAL` | 同上 + 源码 `src/hnsw.c` `src/hnsw.h` `src/ivfflat.c` `src/ivfflat.h` |
| HNSW 与 IVFFlat 官方对比、IVFFlat 需数据后建索引、过滤在索引之后（10% × 40 = 4）、迭代扫描、多租户共享索引的影响、过滤列建普通索引、部分索引与分区建议 | [pgvector — README（Filtering / Iterative index scans / Troubleshooting / Scaling）](https://github.com/pgvector/pgvector) |
| 二值量化表达式索引与必须回排、官方无压缩比数字 | 同上（Binary quantization） |
| pgvector 版本 0.8.7、0.9.0 未发布并移除 Postgres 13/14、0.8.0 与 0.7.0 沿革 | [pgvector — CHANGELOG](https://github.com/pgvector/pgvector/blob/master/CHANGELOG.md) |
| 非分区表 32 TB 上限 | [pgvector — README（FAQ）](https://github.com/pgvector/pgvector) |
| RRF 定义与公式、`rank_constant` 默认 60、`rank_window_size` 默认等于 size、需至少两个子检索器、SIGIR'09 原文 | [Elasticsearch — Reciprocal rank fusion](https://www.elastic.co/docs/reference/elasticsearch/rest-apis/reciprocal-rank-fusion) |
| file_search 是语义+关键词混合检索、托管工具、结果默认不返回、`max_num_results`、`filters`、`ranker` 枚举两个值、`score_threshold` 默认 0、`HybridSearchOptions` 的 `embedding_weight` / `text_weight`、vector_stores search 端点与 `rewrite_query`、速率限制 | [OpenAI — File search](https://developers.openai.com/api/docs/guides/tools-file-search)、[Retrieval](https://developers.openai.com/api/docs/guides/retrieval) |
| OpenAI 无 rerank 端点（245 个 path 零命中） | [openai/openai-openapi — openapi.yaml](https://github.com/openai/openai-openapi/blob/master/openapi.yaml) |
| Cohere Rerank v2 端点、v5.0 / v4.0 / v3.5 模型、`documents` ≤ 1000、`max_tokens_per_doc` 默认 4096、`top_n`、`relevant_spans`（仅 Rerank 5+）、官方定位句 | [Cohere — Rerank](https://docs.cohere.com/docs/rerank)、[API 参考](https://docs.cohere.com/reference/rerank)、[Models](https://docs.cohere.com/docs/models) |
| 重排器与嵌入模型的定义差异 | [BAAI/bge-reranker-v2-m3 模型卡](https://huggingface.co/BAAI/bge-reranker-v2-m3) |
| 各专用向量库的官方定位 | [Qdrant](https://qdrant.tech/documentation/overview/what-is-qdrant/)、[Milvus](https://milvus.io/docs/overview.md)、[Weaviate](https://docs.weaviate.io/weaviate)、[Vespa](https://docs.vespa.ai/en/learn/overview.html)、[Elasticsearch](https://www.elastic.co/elasticsearch/hybrid-search) |
| BM25 + 向量混合检索与 RRF 融合 SQL | 站内 [《pgvector 深度解析》· 8.2 / 8.3](../../../postgresql/L8-extensions-perf/pgvector-deep-dive/index.md) |

> 注：文中 OpenAI 的 MTEB（62.3% / 64.6% / 61.0%）与 MIRACL 分数是 **OpenAI 自报**，
> 属厂商数据，非第三方榜单实测。
>
> **pgvector 的二进制量化压缩比**在官方 README 中**没有对应数字**；
> 若按存储公式推算（float4 32 bit/维 → bit 1 bit/维）须标注为推算，本文未引用该推算。
>
> **「什么时候不该用 pgvector」无官方出处**，本文已标注为通用做法。
> 各向量库之间的性能 / QPS 对比本次**刻意未采信厂商宣传数字**，请自行建基准。
