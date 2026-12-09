---
title: "内存回收与 swap"
description: "内存不够了内核怎么办：kswapd 与直接回收怎么分工、LRU 页面怎么老化、匿名页怎么换出换入、真的不够时 OOM killer 怎么选人。三篇连起来是内存子系统的完整兜底路径。"
cascade:
  categories:
    - 内存回收与 swap
tags:
  - 内存回收与 swap
---

# 内存回收与 swap

内存这一站前面已经读过两次，但都只读到「内存怎么被分配」：
第 04 篇讲地址空间、缺页和页分配器，第 18 篇讲 cgroup 怎么给容器一份内存配额。
**分配只是内存的一半** —— 另一半是「用完了怎么办」。

这一站补上那另一半。整条兜底路径分三步，每步一篇：

| 步骤 | 什么时候发生 | 代价 | 哪一篇 |
| --- | --- | --- | --- |
| 回收 | 空闲页低于水位线 | 扫 LRU、丢缓存，必要时卡住业务线程 | 19 |
| swap | 匿名页没有后备文件，回收只能写盘 | 一次 major fault = 一次磁盘读 | 20 |
| OOM | 回收和 swap 都救不回来 | 杀进程 | 21 |

三篇的顺序就是内核的顺序：`shrink_node` 往下走，到 `shrink_folio_list` 换出，
还是不行就 `out_of_memory`。

## 三篇的分工

**19 内存回收**讲的是「内存用了 90% 为什么不是问题」这件事的机制部分。

四条水位线（min / low / high / promo）决定 kswapd 什么时候被叫醒、什么时候肯睡；
kswapd 来不及的时候，**正在分配内存的那个业务线程自己下场回收** ——
这就是「`malloc` 突然变慢」的真正原因。

LRU 的 active / inactive 两条链加 `PG_referenced` 与页表访问位，
构成「两次机会」的老化机制；`shrink_node` → `shrink_lruvec` → `shrink_list` →
`shrink_folio_list` 这条链上每一步负责什么，anon 与 file 各扫多少怎么算。

**20 swap** 接着 19 的终点往下走：第 19 篇的 `shrink_folio_list` 最后调
`folio_alloc_swap`，从那里开始就是 swap 的事。

这篇讲 `swp_entry` 怎么编码进 PTE、swap table 怎么取代老文章里的 XArray swap cache、
`swap_writeout` 怎么攒批提交到块层、`do_swap_page` 换入时走同步还是预读。

zram（块设备那一侧）与 zswap（写路径中间那一层）各自的站位，也在这一篇里。

**21 OOM killer** 讲最后一条路。分配路径在回收彻底失败之后才会叫 OOM killer，
中间有五道「杀了也白杀」的闸；选人靠 `oom_badness` 的算分公式，
`oom_score_adj` 是唯一能表达「谁该背锅」的旋钮。
它也解释了为什么被杀的总不是「最该杀的那个」，以及 dmesg 里那几行日志怎么读。

## 与前面几站的关系

- 第 04 篇（内存管理）讲的是缺页与分配：页从哪来、怎么映射进地址空间。
  这一站讲的是页用完之后往哪去 —— 两篇合起来才是内存子系统的完整闭环。
  04 里提到的 `page allocator` 找不着页时的那条慢路径，正是 19 的起点。
- 第 18 篇（cgroup）讲 `memory.max` 怎么给容器设配额。
  这一站的 21 会告诉你配额超了之后发生什么：memcg OOM 的候选范围只在那个 cgroup 里，
  `memory.oom.group` 还能一次杀一整组。
  `memory.high` 作为软限制，则是把 OOM 提前转成回收的那个旋钮。
- 第 14 篇（信号）讲 SIGKILL 怎么送到进程手上。21 里 OOM killer 干的第一件事就是
  `do_send_sig_info(SIGKILL, ...)`，之后靠 `oom_reaper` 把地址空间拆掉。

## 本系列文章

- [19 内存回收：kswapd、直接回收与 LRU 页面老化](./learning-path/19-内存回收-kswapd直接回收与LRU页面老化.md)
- [20 swap：换出换入怎么落到盘上](./learning-path/20-swap-换出换入怎么落到盘上.md)
- [21 OOM killer：内存不够时内核怎么选人](./learning-path/21-OOM-killer-内存不够时内核怎么选人.md)
