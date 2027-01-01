---
description: "vLLM V1 attention 后端选择与 kernel 落地：55 个枚举、平台优先级、AttentionBackend/metadata、FlashAttention/Triton 的 paged prefill/decode、block table，以及 csrc 算子调用链。"
---

# Attention 后端与 CUDA 算子

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：attention 后端注册表与 selector 的平台优先级、AttentionBackend/AttentionMetadata 接口、FlashAttention 与 Triton 两条 paged 路径在 prefill/decode 下的差异、block table 与 slot mapping 怎么从 worker 传到 kernel，以及 csrc/torch_bindings 里的算子注册与 Python 调用链。依据是 `/work/ai/cwork/vllm` 的 `vllm/v1/attention/`、`vllm/v1/worker/gpu/` 与 `csrc/`。 | 2026-12-08 |

> 这是 L4「模型执行与算子」的第二篇。上一篇讲权重怎么进显存，
> 这一篇讲权重进显存之后，attention 这一层到底执行了什么。
>
> 读完后你应该能回答：一层 attention 怎么选后端？55 个枚举、平台优先级、
> `--attention-backend` 是什么关系？prefill 和 decode 在 FlashAttention / Triton
> 上分别怎么走？block table 和 slot mapping 怎么进 kernel？`csrc/` 的算子怎么
> 注册、又怎么被 Python 调到？

本文所有命令与行号基于 `/work/ai/cwork/vllm`
（`git describe` = `v0.35.0rc0-219-ge9316b5bd7`，commit `e9316b5bd7`，2026-12-04）。

## 8.1 先量一下这块有多大

| 事实 | 数字 | 怎么量的 |
| --- | ---: | --- |
| `vllm/v1/attention/` 下的 `.py` / 总行数 | 140 / 83502 | `find … -name '*.py' \| wc -l`，`cat` 后 `wc -l` |
| `backends/` 下的 `.py` / 总行数 | 70 / 46213 | 同上 |
| `ops/` 下的 `.py` / 总行数 | 67 / 35856 | 同上 |
| `AttentionBackendEnum` 的成员 | 55 | 数 `registry.py` 里的枚举赋值 |
| `csrc/` 下的 `.cu` / `.cpp` / 总行数 | 202 / 100684 | `find csrc \( -name '*.cu' -o -name '*.cpp' \)` |
| `csrc/torch_bindings.cpp` 里的 `ops.def(` | 137 | `grep -c 'ops.def('` |

**55 个枚举不等于 55 套独立实现。** 很多枚举只是同一套 kernel 的不同量化、
不同 KV cache 布局或不同硬件分支，例如 `FLASH_ATTN`、`FLASH_ATTN_DIFFKV`、
`FLASH_ATTN_MLA`、`FLASH_ATTN_MLA_SPARSE` 共享大量基础设施。真正决定“这一层
走哪条代码路径”的，是 8.3 的 selector 和 8.4 的 backend 能力声明。

另一个容易误解的点：**CUDA 主路径的 attention 计算不在 `csrc/` 里。**
FlashAttention 走 `vllm_flash_attn` 的 JIT / 预编译 kernel，Triton 走
`triton_unified_attention.py`；`csrc/` 主要负责 KV cache 写入
（`reshape_and_cache_flash`）、MLA cache 拼接和融合小算子。8.9 会拆这条链路。

## 8.2 attention 在 V1 里的位置

一层 attention 的生命周期分三段：

1. **建层时选后端。** 模型类构造 `Attention(...)`，`__init__` 调
   `get_attn_backend(...)`，把后端类存进 `self.attn_backend`，再用
   `get_impl_cls()` 实例化 `self.impl`。
2. **worker 初始化时分组。** `init_attn_backend` 按 KV cache group 扫描所有
   attention 层，把“后端类 + KV cache spec + 每 rank 的 Q 头数”相同的层归进
   一个 `AttentionGroup`，每个 group 建自己的 metadata builder。
3. **每步 forward 前建 metadata。** `BlockTables` 先算好本批的 block table
   和 slot mapping，`build_attn_metadata` 把它们包成
   `CommonAttentionMetadata`，再让每个 group 的 builder 生成后端 metadata。
   forward 时 `Attention.forward` 通过 `forward_context` 按层名取回 metadata。

建层时的选择只有几行（`vllm/model_executor/layers/attention/attention.py:__init__`）：

```python
# vllm/model_executor/layers/attention/attention.py:383-396
        if attn_backend is None:
            self.attn_backend = get_attn_backend(
                head_size,
                dtype,
                kv_cache_dtype,
                use_mla=False,
                has_sink=self.has_sink,
                use_mm_prefix=self.use_mm_prefix,
                use_per_head_quant_scales=use_per_head_quant_scales,
                attn_type=attn_type,
                has_sliding_window=sliding_window is not None,
            )
        else:
            self.attn_backend = attn_backend
```

`attn_backend` 参数是给模型代码硬指定后端用的；正常路径传 `None`，走 selector。
这里传的是**单层视角**的配置：头大小、dtype、KV cache dtype、有没有 sink、
是不是 sliding window。selector 还会从全局 `vllm_config` 补上 TP / DCP / PCP、
spec-decode、KV connector 等信息。

