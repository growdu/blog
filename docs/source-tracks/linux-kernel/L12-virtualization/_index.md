---
title: "虚拟化：KVM、EPT 与 virtio"
description: "虚拟机里跑一条指令，中间到底发生了什么：KVM 的三个 ioctl 建了什么、vCPU 为什么是一个线程、VM exit 怎么分派、EPT 怎么把 guest 物理地址翻译到宿主，以及 virtio 与 vCPU 调度怎么配合。"
cascade:
  categories:
    - 虚拟化
tags:
  - 虚拟化
---

# 虚拟化：KVM、EPT 与 virtio

虚拟化的主线只有一句话：让 guest 里绝大多数指令直接跑在 CPU 上，只在必须让 hypervisor
介入的时刻退出。这一站顺着一次 VM exit 往下拆：KVM 建了哪些对象、退出原因码怎么分派、
内存虚拟化多了一层什么、设备 I/O 为什么要退回 QEMU。

## 本系列文章

- [25 KVM：一条指令怎么变成 VM exit](./learning-path/25-KVM-一条指令怎么变成VM-exit.md)
- [26 EPT 与内存虚拟化](./learning-path/26-EPT与内存虚拟化.md)
- [27 virtio 与 vCPU：设备与调度](./learning-path/27-virtio与vCPU-设备与调度.md)
