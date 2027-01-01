---
description: "DDP 的三件套：构造期广播权重与切桶、AccumulateGrad 的 post hook 把反向接入集合通信、桶按 pending 计数就绪按序发射——通信与反向的重叠就这么来的。「卡通信还是卡计算」的判据。按本机源码树逐字核验。"
difficulty: 4
---

# DDP：桶、钩子与重叠

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 基于 PyTorch trunk 源码（本机 `/work/ai/cwork/pytorch`，`version.txt` = 2.17.0a0，commit `6dfe25f39f8`，2026-12-04；文中引用的行号与代码块全部按这棵树核验）拆 DDP 三件套：构造期的权重广播与桶划分、挂在 AccumulateGrad 上的 post hook、桶按 pending 计数就绪按序发射——通信与反向计算的重叠机制，以及「卡通信还是卡计算」的判据 | 2026-12-14 |

```python
model = DDP(model.cuda(), device_ids=[rank])
loss = model(x).sum()
loss.backward()        # 反向还没跑完，通信已经开始了
optimizer.step()
```

`backward()` 里同时发生两件事：autograd 引擎在算梯度
（[引擎那篇](../../L3-autograd-engine/engine-backward-execution/index.md)），
NCCL 在**同一时间**把已经算完的桶搬过网卡（[上一篇](./all-reduce-journey/index.md)
的集合通信）。

两者互不阻塞——这就是 DDP 的全部卖点，论文里叫 overlap（重叠）：
计算与通信在同一时间窗里都别闲着。

这篇文章拆它靠哪三个零件：**桶**（把参数打包成批）、**钩子**
（把反向接进集合通信的插头）、**计数器**（决定什么时候发射）。

本文假设你读过本系列前两篇与引擎那篇；不需要分布式训练经验，
DDP（DistributedDataParallel）出现即解释。

---

## 一、构造期：先把所有人变成同一个模型

DDP 构造时干两件事。第一件：**广播权重**——四个进程里的模型
必须从同一份参数出发，否则各算各的。广播按 250 MB 一批搬
（`torch/nn/parallel/distributed.py:broadcast_bucket_size`、调用点
`torch/nn/parallel/distributed.py:_sync_module_states`）：

```python
# torch/nn/parallel/distributed.py:1078-1086
            _sync_module_states(
                module=self.module,
                process_group=self.process_group,
                broadcast_bucket_size=self.broadcast_bucket_size,
                src=0,
                params_and_buffers_to_ignore=self.parameters_to_ignore,
                broadcast_buffers=init_sync_buffers,
            )
```

`src=0`——rank 0 是发件人，其余 rank 是收件人。第二件：**切桶**
（bucket）：按默认 25 MiB 的容量把全部参数打包成若干桶
（`torch/nn/parallel/distributed.py:bucket_cap_mb` 的字段说明），桶内参数
拼成一份扁平缓冲。

为什么切桶而不是逐参数通信？每条集合通信有固定开销（kernel
启动、同步、NCCL 协议头），一个模型动辄上百个参数，逐个
allreduce 光开销就吃掉收益；一把全发又必须等反向**全部**跑完
才开始搬——桶是两者的折中：**攒够 25 MB 就发一批**。

桶的切分顺序暗藏玄机：参数按**模型定义序的反序**装桶——反向
传播里最先就绪的是**最后**的层，反序切桶让「最先算完的梯度」
恰好落在同一个桶里，桶一满就能发。这是 overlap 的前提。

```mermaid
flowchart LR
    A["参数（模型序）"] --> B["反序排列"]
    B --> C["按 25 MiB 切桶<br/>桶 0 = 最后的层"]
    C --> D["桶内拼成扁平缓冲"]
    D --> E["桶 0 反向最先就绪<br/>最早开始通信"]
```

---

## 二、挂钩：AccumulateGrad 的 post hook

桶怎么知道「自己的参数梯度都算完了」？答案挂在[引擎那篇](../../L3-autograd-engine/engine-backward-execution/index.md)
的老地方——AccumulateGrad 的 post hook。

Reducer 构造时给每个参数的累积器挂上回调
（`torch/csrc/distributed/c10d/reducer.cpp:LambdaPostHook`）：

```cpp
// torch/csrc/distributed/c10d/reducer.cpp:184-206
      // The gradient accumulator function is lazily initialized once.
      // Therefore we can use its presence in the autograd graph as
      // evidence that the parameter has participated in an iteration.
      auto grad_accumulator = torch::autograd::impl::grad_accumulator(variable);

#ifndef _WIN32
      using torch::distributed::autograd::ThreadLocalDistAutogradContext;
#endif
      // Hook to execute after the gradient accumulator has executed.
      hooks_.emplace_back(
          grad_accumulator->add_post_hook(std::make_unique<
                                          torch::autograd::utils::
                                              LambdaPostHook>(
              [this, variable_index](
                  const torch::autograd::variable_list& outputs,
                  const torch::autograd::variable_list& /* unused */) {
#ifndef _WIN32
                this->rpc_context_.set(
                    ThreadLocalDistAutogradContext::getContextPtr());
#endif
                this->autograd_hook(variable_index);
                return outputs;
              },
```

