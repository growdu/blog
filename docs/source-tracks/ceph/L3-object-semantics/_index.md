---
title: "对象语义与客户端"
description: "对象语义之外的两块地基：消息怎么在机器之间跑，客户端库那一侧怎么把一次 API 调用变成 OSD 操作。"
cascade:
  categories:
    - 对象语义与客户端
tags:
  - 对象语义与客户端
---

# 对象语义与客户端

RADOS 的对象语义（omap、快照、xattr、watch/notify）在上一站讲完了。
这一站补上另外两块地基：**消息怎么在机器之间跑**，
以及**客户端库那一侧怎么把一次 API 调用变成一条 OSD 操作**。

## 本系列文章

- [08 RADOS 对象语义：omap、快照、xattr、watch/notify](./learning-path/08-RADOS对象语义.md)
- [09 Messenger：消息怎么在机器之间跑](./learning-path/09-Messenger消息怎么在机器之间跑.md)
- [10 librados：客户端库那一侧](./learning-path/10-librados客户端库那一侧.md)
