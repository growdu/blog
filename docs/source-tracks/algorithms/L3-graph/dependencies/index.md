---
date: 2026-12-29 18:53:01
author: growdu
categories:
  - 数据结构与算法
tags:
  - 数据结构与算法
  - 哈希表与图搜索
description: "用模块编译顺序理解有向图、深度优先搜索、回溯与环检测。"
---

# 构建依赖图里，遇见两次就是环吗？

构建 App 需要 UI 和 API，两个模块都要 Core。第二次读到 Core，要不要报循环依赖？打开[深度优先搜索](/labs/algorithms/#dfs)，在「共享依赖」与「循环依赖」之间切换。两幅图只差一条边。

## 一、先把箭头方向说清楚

每个模块是一个顶点。这里 A → B 表示 A 要等 B 做完。把每个模块直接依赖的对象列出来，就得到邻接表。若项目有一万个模块，平均只依赖三个模块，这张表只需记录约三万条边。用邻接矩阵要预留一亿个格子，即使绝大多数为空。

```python
deps = {"App": ["UI", "API"], "UI": ["Core"],
        "API": ["Core"], "Core": []}
active, done, order = set(), set(), []

def build(u):
    if u in active:
        raise ValueError("循环依赖", u)
    if u in done:
        return
    active.add(u)
    for v in deps[u]:
        build(v)
    active.remove(u)
    done.add(u)
    order.append(u)

build("App")
print(order)
```

## 二、一条路走到头，再返回

App 先等 UI，UI 等 Core。走到 Core 才发现它没有前置任务，于是先完成 Core，再回到 UI。这一步叫回溯。走另一条分支时，API 再次依赖 Core，但它已经完工。最终顺序是 Core、UI、API、App。图中两个父节点共享同一个子节点，普通树就无法直接表达这种共享。

现在把 Core 的依赖改成 UI。调用栈里还挂着 UI，Core 又要等 UI，构建无法继续。**灰色代表还没返回，绿色代表已经完成**。只用一个 visited 集合会混淆这两种情况。按本文的依赖箭头，退出时直接追加就是可执行顺序。若箭头改成从前置任务指向后续任务，退出顺序还要反转。

## 三、为什么上一节用了队列？

[广度优先搜索](/labs/algorithms/#bfs)按距离一层层找，适合求无权图最少边数。这里关心的是沿依赖链回到哪个祖先，DFS 的调用栈正好记录这条路径。两者遍历邻接表都只需 O(V + E) 时间。工程中还要考虑深链触发递归深度限制，可以显式保存每一层的模块和下一个待检查的邻居。
