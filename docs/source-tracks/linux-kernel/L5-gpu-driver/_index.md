---
title: "GPU 驱动专题"
description: "一块 GPU 在内核里是什么：PCIe 枚举与 BAR、DRM 框架、显存的分配与页表、命令提交与调度，最后横向看清开源驱动与厂商专有驱动各自的形状。"
cascade:
  categories:
    - GPU 驱动专题
tags:
  - GPU 驱动专题
---

# GPU 驱动专题

一块 GPU 在内核里是什么。

GPU 是内核里最长的一条设备线 —— 比网卡长，比块设备长，比任何一个字符设备都长。
一块卡上同时挂着这些东西：

- **PCIe 资源**：几个 BAR（地址窗口）、一个 ROM BAR（VBIOS）、MSI-X 中断向量；
- **MMIO 寄存器**：几百个 IP block 的寄存器，分布在 BAR 的不同区段里；
- **自己的地址空间与页表**：GPU 有 GPU 虚拟地址，翻译要过 GPU 自己的页表；
- **显存管理器**：VRAM 不够时怎么把数据挪到 GTT 或系统内存；
- **命令提交与调度器**：用户态把活交给 GPU，内核排队列、下命令包、等中断。

这一站把这五件事一条条拆开。顺序是「从外往里」：
先看卡怎么被 PCIe 枚举出来、BAR 怎么映射进内核（G1），
再看所有开源 GPU 驱动共用的那层通用框架 DRM（G2），
然后往里走显存与页表（G3），再往里走命令提交与调度（G4），
最后把镜头拉开，看清楚 amdgpu、NVIDIA 专有驱动、Intel 的两条线各自的形状（G5）。

## 本系列文章

- [G1 GPU 硬件与 PCIe 枚举：BAR、MMIO 与中断](./learning-path/G1-GPU硬件与PCIe枚举-BAR-MMIO与中断.md)
- [G2 DRM 框架：从 /dev/dri 到一次 ioctl](./learning-path/G2-DRM框架-从dev-dri到一次ioctl.md)
- [G3 显存与 GEM：GPU 内存怎么被分配、映射与共享](./learning-path/G3-显存与GEM-GPU内存怎么被分配和共享.md)
- [G4 命令提交与调度：一次 GPU 任务是怎么下发的](./learning-path/G4-命令提交与调度-一次GPU任务是怎么下发的.md)
- [G5 两条 GPU 驱动路线：amdgpu 与 NVIDIA 专有驱动](./learning-path/G5-两条GPU驱动路线-amdgpu与NVIDIA专有驱动.md)
