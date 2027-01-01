---
description: "沿一次 4 卡 all_reduce 拆集合通信全链：rendezvous 会合、Store 公告板、Python 侧的翻译层、ProcessGroupNCCL 的十步、ncclAllReduce 的树外边界——async_op 与流、DDP 的接入点各在哪。按本机源码树逐字核验。"
difficulty: 3
---

# all_reduce：一次集合通信的完整旅程

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 基于 PyTorch trunk 源码（本机 `/work/ai/cwork/pytorch`，`version.txt` = 2.17.0a0，commit `6dfe25f39f8`，2026-12-04；文中引用的行号与代码块全部按这棵树核验）拆一次 4 卡 all_reduce：init_process_group 的 rendezvous 会合、Store 公告板、Python 侧的翻译层、ProcessGroupNCCL 的完整十步、ncclAllReduce 调用边界与 async_op 的流语义 | 2026-12-14 |

```python
import torch.distributed as dist
dist.init_process_group(backend="nccl")     # 4 卡，rank 0..3
t = torch.ones(1, device="cuda") * (rank + 1)
dist.all_reduce(t)                          # SUM
# 每张卡的 t 都变成 10
```

五行代码跑完，四张卡各自手里的 `t` 全部变成 10——1+2+3+4。
[架构地图](../../L1-overview/pytorch-architecture-map/index.md)
4.7 节引过 `ProcessGroup` 基类的那段注释：集合通信定义在基类，
实现在子类，I/O 跑在自己的线程池里。这篇文章把 4.7 节悬着的问题
接住。

**进程之间互不知道对方的地址，集合是怎么凑齐人的？**
**`dist.all_reduce` 一行从 Python 到 NCCL kernel 要过几道手？**
以及老朋友 `async_op` 与流是什么关系。

本文假设你读过本系列前四篇；知道 rank（进程编号）与
world_size（进程总数）是什么即可，其余概念出现即解释。

---

## 一、集合通信：全员参与的对称操作

集合通信（collective）与点到点通信（send/recv）的分野在于
**参与方式**：send 是两个人的事，collective 是全员的事——
每个 rank 都必须调同一个函数，少一个就全员干等。`all_reduce`
是最常用的一种：所有 rank 各出一份数据，按约定算子（SUM/AVG/MAX…）
归约，**结果每个 rank 都拿到一份**。

三要素在 `init_process_group` 时确定：

| 要素 | 是什么 | 例 |
| --- | --- | --- |
| rank | 本进程在组内的编号 | 0..3 |
| world_size | 组内进程总数 | 4 |
| backend | 集合通信的实现 | nccl（GPU）/ gloo（CPU） |

```mermaid
flowchart LR
    R0["rank 0<br/>t = 1"] --> X["all_reduce(SUM)"]
    R1["rank 1<br/>t = 2"] --> X
    R2["rank 2<br/>t = 3"] --> X
    R3["rank 3<br/>t = 4"] --> X
    X --> O0["rank 0: t = 10"]
    X --> O1["rank 1: t = 10"]
    X --> O2["rank 2: t = 10"]
    X --> O3["rank 3: t = 10"]
```

---

## 二、进门：rendezvous 与公告板

四张卡上的四个进程启动时互相不知道对方在哪。`init_process_group`
（`torch/distributed/distributed_c10d.py:init_process_group`）的第一件事是
**会合（rendezvous）**。

`init_method="env://"` 的意思是从环境变量（`MASTER_ADDR`/`MASTER_PORT`）
找一个约定的会合点。

会合点的实现是一个 **Store**——进程间共享的键值公告板：

```python
# torch/distributed/distributed_c10d.py:2504-2513
            else:
                rendezvous_iterator = rendezvous(
                    not_none(init_method), rank, world_size, timeout=timeout
                )
                store, rank, world_size = next(rendezvous_iterator)
                store.set_timeout(timeout)

            # Use a PrefixStore to avoid accidental overrides of keys used by
            # different systems (e.g. RPC) in case the store is multi-tenant.
            store = PrefixStore("default_pg", store)
```

两个细节：`rendezvous()` 返回的 `store, rank, world_size` 是
三件套——公告板、本进程经公告板确认后的最终编号、全组人数
（写死在环境变量里的数字只是申报，所有人一致才生效）；
`PrefixStore` 给公告板加命名空间前缀，防止多个系统共用一块
公告板时互相覆盖键名。

公告板在会合阶段干两件事：各 rank 报到（确认人齐）、各 rank
交换自己的 NCCL 通信地址——NCCL communicator 建立时进程间要
互传握手信息，传的通道就是这块公告板。人齐、地址互换之后，
ProcessGroup 才算建成，之后的**数据**通信不再走公告板
（公告板只搬元数据，搬不动 GB 级的张量）。