worker 侧分组在 `vllm/v1/worker/gpu/attn_utils.py:num_heads_q`，key 是
`(后端类全名, KV cache spec, num_heads_q)`。同一个 KV cache group 里的层共享
block table 和 slot mapping，这是 V1 把 metadata 做成 per-group 而不是 per-layer
的原因。hybrid 模型用 `backend_per_kind` 在**建组阶段**按 KV cache 种类拆开。

## 8.3 后端注册表与 selector

### 8.3.1 注册表：枚举值是类路径

`AttentionBackendEnum`（`vllm/v1/attention/backends/registry.py:AttentionBackendEnum`）的每个值都是**类的全限定路径字符串**，
例如 `FLASH_ATTN = "vllm.v1.attention.backends.flash_attn.FlashAttentionBackend"`。
好处是**延迟导入**：枚举本身不 import torch 扩展，`get_class()` 才
`resolve_obj_by_qualname(self.get_path())`。没装 FlashAttention 的机器上，
枚举里仍有 `FLASH_ATTN`，只有去取类时才抛 `ImportError`。

`_ATTN_OVERRIDES` 是第二层：`register_backend()` 可以把某个枚举指向另一个类，
也可以动态注册新名字（`vllm/v1/attention/backends/registry.py:register_backend`）。`get_path()` 先查 override，
再退回枚举值（`vllm/v1/attention/backends/registry.py:get_path`）。第三方后端接进来走这条路，不改源码。

### 8.3.2 selector：收集信号，交给平台排序

`get_attn_backend`（`vllm/v1/attention/selector.py:get_attn_backend`）做三件事：

1. 把单层参数和全局配置合成 `AttentionSelectorConfig`（19 个字段，
   `vllm/v1/attention/selector.py:AttentionSelectorConfig`）。
2. 如果配了 `attention_config.backend_per_kind`，按 `KVCacheSpecKind` 覆盖。
3. 调 `_cached_get_attn_backend`，落到 `current_platform.get_attn_backend_cls`。

第 2 步在 `vllm/v1/attention/selector.py:get_attn_backend`：`get_attn_spec_kind` 把一层映射成
`FULL_ATTENTION` / `SLIDING_WINDOW` / `MLA_ATTENTION` / `SLIDING_WINDOW_MLA` /
`CROSS_ATTENTION` 等 kind，再用 `backend_per_kind.get(kind.value, backend)`
覆盖全局值。一个模型如果一半层全注意力、一半层滑动窗口，就能给两类层配不同后端。

### 8.3.3 平台优先级：先问用户，再按硬件排

CUDA 的 `get_attn_backend_cls`（`cuda.py:get_attn_backend_cls`）：

- 用户显式指定 `--attention-backend` 时，只校验这一个后端；不合法直接抛
  `ValueError`，不会偷偷换一个。
- 没指定或 `auto` 时，取候选列表，逐个调 `validate_configuration`，合法的按
  优先级排序，取最小的那个。

自动选择的候选顺序由 `_get_backend_priorities`（`cuda.py:_get_backend_priorities`）给出：

| 硬件 / 条件 | 候选顺序（从高到低） |
| --- | --- |
| SM100 且 causal | `FLASHINFER` → `FLASH_ATTN` → `TRITON_ATTN` → `FLEX_ATTENTION` |
| SM100 且 non-causal | `FLASH_ATTN` → `FLASHINFER` → `TRITON_ATTN` → … |
| 其他 NVIDIA | `FLASH_ATTN` → `FLASHINFER` → `TRITON_ATTN` → … |
| 带 mm_prefix 的 SM90 / SM100 | 前面分别插 `TRITON_FLASH_ATTN` / `TRITON_FLASHINFER` |

所以“默认后端”不是固定答案：同样 CUDA，SM100 的 causal 默认 FlashInfer，
SM90 默认 FlashAttention；一旦 `--attention-backend` 写死，优先级表就不参与。

## 8.4 AttentionBackend 接口

`AttentionBackend`（`vllm/v1/attention/backend.py:AttentionBackend`）是只含类方法和类变量的抽象类，要回答
三个身份问题（`get_name` / `get_impl_cls` / `get_builder_cls`）和一组能力问题
（dtype、KV cache dtype、block size、head size、硬件能力）。

前三个是抽象方法（`vllm/v1/attention/backend.py:get_supported_kernel_block_sizes_for_layers`）。后一组是**能力声明**，基类默认很宽松，
具体后端覆盖：

| 能力 | 基类默认 | FlashAttention | Triton |
| --- | --- | --- | --- |
| `supported_dtypes` | fp16 / bf16 | fp16 / bf16 | fp16 / bf16 / fp32 |
| `supported_kv_cache_dtypes` | auto / fp16 / bf16 | 加 fp8 / fp8_e4m3 | 加 fp8_e4m3 / fp8_e5m2 / per-token-head 量化 |
| `get_supported_kernel_block_sizes` | `[MultipleOf(1)]` | `[MultipleOf(16)]`，SM90 d512 FP8 特例 64 | `[MultipleOf(16)]` |
| `supports_head_size` | 不限制 | 8 的倍数，≤256；FA4/XPU 可到 512 | ≥32 |
| `supports_compute_capability` | 恒真 | ≥ SM80 | 恒真 |
| `forward_includes_kv_cache_update` | `True` | `False` | `False` |