[引擎那篇](../../L3-autograd-engine/engine-backward-execution/index.md)
讲过 AccumulateGrad 的 `post_hooks()`：它是回调的合法挂点，DDP
是它最大的用户——每个参数一个 LambdaPostHook，梯度落进
`.grad` 的下一瞬就触发 `autograd_hook(index)`。

hook 本体（`torch/csrc/distributed/c10d/reducer.cpp:autograd_hook` 起）里
第一道门决定了一个著名的开关（`torch/csrc/distributed/c10d/reducer.cpp:expect_autograd_hooks_`）：

```cpp
// torch/csrc/distributed/c10d/reducer.cpp:732-736
  if (!expect_autograd_hooks_) {
    return;
  }
  grad_ready_order_indices_.push_back(static_cast<int64_t>(index));
```

`expect_autograd_hooks_` 在前向时由 `prepare_for_backward` 打开。
它关着的时候 hook 直接返回——这就是 **`no_sync()` 语境**：梯度
只累积在本地，不触发通信，攒几轮再一并同步。梯度累积（gradient
accumulation）的正确姿势就建立在这道门上。

---

## 三、就绪与发射：计数器再次登场

hook 把参数标记为就绪后，检查的是桶级的**未决计数**——与
[引擎那篇](../../L3-autograd-engine/engine-backward-execution/index.md)
GraphTask 的依赖计数同一手法（`torch/csrc/distributed/c10d/reducer.cpp:mark_variable_ready`
节选）：

```cpp
// torch/csrc/distributed/c10d/reducer.cpp:923-964（节选）
void Reducer::mark_variable_ready(size_t variable_index) {
  REDUCER_CHECK(
      variable_index < variable_locators_.size(),
      logger_,
      "Out of range variable index.");
  checkAndRaiseMarkedTwiceError(variable_index);
  perIterationReadyParams_.insert(variable_index);
  backward_stats_[variable_index] =
      current_time_in_nanos() - backward_compute_start_time_;
  // Any time we mark a variable ready (be it in line due to unused parameters,
  // or via an autograd hook), we require a call to the finalize function. If
  // this doesn't happen before the next iteration (or call to
  // `prepare_for_backwards`), we know something is wrong.
  require_finalize_ = true;
  const auto& bucket_index = variable_locators_[variable_index];
  auto& bucket = buckets_[bucket_index.bucket_index];
  set_divide_factor();
  if (bucket.expect_sparse_gradient) {
    mark_variable_ready_sparse(variable_index);
  } else {
    mark_variable_ready_dense(variable_index);
  }
  // TODO(@pietern): Make this work for both CPU/CUDA tensors.
  // When using CPU tensors we don't need to do this.
  // Record event so that we can wait for all of them.
  // auto& event = bucket.events[bucket_index.intra_bucket_index];
  // event.record();
  // Check if this was the final gradient for this bucket.
  if (--bucket.pending == 0) {
    // When batched_grad_copy_ is enabled, flush deferred copies and perform
    // a single div on the flat bucket tensor instead of per-variable ops.
    if (batched_grad_copy_) {
      flush_deferred_copies(bucket, bucket_index.bucket_index);
    }
    mark_bucket_ready(bucket_index.bucket_index);
  }
```

桶内每个参数就绪，`pending` 减一；**减到零，桶发射**。发射的
次序有讲究（`torch/csrc/distributed/c10d/reducer.cpp:mark_bucket_ready`）：

```cpp
// torch/csrc/distributed/c10d/reducer.cpp:1090-1104
void Reducer::mark_bucket_ready(size_t bucket_index) {
  TORCH_INTERNAL_ASSERT(bucket_index >= next_bucket_);
  // Buckets are reduced in sequence. Ignore this bucket if
  // it's not its turn to be reduced.
  if (bucket_index > next_bucket_) {
    return;
  }
  // Keep going, until we either:
  // - have kicked off reduction for all buckets, or
  // - found a bucket that's not yet ready for reduction.
  for (; next_bucket_ < buckets_.size() && buckets_[next_bucket_].pending == 0;
       next_bucket_++) {
    num_buckets_ready_++;
```

`next_bucket_` 是游标：桶**严格按编号顺序**发射——编号 0 的桶
（最后的层）先发。

这个次序约束与 overlap 并不矛盾：发射是**异步投递**
（[上一篇](./all-reduce-journey/index.md)的 `ncclAllReduce` 入队
即返回，跑在通信流上），反向计算在计算流上继续。两条流的分工，
[流那篇](../../L4-cuda-backend/stream-launch-graph/index.md)
已经铺好。

