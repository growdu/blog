---
description: "把 KV cache 的显存账算平：一个 token 在一层占多少字节、vLLM 怎么把显存切成固定大小的 block、谁来分配、空闲 block 怎么串成链表、block table 怎么交到 attention 后端，以及显存不够时调度器看到的信号。"
---

# 显存账与 block 管理

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：KV cache 显存账的三个层次（一个 token 一层多少字节 → 一个 block 多少字节 → 一共多少个 block），`BlockPool` 与空闲双向链表的组织，`allocate_slots` 到 block table 再到 attention 后端的完整链路，以及「显存不够」在调度器里到底以什么形式出现。依据是 `/work/ai/cwork/vllm` 里 `vllm/v1/core/`、`vllm/v1/worker/` 的实际代码。 | 2026-12-07 |

> 这是这条线的第 5 章，也是 L3「KV cache 与显存」的起步文。
> PagedAttention 的**原理**（为什么按页切显存、怎么省掉外部碎片）
> 在站上另一条线 [FlashAttention 与 PagedAttention 深入](../../../gpu-systems/L5-inference-serving/flashattention-and-pagedattention/index.md)
> 已经讲过；这一篇只讲**它落到 vLLM 代码里长什么样**。
>
> 读完之后你应该能回答：
> 1. 一个 token 在一层里到底占多少字节？K 和 V 各占多少、dtype 从哪来、
>    层数与 head 维度从哪来？
> 2. vLLM 怎么把这块显存切成固定大小的 block —— 是一层一块，还是一次分完？
> 3. 谁来分配 block？空闲 block 用什么结构组织？为什么不用 `deque`？
> 4. block table 怎么交到 attention 后端手上？显存不够时调度器看到的是什么信号？

本文所有命令与行号基于 `/work/ai/cwork/vllm`
（`git describe` = `v0.35.0rc0-219-ge9316b5bd7`，commit `e9316b5bd7`，2026-12-04）。

先给个体量感，免得读着读着怀疑人生：

| 文件 | 行数 | 管什么 |
| --- | ---: | --- |
| `vllm/v1/core/single_type_kv_cache_manager.py` | 3520 | 每种 attention 形态一个 manager（14 个类） |
| `vllm/v1/core/kv_cache_planning.py` | 1692 | 从可用显存推出 block 数与张量布局 |
| `vllm/v1/core/kv_cache_utils.py` | 1334 | `KVCacheBlock`、空闲队列、block 哈希 |
| `vllm/v1/kv_cache_interface.py` | 983 | 一层的显存规格 `KVCacheSpec` 及其子类 |
| `vllm/v1/core/kv_cache_manager.py` | 1000 | 调度器唯一直接调用的入口 |
| `vllm/v1/core/block_pool.py` | 961 | 全部 block 的账本、空闲链表、哈希表 |
| `vllm/v1/core/kv_cache_coordinator.py` | 882 | 多个 manager 之间怎么协调 |
| `vllm/v1/worker/gpu/block_table.py` | 432 | worker 侧的 block table 与 slot mapping |

这九个文件加起来 11941 行。**KV cache 是 vLLM 里代码量最大的单一子系统**，
没有之一 —— 值得花两章把它拆开。

## 1.1 先把账算平：一个 token 到底占多少

### 1.1.1 公式藏在哪个 property 里

一个 token 在一层里占的字节数，vLLM 没有把它写成一个到处引用的常量，
而是挂在 `AttentionSpec` 的三个 property 上（`vllm/v1/kv_cache_interface.py:AttentionSpec`）：

```python
# vllm/v1/kv_cache_interface.py:497-513
    @property
    def state_content_size_bytes(self) -> int:
        """Bytes per (head slot, stored state) cell of the page."""
        if self.state_content_bytes is not None:
            return self.state_content_bytes
        return (self.head_size + self.head_size_v) * get_dtype_size(self.dtype)

    @property
    def unpadded_page_size_bytes(self) -> int:
        return self.num_heads * self.num_states * self.state_content_size_bytes

    @property
    def page_size_bytes(self) -> int:
        if self.page_size_padded is not None:
            assert self.page_size_padded >= self.unpadded_page_size_bytes
            return self.page_size_padded
        return self.unpadded_page_size_bytes
```

把它读成乘法：

```
一个 block 的字节数 = num_heads × num_states × (head_size + head_size_v) × dtype 字节数
```

三个因子各自的意义：

- `num_heads` —— KV 的 head 数。默认就是 `num_kv_heads`
  （`num_head_slots` 被后端用来表达「打包后不止一个槽位」的特例）。
- `num_states` —— 一个 block 里有几个「状态」。对普通 attention，
  `tokens_per_state` 是 1（`vllm/v1/kv_cache_interface.py:tokens_per_state`），
  所以 `num_states` 就等于 `block_size` —— **一个 token 一个状态**。