`MultipleOf(16)` 的意思是“block size 只要是 16 的倍数就行”，不是“必须是 16”。
所以 `--block-size 32` / `64` 通常不会把后端排除。

### 8.4.1 KV cache 形状：基类不再有 `get_kv_cache_shape`

如果你拿旧笔记找 `get_kv_cache_shape`，这棵树里基类已经没有这个抽象方法了。
`grep -rn "get_kv_cache_shape" vllm/` 只剩
`vllm/v1/attention/backends/mla/flashinfer_mla_sparse_sm90.py:get_kv_cache_shape` 一个局部实现。
V1 把形状拆成两部分：

- **逻辑形状**由 `AttentionSpec` 描述（`vllm/v1/kv_cache_interface.py:AttentionSpec`）：
  `num_kv_heads`、`head_size`、`head_size_v`、`dtype`、`block_size`、
  `kv_quant_mode`、`page_size_padded` 等。
- **物理布局**由 `KVCacheLayout` 描述（`vllm/v1/kv_cache_layout.py:KVCacheLayout`）。
  逻辑轴固定是 `[L, B, H, N, C]`，每个枚举值是一组 stride permutation：
  `LBHNC`、`LBNHC`、`LHBNC`、`BLHNC`、`BLNHC`、`BHLNC`。

后端只通过 `supported_kv_cache_layouts()` 表达偏好（`vllm/v1/attention/backend.py:supported_kv_cache_layouts`），
默认返回 `None`，表示“任何布局都能吃”。FlashAttention 和 Triton 都没覆盖它。

对最常见的 NHD 布局，单层 KV cache 形状是
`[num_blocks, num_kv_heads, block_size, 2 * head_size]`：K 和 V 在最后一维拼在
一起。两个后端的 forward docstring 都这么写（`vllm/v1/attention/backends/flash_attn.py:forward`、
`triton_attn.py:forward`），forward 里再用 `transpose(1, 2)` 变成
`[num_blocks, block_size, num_kv_heads, head_size]`。

## 8.5 AttentionMetadata 怎么从调度结果构造出来

`AttentionMetadata` 基类是一个空类（`vllm/v1/attention/backend.py:AttentionMetadata`），真正字段由每个后端
自己的 dataclass 定义。共享的是 `CommonAttentionMetadata`
（`vllm/v1/attention/backend.py:CommonAttentionMetadata`），核心字段：

```python
# vllm/v1/attention/backend.py:417-425
    query_start_loc: torch.Tensor
    query_start_loc_cpu: torch.Tensor
    """(batch_size + 1,), the start location of each request in query Tensor"""

    seq_lens: torch.Tensor
    """(batch_size,), the number of computed tokens for each request"""

    num_reqs: int
    """Number of requests"""
```

`query_start_loc` 是 `[batch + 1]` 的前缀和：第 `i` 个请求的 query 在
`query_start_loc[i]:query_start_loc[i+1]`。`seq_lens[i]` 是这个请求**已经算过**的
token 数（包括本步 query），所以 `num_computed_tokens = seq_lens - query_lens`
（`vllm/v1/attention/backend.py:query_lens`）。prefill 和 decode 共用同一套字段，区别只在 query 长度。
另外两个关键字段是 `block_table_tensor` 和 `slot_mapping`（`vllm/v1/attention/backend.py:block_table_tensor`）。

`build_attn_metadata`（`vllm/v1/worker/gpu/attn_utils.py:build_attn_metadata`）按 KV cache group 循环，每个 group 取
自己的 block table / slot mapping，拼一个 `CommonAttentionMetadata`
（`vllm/v1/worker/gpu/attn_utils.py:common_attn_metadata`），再交给 builder（`vllm/v1/worker/gpu/attn_utils.py:build_metadata`）：
`attn_group.build_metadata(common_attn_metadata, ubatch_idx, ...)`。最后这个
`dict[layer_name, metadata]` 放进 `forward_context.attn_metadata`。
`Attention.forward` 里的 Python custom op 按 `layer_name` 取回
（`vllm/model_executor/layers/attention/attention.py:get_attention_context`）。所以模型代码只写 `attn(query, key, value)`。

`AttentionMetadataBuilder`（`vllm/v1/attention/backend.py:AttentionMetadataBuilder`）还有两个和 CUDA graph 强相关的钩子：

- `build_for_cudagraph_capture`：capture 时用。Triton builder 会把 `seq_lens`
  临时填成 1，避免按 `max_model_len` 跑一遍巨慢的 kernel
  （`triton_attn.py:build_for_cudagraph_capture`）。
- `update_block_table`：只换 block table 和 slot mapping，复用其余 metadata
  （`vllm/v1/attention/backend.py:update_block_table`）。FlashAttention builder 设了
  `supports_update_block_table = True`（`vllm/v1/attention/backends/flash_attn.py:supports_update_block_table`）。

## 8.6 block table 与 slot mapping

### 8.6.1 两套索引

- **block table**：`[num_reqs, max_num_blocks_per_req]` 的 int32 表，第 `i` 行是
  第 `i` 个请求的逻辑 block 到物理 block 的映射。attention kernel 用它找
  “第 j 个 KV token 在哪个物理 block”。