重叠的真相是：**计算流算第 k 层时，通信流在搬第 k+1 层已就绪
的桶**：

```mermaid
flowchart TB
    subgraph C["计算流（autograd 引擎）"]
        C1["算最后一层梯度"] --> C2["算中间层梯度"] --> C3["算首层梯度"]
    end
    subgraph N["通信流（NCCL）"]
        N1["桶 0 allreduce<br/>（最后的层，最先满）"] --> N2["桶 1 allreduce"] --> N3["桶 2 allreduce"]
    end
    C1 -. "桶 0 满" .-> N1
    C2 -. "桶 1 满" .-> N2
    C3 -. "桶 2 满" .-> N3
```

让桶 1 在第 2 ms 就绪，桶 0 到第 6 ms 才就绪。[按桶序发起归约](/labs/pytorch/#buckets)时，桶 1 会在哪一刻发出去？

---

## 四、收尾与判据

最后一个桶发射完，`finalize_backward` 收尾：桶内归约结果除以
world_size（`set_divide_factor` 在第三节的代码里已现过身）、
从扁平桶缓冲拷回各参数的 `.grad`（`gradient_as_bucket_view=True`
时省掉这一步——`.grad` 直接是桶的视图）。至此优化器拿到的梯度
才是四卡一致的。

「卡在通信上还是卡在计算上」有了判据表：

| 症状 | 物理原因 | 旋钮 |
| --- | --- | --- |
| 反向尾部长时间空转（计算等通信） | 桶太大，最后一个桶太晚满 | 调小 `bucket_cap_mb` |
| 通信频繁但每次都小、总带宽利用率低 | 桶太小，固定开销吃收益 | 调大 `bucket_cap_mb` |
| 反向提前结束、通信拖到 step 末尾 | unused 参数让某些桶迟迟不满 | `find_unused_parameters=True` |
| 每 step 梯度悄悄累加、通信没发生 | `no_sync()` 语境（第二节那道门关着） | 进 `no_sync` 后记得出 |

25 MiB 的默认值不是玄学：典型网卡上一条 allreduce 打满带宽需要
若干 MiB 的数据量，25 MB 让单桶的「协议开销 / 有效载荷」比小到
可以忽略，同时桶数还够多、重叠窗口足够大。网络升级（更快的卡间
互联）时它值得重估，但方向永远是「实测反向时间线」，不是猜。

---

## 五、终局时序与速查清单

```mermaid
sequenceDiagram
    participant Py as 用户代码
    participant R as Reducer
    participant A as AccumulateGrad
    participant N as NCCL 通信流
    Py->>R: 前向后 prepare_for_backward（开门）
    Py->>A: backward() 启动
    A->>R: 每个参数算完 → post hook → autograd_hook
    R->>R: pending 减到 0 → mark_bucket_ready
    R->>N: 桶按序 allreduce（异步，通信流）
    Note over A,N: 计算流继续算 → 通信流继续搬
    N->>R: 全部桶完成 → finalize
    R->>Py: .grad 除以 world_size，拷回参数
    Py->>Py: optimizer.step()
```

| 想看什么 | 去哪 |
| --- | --- |
| 初始权重广播（250 MB 分批） | `torch/nn/parallel/distributed.py:_sync_module_states` |
| 广播批次大小 | `torch/nn/parallel/distributed.py:broadcast_bucket_size` |
| 桶容量默认值 25 MiB | `torch/nn/parallel/distributed.py:bucket_cap_mb` |
| post hook 挂上 AccumulateGrad | `torch/csrc/distributed/c10d/reducer.cpp:LambdaPostHook` |
| hook 本体与 no_sync 之门 | `torch/csrc/distributed/c10d/reducer.cpp:autograd_hook` |
| 桶级 pending 计数 | `torch/csrc/distributed/c10d/reducer.cpp:mark_variable_ready` |
| 桶按序发射 | `torch/csrc/distributed/c10d/reducer.cpp:mark_bucket_ready` |

到这一篇，训练里最热的那条路径——**前向、反向、通信、优化器**
——的源码地图就拼齐了：引擎管调度（谁就绪谁跑），分配器管显存
（批发出租），c10d 管集合（会合与归约），DDP 把三者串成一行
`loss.backward()` 里的重叠。

本系列的下一站是推理侧的对偶问题：多卡**推理**怎么协作（张量
并行把一层切开、流水线并行把层串起来——那是并行策略而非集合
通信的故事），本合集后续专章展开。

想把重叠与桶调优放到真实集群上看数据，
[GPU 集群的落地手册](../../../gpu-systems/L6-cluster-scheduling/gpu-cluster-operations-runbook/index.md)
讲的是运行时的实测那一半。
