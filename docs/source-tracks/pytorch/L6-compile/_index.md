---
title: "torch.compile"
description: "编译链路的四个站点：PEP 523 帧拦截、字节码到 FX Graph 的捕获、AOTAutograd 联合追踪与切分、Inductor 的代码下沉——以及守卫机制如何让第二次调用快在哪里。"
cascade:
  categories:
    - torch.compile
tags:
  - torch.compile
---

# torch.compile

编译链路的四个站点：PEP 523 帧拦截、字节码到 FX Graph 的捕获、
AOTAutograd 联合追踪与切分、Inductor 的代码下沉——以及守卫
机制如何让第二次调用快在哪里。

这一系列是架构地图横切面「compile」的展开。eager 与 compile
共用同一套 aten 算子语义（[张量与分发](../L2-tensor-dispatch/_index.md)
的位算术、[TensorIterator](../L2-tensor-dispatch/_index.md) 的对齐规则
在图里同样成立），差的是「何时决定用哪个 kernel」——eager 每次调用
问分发器，compile 提前到编译期问一次。这一系列拆的就是那次
「提前的决定」怎么做成。

## 本系列文章

- [torch.compile：一行装饰器的四段旅程](./compile-journey/index.md) —— 起步文：从 PEP 523 拦帧到守卫重放，四段的源码入口与常见现象的出处
- [dynamo：控制流怎么变成图](./control-flow-three-exits/index.md) —— 图里没有 if 也没有 for：常量条件物理跳走、符号条件变守卫、张量条件断图，循环靠物理展开，循环里断图则整帧回退
- [AOTAutograd：存还是重算的最小割](./min-cut-partition/index.md) —— 反向被当场跑一遍录进联合图；存还是重算变成容量网络上的最小割，割集就是保存清单，重算是没被保存的部分自动落在反向侧的后果
- [Inductor：算子怎么拼成 kernel](./fusion-and-triton/index.md) —— 融合是编译期决策：can_fuse 的否定清单、省访存打分与 10 字节阈值、10 轮贪心配对，融合组织进同一个带 mask 的 Triton kernel
