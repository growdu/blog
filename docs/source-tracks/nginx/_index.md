---
title: "nginx 源码内核"
description: "nginx 源码内核：从编译一棵 nginx 树，到一个请求从 accept 到响应，再到反向代理、负载均衡与缓存，一主线 16 章，每章都给出 nginx 1.31.11 真实源码里的文件、函数与行号。"
cascade:
  categories:
    - nginx 源码内核
tags:
  - nginx 源码内核
---

# nginx 源码内核

从编译一棵 nginx 树，到一个请求从 accept 到响应，再到反向代理、负载均衡与缓存，
一条主线 16 章，每章都给出 nginx 1.31.11 真实源码里的文件、函数与行号。

这条线讲的是**源码**：nginx 到底怎么跑的、为什么这么设计、性能损耗落在哪。

主线是 **16 章**，分 **8 个系列**：每一段读两篇 —— 一篇起步文、一篇进阶文，
读完这一段你就多回答得出一个真问题。

和站上另一条 [DPDK 源码内核](../dpdk/_index.md) 合集**分工不同**：
那条线讲的是**用户态数据面**（网卡、报文、PMD、mempool）；
这条线讲的是**接入层服务器**（进程模型、事件循环、内存池、协议栈与反代）。

> **本线的版本坐标**：主线章节以 **nginx 1.31.11（mainline）** 为准，
> 源码树在 `/work/ai/cwork/nginx`，HEAD 是 `e76b6746c`
> （`git describe` = `release-1.31.10-17-ge76b6746c`）。
> 章节里给出的都是**文件与函数**：正文指到函数名，
> 代码块首的锚注释标行号。
>
> nginx 的 mainline 与 stable 分支行号会差 —— 换分支读之前，
> 先按函数名对一遍，别照抄行号。

## 系列

- [环境与起步](./L1-getting-started/_index.md) —— 这棵树怎么编译、目录怎么分、master 与 worker 怎么分工
- [事件模型](./L2-event-model/_index.md) —— 一个连接进来，事件循环怎么醒、怎么跑、怎么睡
- [内存与缓冲](./L3-memory-and-buffers/_index.md) —— 内存池、slab、buffer 与 chain 为什么存在
- [配置系统](./L4-configuration/_index.md) —— 配置怎么被切成 token、指令怎么合并、location 怎么选中
- [HTTP 协议栈](./L5-http-protocol/_index.md) —— 请求行/头/体怎么解析；HTTP/2 与 HTTP/3 换了哪一层
- [反向代理与负载均衡](./L6-proxy-and-balancing/_index.md) —— upstream 怎么选后端、连接怎么复用、算法怎么挑
- [静态文件与缓存](./L7-static-files-and-cache/_index.md) —— 静态文件怎么送出去、三套缓存各管什么
- [stream 与扩展](./L8-stream-and-extensions/_index.md) —— TCP 代理怎么做、DNS 怎么解析、日志怎么落盘

每段的页面上是**这一系列的两篇主线章节**；这里给的是整条线的总表。

## 主线章节

| 系列 | # | 章节 | 回答什么问题 |
| --- | --- | --- | --- |
| L1 | 01 | [编译与代码地图](./L1-getting-started/learning-path/01-编译与代码地图.md) | 这棵树怎么编译？src/ 下的目录各管什么？ |
| L1 | 02 | [master 与 worker 进程模型](./L1-getting-started/learning-path/02-master与worker进程模型.md) | master 做什么、worker 做什么？reload 为什么能不断服务？ |
| L2 | 03 | [epoll 与事件循环](./L2-event-model/learning-path/03-epoll与事件循环.md) | 事件循环的骨架长什么样？一次 epoll_wait 之后发生了什么？ |
| L2 | 04 | [连接管理](./L2-event-model/learning-path/04-连接管理.md) | 连接是怎么被 accept 出来的？connect 失败之后怎么重连？ |
| L3 | 05 | [内存池与 slab 分配器](./L3-memory-and-buffers/learning-path/05-内存池与slab分配器.md) | 一块内存怎么被切成 pool？slab 怎么在 pool 里分配对象？ |
| L3 | 06 | [buffer 与 chain](./L3-memory-and-buffers/learning-path/06-buffer与chain.md) | buffer 和 chain 各是什么？请求体是怎么被读成一条链的？ |
| L4 | 07 | [指令解析](./L4-configuration/learning-path/07-指令解析.md) | 一个配置文件是怎么被读成指令树的？ |
| L4 | 08 | [server 与 location 的查找](./L4-configuration/learning-path/08-server与location的查找.md) | 一个请求怎么找到该走哪个 server 和 location？ |
| L5 | 09 | [请求解析](./L5-http-protocol/learning-path/09-请求解析.md) | 一个请求从字节到结构体要经过几步？ |
| L5 | 10 | [HTTP/2 与 HTTP/3](./L5-http-protocol/learning-path/10-HTTP2与HTTP3.md) | 多路复用与 QUIC 分别把状态机挪到了哪里？ |
| L6 | 11 | [upstream 与轮询](./L6-proxy-and-balancing/learning-path/11-upstream与轮询.md) | upstream 怎么建起来？轮询怎么挑下一个后端？ |
| L6 | 12 | [连接池与调度算法](./L6-proxy-and-balancing/learning-path/12-连接池与调度算法.md) | keepalive 连接池怎么管？hash 与 least_conn 各按什么挑？ |
| L7 | 13 | [静态文件与 sendfile](./L7-static-files-and-cache/learning-path/13-静态文件与sendfile.md) | 零拷贝到底省了什么？aio 什么时候反而不划算？ |
| L7 | 14 | [文件缓存](./L7-static-files-and-cache/learning-path/14-文件缓存.md) | file cache 与 open file cache 各自缓存的是什么？ |
| L8 | 15 | [stream 代理](./L8-stream-and-extensions/learning-path/15-stream代理.md) | TCP 代理和 HTTP 代理的差别落在哪一层？ |
| L8 | 16 | [DNS、日志与编译期选项](./L8-stream-and-extensions/learning-path/16-DNS日志与编译期选项.md) | 名字怎么解析、日志怎么写、模块是怎么被编译进来的？ |

## 这条线的读法

1. **每一段两篇，先起步后进阶。** 起步文先把这一段的机制讲清楚，
   进阶文把它拆到函数一级。先读起步文，别跳。

2. **章号不是阅读顺序。** `01`–`16` 是**文章身份**。
   **阅读顺序由系列表达**：从 L1 往下走，每段两篇，读完再进下一段。

3. **落点是源码，不是概念。** 读完一章，你应该能打开
   `/work/ai/cwork/nginx` 指出对应的文件与函数。

4. **每一处引用都能当场核对。** 这条线上的引用由
   `tools/check-source-citations.py` 机器核过 —— 正文里的 `path:符号`
   核这个符号在不在文件里，代码块首的 `path:行号` 核行号在范围内、
   代码逐字抄对了。**自己核对一遍**，别信我说的。

5. **参数是机制的投影。** `worker_processes`、`worker_connections`、
   `proxy_buffer_size`、`keepalive` 这些参数在这条线里都能落到具体代码上；
   读源码的时候顺手把参数的落点标出来。

## 参考

- nginx 官方文档：[nginx.org/en/docs](https://nginx.org/en/docs/)
- 源码树：`/work/ai/cwork/nginx`（nginx 1.31.11，mainline）
- nginx 源码镜像：[github.com/nginx/nginx](https://github.com/nginx/nginx)（本线读的是本地那棵树，行号以本地为准）
- 同一层的另一条线：[DPDK 源码内核](../dpdk/_index.md)（网卡与报文那一侧）
