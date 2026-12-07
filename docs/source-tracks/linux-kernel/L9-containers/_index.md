---
title: "容器隔离：namespace 与 cgroup"
description: "容器凭什么看起来像一台独立机器：namespace 怎么给每个容器一套自己的视图（pid/mnt/net/uts/ipc/user/time），cgroup 怎么给每个容器一套配额（cpu/memory/pids/io）；以及两者合起来才是一个容器。"
cascade:
  categories:
    - 容器与隔离
tags:
  - 容器与隔离
---

# 容器隔离：namespace 与 cgroup

容器不是一种新的内核机制。它是**已有的两套内核机制**被拼在一起：

- **namespace** 管「**看得见什么**」—— 给每个容器一套自己的视图；
- **cgroup** 管「**能用多少**」—— 给每个容器一套资源配额。

Docker、podman、containerd 干的活，绝大部分是**把这两套机制按正确的顺序接起来**，
再在上面加一层镜像与网络。所以读懂 namespace 与 cgroup，就读懂了容器的主体。

## 两套机制的分工

| | namespace | cgroup |
| --- | --- | --- |
| 隔离的东西 | **视图**：进程列表、挂载点、网络设备、主机名、IPC、用户 | **资源**：CPU 时间、内存、PID 数量、磁盘 I/O |
| 效果 | 容器里 `ps` 看不到宿主机进程 | 容器吃不到超过配额的 CPU 与内存 |
| 方向 | 进程进入新 namespace = 换一套视角 | 把进程挪进 cgroup = 换一套配额 |
| 谁提供 | `unshare` / `setns` 系统调用 | `cgroup.procs` / `cgroup.subtree_control` 文件 |

一句话：**namespace 让你看不见，cgroup 让你用不完**。

## 为什么必须两套都要

只做 namespace 不做 cgroup：容器里的进程能看见自己的世界，
但它能把宿主机 CPU 吃光 —— 因为它和宿主机进程在**同一个调度器**里、
在**同一批物理页**上。

只做 cgroup 不做 namespace：容器资源被限住了，
但它还能看见宿主机上所有的进程和文件 —— 隔离形同虚设。

所以容器 = namespace（视野）+ cgroup（配额）+ 少量胶水（文件系统、镜像层）。

## 与前面几站的关系

- 第 13 篇（中断）解释了**一个 CPU 核上多个容器怎么共存** —— 靠调度器，
  而调度器看到的是**全部进程**（PID namespace 不影响内核调度）。
- 第 14 篇（信号）解释了**容器里 `kill` 别人为什么打错进程** ——
  PID namespace 把 PID 重新编号了。
- 第 16 篇（事件机制）解释了 `timerfd` 在容器里为什么按容器的时钟走 ——
  time namespace 只影响 `CLOCK_MONOTONIC` 的视图。

## 本系列文章

- [17 namespace：容器怎么给自己一套视图](./learning-path/17-namespace-容器怎么给自己一套视图.md)
- [18 cgroup：容器怎么给自己一套配额](./learning-path/18-cgroup-容器怎么给自己一套配额.md)
