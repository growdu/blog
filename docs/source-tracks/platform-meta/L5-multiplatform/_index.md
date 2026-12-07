---
title: "多平台分发"
description: "同一份内容怎么发到公众号、头条号、抖音、视频号、B 站，各平台各有什么规矩，以及人和自动化在哪里交接。"
cascade:
  categories:
    - 多平台分发
tags:
  - 多平台分发
---

# 多平台分发

同一份内容怎么发到公众号、头条号、抖音、视频号、B 站，
各平台各有什么规矩，以及人和自动化在哪里交接。

同一个内容单元，发到五个平台，
每个平台的形态、限额、自动化程度都不一样。

这一系列讲三件事：

- 怎么把这些差异**从代码里抽出来变成数据**；
- 怎么保证「重复跑一遍不会发两遍」；
- 以及自动化**停在哪**，为什么停在那儿。

## 本系列文章

- [一份声明顶掉五套 if-else](./capability-model-and-publishing-pipeline.md) —
  平台能力模型、发布清单、四层幂等键、调度器为什么故意停在半路，
  以及这套数据今天哪里还跟现实对不上
- [草稿箱是闸门，不是失败](./draft-box-and-browser-publisher.md) —
  为什么「填表」与「发表」必须分成两步，主题白名单怎么管住草稿箱，
  浏览器投稿的选择器为什么是数据，登录态为什么必须由人扫码

## 相关

- [内容单元与内容契约](../L2-content-model/content-unit-and-contract.md) — 分发链路的输入长什么样
- [一个仓库，三条产线](../L1-platform-overview/one-repo-three-pipelines.md) — 三条产线里最年轻的一条
- [期号页与审校闭环](../L6-video-line/episode-page-and-review-loop.md) —
  视频线那一侧的对应机制