```mermaid
sequenceDiagram
    participant R0 as rank 0
    participant St as Store（公告板）
    participant R1 as rank 1..3
    R0->>St: 起在 MASTER_PORT
    R1->>St: 按 env:// 报到
    St-->>R1: rank=1, world_size=4 确认
    R0->>St: 写下自己的 NCCL 地址
    R1->>St: 读走 rank 0 的地址
    Note over R0,R1: NCCL communicator 建成<br/>之后的张量走 NCCL 不走公告板
```

---

## 三、Python 侧：all_reduce 是一层翻译

`dist.all_reduce`（`torch/distributed/distributed_c10d.py:all_reduce`
的重载实现）的正文只有一层翻译——参数检查、装 options、找到
ProcessGroup、调用它的 C++ 方法（
节选）：

```python
# torch/distributed/distributed_c10d.py:3940-3975（节选）
    _check_single_tensor(tensor, "tensor")
    if _rank_not_in_group(group):
        _warn_not_in_group("all_reduce")
        return None
    if tensor.is_complex():
        if not supports_complex(op):
            raise ValueError(f"all_reduce does not support {op} on complex tensors")
        tensor = torch.view_as_real(tensor)
    opts = AllreduceOptions()
    opts.reduceOp = op
    opts.asyncOp = async_op
    opts.config = config
    if group is None:
        group = _get_default_group()
    if group in _world.pg_coalesce_state:
        coll = _CollOp(all_reduce, tensor, None, op, None, config=config)
        _world.pg_coalesce_state[group].append(coll)
        if async_op:
            return _IllegalWork()
        else:
            return None
    work = group.allreduce([tensor], opts)
    if async_op:
        return work
    elif (
        work is not None
    ):  # Backward compatible with backends that don't sync at CPP level
        work.wait()
    # Otherwise, the backend has sync'ed at CPP level
    return None
```

两个分支各有讲究。**组过滤**：`group is None` 时落到默认组
（`_get_default_group`，`torch/distributed/distributed_c10d.py:_get_default_group`）——
多训练共存时各自建组，互不串台。

**async_op**：`True` 返回 work 句柄由你择机 `wait()`；`False`
当场 `work.wait()`——「同步」不是后端真同步，是 Python 侧替你等
（注释承认了例外：有的后端在 C++ 层就同步完了）。

这与[流那篇](../../L4-cuda-backend/stream-launch-graph/index.md)的
结论一脉相承：**异步是常态，同步是调用方的一个决定**。

还有个容易忽略的分支：`pg_coalesce_state` 非空时（上层正在
批量合并集合调用），单次 all_reduce 只是**被记进队列**而不发射
——攒一批一次发，省每条的固定开销。

---

## 四、C++ 侧：ProcessGroupNCCL 的十步

`group.allreduce` 按 backend 分派到 NCCL 实现。整个函数十步
走完（`torch/csrc/distributed/c10d/nccl2/ProcessGroupNCCL.cpp:all_reduce`）：

```cpp
// torch/csrc/distributed/c10d/nccl2/ProcessGroupNCCL.cpp:1073-1116
c10::intrusive_ptr<WorkNCCL> ProcessGroupNCCL::all_reduce(
    at::Tensor& tensor,
    const ::c10d::ReduceOp& op,
    bool async_op,
    std::chrono::milliseconds timeout,
    const MaterializedCollectiveConfig& native_config) {
  checkInitialized();
  checkAndAbortIfTimedOutOrError();
  ensureTensorContiguous(tensor);
  checkTensorDevice(tensor);

  TracingGuard tracingGuard(
      name_, comm_size_, "all_reduce", rank_, sequence_number_, tensor, tensor);

  c10::cuda::CUDAGuard device_guard(device_);
  cudaStream_t stream = getOperationStream(async_op);
  auto work = async_op ? createWork(stream, timeout, tensor)
                       : createWork(stream, timeout);

  // Record start event before NCCL operation
  work->recordStart("all_reduce", tensor);

  const auto dataType = getNcclDataType(tensor);
  waitForNcclOperation(
      nccl_api_->allReduce(
          tensor.data_ptr(),
          tensor.data_ptr(), // In-place operation
          tensor.numel(),
          dataType,
          getNcclReduceOp(op, nccl_comm_, tensor),
          nccl_comm_,
          stream,
          native_config),
      timeout,
      "NCCL AllReduce failed");

  // Record end event after NCCL operation
  work->recordEnd();

  // Enqueue the work after events have been recorded
  enqueueWork(work, stream);

  return work;
}
```