- `state_content_size_bytes` —— 一个状态里 K 加 V 的字节数。
  `(head_size + head_size_v) * dtype_size` 里的 `head_size` 是 K，
  `head_size_v` 是 V；**两者相加就是这个式子里的「K 和 V 各占多少」**。

所以除以 `block_size` 就是「一个 token 在一层里占多少字节」：

```
每 token 每层 = num_kv_heads × (head_size + head_size_v) × dtype_size
```

有一个例外值得单独记一笔：MLA 没有独立的 V。`MLAAttentionSpec` 把
`head_size_v` 钉成 0（`vllm/v1/kv_cache_interface.py:MLAAttentionSpec`），
K 和 V 共用一个 latent 向量 —— 同样的 head 维度下，MLA 的 KV cache 直接砍一半。
这也是为什么这段代码要把 K、V 写成两个字段而不是一个 `2 * head_size`。

### 1.1.2 这三个数从哪来

不是从 config 里猜的，是**每一层自己报上来的**。`Attention` 层在
`get_kv_cache_config` 里构造 spec（`vllm/model_executor/layers/attention/attention.py:get_kv_cache_config`）：

```python
# vllm/model_executor/layers/attention/attention.py:749-758
        else:
            spec = AttentionSpec(
                block_size=block_size,
                num_kv_heads=self.num_kv_heads,
                head_size=self.head_size,
                head_size_v=self.head_size_v,
                dtype=self.kv_cache_torch_dtype,
                kv_quant_mode=quant_mode,
            )
            return FullAttentionManager.layer_config(spec)
```

注意 `block_size` 是从 `vllm_config.cache_config.block_size` 现取的 ——
注释里写了「block size 可能在模型加载后被更新过，所以这里刷新一次」。
这个字段的默认值是 **64**，不是网上到处写的 16
（`vllm/config/cache.py:CacheConfig` 的 `DEFAULT_BLOCK_SIZE: ClassVar[int] = 64`）。
`vllm/config/cache.py:_apply_block_size_default` 那个 validator 决定：用户没显式给，就用 64；
给了就记下 `user_specified_block_size = True`。

`self.num_kv_heads` 已经是**张量并行切过之后**的数。各个模型自己算，
写法大同小异，以 `vllm/models/beam/nvidia/attention.py:__init__` 为例：

```python
# vllm/models/beam/nvidia/attention.py:59-67
        assert self.total_num_heads % tp_size == 0
        self.num_heads = self.total_num_heads // tp_size
        self.total_num_kv_heads = config.num_key_value_heads
        if self.total_num_kv_heads >= tp_size:
            assert self.total_num_kv_heads % tp_size == 0
        else:
            assert tp_size % self.total_num_kv_heads == 0
        self.num_kv_heads = max(1, self.total_num_kv_heads // tp_size)
        self.head_dim = config.head_dim or (hidden_size // self.total_num_heads)
```

`max(1, ...)` 那一行是 GQA 遇上大 TP 的关键：KV head 比 TP 规模还少的时候，
每个 rank 至少留一个 head，多出来的 rank **各存一份副本**。
也就是说 **TP 不会让 KV cache 无限变小** —— 它受 KV head 数封顶。

层数不在 spec 里。spec 是「一层」的规格；一个 `KVCacheGroup` 把若干层
捆在一起，组的 `page_size_bytes` 是各层之和（`vllm/v1/kv_cache_interface.py:page_size_bytes`）：

```python
# vllm/v1/kv_cache_interface.py:731-734
    @property
    def page_size_bytes(self) -> int:
        """Bytes one block of the group occupies across all its layers."""
        return sum(spec.page_size_bytes for spec in self.kv_cache_specs.values())
```

### 1.1.3 拿一组数算一遍

设一个 32 层、8 个 KV head、head_size 128、bf16（2 字节）的模型，TP=1，
`block_size` 用默认的 64：

| 量 | 算式 | 结果 |
| --- | --- | ---: |
| 一个 token 一层 | 8 × (128 + 128) × 2 | 4096 B = 4 KiB |
| 一个 token 全模型 | 4096 × 32 | 131072 B = 128 KiB |
| 一个 block（64 token） | 131072 × 64 | 8388608 B = 8 MiB |
| 8 GiB 显存能放多少 block | 8 GiB / 8 MiB | 1024 个 |
| 折合 token | 1024 × 64 | 65536 token |

**一个 block 8 MiB** 这个数字有点反直觉，值得停一下：block 变大，粒度就变粗。
把 `block_size` 调成 16，同样的 8 GiB 能切出 4096 个 block，
但每块的内部浪费也跟着变小。06 章讲前缀缓存时会看到，block 粒度同时也是
缓存命中的粒度 —— 这是同一个旋钮的两面。

真正的数不用手算，启动日志里有（`vllm/v1/core/kv_cache_utils.py:update_kv_cache_capacity`）：

```python
# vllm/v1/core/kv_cache_utils.py:1218-1225
    logger.info_once(
        "%s KV cache size: %s tokens, "
        "Maximum concurrency for %s tokens per request: %.2fx",
        pools,
        f"{num_tokens:,}",
        f"{max_model_len:,}",
        max_concurrency,
    )
```

