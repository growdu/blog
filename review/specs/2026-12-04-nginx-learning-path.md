# nginx 源码内核 —— 学习路径规格书

- 日期：2026-12-04
- 源码树：`/work/ai/cwork/nginx`
- 版本坐标：**nginx 1.31.11**（mainline），`git describe` = `release-1.31.10-17-ge76b6746c`，HEAD = `e76b6746c`
- 体例参照：`dpdk` 赛道（最近新增的源码内核线）、`postgresql` 赛道的「主线章节 / 其它材料」两段式

---

## 一、为什么要加这条线

站上现在有三条源码内核线，各自讲不同的东西：

| 赛道 | 讲什么 | 源码树 |
| --- | --- | --- |
| `dpdk` | 网卡、报文、用户态数据面 | DPDK 27.03 |
| `postgresql` | 数据库内核：存储、MVCC、执行器 | PostgreSQL 18 |
| `pgvector` | 一个扩展的类型与索引 | pgvector |

**nginx 是空的**。但它是运维里最常被问「它到底怎么干的」的那个进程：

- 「为什么 worker 进程数设成 CPU 核数？」
- 「`proxy_buffer_size` 到底管什么？」
- 「keepalive 到后端和到客户端，是同一个池吗？」
- 「一个慢后端为什么能拖垮整个 nginx？」
- 「`sendfile` 开了就一定快吗？」

这些问题的答案全在源码里，而且 nginx 的源码有一个别的内核没有的**优势**：
它是**单进程事件驱动**的 —— 一条请求从 accept 到响应的全过程，
在两三个文件里就能走完，不像数据库那样散在几十个子系统里。
代价是**抽象层次极高**：一次函数调用可能穿过 event、http、core 三层。

所以这条线要解决的就是**「读得下去」**：
把 nginx 拆成 8 段，每段两篇，一篇讲机制、一篇讲源码落点。

### 与既有赛道的关系

- 与 `dpdk` **不重叠**：dpdk 讲网卡与报文，nginx 讲接入层服务器。
  两者唯一的交集是「都在用户态、都做网络 IO」，但落点完全不同
  （一个在 PMD/网卡描述符，一个在 socket/epoll）。
- 与 `postgresql` **不重叠**：一个是网络服务器，一个是数据库。
- 与 `dataplane`（历史赛道）**不重叠**：`dataplane` 讲 DPDK/VPP 的**应用与运维**，
  `dpdk` 讲 DPDK 的**源码**；nginx 是第三件事。

---

## 二、这条线长什么样

### 2.1 8 个阶段，每段 2 篇

| 阶段 | 目录 | 标题 | 这一段回答什么 |
| --- | --- | --- | --- |
| L1 | `L1-getting-started` | 环境与起步 | 这棵树怎么编译、目录怎么分、master/worker 怎么分工 |
| L2 | `L2-event-model` | 事件模型 | 一个连接进来，事件循环怎么醒、怎么跑、怎么睡 |
| L3 | `L3-memory-and-buffers` | 内存与缓冲 | 内存池、slab、buffer/chain 为什么存在 |
| L4 | `L4-configuration` | 配置系统 | 配置怎么被解析成 token、指令怎么合并、location 怎么选中 |
| L5 | `L5-http-protocol` | HTTP 协议栈 | 请求行/头/体怎么解析；HTTP/2 与 HTTP/3 换了哪一层 |
| L6 | `L6-proxy-and-balancing` | 反向代理与负载均衡 | upstream 怎么选后端、连接怎么复用、算法怎么挑 |
| L7 | `L7-static-files-and-cache` | 静态文件与缓存 | 静态文件怎么送出去、file cache 与 open file cache 干什么 |
| L8 | `L8-stream-and-extensions` | stream 与扩展 | TCP 代理怎么做、DNS 怎么解析、日志怎么落盘 |

### 2.2 16 篇主线文章

| 阶段 | # | 文章 | 落点 |
| --- | --- | --- | --- |
| L1 | 01 | 编译与代码地图 | `auto/configure`、`auto/modules`、`src/` 五层目录 |
| L1 | 02 | master 与 worker 进程模型 | `src/core/nginx.c`、`src/os/unix/ngx_process_cycle.c` |
| L2 | 03 | epoll 与事件循环 | `src/event/ngx_event.c`、`src/event/modules/ngx_epoll_module.c` |
| L2 | 04 | 连接管理 | `src/event/ngx_event_accept.c`、`ngx_event_connect.c` |
| L3 | 05 | 内存池与 slab 分配器 | `src/core/ngx_palloc.c`、`ngx_slab.c` |
| L3 | 06 | buffer 与 chain | `src/core/ngx_buf.c`、`ngx_chain.c` |
| L4 | 07 | 指令解析 | `src/core/ngx_conf_file.c`、`ngx_conf_file.h` |
| L4 | 08 | server 与 location 的查找 | `src/http/ngx_http_core_module.c`、`ngx_http_request.c` |
| L5 | 09 | 请求解析 | `src/http/ngx_http_request.c` |
| L5 | 10 | HTTP/2 与 HTTP/3 | `src/http/v2/ngx_http_v2.c`、`src/http/v3/` |
| L6 | 11 | upstream 与轮询 | `src/http/ngx_http_upstream.c`、`ngx_http_upstream_round_robin.c` |
| L6 | 12 | 连接池与调度算法 | `src/http/modules/ngx_http_upstream_keepalive_module.c` 等 |
| L7 | 13 | 静态文件与 sendfile | `src/http/modules/ngx_http_static_module.c` |
| L7 | 14 | 文件缓存 | `src/http/ngx_http_file_cache.c`、`src/core/ngx_open_file_cache.c` |
| L8 | 15 | stream 代理 | `src/stream/ngx_stream_proxy_module.c` |
| L8 | 16 | DNS、日志与编译期选项 | `src/core/ngx_resolver.c`、`src/core/ngx_log.c` |

