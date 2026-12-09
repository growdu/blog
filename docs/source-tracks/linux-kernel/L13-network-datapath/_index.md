---
title: "网络数据面：netfilter 与流量控制"
description: "一个包在协议栈里被谁拦、被谁整形：netfilter 五个钩子的调用点与优先级、iptables 与 nftables 各自落在内核哪一行、conntrack 状态表怎么挂在钩子上，以及 TC qdisc 怎么排队与限速。"
cascade:
  categories:
    - 网络数据面
tags:
  - 网络数据面
---

# 网络数据面：netfilter 与流量控制

第 09 篇把一次 `sendto` 跟到了网卡，中间在 IP 层留了几个固定位置没有展开。
这一站补上那两个位置：netfilter 在协议栈里写死的五个钩子，以及 TC 在出口
排队与整形的那一层。读懂它们，`iptables`、`nft`、`tc` 的行为就不再是黑盒。

## 本系列文章

- [28 netfilter 钩子与 conntrack](./learning-path/28-netfilter钩子与conntrack.md)
- [29 TC qdisc 与流量整形](./learning-path/29-TC-qdisc与流量整形.md)