- **slot mapping**：`[num_tokens]` 的 int64 表，每个 query token 对应一个一维
  物理槽位号，等于 `physical_block_id * block_size + offset_in_block`。KV cache
  写入 kernel 用它把当前 token 的 K/V 散射进 paged cache。

两套索引是同一件事的两面：block table 给读路径（attention），slot mapping 给
写路径（reshape_and_cache）。

### 8.6.2 BlockTables 的存储与更新

`BlockTables`（`vllm/v1/worker/gpu/block_table.py:BlockTables`）每个 KV cache group 一张表，用
`StagedWriteTensor` 包一层。写入先 stage，`apply_staged_writes()` 再统一刷进
GPU；单 group 直接写，多 group 用一个 fused kernel 一次写完
（`vllm/v1/worker/gpu/block_table.py:apply_staged_writes`）。`append_block_ids`（`vllm/v1/worker/gpu/block_table.py:append_block_ids`）只写
staging 区，不在 Python 里做 GPU 同步。

`gather_block_tables`（`vllm/v1/worker/gpu/block_table.py:gather_block_tables`）用一个 Triton kernel 把本批请求
的行 gather 到 `input_block_tables`（`vllm/v1/worker/gpu/block_table.py:input_block_tables`）。

这里有个容易踩的坑：sliding window 请求的窗口起点之前，block 可能已被释放并
复用；如果 kernel 仍按 tile 读到这些 block，masked 的 NaN 会顺着 softmax 传播
到输出。所以给了 `num_computed_tokens` 时，gather 会把整段落在窗口外的表项替换
成 null block。

`compute_slot_mappings`（`vllm/v1/worker/gpu/block_table.py:compute_slot_mappings`）用一个 Triton kernel 同时处理
所有 group、所有请求；`PAD_SLOT_ID = -1`
（`vllm/v1/attention/backends/utils.py:PAD_SLOT_ID`）。CUDA graph 的 padding token 拿到
-1，写 cache 的 kernel 看到负数直接 `return`。

### 8.6.3 从 worker 到 kernel

`model_runner.prepare_attn`（`vllm/v1/worker/gpu/model_runner.py:prepare_attn`）先
`gather_block_tables`，再 `compute_slot_mappings`，把两组结果返回给
`build_attn_metadata`。之后：

```text
prepare_attn
  → build_attn_metadata
      → CommonAttentionMetadata(block_table_tensor=..., slot_mapping=...)
      → Builder.build()
  → Attention.forward
      → unified_kv_cache_update(..., slot_mapping)
      → unified_attention_with_output(..., block_table)
          → impl.forward
              → flash_attn_varlen_func(block_table=...) / unified_attention(block_table=...)
```

如果后端 kernel block size 比 KV cache manager 的 block size 小，
`AttentionGroup.map_to_kernel_block_table`（`vllm/v1/worker/utils.py:map_to_kernel_block_table`）
会把每列展开成多个 kernel block。这是 packed KV cache / MLA 的兼容层，展开本身
要跑一个 `torch.add`，不是零成本。