十步里四个值得停下的：

1. **`getOperationStream`**：集合通信跑在**自己的流**上，不占
   计算流——NCCL 的通信 kernel 与你的计算 kernel 并行排队
   （overlap 的物理基础：梯度通信与下一步前向同时跑）；
2. **`createWork` + `recordStart`/`recordEnd`**：work 是异步句柄，
   前后各插一个事件——就是[流那篇](../../L4-cuda-backend/stream-launch-graph/index.md)
   第三节的事件门禁，这次用来量通信耗时；
3. **两个 `data_ptr()`**：收发同一个缓冲——all_reduce 天然就地
   （in-place），`t` 被原地改成归约结果；
4. **`nccl_api_->allReduce(...)`**：树的边界。这层薄封装最终调
   NCCL 库的 `ncclAllReduce`（`torch/csrc/distributed/c10d/nccl2/NcclApi.cpp:allReduce`）：

```cpp
// torch/csrc/distributed/c10d/nccl2/NcclApi.cpp:402
  return ncclAllReduce(sendbuff, recvbuff, count, datatype, op, comm, stream);
```

跨过这一行就是 NCCL 库的地盘：ring 还是 tree、怎么分块、
NVLS 用不用，全是库内部的事，PyTorch 的源码树里找不到答案
（可调的口子是 `NCCL_ALGO` 等环境变量）。读 PyTorch 分布式源码
的正确预期：**这棵树管「组织与调度」，算法在库里有它的另一棵树**。

```mermaid
flowchart LR
    A["dist.all_reduce(t)"] --> B["翻译层<br/>checks + opts + 默认组"]
    B --> C["group.allreduce"]
    C --> D["ProcessGroupNCCL::all_reduce<br/>十步：流、work、事件"]
    D --> E["ncclAllReduce<br/>树的边界"]
    E --> F["NCCL 库内部<br/>ring / tree / NVLS"]
    F --> G["每张卡的 t = 10"]
```

---

## 五、终局时序与速查清单

四行代码从头到尾：

```mermaid
sequenceDiagram
    participant Py as 用户代码
    participant T as 翻译层（Python）
    participant P as ProcessGroupNCCL
    participant N as NCCL 库
    participant S as Store
    Py->>S: init_process_group：rendezvous 报到
    S-->>P: 人齐、地址互换，communicator 建成
    Py->>T: all_reduce(t)
    T->>P: group.allreduce（装 opts）
    P->>N: ncclAllReduce（in-place，专用流）
    N-->>P: 入队即返回，work 挂事件
    P-->>T: work 句柄
    T->>T: async_op=False → work.wait()
    Note over N: ring/tree 归约在库内完成
    Note over Py: 四张卡的 t 都 = 10
```

| 想看什么 | 去哪 |
| --- | --- |
| init_process_group 入口 | `torch/distributed/distributed_c10d.py:init_process_group` |
| rendezvous 三件套 | `torch/distributed/distributed_c10d.py:rendezvous` |
| 公告板的命名空间 | `torch/distributed/distributed_c10d.py:PrefixStore` |
| 默认组的取法 | `torch/distributed/distributed_c10d.py:_get_default_group` |
| all_reduce 翻译层 | `torch/distributed/distributed_c10d.py:all_reduce`（`group.allreduce`） |
| NCCL 十步 | `torch/csrc/distributed/c10d/nccl2/ProcessGroupNCCL.cpp:all_reduce` |
| ncclAllReduce 调用边界 | `torch/csrc/distributed/c10d/nccl2/NcclApi.cpp:allReduce` |
| ProcessGroup 基类的异步约定 | [架构地图](../../L1-overview/pytorch-architecture-map/index.md) 4.7 节引文 |

这篇立起了分布式的骨架：**会合靠公告板，数据走 NCCL，
异步靠 work**。

三块地基本铺完，下一篇沿着最大的消费者往下钻：**DDP**——它在
[autograd 引擎](../../L3-autograd-engine/engine-backward-execution/index.md)
的 AccumulateGrad 上挂了 post hook（反向拿到梯度就触发
allreduce），把参数切成桶、把通信与反向计算叠在一起。

训练「卡在通信上」还是「卡在计算上」的判据，要从那个 hook 的
排队规则里找。本系列后续专章拆它。

想在硬件侧看通信本身（NCCL 的 ring 怎么在真实集群上跑、
NCCL 日志怎么读、卡怎么排拓扑），
[GPU 集群的落地手册](../../../gpu-systems/L6-cluster-scheduling/gpu-cluster-operations-runbook/index.md)
讲的是运行时的那一半。