`tokens` 是**按组算出来的容量**，不是简单的 `num_blocks × block_size` ——
混合模型（同一个模型里既有全 attention 又有 Mamba 状态）下一个请求要同时占好几个组，
直接乘会算错。`get_max_concurrency_for_kv_cache_config`
（`vllm/v1/core/kv_cache_utils.py:get_max_concurrency_for_kv_cache_config`）就是把每个组在 `max_model_len` 下
需要的 block 数加起来再除。

用[KV 块预算](/labs/vllm/#kv)算 1025 个 token 的序列。池子固定为 512 MiB，先用 32 个 KV 头，再改为 8 个，最后一块的取整会影响几条请求？

## 1.2 这块显存是怎么落地的

### 1.2.1 有多少显存给 KV cache：先 profile 一遍

vLLM 不是「总显存减去权重」，而是**先跑一遍假 batch 量峰值**。
`GPUWorker.determine_available_memory`（`vllm/v1/worker/gpu_worker.py:determine_available_memory`）
拿 dummy 输入跑一次 forward，记下激活峰值，再减掉 CUDA graph 的预估占用
（同一个函数里）：

```python
# vllm/v1/worker/gpu_worker.py:854-860
        self.cudagraph_memory_estimate = cudagraph_memory_estimate

        self.available_kv_cache_memory_bytes = (
            self.requested_memory
            - profile_result.non_kv_cache_memory
            - cudagraph_memory_estimate
        )
```

`requested_memory` 是 `gpu_memory_utilization × 总显存`。
这个默认值本身也变了：不开可扩展 KV cache 时是 0.92，开了就是 1.0
（`vllm/config/cache.py:resolved_gpu_memory_utilization` 的 `resolved_gpu_memory_utilization`）。

### 1.2.2 block 数：一次整除

拿到可用字节数之后，除以「一个 block 的字节数」就完事了
（`vllm/v1/core/kv_cache_planning.py:get_kv_cache_configs`）：

```python
# vllm/v1/core/kv_cache_planning.py:1455-1465
        ), "Some layers are not assigned to any group."
        bytes_per_block = _pool_bytes_per_block_from_builder(
            builder, vllm_config, projected_groups
        )
        num_blocks = (
            available_memory_one_worker // bytes_per_block if projected_groups else 1
        )
        kv_cache_configs.append(
            builder.get_kv_cache_config_from_groups(
                vllm_config, projected_groups, num_blocks
            )
```

注意 `if projected_groups else 1` —— 一个完全没有 attention 层的模型
也得分 1 个 block，因为 `BlockPool` 永远需要一个 null block 占位。
多卡情况下后面还有一步：取所有 rank 里**最小的** `num_blocks`，
让每个 rank 的 block 数一致（`vllm/v1/core/kv_cache_planning.py:get_kv_cache_configs`）。

### 1.2.3 一次分配，全层共享

这是最容易被想错的一点：**vLLM 不是每层 `torch.zeros` 一个张量，
而是整块显存一次分配，再给每层切视图**。
`allocate_kv_cache` 的 docstring 把地址公式写得很直白
（`vllm/v1/worker/utils.py:allocate_kv_cache`）：

```python
# vllm/v1/worker/utils.py:596-611
def allocate_kv_cache(
    kv_cache_config: KVCacheConfig,
    device: torch.device,
    layout: KVCacheLayout,
    kernel_block_sizes: list[int] | None = None,
    allocate: Callable[[int], torch.Tensor] | None = None,
) -> dict[str, torch.Tensor]:
    """Allocate the KV cache and view it as `[B, H, N, C]` per layer.

    Every KVCacheTensor places its layers in the same backing allocation: layer `l` of
    block `b` starts at `offset + l * layer_stride + b * block_stride`. Cache
    groups overlay each other, so tensors may address the same bytes.

    allocate replaces the default zeroed backing allocation: it takes the
    size in bytes and returns a one-byte-per-element tensor.
    """
```

「layer `l` of block `b` starts at `offset + l * layer_stride + b * block_stride`」
—— 这一行就是整块显存的寻址公式。底下那个 buffer 是个 `int8` 张量
（`vllm/v1/worker/utils.py:_allocate_kv_cache_buffer`）：

```python
# vllm/v1/worker/utils.py:668-679
def _allocate_kv_cache_buffer(raw_size: int, device: torch.device) -> torch.Tensor:
    if current_platform.is_rocm():
        # Pad to the page granularity MoRIIO needs to register the shared
        # backing as a single RDMA memory region. Other platforms keep the
        # exact-size allocation (see #53974), so anything reading
        # storage.nbytes() has to tolerate the tail on ROCm alone.
        page_size = 4096
        buf_size = ((raw_size + page_size - 1) // page_size) * page_size
    else:
        buf_size = raw_size
    return torch.zeros(buf_size, dtype=torch.int8, device=device)
```

用 `int8` 是因为它按字节寻址 —— 底下的 dtype 是 bf16 还是 fp8 由视图决定
（`create_kv_cache_views` 里 `cache_logical.view(dtype)`）。
一次分配的好处很实在：碎片只有一次，显存占用在启动时就钉死，
睡眠/唤醒（sleep/wake）也只需要动一个池子。

代价是**张量布局变成了一套要自己维护的算术**：`kv_cache_layout`
（block-outer / layer-outer 两种）、`layer_stride`、`block_stride`、
`page_size_padded` 对齐……`kv_cache_planning.py` 有 1692 行，绝大部分都在算这些。
这是本节最该记住的取舍。

## 1.3 谁来分配：BlockPool 与空闲链表

### 1.3.1 一个 block 的元数据长什么样

GPU 上的 block 是一段字节，CPU 上它是一个 60 字节不到的对象
（`vllm/v1/core/kv_cache_utils.py:init_none_hash`）：

```python
# vllm/v1/core/kv_cache_utils.py:159-184
@dataclass(slots=True)
class KVCacheBlock:
    """KV-cache block metadata."""

    # Block ID, ranging from 0 to num_gpu_blocks - 1.
    block_id: int
    # Reference count.
    ref_cnt: int = 0
    # Deferred frees may contain blocks from multiple pools. Weak to avoid ref cycles.
    pool: "weakref.ref[BlockPool] | None" = field(
        default=None, repr=False, compare=False, kw_only=True
    )
    # The hash key (block hash + group id) of the block, only available
    # when the block is full and cached.
    block_hash: BlockHashWithGroupId | None = None
    # Number of prefix tokens covered by block_hash. For full blocks this is
    # the full block boundary; partial entries can end inside a cache block.
    block_hash_num_tokens: int | None = None

    # Used to construct a doubly linked list for free blocks.
    # These two attributes should only be manipulated by FreeKVCacheBlockQueue.
    prev_free_block: "KVCacheBlock | None" = None
    next_free_block: "KVCacheBlock | None" = None

    # Whether the block is a null block that should never be cached.
    is_null: bool = False
```

三个字段是这一章的主线：`block_id`（在显存里的第几块）、
`ref_cnt`（几个请求在用）、`block_hash`（前缀缓存的钥匙，06 章展开）。
`prev_free_block` / `next_free_block` 是链表指针 —— 注意注释写着
「只能被 `FreeKVCacheBlockQueue` 动」。

### 1.3.2 空闲 block 为什么不用 deque

`FreeKVCacheBlockQueue` 的 docstring 直接回答了这个问题
（`vllm/v1/core/kv_cache_utils.py:FreeKVCacheBlockQueue`）：

```python
# vllm/v1/core/kv_cache_utils.py:248-269
class FreeKVCacheBlockQueue:
    """This class organizes a list of KVCacheBlock objects to a doubly linked
    list of free blocks. We implement this class instead of using Python
    builtin deque to support removing a block in the middle of the queue
    in O(1) time. To close the performance gap to the builtin deque which is
    implemented in C++, this class does not allocate any Python objects when
    manipulating the linked list. Instead, this class manipulates the
    prev_free_block and next_free_block attributes of the given blocks.

    The queue is ordered by block ID in the beginning. When a block is allocated
    and then freed, it will be appended back with the eviction order:
    1. The least recent used block is at the front (LRU).
    2. If two blocks have the same last accessed time (allocated by the
    same sequence), the one with more hash tokens (the tail of a block
    chain) is at the front.
    Note that we maintain this order by reversing the block order when free
    blocks of a request. This operation is outside of this class.

    Args:
        blocks: A list of KVCacheBlock objects.

    """
```

两条理由：

1. **要从中间摘元素**。前缀缓存命中时，一个「已经在空闲队列里当淘汰候选」
   的 block 要被 `touch` 回来 —— `deque` 摘中间是 O(n)，链表是 O(1)。
2. **不能分配 Python 对象**。链表指针直接复用 block 自己的字段，
   所以「空闲队列」这个结构本身零额外内存。实现上还加了假头假尾
   两个哨兵 block（`block_id=-1`），把边界判断从代码里消掉。

排序规则也写在这里：**队首是最该被淘汰的**。第 2 条「同一个序列的 block 里，
覆盖 token 多的排前面」是个细节 —— 尾部的 block 覆盖了整个前缀，
先淘汰它，前面的 block 还能继续命中；反过来就全断了。

### 1.3.3 BlockPool：账本 + 链表 + 哈希表

`BlockPool.__init__` 里三样东西一次建好（`vllm/v1/core/block_pool.py:__init__`）：

```python
# vllm/v1/core/block_pool.py:146-165
        # All kv-cache blocks.
        self.blocks: list[KVCacheBlock] = [
            KVCacheBlock(idx, pool=self._weak_self) for idx in range(num_gpu_blocks)
        ]
        # Free block queue that constructs and manipulates a doubly linked
        # list of free blocks (including eviction candidates when caching is
        # enabled).
        self.free_block_queue = FreeKVCacheBlockQueue(self.blocks)

        # Cache for block lookup
        self.cached_block_hash_to_block: BlockHashToBlockMap = BlockHashToBlockMap(
            self.blocks
        )
        self.cached_block_hashes_by_block: dict[int, set[BlockHashWithGroupId]] = {}

        # To represent a placeholder block with block_id=0.
        # The ref_cnt of null_block is not maintained, needs special care to
        # avoid freeing it.
        self.null_block = self.free_block_queue.popleft()
        self.null_block.is_null = True
```

三个细节：

- `self.blocks` 是**按 block_id 索引的定长数组**，创建后不再增删。
  分配和释放只改 `ref_cnt` 和链表指针 —— 这是「显存启动时就钉死」在 CPU 侧的对应物。
- `cached_block_hash_to_block` 是前缀缓存的哈希表，06 章的主角。
- `null_block` 就是 `block_id == 0`，从队首摘出来永久占着。
  它的 `ref_cnt` **不维护**，所以任何释放路径都要先判 `is_null` 跳过
  （后面 `free_blocks` 里能看到）。

### 1.3.4 取 block：popleft_n

分配走 `get_new_blocks`（`vllm/v1/core/block_pool.py:get_new_blocks`）：

```python
# vllm/v1/core/block_pool.py:693-722
        if num_blocks > self.get_num_free_blocks():
            raise ValueError(f"Cannot get {num_blocks} free blocks from the pool")

        ret: list[KVCacheBlock] = self.free_block_queue.popleft_n(num_blocks)

        if self._reuse_watchers:
            self._notify_reuse(ret)

        # In order to only iterate the list once, we duplicated code a bit
        if self.enable_caching:
            if self.metrics_collector:
                for block in ret:
                    self._maybe_evict_cached_block(block)
                    assert block.ref_cnt == 0
                    block.ref_cnt = 1
                    self.metrics_collector.on_block_allocated(block)
            else:
                for block in ret:
                    # Most blocks were never cached, so skip the call when possible.
                    if block.block_hash is not None:
                        self._maybe_evict_cached_block(block)
                    assert block.ref_cnt == 0
                    block.ref_cnt = 1
        else:
            for block in ret:
                assert block.ref_cnt == 0
                block.ref_cnt = 1
                if self.metrics_collector:
                    self.metrics_collector.on_block_allocated(block)
        return ret
```

读法：

- **空闲 block 归零时不会 panic**，是 `raise ValueError`。
  这不是防御性代码 —— 它意味着**上层必须先算好够不够**，
  `allocate_slots` 的存在意义就是保证永远不会走到这一行。
- 取出来的 block 如果还挂着 `block_hash`（它是缓存候选但被淘汰了），
  要先 `_maybe_evict_cached_block` 把哈希从表里摘掉，否则会出现
  「哈希还在、但内容已经被覆盖」的脏命中。
- `ref_cnt = 1`：新分配出来的 block 归当前请求独占。

### 1.3.5 还 block：两条队

释放走 `free_blocks`（`vllm/v1/core/block_pool.py:free_blocks`）：

```python
# vllm/v1/core/block_pool.py:826-851
        # Identify blocks with hash (LRU cache) and without it (never match APC)
        blocks_to_evict_last = []
        blocks_to_evict_first = []
        other_pools: dict[BlockPool, list[KVCacheBlock]] = {}
        for block in ordered_blocks:
            if block.is_null:  # never pooled; its ref_cnt is not maintained
                continue
            if block.pool is not None and block.pool is not self._weak_self:
                pool = block.pool()
                if pool is not None:
                    other_pools.setdefault(pool, []).append(block)
                continue
            block.ref_cnt -= 1
            if block.ref_cnt == 0:
                if block.block_hash is None or not self.enable_caching or evict_first:
                    # LIFO reuse of non-cached blocks for better GPU locality,
                    # and of cached ones when asked to evict them first.
                    blocks_to_evict_first.append(block)
                else:
                    # FIFO reuse of cached blocks for LRU eviction behavior.
                    blocks_to_evict_last.append(block)

        # Blocks to reuse first are prepended to the front of the free queue.
        self.free_block_queue.prepend_n(blocks_to_evict_first)
        # Blocks to reuse last are appended to the end of the free queue.
        self.free_block_queue.append_n(blocks_to_evict_last)
```

关键在最后那个分岔：**带哈希的 block 排到队尾，不带哈希的排到队首**。

- 带哈希 = 内容还能被后来的请求命中 → 放队尾，**尽量晚淘汰**（LRU）。
- 不带哈希 = 没人会命中它 → 放队首，**马上复用**。注释说是为了 GPU 局部性
  （刚用过的 block 缓存还是热的）。

`ref_cnt -= 1` 而不是直接清零：多个请求共享同一个前缀 block 时，
只有最后一个走掉才真正回到空闲队列。这就是「共享前缀不复制」的机制。

## 1.4 从 block 到 attention：block table 与 slot mapping

### 1.4.1 调度器算出的 block id 怎么到 worker

调度器侧只有 `KVCacheBlocks` 这个壳（`vllm/v1/core/kv_cache_manager.py:KVCacheBlocks`）：

```python
# vllm/v1/core/kv_cache_manager.py:35-42
@dataclass
class KVCacheBlocks:
    """The allocation result of KVCacheManager, work as the interface between
    Scheduler and KVCacheManager, to hide KVCacheManager's internal data
    structure from the Scheduler.
    """

    blocks: tuple[Sequence[KVCacheBlock], ...]
```

它对调度器只暴露 `get_block_ids()`。调度器把 block id 塞进
`SchedulerOutput`（新请求在 `NewRequestData.block_ids`，
老请求在 `CachedRequestData.new_block_ids`），worker 收到后调
`BlockTables.append_block_ids`（`vllm/v1/worker/gpu/block_table.py:append_block_ids`）：

```python
# vllm/v1/worker/gpu/block_table.py:138-157
    def append_block_ids(
        self,
        req_index: int,
        new_block_ids: tuple[list[int], ...],
        overwrite: bool,
    ) -> None:
        for i in range(self.num_kv_cache_groups):
            start = self.num_blocks.np[i, req_index] if not overwrite else 0
            block_ids = new_block_ids[i]
            if self.redirect_writes_to_null_block:
                block_ids = [0] * len(block_ids)
            end = start + len(block_ids)
            row_capacity = self.block_tables[i].gpu.shape[1]
            if end > row_capacity:
                raise RuntimeError(
                    f"Block table write for request {req_index}, group {i} exceeds "
                    f"row capacity ({end} > {row_capacity})"
                )
            self.block_tables[i].stage_write(req_index, start, block_ids)
            self.num_blocks.np[i, req_index] = end
```

`stage_write` 是「先在 CPU 侧排队、之后一次性拷上 GPU」的写法
（`apply_staged_writes` 里，单组直接拷，多组用一个融合 kernel）。
block table 的形状是 `[max_num_reqs, max_num_blocks]`，`int32`，
每个 KV cache 组一张表。

### 1.4.2 slot mapping：一行算术

attention kernel 不认 block，它认 **slot**（显存里第几个 token 位置）。
翻译在一个 Triton kernel 里（`vllm/v1/worker/gpu/block_table.py:_compute_slot_mappings_kernel`）：

```python
# vllm/v1/worker/gpu/block_table.py:420-432
        block_indices = tl.where(mapping_enabled, local_positions // kv_block_size, 0)
        block_offsets = local_positions % kv_block_size
        block_numbers = tl.load(
            block_table_ptr + req_state_idx * block_table_stride + block_indices,
            mask=is_local & is_real_req,
            other=0,
        )
        slot_ids = block_numbers * kv_block_size + block_offsets
        if CP_SIZE != 1:
            slot_ids = tl.where(is_local, slot_ids, PAD_ID)

        slot_ids = tl.where(mapping_enabled & is_real_req, slot_ids, PAD_ID)
        tl.store(slot_mapping_ptr + offset, slot_ids, mask=offset < end_idx)
```

一句话：**`slot = block_table[req][pos // block_size] * block_size + pos % block_size`**。
前半段查表，后半段加块内偏移 —— 逻辑块的顺序和物理块的顺序没有任何关系，
这正是 PagedAttention 「页表」那一层。写不进去的位置填 `PAD_SLOT_ID`（-1）。

### 1.4.3 交给后端

`build_attn_metadata` 把 batch 的公共部分打成
`CommonAttentionMetadata`（`vllm/v1/worker/gpu/attn_utils.py:CommonAttentionMetadata`），
`block_table_tensor` 与 `slot_mapping` 就在里面：

```python
# vllm/v1/worker/gpu/attn_utils.py:540-561
        common_attn_metadata = CommonAttentionMetadata(
            query_start_loc=query_start_loc_gpu,
            query_start_loc_cpu=query_start_loc_cpu,
            seq_lens=seq_lens,
            seq_lens_cpu_upper_bound=seq_lens_cpu_upper_bound,
            max_seq_len=max_seq_len,
            num_reqs=num_reqs,
            num_actual_tokens=num_tokens,
            max_query_len=max_query_len,
            block_table_tensor=block_table,
            slot_mapping=slot_mapping,
            causal=group_causal,
            dcp_local_seq_lens=dcp_local_seq_lens,
            dcp_local_seq_lens_cpu_upper_bound=dcp_local_seq_lens_cpu_upper_bound,
            positions=positions,
            is_prefilling=group_is_prefilling,
            mm_req_doc_ranges=mm_req_doc_ranges,
            rswa_prefix_lens=rswa_prefix_lens,
            req_idx=req_idx,
            _token_to_req_indices_cache=token_to_req_indices,
            **common_attn_metadata_extra_kwargs,
        )
```

之后每个 attention 组各自拿这份公共元数据去构造自己后端要的
`AttentionMetadata`（FlashAttention、MLA、Triton attention 各不一样）。
**block table 走到这里就到底了** —— 再往下是 L4 那篇的事。

## 1.5 显存不够时，调度器看到的是什么

### 1.5.1 信号是 `None`

不是异常、不是标志位、不是回调。`KVCacheManager.allocate_slots`
在 block 不够时**返回 `None`**（`vllm/v1/core/kv_cache_manager.py:allocate_slots`）：

```python
# vllm/v1/core/kv_cache_manager.py:634-651
        # Keep `reserved_blocks` free for other in-flight sequences, and an
        # additional watermark of headroom for waiting/preempted admissions.
        available_blocks = self.block_pool.get_num_free_blocks() - reserved_blocks
        required_blocks = num_blocks_to_allocate + watermark_blocks
        deficit = required_blocks - available_blocks
        if full_sequence_shortfall > 0:
            deficit = max(deficit, full_sequence_shortfall)
        # Blocks taken by the hook could evict this request's untouched hits.
        if deficit > 0 and (
            self.reclaim_blocks is None
            or any(new_computed_block_list)
            or not self.reclaim_blocks(
                request.request_id,
                deficit,
                available_blocks - watermark_blocks,
            )
        ):
            return None
```

`get_num_free_blocks()` 就是空闲链表的长度（`vllm/v1/core/block_pool.py:get_num_free_blocks`），
O(1)。`deficit > 0` 就是「显存不够」的全部内容。

### 1.5.2 两个调用点，两种反应

调度器在两个地方调 `allocate_slots`，拿到 `None` 的反应完全不同：

| 队列 | 位置 | 拿到 `None` 之后 |
| --- | --- | --- |
| waiting（新请求 / 被抢占回来的请求） | `vllm/v1/core/sched/scheduler.py:schedule` | `break` —— 整个等待队列到此为止，不再往下试 |
| running（已经在跑的请求要加 block） | `schedule` | 进 `while True`，**抢占一个低优先级请求腾地方**，再试 |

running 那条路径就是抢占（`vllm/v1/core/sched/scheduler.py:schedule`）：

```python
# vllm/v1/core/sched/scheduler.py:913-944
            # Schedule newly needed KV blocks for the request.
            with record_function_or_nullcontext("schedule: allocate_slots"):
                while True:
                    new_blocks = self.kv_cache_manager.allocate_slots(
                        request,
                        num_new_tokens,
                        num_lookahead_tokens=self.num_lookahead_tokens,
                    )

                    if new_blocks is not None:
                        # The request can be scheduled.
                        break

                    if (
                        self.connector is not None
                        and self.connector.has_pending_block_frees()
                    ):
                        break

                    # The request cannot be scheduled.
                    # Preempt the lowest-priority request.
                    if self.policy == SchedulingPolicy.PRIORITY:
                        preempted_req = max(
                            self.running,
                            key=lambda r: (r.priority, r.arrival_time),
                        )
                    else:
                        preempted_req = self.running[-1]

                    # A deferred free will not help with immediate allocation.
                    if not self._request_blocks_can_be_freed(preempted_req):
                        break
```

`self.running[-1]` —— 默认 FCFS 策略下，**最后进来的那个请求被踢**。
抢占做什么、代价多少，06 章接着讲。

### 1.5.3 watermark：给回来的请求留余量

有一个容易被忽略的细节：waiting 队列准入时会额外要求一段余量
（`vllm/v1/core/kv_cache_manager.py:allocate_slots`）：

```python
# vllm/v1/core/kv_cache_manager.py:566-573
        watermark_blocks = 0
        # The watermark is applied to waiting/preempted requests only, and only
        # when there's at least one request already scheduled.
        if has_scheduled_reqs and request.status in (
            RequestStatus.WAITING,
            RequestStatus.PREEMPTED,
        ):
            watermark_blocks = self.watermark_blocks
```

`watermark_blocks = int(watermark * num_blocks)`，在
`KVCacheManager.__init__` 里算好。它的作用是防抖：不给余量的话，
刚被抢占的请求立刻又被放进来、立刻又抢不到、再被抢占，
形成活锁式抖动。

## 1.6 取舍

**为什么一次分配 + 视图，而不是每层一个张量？**
每层一个张量更直观、也更好调试，但那样 KV cache 会被切碎成几十上百个分配，
CUDA caching allocator 的碎片吃掉的不只是零头，而且睡眠/唤醒、
RDMA 注册（KV connector 要把整块 KV cache 注册成一个 memory region）
都得按张量逐个来。一次分配的代价是布局算术要自己写对 ——
`kv_cache_planning.py` 那 1692 行就是这笔账。

**为什么空闲队列手写链表，而不是 `deque` 或堆？**
`deque` 摘中间 O(n)；堆没法 O(1) 摘任意元素，也没法表达
「队首最该淘汰、队尾尽量留」这种带优先级的顺序。双向链表 + 哨兵
是唯一能同时满足「O(1) 中间摘除」「零额外对象」「顺序可控」的方案。
代价是链表指针和 block 字段耦合，注释里那条「只能被
`FreeKVCacheBlockQueue` 动」的纪律必须守住。

**为什么 block_size 默认 64 而不是 16？**
block 越大，一次分配的粒度越粗、kernel 侧的 block table 越短、
Triton kernel 的 grid 越少；代价是短序列的内部浪费变大、
前缀缓存命中的粒度变粗。vLLM 选了 64，说明它认为
「kernel 效率」比「省下那点内部碎片」更值。
这个结论在**序列普遍很短**（比如全是 200 token 的对话）的场景下会失效 ——
那时把 `block_size` 调小（甚至调回 16）能明显多装几路并发。

**什么时候这套结论不成立？**
混合模型（Mamba + 全 attention）下一个请求同时占多个 KV cache 组，
`num_blocks × block_size` 不再等于 token 容量；
开了 decode context parallel（DCP）时一个 block 覆盖的 token 数要乘 DCP 规模；
`page_size_padded` 非空时 `page_size_bytes` 已经不是
`num_heads × num_states × ...` 的纯乘积。**任何时候都别手算，
读启动日志里那行 `KV cache size` 和 `Maximum concurrency`。**

## 1.7 可带走的产物

### 1.7.1 显存账速查

```
每 token 每层字节 = num_kv_heads × (head_size + head_size_v) × dtype_size
一个 block 字节    = 每 token 每层字节 × 层数 × block_size
block 数           = 可用 KV 显存 / 一个 block 字节      （整除，向下取整）
```

其中 `num_kv_heads = max(1, 总 KV head / TP)`，`head_size_v` 对 MLA 是 0。
`block_size` 默认 64（`vllm/config/cache.py:CacheConfig`）。

### 1.7.2 排查清单

| 症状 | 先看什么 | 锚点 |
| --- | --- | --- |
| 并发上不去 | 启动日志 `KV cache size: N tokens` | `vllm/v1/core/kv_cache_utils.py:update_kv_cache_capacity` |
| KV 显存比预期小 | `Available KV cache memory: X GiB` 那行 | `vllm/v1/worker/gpu_worker.py:determine_available_memory` |
| 抢占频繁 | `Preemptions: N` 与 `KV cache usage: X%` | `vllm/v1/metrics/loggers.py:log` |
| 想定住 block 数做实验 | `--num-gpu-blocks-override` | `vllm/config/cache.py:device_memory_utilization` |
| 想知道每层到底多大 | `page_size_bytes` / `state_content_size_bytes` | `vllm/v1/kv_cache_interface.py:state_content_size_bytes` |
| 混合模型容量算错 | `get_max_concurrency_for_kv_cache_config` | `vllm/v1/core/kv_cache_utils.py:get_max_concurrency_for_kv_cache_config` |

### 1.7.3 源码入口表

| 想弄清 | 从这里进 |
| --- | --- |
| 一层的显存规格 | `vllm/model_executor/layers/attention/attention.py:get_kv_cache_config` |
| 每 token 每层多少字节 | `vllm/v1/kv_cache_interface.py:page_size_bytes` |
| block 数怎么定 | `vllm/v1/core/kv_cache_planning.py:get_kv_cache_configs` |
| 显存怎么落地 | `vllm/v1/worker/utils.py:allocate_kv_cache` |
| block 元数据与空闲队列 | `vllm/v1/core/kv_cache_utils.py:init_none_hash`、`vllm/v1/core/kv_cache_utils.py:FreeKVCacheBlockQueue` |
| 分配 / 释放 | `vllm/v1/core/block_pool.py:get_new_blocks`、`vllm/v1/core/block_pool.py:free_blocks` |
| 调度器侧的入口 | `vllm/v1/core/kv_cache_manager.py:allocate_slots` |
| block table 与 slot mapping | `vllm/v1/worker/gpu/block_table.py:append_block_ids`、`vllm/v1/worker/gpu/block_table.py:_gather_block_tables_kernel` |
| 「显存不够」信号 | `vllm/v1/core/kv_cache_manager.py:available_blocks` |

### 1.7.4 接下来

- **06 章**：[前缀缓存、抢占与换出](./06-前缀缓存与抢占换出.md) ——
  跑完的请求留下的 KV 怎么被后来的请求复用（block 哈希怎么算、命中后引用计数怎么变），
  以及显存被抢光时 vLLM 到底怎么办。
- **07 章**：[模型加载与权重](../../L4-model-execution/learning-path/07-模型加载与权重.md) ——
  回到 L4，看权重是怎么进到显存里的 —— 那是这笔显存账里
  `non_kv_cache_memory` 的主要来源。