### 2.3 读法

1. **先机制、后源码**。每段两篇：第一篇讲清楚「这东西解决什么问题」，
   第二篇才逐函数、逐行号地拆。第二篇默认你已经知道第一篇的落点。
2. **章号是文章身份，不是阅读顺序**。跟 postgresql 那条线一样：
   `01`–`16` 只是编号，**阅读顺序由阶段表达**。
3. **落点是源码，不是概念**。读完一章，你应该能打开
   `/work/ai/cwork/nginx` 指出对应的文件、函数与行号。
4. **每篇至少 20 处 `path:line` 引用**，并且每一处都用
   `tools/check-source-citations.py` 机器核过 —— 文件存在、行号在范围内、
   代码块逐字抄对了。这是这条线的质量闸门。

---

## 三、接线清单

| # | 接线点 | 做什么 |
| --- | --- | --- |
| 1 | `data/learning-path.json` | `tracks` 数组末尾追加 `nginx` 轨道（8 个阶段），note 记一段 |
| 2 | `docs/source-tracks/nginx/_index.md` | 赛道根目录页 |
| 3 | `docs/source-tracks/nginx/L*/_index.md` | 8 个段目录页（各带 `cascade.categories`） |
| 4 | `docs/source-tracks/nginx/L*/learning-path/*.md` | 16 篇文章 |
| 5 | `themes/matery/source/css/tech.css` | `.lane-card--nginx` / `.archive-card--nginx` |
| 6 | `data/journey.json` | `nginx/L1`–`nginx/L8` 归到 `p2`（看见机器） |
| 7 | `agent.md` / `README.md` | 赛道数与阶段数跟着规则表改 |
| 8 | `tests/test_journey_path.py` | 阶段数断言跟着改 |
| 9 | `tools/check-source-citations.py` | 用来核 `nginx` 这条线（工具已存在，参数化 `--source` / `--docs`） |
| 10 | `data/date-overrides.json` | 16 篇文章各一条固化日期（全树篇数因此 +25） |
| 11 | `review/scope/2026-11-14-scope-classification.md` / `review/INDEX.md` | 审校范围记账：全树 736 → 761 篇、桶 1 131 → 140、桶 5 501 → 517、排除清单 235 → 244 |
| 12 | `tests/test_podcast_spec.py` / `publish/spec/08-站点IP骨架.md` / `publish/spec/09-长视频三档.md` | p90 随语料刷新：23,203 → 22,609（**实测值**，篇数变了分位点也跟着移） |
| 13 | `tests/test_nginx_track.py` | 这条线自己的结构守卫：8 段 × 2 篇、体例、引用密度、引用为真 |
| 14 | `_config.yml` | 归档首页 `per_page` 30 → 60：12-04 一天 26 篇把 12-02 的 Ceph 四章挤出首页 |

### 3.1 分类链

每篇文章的分类链是三级，由**目录上的 `_index.md`** 决定，文章自己不带分类：

```
内容库 / nginx 源码内核 / <阶段标题>
```

`docs/source-tracks/_index.md` 给第一级（内容库），
`docs/source-tracks/nginx/_index.md` 给第二级，
`docs/source-tracks/nginx/L*/_index.md` 给第三级。
**这三处 `cascade.categories` 不能写错** —— 写错会把 16 篇文章的分类链洗掉。

---

## 四、验收

- `python3 tools/build-learning-path.py --check` 绿，nginx 一段 16 篇、8 个阶段都非空
- `python3 -m pytest tests/ -q` 绿
- `python3 tools/check-source-citations.py --source /work/ai/cwork/nginx --docs docs/source-tracks/nginx` 退出码 0
- `python3 tools/check-content-contract.py` 绿（16 篇的 `description` 都在 150 字以内）
- `python3 tools/check-internal-links.py --docs-only` 断链数不增加
- `npx hexo generate` 无错；`/learning/nginx/` 页面上 8 个阶段各两篇主线

---

## 五、不在这次范围内

- **HTTP/3 的 QUIC 协议细节**（拥塞控制、0-RTT、QPACK）—— 只讲 nginx 侧怎么接住
- **njs / Lua 动态模块** —— 树里是 `src/http/modules/perl`，动态脚本另开一条
- **与 OpenResty、Tengine 的差异** —— 那是别的树
- **性能调优手册** —— 这条线讲源码，调参是它的下游