把块表换成 `[2,5,1]`，沿[物理槽映射](/labs/vllm/#slot)跟到位置 8。逻辑序列明明在向后延伸，槽号为什么变小了？

## 8.7 prefill 路径

prefill 的特点是 `query_len > 1`，而且本步 K/V 通常也要写进 cache。V1 的顺序是
**先写 cache，再算 attention**：模型算出 `q/k/v`，`Attention.forward` 看到
`forward_includes_kv_cache_update == False`，先调 `unified_kv_cache_update`；
`impl.do_kv_cache_update` 用 slot mapping 把当前 chunk 的 K/V 散射进 paged cache；
`impl.forward` 再拿 `key_cache` / `value_cache` / `block_table` 算 attention。

调度在 `vllm/model_executor/layers/attention/attention.py:forward`：当
`not self.attn_backend.forward_includes_kv_cache_update` 且没有 KV sharing 时，
先调 `unified_kv_cache_update(key, value, self.layer_name)`，再把返回的
`kv_cache_dummy_dep` 传给 `unified_attention_with_output`。

`kv_cache_dummy_dep` 是空 tensor，唯一作用是给 `torch.compile` 造一条数据依赖，
保证“写 cache”排在“读 cache”前面。没有它，编译器可能重排两个 custom op。

FlashAttention 的写入就是一行 `reshape_and_cache_flash`
（`vllm/v1/attention/backends/flash_attn.py:do_kv_cache_update`）。写完以后，prefill 的 attention 和 decode 用的是
同一个 paged kernel：query 是当前 chunk，key/value 从 cache 里按 block table 读。
prefix caching 命中的历史 block 和新写入的 block 在 kernel 眼里没有区别。

Triton 侧是 `unified_attention`，prefill 走 2D grid：
`(total_num_q_blocks, num_kv_heads)`，每个 program 处理一个 Q block 和一个 KV
head；内部按 `TILE_SIZE` 循环 KV，`seq_offset // BLOCK_SIZE` 查 block table 得到
physical block id，再用 stride 算 K/V 地址（`vllm/v1/attention/ops/triton_unified_attention.py:kernel_unified_attention`）。

prefill 的 causal mask 由 `loop_hi` / `max_seq_prefix_len` 控制：当前 query 只能
看到自己及之前的 KV。sliding window、softcap、sink、mm_prefix、R-SWA 都在 tile
循环里加 mask 或偏置，不改变主循环结构。

## 8.8 decode 路径

decode 的 query 长度通常是 1；spec-decode 下是 `1 + num_speculative_tokens`
（再加大 draft slot）。KV 已全在 cache 里，所以 decode 的核心问题是
**一个 query 要扫很长 context，怎么把 batch 做大、把 SM 填满**。

### 8.8.1 FlashAttention：q_stage 与 SplitKV

FlashAttention 用 `max_query_len` 区分 Q 的 stage：`q_stage=1` 对应一行 Q
（decode 或 spec 的一小段），`q_stage=2` 对应两行 Q tile。`FA4DenseAttentionKernel`
的 `CompileKey` 带 `q_stage`（`vllm/v1/attention/backends/flash_attn.py:CompileKey`），JIT 按这个 key 编译不同变体。
decode 的长 context 由 FA4 的 SplitKV 处理：KV 切成多个 split，各自算 partial
softmax，再 combine。`max_num_splits` 只在 CUDA graph 下显式设置，因为 split
的中间 buffer 会额外占显存（`vllm/v1/attention/backends/flash_attn.py:max_num_splits`）。

最终 `block_table` 直接交给 `flash_attn_varlen_func`（`vllm/v1/attention/backends/flash_attn.py:cu_seqlens_q`）：
q/k/v、`cu_seqlens_q`、`seqused_k`、`max_seqlen_q`、`block_table` 和
`scheduler_metadata` 一起传进去，`num_splits` 来自 metadata。

`flash_attn_varlen_func` 内部把 `block_table` 当 page table：逻辑 token 位置先
除以 `page_size` 找页表项，再在页内偏移。vLLM 只负责把表准备好。

### 8.8.2 Triton：小 batch 走 3D Split-KV

Triton decode 有两个选择：

- **2D**：grid `(Q blocks, KV heads)`，和 prefill 同路径，只是 `max_seqlen_q`
  很小。
- **3D**：grid `(Q blocks, KV heads, segments)`，把 context 切成
  `num_par_softmax_segments` 段，每段算 partial softmax，最后 `reduce_segments`
  合并。

选择条件在 `vllm/v1/attention/ops/triton_unified_attention.py:unified_attention`。`seq_threshold_3D` 来自
`MIN_LAUNCH_GRID_SIZE_2D // num_heads_kv`（`triton_attn.py:MIN_LAUNCH_GRID_SIZE_2D`），也就是
“2D 至少要有 128 个 program 才不亏”。batch 小时 2D grid 填不满 SM，就用 3D
把 context 切开制造更多并行；batch 大了以后 3D 的 partial buffer 和 combine
反而成负担，于是回 2D。partial 结果由 `reduce_segments`
（`vllm/v1/attention/ops/triton_unified_attention.py:reduce_segments`）合并。

### 8.8.3 prefill 与 decode 的差异

| 维度 | prefill | decode |
| --- | --- | --- |
| query 长度 | 一段 chunk，通常几十到几千 | 1，或 spec 的 `1+k` |
| 读的 KV | prefix cache 命中块 + 本步写入块 | 全部历史 KV |
| 写 cache | 本步 K/V 全写 | 本步 1 个（或 `1+k`）token |
| FlashAttention | varlen kernel，`q_stage` 按 Q tile 数选 | SplitKV，`num_splits` 控制切分 |
| Triton | 2D grid，Q block × KV head | 小 batch 走 3D Split-KV，大 batch 回 2D |
| CUDA graph | 混合 batch 也能 capture | 最常见 capture 场景，metadata 复用持久 buffer |

两者共用 `query_start_loc` / `seq_lens` / `block_table` / `slot_mapping`，所以一个
batch 里 prefill 和 decode 混跑是正常的。

## 8.9 csrc 里的算子怎么注册、怎么被 Python 调起来

### 8.9.1 两层“算子”

1. **C++/CUDA 扩展算子**：注册在 `torch.ops._C_cache_ops` 等命名空间，走
   libtorch stable ABI，典型是 `reshape_and_cache_flash`、`concat_and_cache_mla`。
2. **Python custom op**：注册在 `torch.ops.vllm`，函数体是 Python，主要作用是
   给 `torch.compile` 一个边界，让编译器知道这里有副作用、不要随便重排，
   典型是 `unified_kv_cache_update` / `unified_attention_with_output`。

FlashAttention / Triton 的主计算不走第 1 层，而走各自的外部 kernel；第 1 层主要
负责 KV cache 写入和 MLA 拼接。

### 8.9.2 C++ 侧：def、impl、扩展入口

`csrc/torch_bindings.cpp` 用 `STABLE_TORCH_LIBRARY_FRAGMENT` 声明签名，用
`STABLE_TORCH_LIBRARY_IMPL` 绑定 CUDA 实现：

```cpp
// csrc/torch_bindings.cpp:1099-1105
  ops.def(
      "reshape_and_cache_flash(Tensor key, Tensor value,"
      "                        Tensor! key_cache,"
      "                        Tensor! value_cache,"
      "                        Tensor slot_mapping,"
      "                        str kv_cache_dtype,"
      "                        Tensor k_scale, Tensor v_scale) -> ()");
```

CUDA 实现在 `STABLE_TORCH_LIBRARY_IMPL(_C_cache_ops, CUDA, ops)`
（`csrc/torch_bindings.cpp:STABLE_TORCH_LIBRARY_IMPL`）里用 `ops.impl(..., TORCH_BOX(&...))` 逐个绑定，
例如 `reshape_and_cache_flash`。文件最后用
`REGISTER_EXTENSION(_C_stable_libtorch)`（`csrc/torch_bindings.cpp:REGISTER_EXTENSION`）
生成 Python 扩展入口。平台初始化时 `import_kernels()` 负责 import
（`vllm/platforms/cuda.py:import_kernels`）。import 成功后，
`torch.ops._C_cache_ops` 就有 `reshape_and_cache_flash` 了。
`vllm/_custom_ops.py` 再提供薄包装（`_custom_ops.py:reshape_and_cache_flash`），不让上层直接
写 `torch.ops._C_cache_ops`。

C++ 实现开头有一段值得读的注释（`csrc/cache_kernels.cu:reshape_and_cache_flash`）：V1 的 key
带 CUDA graph padding，`slot_mapping` 不带，所以写入 kernel 不能用
`key.size(0)` 当 token 数，必须用 `slot_mapping.size(0)`。`slot_mapping` 里的 -1
表示 padding，kernel 直接跳过。

### 8.9.3 Python custom op：给 torch.compile 看的边界

`unified_kv_cache_update`（`vllm/model_executor/layers/attention/attention.py:unified_kv_cache_update`）按 `layer_name` 从
`forward_context` 取 `attn_layer` / `kv_cache` / `slot_mapping`，再调
`impl.do_kv_cache_update(...)`，最后返回一个空 tensor 作为依赖：

```python
# vllm/model_executor/layers/attention/attention.py:813-827
    layer_name = _resolve_layer_name(layer_name)
    _, attn_layer, kv_cache, layer_slot_mapping = get_attention_context(layer_name)
    if layer_slot_mapping is not None:
        assert hasattr(attn_layer.impl, "do_kv_cache_update"), (
            f"{attn_layer.impl.__class__.__name__} does not support kv cache update"
        )
        attn_layer.impl.do_kv_cache_update(  # type: ignore[attr-defined]
            attn_layer,
            key,
            value,
            kv_cache,
            layer_slot_mapping,
        )

    return key.new_empty(0)
```

`unified_attention_with_output`（`vllm/model_executor/layers/attention/attention.py:unified_kv_cache_update_fake`）同理，取回 metadata 后调
`self.impl.forward(...)`，再用 `direct_register_custom_op` 注册成
`torch.ops.vllm.unified_attention_with_output`。这两个 op 的参数里没有
`attn_metadata` / `kv_cache`，它们来自 forward context；所以这些值必须在 op
执行时已经挂好。`use_direct_call` 为真时直接调 Python 函数，否则走
`torch.ops.vllm.*`，让 `torch.compile` 把整段 attention 当成不透明 custom op。

### 8.9.4 这棵树里没有 CUDA 的 `paged_attention_v1/v2`

如果你找旧版 vLLM 的 `csrc/attention/paged_attention_v1.cu`，这棵树里没有。
`grep -rn "paged_attention_v1"` 只在 ROCm 路径、benchmark 和测试里命中。
CUDA V1 的主路径是：FlashAttention 的 `flash_attn_varlen_func` 和 Triton 的
`unified_attention`，block table 都由各自 kernel 解释。
`vllm/v1/attention/ops/paged_attn.py` 里的 `PagedAttention` 只剩
`split_kv_cache` / `write_to_paged_cache`，调用方是 `rocm_attn.py` 的 ROCm 老路径。
不是代码丢了，而是 V1 把 paged attention 的读路径下沉到了各后端 kernel。

## 8.10 何时切后端、什么时候会退化成慢路径

### 8.10.1 显式指定：不合法就报错

`--attention-backend` 写枚举名（大小写不敏感，`AttentionConfig` 会
`value.upper()`，`vllm/config/attention.py:AttentionConfig`）。不满足当前配置时，
`get_attn_backend_cls` 直接抛 `ValueError`，不会静默降级。错误信息带
`invalid_reasons`，例如 `['head_size not supported', 'kv_cache_dtype not supported']`。

### 8.10.2 自动选择：候选被排除是常态

`get_valid_backends` 逐个调 `validate_configuration`，收集不合法原因
（`cuda.py:get_valid_backends`）。常见排除条件：

| 条件 | 被排除的后端 | 结果 |
| --- | --- | --- |
| `head_size` 不是 8 的倍数 | FlashAttention | 落到 Triton（只要 ≥32） |
| `head_size > 256` 且 FA4 不可用 | FlashAttention | 落到 Triton 或其他 |
| 计算能力 < SM80 | FlashAttention / FlashInfer | 落到 Triton |
| KV cache dtype 是 `fp8_e5m2` | FlashAttention | 落到 Triton |
| KV cache dtype 是 `int4_per_token_head` | FlashAttention | 落到 Triton |
| `--block-size` 不是 16 的倍数 | FlashAttention / Triton | 可能没有合法后端，启动报错 |
| 开了 DCP / PCP 但后端不支持 | 对应后端 | 落到支持的后端 |
| batch invariant 模式 | 不支持的后端 | selector 直接排除 |

`--block-size` 有一个专门的 warning（`cuda.py:get_attn_backend_cls`）：如果用户指定的 block
size 把更高优先级的后端排除了，vLLM 会提示“你本可以用更快的后端，但 block
size 约束把它排除了”。这是最容易被忽略的慢路径来源之一：**不是后端坏了，
是用户给的约束让更快的后端不合法**。

### 8.10.3 退化不等于报错

- **Triton decode 从 3D 回 2D。** batch 大了以后
  `num_seqs * cdiv(max_seqlen_q, BLOCK_Q) > seq_threshold_3D`，3D 的 partial
  buffer 不划算，自动回 2D（`vllm/v1/attention/ops/triton_unified_attention.py:unified_attention`）。这是调度，
  不是故障。
- **batch invariant 强制 2D。** `VLLM_BATCH_INVARIANT=1` 时 `use_3d` 为 False，
  decode 失去 Split-KV 并行。这是正确性优先的取舍。
- **FlashAttention 2 的 CUDA graph 支持较弱。** FA3/FA4 builder 是
  `AttentionCGSupport.ALWAYS`；FA2 是 `UNIFORM_BATCH`（`vllm/v1/attention/backends/flash_attn.py:FlashAttentionMetadataBuilder`）。
  capture 模式要求 mixed prefill-decode 时，FA2 可能拿不到 full graph。
- **kernel block size 被拆小。** packed KV cache 下后端可能要求比 manager 更小的
  block；`map_to_kernel_block_table` 要额外做一次列展开，这是兼容性成本。
- **FlashInfer 在 SM100 non-causal 下被降到第二。** 不是不能用，而是它的
  non-causal cutlass 路径已知有问题（`cuda.py:_get_backend_priorities`）。

### 8.10.4 后端 override 是最后手段

`register_backend()` 可以覆盖任何枚举，包括 `CUSTOM`。第三方后端接进来、或者
线上临时回退某个后端时有用。代价是 override 是**进程级全局状态**，所有模型、
所有层共享；用完之后要 `clear_override()`，否则后面新建的引擎也会拿到被覆盖的类。

## 8.11 取舍

**为什么注册表和 selector 分开？** 注册表只回答“名字到类路径”，selector 只回答
“这个配置下谁能用、谁优先”。新增后端只要加枚举值和类，不用碰平台优先级；
平台调整优先级也不用动后端实现。代价是排查时要同时看两处。

**为什么一个 KV cache group 只能有一个后端？** metadata builder 是按 group 建的，
block table / slot mapping 也按 group 共享。一个 group 混两个后端，就要在一个
metadata 对象里塞两套字段，CUDA graph 的持久 buffer 也不好复用。hybrid 模型用
`backend_per_kind` 在建组阶段拆开。

**为什么 FlashAttention 是默认，Triton 还在？** FlashAttention 在 NVIDIA 上通常
更快，尤其 FA3/FA4 的 TMA、SplitKV 和 full CUDA graph；但它挑硬件、挑 head
size、挑 KV cache dtype，而且是可选依赖。Triton 是“总能跑”的兜底：支持 fp32、
fp8_e5m2、per-token-head 量化，head size 只要 ≥32，计算能力不限。代价是 Triton
的 launch 和 Python 侧开销更高，decode 小 batch 需要 Split-KV 才填得满 SM。

**为什么 metadata 要分 Common 和 backend-specific 两层？** Common 层只放所有
后端都需要的 batch 边界，backend-specific 层放自己的 scratch（Triton 的 softmax
segment buffer、FA 的 scheduler metadata）。公共逻辑只有一份。

**为什么 KV cache 写入要单独一个 op？** FA/Triton 都是
`forward_includes_kv_cache_update = False`，写入由 `unified_kv_cache_update`
单独做。好处是写入逻辑复用、可被 `torch.compile` 单独优化；坏处是多一次 launch
和一个 dummy tensor 依赖。

**为什么 block table 是固定宽度的？** CUDA graph 要求 capture 时的 tensor 地址
和形状稳定。`BlockTables` 预分配 `[max_num_reqs, max_num_blocks]`，每步只改内容
不改形状。代价是显存：一张表大约 `max_num_reqs * max_num_blocks * 4` 字节。

## 8.12 可带走的产物

### 8.12.1 源码入口表

| 想看什么 | 去哪 |
| --- | --- |
| 后端枚举与类路径 / 覆盖入口 | `vllm/v1/attention/backends/registry.py:AttentionBackendEnum` / `vllm/v1/attention/backends/registry.py:register_backend` |
| selector 主入口 / 按 kind 覆盖 | `vllm/v1/attention/selector.py:get_attn_backend` / `vllm/v1/attention/selector.py:get_attn_spec_kind` |
| CUDA 平台优先级 / 最终选择 | `vllm/platforms/cuda.py:_get_backend_priorities` / `vllm/platforms/cuda.py:get_attn_backend_cls` |
| 后端基类 / 配置校验 | `vllm/v1/attention/backend.py:AttentionBackend` / `vllm/v1/attention/backend.py:validate_configuration` |
| CommonAttentionMetadata / builder | `vllm/v1/attention/backend.py:CommonAttentionMetadata` / `vllm/v1/attention/backend.py:AttentionMetadataBuilder` |
| Attention 层建后端 / forward | `vllm/model_executor/layers/attention/attention.py:__init__` / `vllm/model_executor/layers/attention/attention.py:forward` |
| KV cache 写入 / 计算 custom op | `vllm/model_executor/layers/attention/attention.py:unified_kv_cache_update` / `vllm/model_executor/layers/attention/attention.py:unified_kv_cache_update_fake` |
| worker 建组 / 每步建 metadata | `vllm/v1/worker/gpu/attn_utils.py:init_attn_backend` / `vllm/v1/worker/gpu/attn_utils.py:build_attn_metadata` |
| 每步准备 block table | `vllm/v1/worker/gpu/model_runner.py:prepare_attn` |
| BlockTables / gather / slot mapping | `vllm/v1/worker/gpu/block_table.py:BlockTables` / `vllm/v1/worker/gpu/block_table.py:gather_block_tables` / `vllm/v1/worker/gpu/block_table.py:compute_slot_mappings` |
| FlashAttention 后端 / forward / 写 cache | `vllm/v1/attention/backends/flash_attn.py:FlashAttentionBackend` / `vllm/v1/attention/backends/flash_attn.py:forward` / `vllm/v1/attention/backends/flash_attn.py:do_kv_cache_update` |
| Triton 后端 / forward | `vllm/v1/attention/backends/triton_attn.py:TritonAttentionBackend` / `vllm/v1/attention/backends/triton_attn.py:forward` |
| Triton unified kernel / block table 读取 | `vllm/v1/attention/ops/triton_unified_attention.py:unified_attention` / `vllm/v1/attention/ops/triton_unified_attention.py:kernel_unified_attention` |
| Triton Split-KV 合并 | `vllm/v1/attention/ops/triton_unified_attention.py:reduce_segments` |
| C++ 算子声明 / CUDA 绑定 / 扩展入口 | `csrc/torch_bindings.cpp:STABLE_TORCH_LIBRARY_FRAGMENT` / `csrc/torch_bindings.cpp:STABLE_TORCH_LIBRARY_IMPL` / `csrc/torch_bindings.cpp:REGISTER_EXTENSION` |
| cache 写入 kernel / Python 包装 | `csrc/cache_kernels.cu:reshape_and_cache_flash` / `vllm/_custom_ops.py:reshape_and_cache_flash` |

### 8.12.2 三条验证命令

```bash
# 1. 看平台最终选了谁、哪些后端因为什么落选
VLLM_LOGGING_LEVEL=DEBUG vllm serve <model> 2>&1 \
  | grep -E "attention backend|Selected backend|not valid"

# 2. 强制某个后端，看它是否接受当前配置
vllm serve <model> --attention-backend TRITON_ATTN

# 3. 确认这棵树里 55 个枚举、137 个 C++ op 声明还在
cd /work/ai/cwork/vllm
python - <<'PY'
from vllm.v1.attention.backends.registry import AttentionBackendEnum
print("backends:", len(AttentionBackendEnum))
PY
grep -c 'ops.def(' csrc/torch_bindings.cpp
```

### 8.12.3 一张排查表

| 症状 | 先看哪 | 可能原因 |
| --- | --- | --- |
| 启动报 `No valid attention backend` | 日志里的 `Reasons:` | head size / dtype / block size / 计算能力不满足所有候选 |
| 启动报 `Selected backend ... is not valid` | 错误里的 `invalid_reasons` | `--attention-backend` 写死了一个不兼容的后端 |
| 性能比预期低，但没有报错 | `--block-size` 与 warning | block size 排除了更高优先级后端 |
| decode 延迟高，batch 小 | 是否走了 Triton 3D | `seq_threshold_3D` 没到，或 batch invariant 强制 2D |
| prefill 慢 | 是否命中 FA2 | FA2 的 full CUDA graph 支持弱，mixed batch 可能退化 |
| 输出有 NaN / 脏值 | sliding window block table | gather 时是否把窗口外 block 换成 null block |
| CUDA graph capture 慢 | `build_for_cudagraph_capture` | capture 时按 `max_model_len` 建 metadata |

## 8.13 接下来

这一章讲的是**一张卡上**，attention 从调度结果到 kernel 的完整落地：后端怎么选、
metadata 怎么建、block table 怎么传、prefill/decode 怎么分叉。但 attention 的
`qkv_proj` / `o_proj` 一旦遇到一张卡放不下的模型，就要进入张量并行的切分与通信。

- **09 章**：[09 张量并行与通信](../../L5-distributed/learning-path/09-张量并行与通信.md) ——
  接着看 `qkv_proj` 为什么按 head 列切、`o_proj` 为什么行切后要 all-reduce、
  一次 forward 里 TP 组上发生几次通信，以及 vLLM 自定义 all-reduce 什么时候
  退回 NCCL。08 里的 `num_heads` / `num_kv_heads` 在 09 里会变成
  `num_heads_per_partition` / `num_kv_head_replicas`，两边正好接上。
