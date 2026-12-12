---
title: "Linux 源码"
description: "Linux 源码 合集：13 个系列，由浅入深。"
cascade:
  categories:
    - Linux 源码
tags:
  - Linux 源码
---

# Linux 源码

Linux 源码 合集：13 个系列，由浅入深。

Linux 内核是所有「系统级」知识的交汇点：进程怎么被调度、内存怎么被管住、
文件怎么落到盘上、系统调用怎么进内核 —— 这四件事在同一个代码树里，
而且这棵树是**全宇宙最被阅读过的 C 代码**。

这条线按「**先看全景，再跟一条链路**」的顺序走：先把内核的分层和代码地图摸清楚，
然后跟着一次 `write` 从用户态一路走到盘上，再一层层往下拆。

最后两个系列往下再走一层，走到**硬件**那一侧：内核怎么跟设备说话
（模块机制与设备模型），以及这条路上最长的一条分支 —— **GPU 驱动**。

第六系列 `L6` 把**主线**的前半程补完：前面几站读的是内核各部分怎么工作，
这一站把它们接起来 —— 数据从用户态到设备的全程。
存储那条路（VFS → 页缓存与回写 → 块层）与网络那条路（socket → TCP/IP → 设备）
并排放着看：同一个骨架，不同的子系统。

第七系列 `L7` 收掉主线的最后三章（内核工程实践）：**并发与锁**（内核里的几十种锁怎么选）、
**观测与调试**（perf、ftrace、bpftrace、crash、eBPF）、
**现代内核的变化**（Rust、io_uring、RISC-V 与多架构）。
读完这一站，主线里「怎么并发地工作、怎么把它观测出来、
以及内核这十几年换掉了什么」这三块也齐了。

第八系列 `L8` 读**内核被打断**的那半边：前面十二章都是内核**主动**发生的事
（系统调用、缺页、调度），这一站读**被动**发生的四种 —— 硬件中断怎么进内核、
信号怎么送到进程手上、时钟与定时器怎么安排「过一会儿」、`epoll` 怎么把一堆 fd 攒起来等。
四种打断最后收敛到同一件事：**让某个任务停下，换另一个上**。

第九系列 `L9` 往外扩一层，看**容器**怎么拼出来：namespace 管「看得见什么」，
cgroup 管「能用多少」，两者合起来才让一个容器看起来像一台独立机器。

第十系列 `L10` 接着第 04 篇往下走，读**内存不够之后**发生的事：
水位线与 kswapd 怎么决定什么时候回收、LRU 怎么把页老化、匿名页怎么被换到 swap 上、
回收也救不回来时 OOM killer 怎么选人。线上「内存涨了」「被 OOM 了」都落在这三章。

第十一系列 `L11` 读**安全检查**这一层：一次系统调用怎么被 LSM 拦一道、
SELinux 怎么用标签与策略做强制访问控制、内核里的密钥、加密 API 与 audit 各自站在哪。
容器与云上的隔离底座在这里。

第十二系列 `L12` 读**虚拟化**：KVM 怎么把一条指令变成 VM exit、EPT 怎么把 guest 的
物理地址落到 host 的物理页、virtio 与 vCPU 怎么让一台虚拟机既快又省。

第十三系列 `L13` 回到网络这一侧，把第 09 篇没往下讲的那层补完：
一个包怎么穿过 netfilter 的五个钩子与 conntrack、TC 的 qdisc 怎么排队与整形、
socket 缓冲区与收发路径上哪些旋钮真的有用。

> 站里另有一条「[Linux 与网络](/categories/PostgreSQL%20%E6%BA%90%E7%A0%81%E5%86%85%E6%A0%B8/)」专题线，讲的是**怎么用**
> （命令、内存工具、网络协议、抓包、内核模块怎么写）。
> 那条线是「用」，这条线是「读懂它为什么这样表现」—— 两条互补，不重复。

## 路线图

- [Linux 源码学习之路：一张全景图 + 30 章路线](L1-getting-started/linux源码学习之路.md)

## 版本说明

本文基于 Linux `v7.4.0-rc3`（`git describe` 为 `v7.4-rc3-149-g666539eecdf4`）。
内核半年一个大版本，目录结构和内部 API 都会动；引用具体文件时，
请以你手上那棵树的 `git describe` 为准 —— 本文末尾有一张
「老文章会踩空的地方」对照表。

驱动与 GPU 这两个系列的文章同样基于 `v7.4.0-rc3`，行号与上面几篇**同源**，
可以对着同一棵树读。文件与 I/O（L6）、内核工程实践（L7）两站也一样，
后面四站（L10–L13）同样锚在这一棵树上。核对方式是：

```bash
python3 tools/check-source-citations.py \
    --source /work/ai/cwork/linux-v7.4-rc3 \
    --docs docs/source-tracks/linux-kernel --kernel-tree
```

## 系列

- [起步与全景](./L1-getting-started/_index.md)
- [架构与数据路径](./L2-architecture/_index.md)
- [进程与内存](./L3-process-memory/_index.md)
- [驱动模块与设备模型](./L4-driver-modules/_index.md)
- [GPU 驱动专题](./L5-gpu-driver/_index.md)
- [文件与 I/O](./L6-file-io/_index.md)
- [内核工程实践](./L7-engineering-practice/_index.md)
- [中断、信号与事件机制](./L8-interrupts-signals-events/_index.md)
- [容器隔离：namespace 与 cgroup](./L9-containers/_index.md)
- [内存回收与 swap](./L10-memory-reclaim/_index.md)
- [内核安全：LSM、SELinux 与密钥](./L11-security/_index.md)
- [虚拟化：KVM 与 virtio](./L12-virtualization/_index.md)
- [网络数据面：netfilter、TC 与 socket 调优](./L13-network-datapath/_index.md)
