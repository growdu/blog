---
description: "RADOS 只提供对象、原子写、快照和 omap。本章按 v22 源码拆开 CephFS 与 RGW 在上面加的两套系统：CephFS 的目录树、权限、capability 与 MDS 事务日志，RGW 的 S3 协议、桶索引与对象版本，以及元数据落在哪个池、日志怎么保证崩溃一致。"
---

# CephFS 与 RGW：RADOS 之上加了什么

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿：MDS 的角色与元数据池、目录树到 RADOS 对象的映射（`.inode` 对象、dirfrag 的 omap、file_layout 布局）、Journaler 日志与崩溃重放、MDSTable 复制表的 PREPARE/COMMIT/ROLLBACK、FSMap 的角色状态机与 standby-replay、capability 与 lease、`.snap` 客户端合成目录；RGW 的 beast 协程模型与旧 pthread 模型、zone/zonegroup/period 与 `.rgw.*` 池、S3/Swift 请求到 librados 的落点、桶索引 `.dir.<id>` 对象与 `cls_rgw` 的 prepare/complete 事务；末尾给 CephFS 与 RGW 的对照表和一份 v22 对照表。 | 2026-11-30 |

> 目标：讲清楚 RADOS 之上那两个系统各自加了什么、为什么必须加在 RADOS 上，
> 并且把每一条结论钉到 v22 源码的具体行号上。
>
> 前十章讲的都是 RADOS 这一层：对象怎么写、PG 怎么复制、蓝盘怎么存。
> 这一章往上走一层，看两个真正把 RADOS 当地基用的系统。
>
> **CephFS** 是文件存储。它加的是一棵目录树、一套权限模型、一套
> 「谁能在什么范围内读写」的授权机制，以及一个把元数据变更变成可重放日志的
> 事务层。文件数据本身不进 MDS，MDS 只管名字和元数据。
>
> **RGW** 是对象存储。它加的是 S3/Swift 协议、一套桶索引、一套对象版本
> 和多站点同步。RGW 没有单点，它的元数据被摊成一堆对象放在不同的池里。
>
> 读完你应该能回答：
> 1. MDS 自己的元数据放在哪个池？为什么它不能放在数据池里？
> 2. 一个目录在 RADOS 里到底对应几个对象？目录项存在哪？
> 3. MDS 的日志是什么格式的？它也是 RADOS 对象吗？崩溃后怎么重放？
> 4. standby-replay 是怎么防止两个 MDS 同时当 active 的？
> 5. capability 是什么？它存在客户端还是服务端？
> 6. `.snap` 目录是 RADOS 快照吗？它为什么能「看起来」是个目录？
> 7. RGW 的一个 PUT 请求，经过哪几层才落到 librados？
> 8. 桶索引对象叫什么名字？为什么索引更新要走 prepare/complete 两步？

本文所有行号基于 `/work/cwork/ceph`（`v22.0.0` 标签，
commit `90b50e9b879`，2026-10-28）。

## 11.1 先看全景

### 11.1.1 两个系统的共同点与分界线

CephFS 和 RGW 都把 RADOS 当成唯一的存储后端，但用它的方式完全不同。
CephFS 把 RADOS 当成一个**只支持单对象原子写**的文件系统来用，
自己叠了一层树形命名空间和事务日志。RGW 把 RADOS 当成一个
**键值 + 对象类**的存储来用，自己叠了一层桶索引和 HTTP 协议。

```mermaid
flowchart TD
  K[内核客户端] --> M[MDS]
  F[ceph-fuse] --> M
  S[S3/Swift 客户端] --> R[RGW]
  M --> L[librados]
  R --> L
  L --> O[OSD]
  O --> B[BlueStore]
```

三条关键点：

- **两个系统都不直接碰 OSD。** CephFS 的 MDS 用 `Objecter`
  （`src/mds/MDSRank.h:MDSRank`），RGW 用 `librados` 的 `IoCtx`。
  OSD 那侧的语义对它们是黑盒。
- **两个系统都需要自己解决「多对象一致性」。** RADOS 只保证单对象原子写，
  跨对象要么用对象类（RGW 走这条路），要么用日志 + 单点提交（CephFS 走这条路）。
- **两个系统的元数据都不跟用户数据放一个池。** CephFS 有专门的 metadata pool，
  RGW 有 `meta` / `control` / `index` 一堆 `.rgw.*` 池。

### 11.1.2 本章要拆的十一件事

| # | 问题 | 落在哪一节 |
| --- | --- | --- |
| 1 | MDS 自己用不用 librados，元数据在哪个池 | [11.2](#112-cephfs-mds-是什么角色) |
| 2 | 目录树怎么变成 RADOS 对象 | [11.3](#113-目录树怎么变成-rados-对象) |
| 3 | MDS 的事务与持久化 | [11.4](#114-事务与持久化mds-的日志) |
| 4 | 多活与脑裂怎么防 | [11.5](#115-多活与脑裂) |
| 5 | 客户端协议、capability、lease | [11.6](#116-客户端协议) |
| 6 | `.snap` 快照语义 | [11.7](#117-快照snap-目录) |
| 7 | RGW 的进程与线程模型 | [11.8](#118-rgw长什么样) |
| 8 | S3/Swift 请求怎么落到 RADOS | [11.9](#119-一个-s3-请求怎么落到-rados) |
| 9 | 桶和对象的元数据放在哪 | [11.10](#1110-桶与对象元数据在-rados-里的位置) |
| 10 | RGW 的一致性靠什么 | [11.11](#1111-rgw-的一致性模型) |
| 11 | CephFS 与 RGW 的分工对照 | [11.12](#1112-cephfs-与-rgw-对照表) |

## 11.2 CephFS：MDS 是什么角色

### 11.2.1 MDS 自己也用 RADOS

MDS 不是「RADOS 之外」的组件，它是 RADOS 的一个消费者。
`MDSRank` 持有一个 `Objecter`（`src/mds/MDSRank.h:MDSRank`），
这个 `Objecter` 就是 Ceph 自己的 RADOS 客户端库，和 OSD 说话的那一层。

`MDSRank` 构造函数里对它的配置很能说明 MDS 的角色定位
（`src/mds/MDSRank.cc:init`）：

```cpp
  objecter->unset_honor_pool_full();
  // Clients must direct ops to the source of a pool migration
  objecter->set_honor_pool_migration();
```

`unset_honor_pool_full()` 表示 MDS 不因为池满就拒绝服务，
因为它是元数据的唯一权威，池满了也得接着写。

### 11.2.2 元数据池与数据池

CephFS 的每个文件系统有两个池角色。定义在 `MDSMap` 里
（`src/mds/MDSMap.h:MDSMap`）：

```cpp
  int64_t metadata_pool = -1;       // where fs metadata objects go
```

`MDSMap::get_metadata_pool()` 就是它的取值口（`src/mds/MDSMap.h:get_metadata_pool`），
`is_data_pool()` 判定一个池是不是数据池（`src/mds/MDSMap.h:pool_in_use`）：

```cpp
    return get_enabled() && (is_data_pool(poolid) || metadata_pool == poolid);
```

MDS 在启动时把这两个池号记下来（`src/mds/MDSRank.cc:init`）：

```cpp
  metadata_pool = mdsmap->get_metadata_pool();
```

`src/mds/MDSRank.cc:metrics_handler` 的注释说明了为什么可以这样缓存：

```cpp
  // The metadata pool won't change in the whole life time
  // of the fs, with this we can get rid of the mds_lock
  // in many places too.
```

元数据池不能改，因为 MDS 已经在里面写了日志和 inode 对象；
换池等于换文件系统。数据池可以随时增删，数据分布由 CRUSH 管。

### 11.2.3 池里各装什么

| 内容 | 放在哪 | 引用位置 |
| --- | --- | --- |
| inode 元数据 | metadata pool | `src/mds/CInode.cc:store` |
| 目录项（dentry） | metadata pool 的 dirfrag 对象 omap | `src/mds/CDir.cc:_omap_commit_ops` |
| MDS 日志 | metadata pool 的 Journaler 对象 | `src/mds/MDLog.cc:shutdown` |
| 快照表（snaptable） | metadata pool 的 `mds_snaptable` | `src/mds/MDSTable.cc:get_object_name` |
| 文件数据 | data pool | `src/mds/CInode.h:pool` |

表格末尾那一行是 CephFS 和 RGW 最不一样的地方：MDS 完全不碰文件数据。
客户端拿 MDS 授的 capability 直接读写 data pool，MDS 只负责命名和元数据。

## 11.3 目录树怎么变成 RADOS 对象

### 11.3.1 内存里的四层模型

MDS 内存里的目录树不是一个树，是四个类互相咬合：

| 类 | 职责 | 头文件 |
| --- | --- | --- |
| `MDCache` | 整棵树的缓存、全局统计、负载均衡入口 | `src/mds/MDCache.h` |
| `CDentry` | 一个目录项：名字 → inode | `src/mds/CDentry.h` |
| `CInode` | 一个 inode：属性、权限、布局 | `src/mds/CInode.h` |
| `CDir` | 一个目录的内容（子目录项集合） | `src/mds/CDir.h` |

`CDentry` 指向 `CInode`，`CInode` 指向 `CDir`。
一个目录在内存里是「一个 `CInode` + 一个 `CDir`」，
一个文件在内存里是「一个 `CInode` + 空 `CDir`」。

### 11.3.2 inode 落盘：`.inode` 对象

inode 的元数据最终写成一个独立的对象。对象名由
`InodeStoreBase::get_object_name` 生成（`src/mds/CInode.cc:get_object_name`）：

```cpp
object_t InodeStoreBase::get_object_name(inodeno_t ino, frag_t fg, std::string_view suffix)
{
  char n[60];
  snprintf(n, sizeof(n), "%llx.%08llx", (long long unsigned)ino, (long long unsigned)fg);
  ceph_assert(strlen(n) + suffix.size() < sizeof n);
  strncat(n, suffix.data(), suffix.size());
  return object_t(n);
}
```

格式是 `<ino 十六进制>.<frag 八位十六进制>` 再接后缀。
inode 自己没有 frag，所以 frag 恒为 0，后缀是 `.inode`
（`src/mds/CInode.cc:store`）：

```cpp
  object_t oid = CInode::get_object_name(ino(), frag_t(), ".inode");
  object_locator_t oloc(mdcache->mds->get_metadata_pool());
```

写的时候用 `write_full` 整块覆盖（`src/mds/CInode.cc:store`）：

```cpp
void CInode::store(MDSContext *fin)
{
  ...
  ObjectOperation m;
  m.write_full(bl);
  object_t oid = CInode::get_object_name(ino(), frag_t(), ".inode");
  object_locator_t oloc(mdcache->mds->get_metadata_pool());
```

所以在 metadata pool 里 `rados ls` 能看到一堆形如
`10000000.00000000.inode` 的对象。

读取时 `CInode::fetch` 会同时试两种格式（`src/mds/CInode.cc:fetch`）：
老的「dirfrag 对象上的 `inode` xattr」和新的「独立 `.inode` 对象」，
先到先用，都没有才报 `-ENOENT`。这是 CephFS 格式升级留下的兼容代码。

### 11.3.3 目录落盘：dirfrag 对象的 omap

目录内容不进 `.inode` 对象，而是进 dirfrag 对象的 **omap**。
一个目录被按 hash 切成若干 frag，一个 frag 对应一个对象，
对象名同样走 `get_object_name`，frag 部分不再是 0。

`CDir::get_ondisk_object()` 给出这个对象（`src/mds/CDir.h:get_ondisk_object`）：

```cpp
  object_t get_ondisk_object() { 
```

底层是 `file_object_t`（`src/include/object.h:file_object_t`），
它的 `c_str()` 用的还是同一套格式（`src/include/object.cc:c_str`）：

```cpp
const char *file_object_t::c_str() const {
  if (!buf[0])
    snprintf(buf, sizeof(buf), "%llx.%08llx", (long long unsigned)ino, (long long unsigned)bno);
```

omap 的 key 是 `dentry_key_t`，按 hash、name、snapid 三级排序
（`src/mds/mdstypes.h:dentry_key_t`）：

```cpp
struct dentry_key_t {
  dentry_key_t(snapid_t s, std::string_view n, __u32 h=0) :
    snapid(s), name(n), hash(h) {}
```

```cpp
inline bool operator<(const dentry_key_t& k1, const dentry_key_t& k2)
{
  /*
   * order by hash, name, snap
   */
```

排序按 hash 优先，是为了让同一个目录的所有 dentry 落在连续的 key 区间里，
这样「列目录」可以用 omap 的范围读，一次拉一整块。

### 11.3.4 提交时的顺序：header 最后写

目录提交走 `CDir::_omap_commit_ops`（`src/mds/CDir.cc:_omap_commit_ops`）。
这段代码里最值得看的是 header 的写入时机，注释说得很直白
（就在这个函数里）：

```cpp
    /*
     * save the header at the last moment.. If we were to send it off before
     * other updates, but die before sending them all, we'd think that the
     * on-disk state was fully committed even though it wasn't! However, since
     * the messages are strictly ordered between the MDS and the OSD, and
     * since messages to a given PG are strictly ordered, if we simply send
     * the message containing the header off last, we cannot get our header
     * into an incorrect state.
     */
    if (header) {
      bufferlist header;
      encode(*fnode, header);
      op.omap_set_header(header);
    }
```

omap 的 header 相当于这个 dirfrag 的「版本号 + 完整性标记」。
只有当这一批 key 都写完了才写 header，崩溃时 header 还在就说明这批写完了。
这依赖的是 RADOS 的消息有序性：同一个 PG 里的写操作严格按序到达。

### 11.3.5 文件数据落盘：file_layout_t

文件数据对象由 `file_layout_t` 描述：object_size、pg_num、pg_per_ostream。
默认布局在 `src/include/fs_types.h:file_layout_t`：

```cpp
  static file_layout_t get_default() {
    return file_layout_t(1<<22, 1, 1<<22);
```

也就是 4 MB 一个对象、一个 PG、4 MB 的写对齐。
换句话说，一个 1 GB 的文件在 data pool 里是 256 个对象，
每个对象对应文件里的一段连续区间。

```mermaid
flowchart TD
  M[MDCache] --> D[CDentry]
  M --> I[CInode]
  M --> R[CDir]
  D --> O1[dirfrag 对象的 omap]
  R --> O1
  I --> O2[ino.00000000.inode 对象]
  I --> O3[数据池: file_layout 布局]
```

这张图把「一次文件的元数据和它在 RADOS 里的落点」并排画在一起：
左边是内存里的三类对象，右边是三个物理落点。
注意 `CInode` 同时指向元数据池和数据池——inode 本身在元数据池，
inode 描述的数据在数据池。

## 11.4 事务与持久化：MDS 的日志

### 11.4.1 日志也是 RADOS 对象

MDS 的事务日志不是本地文件，是 RADOS 对象。
`MDLog::create` 里直接 new 了一个 `Journaler`（`src/mds/MDLog.cc:create`）：

```cpp
void MDLog::create(MDSContext *c)
{
  ...
  ino = MDS_INO_LOG_OFFSET + mds->get_nodeid();

  // Instantiate Journaler and start async write to RADOS
  ceph_assert(journaler == NULL);
  journaler = new Journaler("mdlog", ino, mds->get_metadata_pool(),
                            CEPH_FS_ONDISK_MAGIC, mds->objecter, logger,
                            l_mdl_jlat, mds->finisher);
```

注意第三个参数：`mds->get_metadata_pool()`。
日志和 inode 对象、dirfrag 对象在同一个池里。

日志对象的名字由 `Journaler` 自己拼（`src/osdc/Journaler.h:print` 是类定义）。
`Journaler` 维护了一条 header 和若干数据对象，
header 记录了 write_pos、flush_pos、safe_pos 这些位置信息。

### 11.4.2 「journal 是 RocksDB」这个说法在 v22 不成立

这里要更正一个流传很广的说法：CephFS 的 MDS 日志**不是** RocksDB。
在 v22 这棵树上 grep `rocksdb` 于 `src/mds/` 是零结果。

MDS 日志是一段线性字节流，格式由 `mds_journal_format` 决定
（`src/common/options/mds.yaml.in`）：

```yaml
- name: mds_journal_format
  type: uint
  level: dev
  default: 1
```

格式 1 是 `RESILIENT` 布局。`Journaler` 提供三个位置概念：
`write_pos`（写到这里了）、`flush_pos`（这之前已刷到 OSD）、
`safe_pos`（这之前已被 OSD 确认落盘）。
MDS 提交事务要等 `safe_pos` 追上来。

### 11.4.3 日志里装的是什么

MDS 的一次元数据变更（`mdr`）会被编码成日志记录。
关键结构在 `src/mds/journal.cc` 和 `src/mds/mdstypes.h`。
日志记录里带上事务号（`tid`）、受影响的对象号、要改的 omap key、
以及一个「备用的操作描述」，让重放时不需要重新执行原来的客户端请求。

这一点很关键：**重放的是已经解析好的操作，不是原始请求**。
所以重放不依赖客户端还在不在，也不依赖 MDS 当时的状态。

### 11.4.4 崩溃后怎么重放

MDS 起来后先进入 `REPLAY` 状态。`MDLog::replay`（`src/mds/MDLog.cc:replay`）
先判断日志是不是空的：

```cpp
  // empty?
  if (journaler->get_read_pos() == journaler->get_write_pos()) {
    dout(10) << "replay - journal empty, done." << dendl;
    mdcache->trim();
```

非空就起一个专门的线程 `_replay_thread`（`src/mds/MDLog.cc:_replay_thread`），
它循环地等日志可读：

```cpp
    // wait for read?
    journaler->check_isreadable(); 
```

然后逐条把记录应用到 `MDCache`。这个循环跑在独立的线程里，
和应用线程共享 `MDCache`，靠 MDS 的锁串行化。

`src/mds/MDLog.cc:_replay_thread` 处理了「日志被别人裁掉了」的情况：

```cpp
      if (r == -ENOENT) {
        if (mds->is_standby_replay()) {
          // journal has been trimmed by somebody else
          r = -EAGAIN;
```

standby-replay 发现日志没了就退回去重来，active 则认为文件系统损坏。
这个区分是 standby-replay 机制的一部分。

### 11.4.5 MDSTable：新的复制表机制

v22 里 MDS 多了一套 `MDSTable` 机制，用来管理那些「不止一个 MDS 需要知道」
的元数据，比如快照表。

`MDSTable` 定义在 `src/mds/MDSTable.h:MDSTable`，派生两类：
`MDSTableServer`（持有权威副本，`src/mds/MDSTableServer.h:MDSTableServer`）和
`MDSTableClient`（发起查询，`src/mds/MDSTableClient.h:MDSTableClient`）。

表类型在 `src/mds/mds_table_types.h:TABLE_ANCHOR`：

```cpp
enum {
  TABLE_ANCHOR,
  TABLE_SNAP,
};
```

`TABLE_SNAP` 就是快照表，`TABLE_ANCHOR` 是目录树锚点表
（v22 里 `MDSRank::get_table_client` 对它直接返回 NULL，
见 `src/mds/MDSRank.cc:get_table_client`，说明这一版还没接上）。

复制表的协议是 prepare / commit / rollback 三段式
（`src/mds/mds_table_types.h:TABLESERVER_OP_QUERY_REPLY`）：

```cpp
enum {
  TABLESERVER_OP_QUERY        =  1,
  TABLESERVER_OP_QUERY_REPLY  = -2,
  TABLESERVER_OP_PREPARE      =  3,
  TABLESERVER_OP_AGREE        = -4,
  TABLESERVER_OP_COMMIT       =  5,
  TABLESERVER_OP_ACK          = -6,
  TABLESERVER_OP_ROLLBACK     =  7,
```

客户端（发起写的那一侧）先 `prepare`，服务器记下这个待定操作并回 `AGREE`，
客户端再去写数据，最后 `commit` 或者 `rollback`。
只有 commit 之后这个变更才对别的 MDS 可见。

表状态本身还是一个 RADOS 对象。`MDSTable::save`（`src/mds/MDSTable.cc:save`）：

```cpp
  object_t oid = get_object_name();
  object_locator_t oloc(mds->get_metadata_pool());
  mds->objecter->write_full(oid, oloc,
```

对象名在 `src/mds/MDSTable.cc:save`：

```cpp
object_t MDSTable::get_object_name() const
{
  char n[50];
  if (per_mds)
    snprintf(n, sizeof(n), "mds%d_%s", int(rank), table_name.c_str());
  else
    snprintf(n, sizeof(n), "mds_%s", table_name.c_str());
```

服务端表是 `per_mds = false`（`src/mds/MDSTableServer.cc:MDSTableServer`），
所以快照表的对象名是 `mds_snaptable`，存在 metadata pool 里。

### 11.4.6 日志与表的关系

MDSTable 的 prepare/commit 本身也要落到 MDS 的日志上，
否则崩溃后没法知道表处于什么状态。
`Server::handle_client_mksnap` 里可以看到这个接线
（`src/mds/Server.cc:handle_client_mksnap`）：

```cpp
    le->metablob.add_table_transaction(TABLE_SNAP, stid);
```

`metablob` 是日志记录的一部分，它同时带着元数据变更和表事务。
一句话概括：**v22 的 MDS 持久化仍然是「RADOS 对象上的日志 + 复制表」，
不是 RocksDB。**

## 11.5 多活与脑裂

### 11.5.1 角色状态机

CephFS 在同一个时刻只允许一个 MDS 是 active。这是防止脑裂的第一道闸：
角色由 monitor 分配，写在 `FSMap` 里的 `MDSMap` 上。

角色枚举在 `src/mds/MDSMap.h:MDSMap`：

```cpp
  typedef enum {
    STATE_NULL     =   CEPH_MDS_STATE_NULL,
    STATE_BOOT     =   CEPH_MDS_STATE_BOOT,
    STATE_STANDBY  =   CEPH_MDS_STATE_STANDBY,

    STATE_STANDBY_REPLAY = CEPH_MDS_STATE_STANDBY_REPLAY,
    STATE_STOPPED  =   CEPH_MDS_STATE_STOPPED,

    STATE_CREATING  =  CEPH_MDS_STATE_CREATING,
    STATE_STARTING  =  CEPH_MDS_STATE_STARTING,

    STATE_REPLAY    =  CEPH_MDS_STATE_REPLAY,
    STATE_RESOLVE   =  CEPH_MDS_STATE_RESOLVE,
    STATE_RECONNECT =  CEPH_MDS_STATE_RECONNECT,
    STATE_REJOIN    =  CEPH_MDS_STATE_REJOIN,
    STATE_CLIENTREPLAY = CEPH_MDS_STATE_CLIENTREPLAY,
    STATE_ACTIVE =     CEPH_MDS_STATE_ACTIVE,
    STATE_STOPPING  =  CEPH_MDS_STATE_STOPPING,
    STATE_DNE       =  CEPH_MDS_STATE_DNE,
```

状态之间允许怎么跳，由 `MDSMap::state_transition_valid` 说了算
（`src/mds/MDSMap.cc:state_transition_valid`）。这段代码是本章最值得抄下来的一段：

```cpp
  if (prev == MDSMap::STATE_BOOT) {
    return next == MDSMap::STATE_STANDBY;
  } else if (prev == MDSMap::STATE_STANDBY) {
    return next == MDSMap::STATE_STANDBY_REPLAY ||
           next == MDSMap::STATE_REPLAY ||
           next == MDSMap::STATE_CREATING ||
           next == MDSMap::STATE_STARTING;
  } else if (prev == MDSMap::STATE_CREATING || prev == MDSMap::STATE_STARTING) {
    return next == MDSMap::STATE_ACTIVE;
  } else if (prev == MDSMap::STATE_STANDBY_REPLAY) {
    return next == MDSMap::STATE_REPLAY;
  } else if (prev == MDSMap::STATE_REPLAY) {
    return next == MDSMap::STATE_RESOLVE ||
           next == MDSMap::STATE_RECONNECT;
```

注意 `STATE_STANDBY_REPLAY` 只有一个合法的后继：`STATE_REPLAY`。
也就是说 standby-replay 不能直接变 active，必须先退回去重放日志。
这就是脑裂的第一道防线：**同一时刻只能有一条路通向 active**。

```mermaid
flowchart TD
  S[STANDBY] --> R[STANDBY_REPLAY]
  S --> RP[REPLAY]
  R --> RP
  RP --> RS[RESOLVE]
  RS --> RC[RECONNECT]
  RC --> RJ[REJOIN]
  RJ --> A[ACTIVE]
  A --> SP[STOPPING]
```

MDS 自己也会校验。`MDSRankDispatcher::handle_mds_map`（`src/mds/MDSRank.cc:handle_mds_map`）
拿到新 map 后先看状态合不合法：

```cpp
  // Validate state transitions while I hold a rank
  if (!MDSMap::state_transition_valid(oldstate, state)) {
    derr << "Invalid state transition " << ceph_mds_state_name(oldstate)
      << "->" << ceph_mds_state_name(state) << dendl;
    respawn();
  }
```

不合法就自杀重启，而不是接着跑。

### 11.5.2 standby-replay 怎么工作

`standby-replay` 的思路是：让第二个 MDS 一直跟着 active MDS 读日志。
active 挂了，standby 手里已经有一份最新的日志，直接接管。

进入这个状态在 `MDSRank::replay_start`（`src/mds/MDSRank.cc:replay_start`）：

```cpp
void MDSRank::replay_start()
{
  dout(1) << "replay_start" << dendl;

  if (is_standby_replay()) {
    standby_replaying = true;
```

standby-replay 的 MDS 拿着 `journaler` 跟着读，读到最新的位置后停住。
`MDSRank::standby_replay_restart`（`src/mds/MDSRank.cc:standby_replay_restart`）负责
「重新从头追」：

```cpp
void MDSRank::standby_replay_restart()
{
  if (standby_replaying) {
    ...
    dout(5) << "Restarting replay as standby-replay" << dendl;
```

standby-replay 和 active 的差别在消息处理上。`handle_mds_map` 里
有一处专门区分（`src/mds/MDSRank.cc:handle_mds_map`）：

```cpp
    } if (state == MDSMap::STATE_STANDBY_REPLAY) {
      dout(1) << "handle_mds_map I am now mds." << mds_gid << "." << incarnation
          << " replaying mds." << whoami << "." << incarnation << dendl;
      messenger->set_myname(entity_name_t::MDS(mds_gid));
```

standby-replay 用自己的 `mds_gid` 当 messenger 名字，
而不是冒充 active 的 rank 号。客户端连的是 active 的 rank 号，
所以 standby-replay 收不到任何客户端请求。

### 11.5.3 老文章里的 `join_session` 已经不存在了

这一条要专门写，因为很多中文材料还在讲「join_session 握手」。
在 v22 这棵树上 grep `join_session`、`MDSJoinMessage`、`MDSJoinNotify`，
命中的是 `rejoin_session_map`（`src/mds/MDCache.h:rejoin_session_map`），
没有 join 消息类型。

v22 的机制换成了客户端会话模型：客户端连上 MDS 时发
`CEPH_SESSION_OPEN`（`src/include/ceph_fs.h:CEPH_SESSION_OPEN`），
MDS 回复也用同一类消息。服务端处理在
`Server::finish_force_open_sessions`：

```cpp
  for (auto &it : smap) {
    Session *session = it.second.first;
    uint64_t sseq = it.second.second;
    if (sseq > 0) {
      if (session->get_state_seq() != sseq) {
	dout(10) << "force_open_sessions skipping changed " << session->info.inst << dendl;
      } else {
	dout(10) << "force_open_sessions opened " << session->info.inst << dendl;
	it.second.second = mds->sessionmap.set_state(session, Session::STATE_OPEN);
```

`sseq` 是会话的状态序号，只有序号没变过的会话才会被强制打开。
这挡住了「客户端已经在关会话了，MDS 又把它打开」这种竞态。

客户端侧对应的是 `Client::handle_client_session`（`src/client/Client.cc:handle_client_session`）：

```cpp
void Client::handle_client_session(const MConstRef<MClientSession>& m)
```

### 11.5.4 Quiesce：把子卷冻住

`quiesce` 是 v22 新增的一套机制，用来在多 MDS 部署下把某个子目录树
「冻」住，让别的 MDS 接管它，而不需要停整个文件系统。

组件在 `src/mds/QuiesceDb.h`、`src/mds/QuiesceDbManager.h:QuiesceDbManager`
、`src/mds/QuiesceAgent.h:QuiesceAgent`
。入口是 MDS 的 admin socket 命令，
`src/mds/MDSRankQuiesce.cc:quiesce_agent_setup`：

```cpp
void MDSRank::command_quiesce_db(const cmdmap_t& cmdmap, asok_finisher on_finish)
```

quiesce 状态本身也是复制表的一种，靠 `MDSTable` 的 prepare/commit 协议
在多个 MDS 之间同步，所以不会出现「A 认为冻了、B 认为没冻」。

### 11.5.5 脑裂防护的完整链条

| 层次 | 机制 | 位置 |
| --- | --- | --- |
| 角色分配 | monitor 的 `FSMap` / `MDSMap` 决定谁是 active | `src/mds/FSMap.cc:get_standby_replay` |
| 状态机 | standby-replay 只能回到 replay，不能直接 active | `src/mds/MDSMap.cc:state_transition_valid` |
| 自检 | 非法状态转移直接 respawn | `src/mds/MDSRank.cc:handle_mds_map` |
| 日志 | standby-replay 一直跟着读日志，接管时不需要重放全部历史 | `src/mds/MDSRank.cc:replay_start` |
| 会话 | 客户端会话按 `state_seq` 校验，不重开已关闭的会话 | `src/mds/Server.cc:C_MDS_session_finish` |
| 目录树 | 每个子树有唯一 auth MDS，跨 MDS 操作走 migrator | `src/mds/Migrator.cc` |

表格末尾那一行是 CephFS 的多 active 设计：CephFS **支持**多个 active MDS，
但每个子树（subtree）只能有一个 auth MDS。跨子树的 rename 要走
`Migrator` 的两阶段提交。

## 11.6 客户端协议

### 11.6.1 内核客户端在做什么

内核客户端是 `src/client/` 这一套代码（`Client.cc`、`Inode.cc`、
`Dentry.cc`、`Cap.cc`），编译成 `ceph.ko`。
`ceph-fuse` 用的是同一套用户态代码。

客户端做的事可以粗略分成三类：

| 类别 | 举例 | 需要 MDS 吗 |
| --- | --- | --- |
| 元数据操作 | lookup、getattr、mkdir、rename | 需要，每次都问 MDS |
| 数据操作 | read、write、fsync | 不需要，走 capability |
| 命名空间缓存 | dentry 缓存、inode 缓存 | 不需要，靠 lease 保持新鲜 |

### 11.6.2 capability 是什么

capability（简称 cap）是 MDS 发给客户端的一张「授权票据」：
在某个 inode 上，允许做什么操作。

cap 的位定义在 `src/include/ceph_fs.h:CEPH_CAP_PIN`：

```cpp
#define CEPH_CAP_PIN         1  /* no specific capabilities beyond the pin */
#define CEPH_CAP_GSHARED     1  /* client can reads */
#define CEPH_CAP_GEXCL       2  /* client can read and update */
#define CEPH_CAP_GCACHE      4  /* (file) client can cache reads */
#define CEPH_CAP_GRD         8  /* (file) client can read */
#define CEPH_CAP_GWR        16  /* (file) client can write */
```

这些是「通用位」，通过移位组合成四种具体能力：

```cpp
#define CEPH_CAP_AUTH_SHARED  (CEPH_CAP_GSHARED  << CEPH_CAP_SAUTH)
#define CEPH_CAP_AUTH_EXCL     (CEPH_CAP_GEXCL     << CEPH_CAP_SAUTH)
#define CEPH_CAP_LINK_SHARED  (CEPH_CAP_GSHARED  << CEPH_CAP_SLINK)
#define CEPH_CAP_LINK_EXCL     (CEPH_CAP_GEXCL     << CEPH_CAP_SLINK)
#define CEPH_CAP_XATTR_SHARED (CEPH_CAP_GSHARED  << CEPH_CAP_SXATTR)
#define CEPH_CAP_XATTR_EXCL    (CEPH_CAP_GEXCL     << CEPH_CAP_SXATTR)
#define CEPH_CAP_FILE_SHARED   (CEPH_CAP_GSHARED   << CEPH_CAP_SFILE)
#define CEPH_CAP_FILE_EXCL     (CEPH_CAP_GEXCL     << CEPH_CAP_SFILE)
```

四类分别是：认证（auth）、链接（link，就是目录项的增删改）、
xattr、文件数据。注意目录项本身也是一种「能力」，
所以「在这个目录下创建文件」需要 LINK + FILE 两种 cap。

### 11.6.3 capability 存在哪、怎么校验

服务端这一侧，cap 由 `Capability` 类表示（`src/mds/Capability.h:Capability`）。
它有三个嵌套结构：

| 结构 | 作用 | 位置 |
| --- | --- | --- |
| `Capability::Export` | 本 MDS 发出去的 cap | `src/mds/Capability.h:Export` |
| `Capability::Import` | 从别的 MDS 收到的 cap | `src/mds/Capability.h:Import` |
| `Capability::revoke_info` | 撤销记录 | `src/mds/Capability.h:revoke_info` |

cap 有个状态机，`src/mds/Capability.h:Capability`：

```cpp
  const static unsigned STATE_NOTABLE		= (1<<0);
  const static unsigned STATE_NEW		= (1<<1);
  const static unsigned STATE_IMPORTING		= (1<<2);
  const static unsigned STATE_NEEDSNAPFLUSH	= (1<<3);
  const static unsigned STATE_CLIENTWRITEABLE	= (1<<4);
```

`STATE_CLIENTWRITEABLE` 是关键：只有带这个位的 cap 才允许客户端写数据。
MDS 在授予 cap 时决定它能不能写。

客户端这一侧，cap 存在 `Inode` 的 `caps` 列表里。
客户端向 MDS 要 cap 的入口是 `Client::get_caps`（`src/client/Client.cc:get_caps`）：

```cpp
int Client::get_caps(Fh *fh, int need, int want, int *phave, loff_t endoff)
{
  Inode *in = fh->inode.get();

  int r = check_pool_perm(in, need);
  if (r < 0)
    return r;
```

MDS 授予 cap 的报文是 `MClientCaps`，客户端在
`Client::handle_cap_grant`（`src/client/Client.cc:handle_cap_grant`）里处理：

```cpp
void Client::handle_cap_grant(MetaSession *session, Inode *in, Cap *cap, const MConstRef<MClientCaps>& m)
{
  ...
  const unsigned new_caps = m->get_caps();
  const bool was_stale = session->cap_gen > cap->gen;
```

`cap_gen` 是会话的代次。MDS 换人（failover）之后会话代次会变，
老 cap 自动作废。客户端收到新 cap 时会用 `new_caps` 覆盖旧的：
`check_cap_issue(in, new_caps)`，并把 inode 的属性同步成 MDS 给的版本。

授权本身走 `MDSAuthCaps`（`src/mds/MDSAuthCaps.h:MDSAuthCaps`）。
它的核心是 `MDSCapGrant`（`src/mds/MDSAuthCaps.h:MDSCapGrant`）：

```cpp
struct MDSCapGrant {
  MDSCapGrant(const MDSCapSpec &spec_, const MDSCapMatch &match_,
	      boost::optional<std::string> n)
    : spec(spec_), match(match_) {
```

一条授权 = 「允许做什么（spec）」+「匹配谁（match）」+「从哪个网络来（network）」。
`MDSAuthCaps::is_capable`（`src/mds/MDSAuthCaps.cc:is_capable`）拿这些去比对，
`allow_all()`（`src/mds/MDSAuthCaps.cc:allow_all`）处理「全放行」的情况。

### 11.6.4 lease 解决什么

cap 只解决「能不能读写」，不解决「缓存的数据是不是还新鲜」。

设想：客户端 A 缓存了目录 `/foo` 的内容，说里面有 `bar`。
客户端 B 删掉了 `/foo/bar`。A 的缓存现在过期了。
如果 A 拿着 cap 直接用自己的缓存回答 `ls /foo`，就会看到一个已经删掉的文件。

lease 就是解决这个的。MDS 告诉客户端：「从现在起 T 秒内，
这个目录项不会有别人改动，你可以放心用缓存；出了事我通知你。」

服务端发 lease 在 `Locker::issue_client_lease`（`src/mds/Locker.cc:issue_client_lease`）：

```cpp
    // issue a dentry lease
    ClientLease *l = dn->add_client_lease(session);
    session->touch_lease(l);
    
    int pool = 1;   // fixme.. do something smart!
    now += mdcache->client_lease_durations[pool];
    mdcache->touch_client_lease(l, pool, now);
```

租的对象是目录项，不是 inode。`ClientLease` 结构在 `src/mds/CDentry.h:ClientLease`：

```cpp
struct ClientLease : public boost::intrusive::set_base_hook<>
{
  ClientLease(CDentry *p, Session *s) :
    parent(p), session(s),
```

到期或者被撤销时，MDS 发 `MClientLease` 给客户端。
客户端在 `Client::handle_lease`（`src/client/Client.cc:handle_lease`）里处理：

```cpp
  ceph_assert(m->get_action() == CEPH_MDS_LEASE_REVOKE);
```

撤销之后客户端把对应的 dentry 缓存标脏，回 MDS 重新问。

## 11.7 快照：`.snap` 目录

### 11.7.1 客户端侧合成的假目录

CephFS 的快照目录是 `.snap`。这个名字是配置项
`client_snapdir`（`src/common/options/mds-client.yaml.in`）：

```yaml
- name: client_snapdir
  type: str
  level: advanced
  desc: Subdirectory name for snapshot access (not a real subdirectory)
  fmt_desc: Set the snapshot directory name.
  default: .snap
```

配置描述里那句 "not a real subdirectory" 就是关键：
**它不是文件系统里真实存在的目录。**

客户端在名字解析时把它特殊处理。`Client::_wrap_name`
（`src/client/Client.cc:_wrap_name`）：

```cpp
  if (dname == cct->_conf->client_snapdir) {
    ldout(cct, 25) << __func__ << ": is special name" << dendl;
    return true;
  }
```

返回 `true` 表示「这个名字我处理了，你别按普通目录项走」。

那它怎么表现得像目录？客户端给它造了一个假 inode。
`Client::open_snapdir`（`src/client/Client.cc:ll_lookup_vino`）：

```cpp
InodeRef Client::open_snapdir(const InodeRef& diri)
{
  Inode *in;
  vinodeno_t vino(diri->ino, CEPH_SNAPDIR);
  auto [it, b] = inode_map.try_emplace(vino, nullptr);
  if (b) {
    in = new Inode(this, vino, &diri->layout);
    refresh_snapdir_attrs(in, diri.get());
```

`CEPH_SNAPDIR` 是一个保留的魔数（`src/include/rados.h:CEPH_SNAPDIR`）：

```c
#define CEPH_SNAPDIR ((__u64)(-1))  /* reserved for hidden .snap dir */
```

`vino(ino, CEPH_SNAPDIR)` 造出一个「版本号是 -1 的 inode」，
它在 inode 表里真实存在（所以 `ls` 能列出来），
但服务端从来没有对应的东西。

### 11.7.2 服务端怎么存

服务端没有「.snap 目录」这个概念。它存的是「某个目录的某个版本」。

一次 `mksnap` 走 `Server::handle_client_mksnap`（`src/mds/Server.cc:handle_client_mksnap`）：

```cpp
void Server::handle_client_mksnap(const MDRequestRef& mdr)
{
  ...
  if (!mds->mdsmap->allows_snaps()) {
    // you can't make snapshots until you set an option right now
    dout(5) << "new snapshots are disabled for this fs" << dendl;
    respond_to_request(mdr, -EPERM);
    return;
  }
```

权限检查之后拿目录的 `snaplock`，准备快照。
快照的元数据交给 `SnapClient` / `SnapServer` 这一对复制表
（`src/mds/SnapClient.cc:prepare_create` 的 `prepare_create`、
`src/mds/SnapServer.cc:SnapServer`）。

快照里的目录项怎么存？答案是**存在同一个 dirfrag 的 omap 里**，
key 的 snapid 部分不同。`dentry_key_t` 的排序把 snapid 放在最后
（`src/mds/mdstypes.h:dentry_key_t`），所以同一个目录的不同快照的 dentry
在 omap 里是挨着的。

读的时候按 snapid 过滤。`CDir::fetch` 里那段 FIXME 说的正是这件事
（`src/mds/CDir.cc:fetch`）：

```cpp
  // FIXME: to fetch a snap dentry, we need to get omap key in range
  //       [(name, last), (name, CEPH_NOSNAP))
  if (!dname.empty() && last == CEPH_NOSNAP) {
```

这段注释说明：想只读某个快照里的一个名字，需要按 omap key 的**范围**
去取，而不是按点取。v22 这里还没有做完，是个明确的未完成项。

### 11.7.3 与 RADOS 快照的区别

这是本章最容易被搞混的一处。两者名字都叫「快照」，机制完全不同：

| 维度 | CephFS `.snap` | RADOS 快照 |
| --- | --- | --- |
| 层次 | MDS 层的目录版本 | OSD 层的对象版本 |
| 存什么 | 目录项 + inode 的元数据版本 | 整个对象的数据 + xattr + omap |
| 对文件数据 | 无影响，文件数据照常写 | 对象被冻结在那个版本 |
| 谁能用 | 只有 CephFS 客户端 | 任何 RADOS 客户端 |
| 隔离 | 按目录树 | 按对象 |

关键差异：**CephFS 快照不影响文件数据**。
拍完快照之后，往那个目录里写文件，文件数据照写不误，
只是新文件不会出现在旧快照里。
RADOS 快照则是把对象「冻」住，写入会 COW 到新的快照层。

所以 CephFS 的 `.snap` 更接近「目录树的一个版本」，
RADOS 快照更接近「文件的一个版本」。

## 11.8 RGW 长什么样

### 11.8.1 进程与线程模型

RGW 是个普通守护进程，入口在 `src/rgw/rgw_main.cc:main`。
`main` 里构造一个 `rgw::AppMain`：

```cpp
  rgw::AppMain main(&dp);

  main.init_frontends1(rgw::InstanceType::Daemon, rgw::ProtocolType::HTTP_S3);
```

`init_frontends1`（`src/rgw/rgw_appmain.cc:init_frontends1`）解析 `rgw_frontends` 配置。
没配的话默认就是 beast：

```cpp
    if (frontends.empty()) {
      frontends.push_back("beast");
    }
```

这一点跟老文章不一样：**v22 里 civetweb 的实现已经删掉了**，
只剩 beast 一条路。`rgw_appmain.cc` 里还留着 `civetweb` 的字样，
但那是配置解析时的兼容分支，没有对应的实现了。

RGW 有两套请求处理模型。

| 模型 | 描述 | 位置 |
| --- | --- | --- |
| beast + boost::asio | 单线程 io_context 上跑协程 | `src/rgw/rgw_asio_frontend.cc:RGWAsioFrontend` |
| 旧 `RGWProcess` | 固定大小的 pthread 池 | `src/rgw/rgw_process.h:RGWProcess` |

旧模型的核心是 `RGWProcess`（`src/rgw/rgw_process.h:RGWProcess`）：

```cpp
class RGWProcess {
  std::deque<RGWRequest*> m_req_queue;
protected:
  CephContext *cct;
  RGWProcessEnv& env;
  ThreadPool m_tp;
  Throttle req_throttle;
```

一个 `ThreadPool` 加一个请求队列。池子大小是 `rgw_thread_pool_size`
（`src/common/options/rgw.yaml.in`），默认 128：

```yaml
- name: rgw_thread_pool_size
  type: int
  level: basic
  desc: Number of RGW request-handling threads.
  default: 128
```

beast 模型下这个选项还在，但语义变了：请求在协程里跑，
`rgw_beast_enable_async`（`src/common/options/rgw.yaml.in`）默认打开：

```yaml
- name: rgw_beast_enable_async
  type: bool
  level: dev
  desc: Enable async request processing under beast using coroutines
  default: true
```

关掉它，同一个线程上就一次只能处理一个请求，方便调试和跟桩。
这个开关的存在本身就是 v22 的一个信号：**协程模型已经成默认**。

前端连接的处理入口是 `handle_connection`
（`src/rgw/rgw_asio_frontend.cc:handle_connection`），签名里能看出协程的痕迹：

```cpp
void handle_connection(boost::asio::io_context& context,
                       RGWProcessEnv& env, Stream& stream,
                       timeout_timer& timeout, size_t header_limit,
                       parse_buffer& buffer, bool is_ssl,
                       SharedMutex& pause_mutex,
                       rgw::dmclock::Scheduler *scheduler,
                       const std::string& uri_prefix,
                       boost::system::error_code& ec,
                       boost::asio::yield_context yield)
```

末尾那个 `yield_context` 就是协程的让出点。

### 11.8.2 全局环境：RGWProcessEnv

不管走哪套模型，所有请求共享一个 `RGWProcessEnv`
（`src/rgw/rgw_process_env.h:RGWProcessEnv`）：

```cpp
struct RGWProcessEnv {
  RGWLuaProcessEnv lua;
  rgw::sal::ConfigStore* cfgstore = nullptr;
  rgw::sal::Driver* driver = nullptr;
  rgw::SiteConfig* site = nullptr;
  RGWREST *rest = nullptr;
  std::unique_ptr<OpsLogSink> olog;
```

四个关键成员：`cfgstore`（zone/realm 配置的存取）、
`driver`（存储后端）、`site`（多站点配置）、`rest`（HTTP 路由表）。

### 11.8.3 zone / zonegroup / realm / period

RGW 的多站点模型是四层嵌套：

| 概念 | 含义 | 定义 |
| --- | --- | --- |
| realm | 最外层，一个独立命名空间 | `src/rgw/rgw_zone.h:RGWRealm` |
| zonegroup | 一组同步的 zone | `src/rgw/rgw_zone.h:RGWZoneGroup` |
| zone | 一个 RGW 实例组，有自己的池 | `src/rgw/rgw_zone_types.h:RGWZone` |
| period | zonegroup 配置的一次变更 | `src/rgw/rgw_zone.h:RGWPeriodConfig` |

`struct RGWZone` 的定义（`src/rgw/rgw_zone_types.h:RGWZone`）里有几个关键字段：

```cpp
  uint32_t bucket_index_max_shards;
```

以及它的默认值（`src/rgw/rgw_zone_types.h:default_bucket_index_max_shards`）：

```cpp
    static constexpr uint32_t default_bucket_index_max_shards = 11;
```

桶索引的默认分片数是 11，不是 2 的幂。这是因为分片数是
「桶 → 分片」的哈希取模结果，2 的幂在扩容时会导致大面积搬迁。
11 是质数，扩容时搬迁比例小。

### 11.8.4 每个 zone 一堆 `.rgw.*` 池

zone 的池名字在 `init_zone_pool_names`（`src/rgw/rgw_zone.cc:init_zone_pool_names`）里定死：

```cpp
  info.domain_root = fix_zone_pool_dup(pools, info.name, ".rgw.meta:root", info.domain_root);
  info.control_pool = fix_zone_pool_dup(pools, info.name, ".rgw.control", info.control_pool);
  info.dedup_pool = fix_zone_pool_dup(pools, info.name, ".rgw.dedup", info.dedup_pool);
  info.gc_pool = fix_zone_pool_dup(pools, info.name, ".rgw.log:gc", info.gc_pool);
  info.lc_pool = fix_zone_pool_dup(pools, info.name, ".rgw.log:lc", info.lc_pool);
```

完整列表有二十多个。按用途分四类：

| 类别 | 池名样例 | 装什么 |
| --- | --- | --- |
| 元数据 | `.rgw.meta:root`、`.rgw.meta:users.keys`、`.rgw.meta:accounts` | 用户、账号、桶的元数据 |
| 控制 | `.rgw.control` | 桶索引相关 |
| 日志 | `.rgw.log`、`.rgw.log:gc`、`.rgw.log:usage`、`.rgw.log:notif` | 操作日志、GC 日志、通知 |
| 数据 | `.rgw.buckets.data`、`.rgw.buckets.index` | 对象数据、桶索引 |

后两个是 placement 相关的，默认后缀在 `src/rgw/rgw_zone.cc:default_bucket_index_pool_suffix`：

```cpp
static std::string default_bucket_index_pool_suffix = "rgw.buckets.index";
```

注意名字前面有个点：`fix_zone_pool_dup` 拼出来的是
`.rgw.buckets.index`（zone 名 + 后缀，带点）。
CephFS 的池是 `cephfs_metadata` / `cephfs_data` 这种不带点的命名，
RGW 的池一律带点，这是辨认「这是 RGW 的池」的快速特征。

placement 信息本身在 `RGWZonePlacementInfo`（`src/rgw/rgw_zone_types.h:RGWZonePlacementInfo`）：

```cpp
struct RGWZonePlacementInfo {
  rgw_pool index_pool;
  rgw_pool data_extra_pool; /* if not set we should use data_pool */
  RGWZoneStorageClasses storage_classes;
  rgw::BucketIndexType index_type;
  bool inline_data;
```

一个 placement 决定「桶索引放哪个池、对象数据放哪个池、
用哪种索引类型（普通还是 Filestore）」。

## 11.9 一个 S3 请求怎么落到 RADOS

### 11.9.1 三层结构

```mermaid
flowchart TD
  H[beast 前端] --> F[RGWHandler_REST_S3]
  F --> O[RGWOp]
  O --> S[sal 层 Object/Bucket]
  S --> R[RGWRados]
  R --> D[librados: 数据池]
  R --> I[librados: 索引池]
```

三层分别是：HTTP 前端层（把请求解析成「要干什么」）、
op 层（业务逻辑）、存储抽象层（把「读一个对象」翻译成 RADOS 操作）。

### 11.9.2 前端层：handler 决定用哪个 op

前端层的入口是 `RGWREST`，它维护一张「URI → handler」的路由表。
每个 handler 提供 `op_get()` / `op_put()` / `op_post()` / `op_delete()`
四个虚函数，返回对应的 `RGWOp` 对象
（`src/rgw/rgw_rest.h:RGWRESTOp`）：

```cpp
  virtual RGWOp *op_get() { return NULL; }
  virtual RGWOp *op_put() { return NULL; }
  virtual RGWOp *op_delete() { return NULL; }
  ...
  virtual RGWOp *op_post() { return NULL; }
```

S3 的实现分两个文件：`rgw_rest_s3.cc` 管 bucket 级和 service 级，
`rgw_rest_s3.h` 里是各个 op 的 S3 特化类。
比如 `RGWGetObj_ObjStore_S3`（`src/rgw/rgw_rest_s3.h:RGWGetObj_ObjStore_S3`）
继承自通用的 `RGWGetObj_ObjStore`，只在响应格式上有差别。

Swift 的对应实现在 `src/rgw/rgw_rest_swift.cc`。
`RGWHandler_REST_Service_SWIFT::op_get`（`src/rgw/rgw_rest_swift.cc:op_get`）：

```cpp
RGWOp *RGWHandler_REST_Service_SWIFT::op_get()
{
  return new RGWListBuckets_ObjStore_SWIFT;
}
```

`RGWOp` 基类在 `src/rgw/rgw_op.h:RGWOp`，虚函数只有一个
（`src/rgw/rgw_op.h:execute`）：

```cpp
  virtual void execute(optional_yield y) = 0;
```

注意是 `void` 不是 `int`：错误通过 `op_ret` 成员往外传。

### 11.9.3 op 层

具体 op 有几十个，都在 `src/rgw/rgw_op.h`。
比如 `RGWGetObj`（`src/rgw/rgw_op.h:RGWGetObj`）、`RGWPutObj`（`src/rgw/rgw_op.h:RGWPutObj`）、
`RGWCreateBucket`、
`RGWDeleteObj`（`src/rgw/rgw_op.h:RGWDeleteObj`）。

`RGWGetObj::execute`（`src/rgw/rgw_op.cc:execute`）是典型例子：

```cpp
void RGWGetObj::execute(optional_yield y)
{
  ...
  std::unique_ptr<rgw::sal::Object::ReadOp> read_op(s->object->get_read_op());
  std::string etag;

  op_ret = get_params(y);
```

`s->object` 是 `req_state` 里的成员（`src/rgw/rgw_common.h:req_state`）：

```cpp
  std::unique_ptr<rgw::sal::Bucket> bucket;
  std::unique_ptr<rgw::sal::Object> object;
```

注意 `bucket` 在前、`object` 在后（`src/rgw/rgw_common.h:RGWBucketEnt`）：
对象总是依附于桶的。桶不存在，对象就无从谈起。

### 11.9.4 sal 层：v22 拆成了两层

这一层的接口在 `src/rgw/rgw_sal.h`。它的顶层是 `rgw::sal::Driver`
（`src/rgw/rgw_sal.h:Driver`），下面挂着 `User`、`Bucket`、`Object`
这些实体（`src/rgw/rgw_sal.h:User`、`src/rgw/rgw_sal.h:Bucket`、`src/rgw/rgw_sal.h:Object`）。

v22 做了一个重要的重构：在这层抽象和具体实现之间，
又插了一层 `Store*` 类（`src/rgw/rgw_sal_store.h`）：

| 层 | 类 | 位置 |
| --- | --- | --- |
| 抽象接口 | `rgw::sal::Driver` | `src/rgw/rgw_sal.h:Driver` |
| 抽象接口 | `rgw::sal::Object` | `src/rgw/rgw_sal.h:Object` |
| 中间层 | `rgw::sal::StoreDriver` | `src/rgw/rgw_sal_store.h:StoreDriver` |
| 中间层 | `rgw::sal::StoreObject` | `src/rgw/rgw_sal_store.h:StoreObject` |
| RADOS 实现 | `RadosStore` | `src/rgw/driver/rados/rgw_sal_rados.h:RadosStore` |
| RADOS 实现 | `RadosObject` | `src/rgw/driver/rados/rgw_sal_rados.h:RadosObject` |
| RADOS 实现 | `RadosBucket` | `src/rgw/driver/rados/rgw_sal_rados.h:RadosBucket` |

`Store*` 这一层是给「同一个对象可以被不同的后端实现」用的：
RADOS 是默认后端，但 RGW 还有 dbstore、posix 这些后端可选
（vstart 的 `--rgw_store` 参数就是选后端的）。

再往下还有一层 `RGWRados`（`src/rgw/driver/rados/rgw_rados.h:fifo_bilog_cache_lock_`），
它不是 sal 层的东西，是 RADOS 后端内部的低层封装。

里面有 `RGWRados::Object`（`src/rgw/driver/rados/rgw_rados.h:Object`）
和 `RGWRados::Bucket`（`src/rgw/driver/rados/rgw_rados.h:Bucket`）。

这一层提供的是「针对一个 RADOS 对象的一次操作」：

| 类 | 做什么 | 位置 |
| --- | --- | --- |
| `RGWRados::Object::Read` | 读数据 / 读 xattr | `src/rgw/driver/rados/rgw_rados.h:Read` |
| `RGWRados::Object::Write` | 写数据 + 写 head xattr | `src/rgw/driver/rados/rgw_rados.h:Write` |
| `RGWRados::Object::Delete` | 删对象 | `src/rgw/driver/rados/rgw_rados.h:Delete` |
| `RGWRados::Object::Stat` | 只取元数据 | `src/rgw/driver/rados/rgw_rados.h:Stat` |

`Write` 里能看到元数据和数据是分开两个字段的
（`src/rgw/driver/rados/rgw_rados.h:Write`）：

```cpp
    struct Write {
      RGWRados::Object *target;

      struct MetaParams {
        ceph::real_time *mtime;
        std::map<std::string, bufferlist>* rmattrs;
        const bufferlist *data;
```

`data` 是对象内容，`rmattrs` 是要写进 head 对象的 xattr。
S3 的 `Content-Type`、`ETag`、`x-amz-meta-*` 全在 `rmattrs` 里。

### 11.9.5 落到 librados

再往下就是 `librados` 了：写数据用 `ObjectWriteOperation`，
写 xattr 用 `setxattr`，写桶索引用 `exec()` 调对象类。

RGW 的对象数据在 data pool 里，对象名是原始对象名加一个前缀。
桶索引在 index pool 里，对象名是 `.dir.` 加桶 ID
（下一节细说）。

## 11.10 桶与对象元数据在 RADOS 里的位置

### 11.10.1 对象数据：head 对象 + 数据对象

一个 S3 对象在 RADOS 里不是「一个对象」。RGW 用的是
「head 对象 + 数据对象」的组合：

- **head 对象**：对象名就是 key 本身，里面只放 xattr（元数据），
  真正的数据在别处。
- **数据对象**：存放对象内容。

`RGWRados::Object::Write::write_meta`（`src/rgw/driver/rados/rgw_rados.cc:write_meta`）
写的是 head；数据由 `write_data`（`src/rgw/driver/rados/rgw_rados.h:write_data`）写。

大对象会变成 manifest（分段清单），由 `RGWObjManifest` 管理，
入口是 `RGWRados::Object::get_manifest`
（`src/rgw/driver/rados/rgw_rados.cc:get_manifest`）。

所以在 data pool 里 `rados ls`，你会看到两类名字：
key 本身，和带前缀的分段对象。

### 11.10.2 桶索引对象：`.dir.<bucket_id>`

桶索引是「这个桶里有哪些对象」的那张表。它是一个 RADOS 对象，
对象名由 `dir_oid_prefix` 加桶 ID 拼出来
（`src/rgw/services/svc_bi_rados.cc:dir_oid_prefix`）：

```cpp
static string dir_oid_prefix = ".dir.";
```

拼桶 ID 的地方在 `src/rgw/services/svc_bi_rados.cc:open_bucket_index_base`：

```cpp
  *bucket_oid_base = dir_oid_prefix;
  bucket_oid_base->append(bucket.bucket_id);
```

分片之后名字还要加片号。生成规则在
`src/rgw/services/svc_bi_rados.cc:bucket_obj_with_generation`：

```cpp
inline std::string
bucket_obj_with_generation(
    std::string_view bucket_oid_base,
    uint64_t gen_id,
    uint32_t shard_id)
{
  return fmt::format("{}.{}.{}", bucket_oid_base, gen_id, shard_id);
}

inline std::string
bucket_obj_without_generation(std::string_view bucket_oid_base, uint32_t shard_id)
{
  return fmt::format("{}.{}", bucket_oid_base, shard_id);
}
```

所以桶索引对象有三种形态：

| 形态 | 对象名 | 什么时候用 |
| --- | --- | --- |
| 单片无代 | `.dir.<bucket_id>` | 桶还没分片 |
| 单片有代 | `.dir.<bucket_id>.<gen>` | 分过片但只有一个片 |
| 多片 | `.dir.<bucket_id>.<gen>.<shard>` | 分片索引 |

代（generation）是「索引重写」的序号。分片数变了或者要重写索引，
就换一个 `gen`，老代的对象等着被清理。

### 11.10.3 索引里存的是什么

桶索引对象的 **omap** 存「对象名 → 条目」，条目里是对象大小、
etag、locator、版本号这些。
条目类型是 `rgw_bucket_dir_entry`（`src/cls/rgw/cls_rgw_types.h:rgw_bucket_dir_entry` 附近）：

```cpp
  std::multimap<std::string, rgw_bucket_pending_info> pending_map;
```

这个 `pending_map` 是本章第 11.11 节的主角。

每个条目还带一个版本号 `rgw_bucket_entry_ver`
（`src/cls/rgw/cls_rgw_types.h:rgw_bucket_entry_ver`）：

```cpp
  uint64_t epoch;
```

`epoch` 是「这个条目最后一次被成功修改的时间戳」。
它是 RGW 解决并发写的关键。

### 11.10.4 桶本身的元数据

桶的属性（名字、创建者、配额、策略）存在 `.rgw.meta:root` 池里，
以对象名的形式存放。桶 ID 就是对象名。
`rgw_metadata.cc`（`src/rgw/driver/rados/rgw_metadata.cc`）负责这层。

## 11.11 RGW 的一致性模型

### 11.11.1 一次 PUT 要写两个地方

一个 S3 PUT 至少要写两处：

1. 对象数据 + head xattr → data pool
2. 桶索引条目 → index pool

这两个写入在不同对象上，RADOS 不提供跨对象原子性。
如果先写索引后写数据，中间崩了，索引里就有一条指向不存在对象的记录；
反过来先写数据后写索引，中间崩了，数据就成了孤儿。

RGW 的解法是**两阶段提交**，但两阶段都发生在**桶索引这一个对象**上，
所以 RADOS 的单对象原子性就够了。

### 11.11.2 prepare：先占位

第一步调对象类的 `bucket_prepare_op`，在索引条目上挂一个「待定操作」。
实现类 `RGWRados::cls_obj_prepare_op`
（`src/rgw/driver/rados/rgw_rados.cc:cls_obj_prepare_op`）：

```cpp
  ObjectWriteOperation o;
  o.assert_exists(); // bucket index shard must exist

  cls_rgw_obj_key key(obj.key.get_index_key_name(), obj.key.instance);
  cls_rgw_guard_bucket_resharding(o, -ERR_BUSY_RESHARDING);
  cls_rgw_bucket_prepare_op(o, op, tag, key, obj.key.get_loc());
```

`tag` 是这次事务的唯一标识，由 `Bucket::UpdateIndex::prepare`
（`src/rgw/driver/rados/rgw_rados.cc:complete`）生成：

```cpp
  if (write_tag && write_tag->length()) {
    optag = string(write_tag->c_str(), write_tag->length());
  } else {
    if (optag.empty()) {
      append_rand_alpha(store->ctx(), optag, optag, 32);
    }
  }
```

服务端（对象类）里，`rgw_bucket_prepare_op`
（`src/cls/rgw/cls_rgw.cc:rgw_bucket_prepare_op`）把待定操作塞进 `pending_map`：

```cpp
  rgw_bucket_pending_info info;
  info.timestamp = real_clock::now();
  info.state = CLS_RGW_STATE_PENDING_MODIFY;
  info.op = op.op;
  entry.pending_map.insert(pair<string, rgw_bucket_pending_info>(op.tag, info));
```

注意这一步是**幂等的准备**，不是最终提交。
索引条目此时还带着旧的 `ver`。

### 11.11.3 写数据

prepare 成功之后，RGW 才去写对象数据和 head xattr。
这一步用的是普通的 librados 写操作，不涉及索引。

### 11.11.4 complete：真正提交

数据写完，再调 `bucket_complete_op` 把待定操作变成生效。
`RGWRados::cls_obj_complete_op` 在
`src/rgw/driver/rados/rgw_rados.cc:cls_obj_complete_op`。

对象类里的实现 `rgw_bucket_complete_op`
（`src/cls/rgw/cls_rgw.cc:rgw_bucket_complete_op`）先摘掉待定项：

```cpp
  if (op.op_tag.size()) {
    auto pinter = entry.pending_map.find(op.op_tag);
    if (pinter == entry.pending_map.end()) {
      ...
      return -EINVAL;
    }
    entry.pending_map.erase(pinter);
  }
```

然后做版本检查（`src/cls/rgw/cls_rgw.cc:rgw_bucket_complete_op`）：

```cpp
  } else if (op.ver.pool == entry.ver.pool &&
             op.ver.epoch && op.ver.epoch <= entry.ver.epoch) {
    CLS_LOG_BITX(bitx_inst, 20,
		 "INFO: %s: skipping request, old epoch", __func__);
    op.op = CLS_RGW_OP_CANCEL;
```

翻译成人话：**如果这次提交的 epoch 不比索引里已有的新，
就把它取消掉。**

这解决了什么？假设两个客户端同时写同一个 key：

- A 的 epoch 是 100，B 的 epoch 是 101。
- A 的 prepare 先到，挂在 pending_map 里。
- B 的 prepare 后到，也挂进去。
- B 的 complete 先到，epoch 101 > 100，通过，条目 `ver` 变成 101。
- A 的 complete 后到，epoch 100 <= 101，被判为 CANCEL，A 的写被丢弃。

于是不会出现「后写的被先写的覆盖」。代价是**后写的赢**，
不是「最后到达的赢」。

### 11.11.5 版本推进的方向

注意 `complete` 里推进版本的条件（`src/cls/rgw/cls_rgw.cc:rgw_bucket_complete_op`）：

```cpp
  // only an applied op moves the entry's version. a cancel, or an op
  // skipped above as stale, must not lower it: an older completion would
  // then pass the epoch check and overwrite the newer entry
  if (op.op != CLS_RGW_OP_CANCEL) {
    entry.ver = op.ver;
  }
```

被取消的操作**不能**推进版本，也**不能**降低版本。
否则一次迟到的取消会把版本号降回去，
后面来的旧操作就能通过 epoch 检查，把新数据覆盖掉。
注释把这条讲得很清楚。

### 11.11.6 强一致还是弱一致

| 操作 | 一致性 | 保证机制 |
| --- | --- | --- |
| 单个对象的 PUT | 强 | RADOS 单对象原子写 |
| 同一 key 的并发 PUT | 强（后写赢） | epoch 检查 + pending_map |
| LIST 桶 | 可能弱 | 读的是某个时刻的索引 |
| 跨桶操作 | 无保证 | 无全局事务 |

所以 RGW 的模型可以概括成：
**对象粒度强一致，桶列表是快照式的，跨桶没有事务。**

这跟 CephFS 正好相反。CephFS 的元数据操作全部经过 MDS，
天然是单点串行的，因此目录项的操作有全局顺序；
代价是 MDS 成了瓶颈和单点（虽然有 standby-replay 和多 active 子树）。

### 11.11.7 cls_rgw 的角色

`cls_rgw` 是 RGW 的对象类集合，在 `src/cls/rgw/`。
它提供的方法都在 `src/cls/rgw/cls_rgw.cc:CLS_INIT` 附近注册：

```cpp
  cls.register_cxx_method(bucket_prepare_op, rgw_bucket_prepare_op, &h_rgw_bucket_prepare_op);
  cls.register_cxx_method(bucket_complete_op, rgw_bucket_complete_op, &h_rgw_bucket_complete_op);
```

它做的事可以归成三类：

| 类别 | 方法 | 作用 |
| --- | --- | --- |
| 桶索引事务 | `bucket_prepare_op` / `bucket_complete_op` | 上面讲的两阶段 |
| 桶索引维护 | `bucket_update_stats` / `bucket_link` 等 | 统计、配额 |
| 日志 | `log_append` 等 | 写 bilog / datalog |

具体方法清单在 `src/cls/rgw/cls_rgw_ops.h` 里，
每个方法都有一份 `rgw_cls_obj_*_op` 的请求结构体。
第 12 章会专门讲对象类框架，这里不展开。

需要强调一点：**RGW 用对象类做两阶段提交，
CephFS 用 MDS 日志做两阶段提交。**
两者解决的是同一个问题——跨对象原子性——
但一个把协调逻辑放进了 OSD，另一个把它放在 MDS 上。

## 11.12 CephFS 与 RGW 对照表

| 维度 | CephFS | RGW |
| --- | --- | --- |
| 协议 | POSIX 文件语义（内核客户端） | S3 / Swift（HTTP） |
| 元数据在哪 | MDS 内存 + metadata pool 的 RADOS 对象 | 各个 `.rgw.*` 池里的 RADOS 对象 |
| 元数据/数据分界 | 硬分界：MDS 只管元数据，客户端直写 data pool | 软分界：head 对象放元数据，数据对象放内容，同一个池 |
| 元数据一致性由谁保证 | MDS 单点串行 + Journaler 日志 | `cls_rgw` 对象类里的 prepare/complete + epoch |
| 目录/桶索引 | dirfrag 对象的 omap，key 是 `dentry_key_t` | `.dir.<bucket_id>` 对象的 omap，key 是对象名 |
| 并发控制粒度 | 目录项锁 + capability + lease | 单 key 的 epoch 版本号 |
| 失败恢复 | MDS 重放日志 → resolve → reconnect → rejoin → active | 每个请求独立，无全局恢复流程 |
| 多副本/高可用 | standby-replay + 多 active 子树 + migrator | 多 zone + bilog/datalog 同步 |
| 快照 | `.snap` 是客户端合成的假目录，服务端存 dentry 版本 | RGW 靠版本化对象（object versioning），不是目录树快照 |
| 谁是单点 | MDS（可被 standby-replay 接管） | 无（但 zone 内的元数据操作有单点协调） |
| 扩展性瓶颈 | MDS 内存与单点串行 | 索引池的写吞吐 |

一句话对比：**CephFS 把元数据集中起来换一致性，
RGW 把元数据分散下去换扩展性。**

## 11.13 动手

### 11.13.1 起一个带 MDS 的集群

v22 的 vstart 换成了 bash 脚本 `src/vstart.sh`
（不再是老文章里的 `src/vstart/vstart.py`）。
在编译目录里跑：

```bash
cd /path/to/ceph/build
MON=1 OSD=1 MDS=1 MGR=1 ../src/vstart.sh -n -d
```

vstart 会自动建两个池并创建文件系统
（`src/vstart.sh`）：

```bash
        local meta_pool="cephfs.${name}.meta"
        local data_pool="cephfs.${name}.data"
        ceph_adm osd pool create "$meta_pool"
        ceph_adm osd pool create "$data_pool" --bulk
        ceph_adm fs new ${name} "$meta_pool" "$data_pool"
```

第一个文件系统的名字是 `a`，所以池名是 `cephfs.a.meta` 和 `cephfs.a.data`。
vstart 还会给 `client.fs` 授权（`src/vstart.sh`）。

想同时要一个 standby-replay MDS，加 `-s`
（`src/vstart.sh` 的用法说明）：

```bash
MON=1 OSD=1 MDS=1 MGR=1 ../src/vstart.sh -n -d -s
```

`-s` 会在配置里加这么两行（`src/vstart.sh`）：

```
        mds standby for rank = $mds
[mds.${name}s]
        mds standby replay = true
```

起来之后确认状态：

```bash
ceph fs ls
ceph fs get a
ceph mds stat
ceph status
```

`ceph mds stat` 里如果有 `standby-replay` 那一行，说明备用 MDS 已经挂上了。

### 11.13.2 挂上客户端

```bash
mkdir -p /mnt/cephfs
sudo mount -t ceph 127.0.0.1:6789:/ /mnt/cephfs -o name=fs
```

挂上之后做几件事，制造出可观察的元数据：

```bash
cd /mnt/cephfs
mkdir -p demo/sub
echo hello > demo/file.txt
ln -s file.txt demo/link
```

再拍一个快照：

```bash
ceph fs subvolume snapshot ls /demo   # v22 用子卷接口
# 或者直接用内核客户端的 ioctl：
```

v22 的 CephFS 快照推荐走子卷接口（`ceph fs subvolume snapshot create`），
因为它能保证快照边界一致；内核客户端的 `mksnap` ioctl 还在
（`Server::handle_client_mksnap`，`src/mds/Server.cc:handle_client_mksnap`），
但权限检查更严。

### 11.13.3 直接在 RADOS 里看 CephFS 的对象

这是本章最有价值的一步：**把 MDS 抽象剥掉，直接看池子。**

```bash
rados -p cephfs.a.meta ls
```

会看到三类对象：

```text
10000000.00000000.inode      # 目录 /demo 的 inode
10000001.00000000.inode      # 目录 /demo/sub 的 inode
200.00000000                 # MDS 日志
```

日志对象名是 `200.00000000`。MDS 的日志 inode 是
`MDS_INO_LOG_OFFSET + rank`（`src/mds/MDLog.cc:shutdown`），
`MDS_INO_LOG_OFFSET = 2*MAX_MDS = 512`（`src/mds/mdstypes.h:MDS_INO_LOG_OFFSET`），
512 的十六进制是 `200`。

日志对象名是 `file_object_t(ino, 0)`（`src/osdc/Journaler.cc:_read_head`）。

看 inode 对象的内容：

```bash
rados -p cephfs.a.meta dump 10000000.00000000.inode | head -40
```

看目录项在哪个对象里：目录 `/demo` 的 dirfrag 对象名由
`CDir::get_ondisk_object()` 给出（`src/mds/CDir.h:get_ondisk_object`），
格式同样是 `<ino-hex>.<frag-hex>`。先用 `rados ls` 找出
`10000000.*` 开头的非 `.inode` 对象，然后：

```bash
rados -p cephfs.a.meta listomapkeys 10000000.00000000
rados -p cephfs.a.meta listomapvals 10000000.00000000
rados -p cephfs.a.meta getomapheader 10000000.00000000
```

`listomapkeys` 出来的就是 `dentry_key_t` 编码后的字符串。
按前面的分析，它的排序是 hash → name → snapid，
所以名字相近的目录项在 omap 里是挨着的。

看目录对象的头：omap header 是这个 dirfrag 的版本标记，
`getomapheader` 打出来是十六进制。

### 11.13.4 RGW 侧怎么观察

起一个带 RGW 的集群：

```bash
cd /path/to/ceph/build
MON=1 OSD=1 MGR=1 RGW=1 ../src/vstart.sh -n -d
```

RGW 起来之后池子就有了：

```bash
ceph osd pool ls | grep rgw
```

按 `init_zone_pool_names`（`src/rgw/rgw_zone.cc:init_zone_pool_names`），
至少会有 `.rgw.control`、`.rgw.meta:root`、`.rgw.buckets.data`、
`.rgw.buckets.index`、`.rgw.log` 这几个。

用 s3cmd 或者 aws cli 传一个对象：

```bash
aws --endpoint-url http://127.0.0.1:7480 s3 cp /etc/hostname s3://mybucket/
aws --endpoint-url http://127.0.0.1:7480 s3 ls s3://mybucket/
```

然后看索引池：

```bash
rados -p .rgw.buckets.index ls
```

会看到 `.dir.<bucket_id>` 这种对象。把 bucket_id 换成真实值：

```bash
rados -p .rgw.buckets.index listomapvals .dir.<bucket_id>
```

omap 里每个 key 是一个对象名，value 里是大小、etag、locator。
再在数据池里找那个对象：

```bash
rados -p .rgw.buckets.data ls | head
rados -p .rgw.buckets.data getomapval <对象名> user.rgw.meta
```

`user.rgw.` 前缀的 xattr 就是 RGW 存的对象元数据。

### 11.13.5 GDB 断点表

给 `ceph-mds` 和 `radosgw` 挂断点，先看这几处：

| 函数 | 文件:行号 | 断在这里看什么 |
| --- | --- | --- |
| `CInode::store` | `src/mds/CInode.cc:store` | inode 落盘：对象名、数据、目标池 |
| `CDir::_omap_commit_ops` | `src/mds/CDir.cc:_omap_commit_ops` | 目录提交：header 为什么最后写 |
| `MDLog::create` | `src/mds/MDLog.cc:create` | 日志对象怎么建起来 |
| `MDLog::replay` | `src/mds/MDLog.cc:replay` | 重放的起点和终点 |
| `MDLog::_replay_thread` | `src/mds/MDLog.cc:_replay_thread` | 日志循环怎么读 |
| `MDSRankDispatcher::handle_mds_map` | `src/mds/MDSRank.cc:handle_mds_map` | 角色变化怎么进来 |
| `MDSRank::standby_replay_restart` | `src/mds/MDSRank.cc:standby_replay_restart` | standby-replay 怎么追日志 |
| `Locker::issue_client_lease` | `src/mds/Locker.cc:issue_client_lease` | lease 的签发条件 |
| `Server::handle_client_mksnap` | `src/mds/Server.cc:handle_client_mksnap` | 快照创建的权限与流程 |
| `Client::get_caps` | `src/client/Client.cc:get_caps` | 客户端要 cap 的路径 |
| `Client::handle_cap_grant` | `src/client/Client.cc:handle_cap_grant` | cap 授予后属性怎么同步 |
| `Client::open_snapdir` | `src/client/Client.cc:ll_lookup_vino` | `.snap` 假目录怎么造 |
| `RGWGetObj::execute` | `src/rgw/rgw_op.cc:execute` | GET 的完整流程 |
| `RGWPutObj::execute` | 同上 | PUT 的完整流程 |
| `RGWRados::Bucket::UpdateIndex::prepare` | `src/rgw/driver/rados/rgw_rados.cc:complete` | 索引 prepare 怎么发起 |
| `RGWRados::cls_obj_prepare_op` | `src/rgw/driver/rados/rgw_rados.cc:cls_obj_prepare_op` | prepare 的 librados 侧 |
| `rgw_bucket_prepare_op` | `src/cls/rgw/cls_rgw.cc:rgw_bucket_prepare_op` | pending_map 怎么写 |
| `rgw_bucket_complete_op` | `src/cls/rgw/cls_rgw.cc:rgw_bucket_complete_op` | epoch 检查与提交 |

挂 MDS 断点的命令：

```bash
gdb -p $(pgrep -f 'ceph-mds -i a')
(gdb) b CInode::store
(gdb) b CDir::_omap_commit_ops
(gdb) c
```

对象类那一侧要单独挂，因为它跑在 OSD 进程里：

```bash
gdb -p $(pgrep -f 'ceph-osd')
(gdb) b rgw_bucket_prepare_op
(gdb) b rgw_bucket_complete_op
```

### 11.13.6 源码阅读顺序

按依赖关系排，建议分四轮：

**第一轮：RADOS 那一侧的契约。**
先读 `object.h:file_object_t`（`file_object_t`）、
`src/include/fs_types.h:file_layout_t`（`file_layout_t`）、
`src/include/rados.h:CEPH_SNAPDIR`（`CEPH_SNAPDIR`）。
这三个结构决定了 CephFS 侧的命名方式。

**第二轮：CephFS 的内存模型。**
`src/mds/CDentry.h` → `src/mds/CInode.h` → `src/mds/CDir.h` → `src/mds/MDCache.h`。
先把这四个类的关系画出来，再看 `MDCache::open_ino`
（`src/mds/MDCache.cc:open_ino`）怎么把一个 inode 从池子里读回来。

**第三轮：落盘与日志。**
`src/mds/CInode.cc:store`（store）→ `src/mds/CInode.cc:fetch`（fetch）→
`src/mds/CDir.cc:_omap_commit_ops`（commit）→ `src/mds/CDir.cc:_omap_fetch`（fetch omap）。

接着 `src/mds/MDLog.cc:create`（create）→ `src/mds/MDLog.cc:replay`（replay）→
`src/osdc/Journaler.h:Journaler`（Journaler 本体）。

**第四轮：角色与客户端。**
`src/mds/MDSMap.h:MDSMap`（状态枚举）→ `src/mds/MDSMap.cc:state_transition_valid`（转移校验）→
`src/mds/MDSRank.cc:handle_mds_map`（handle_mds_map）。

再往下 `src/mds/MDCache.cc:process_imported_caps`（rejoin）→
`src/mds/Server.cc:finish_force_open_sessions`（force open sessions）。

然后读客户端：`src/client/Client.cc:get_caps`（get_caps）→
`src/client/Client.cc:handle_cap_grant`（handle_cap_grant）→
`src/client/Client.cc:ll_lookup_vino`（open_snapdir）。

RGW 那一半的顺序：

`rgw_main.cc:main` → `rgw_appmain.cc:init_frontends1` →
`rgw_asio_frontend.cc:handle_connection`（handle_connection）→
`src/rgw/rgw_rest.h:op_get`（op_get 虚函数）→ `src/rgw/rgw_rest_s3.cc`（S3 handler）。

再往下 `src/rgw/rgw_op.h:RGWGetObj`（RGWGetObj）→ `src/rgw/rgw_sal.h:Driver`（sal::Driver）→
`src/rgw/rgw_sal_store.h:StoreDriver`（StoreDriver）。

落到 `src/rgw/driver/rados/rgw_sal_rados.h:RadosStore`（RadosStore）→
`src/rgw/driver/rados/rgw_rados.h:set_store`（RGWRados::Object）。

索引事务那条线单独走：
`src/rgw/driver/rados/rgw_rados.cc:prepare`（prepare）→
`src/rgw/driver/rados/rgw_rados.cc:cls_obj_prepare_op`（cls_obj_prepare_op）。

对象类那一侧是 `src/cls/rgw/cls_rgw.cc:rgw_bucket_prepare_op`（prepare op）和
`src/cls/rgw/cls_rgw.cc:rgw_bucket_complete_op`（complete op）。

### 11.13.7 相关测试文件

这些路径在 v22 树上真实存在，可以直接拿来读：

| 路径 | 测什么 |
| --- | --- |
| `src/test/mds/TestMDSAuthCaps.cc` | capability 授权规则的单元测试 |
| `src/test/mds/TestSessionFilter.cc` | 会话过滤 |
| `src/test/mds/TestStandbyAffinity.cc` | standby-replay 的排他性 |
| `src/test/mds/TestQuiesceAgent.cc` | quiesce 代理 |
| `src/test/mds/TestQuiesceDb.cc` | quiesce 状态库 |
| `src/test/fs/mds_types.cc` | `dentry_key_t` 等类型的编解码 |
| `src/test/fs/test_trim_caps.cc` | capability 回收 |
| `src/test/fs/test_ino_release_cb.cc` | inode 释放回调 |
| `src/test/rgw/test_rgw_zone.cc` | zone 配置 |
| `src/test/rgw/test_rgw_putobj.cc` | PUT 的端到端 |
| `src/test/rgw/test_rgw_shard_io.cc` | 分片索引 IO |
| `src/test/rgw/test_bilog.cc` | bilog |
| `src/test/rgw/test_datalog.cc` | datalog |
| `src/test/rgw/test_rgw_reshard.cc` | 索引重分片 |
| `src/test/rgw/rgw_sal_test_env.cc` | sal 层测试环境 |
| `src/test/cls_rgw/test_cls_rgw.cc` | 对象类本身 |

`src/test/mds/TestStandbyAffinity.cc` 特别值得读：
它验证的正是「同一个 rank 上不能同时有两个 MDS」
这条脑裂防护规则。

## 11.14 小结

1. MDS 自己就是 RADOS 客户端，用 `Objecter` 写元数据池，
   元数据池在一生中不能变（`src/mds/MDSRank.cc:MDSRank`）。
2. 目录树在内存里是 `CDentry` / `CInode` / `CDir` 三类对象；
   落盘时 inode 进 `<ino>.00000000.inode` 对象，目录项进 dirfrag 对象的 omap，
   文件数据按 `file_layout_t` 的 4 MB 一个对象进数据池。
3. 目录提交时 omap header 最后写，靠 RADOS 的消息有序性保证不会出现
   「header 说提交了但内容没写完」（`src/mds/CDir.cc:add_to_bloom`）。
4. MDS 的日志是 RADOS 对象上的线性字节流，由 `Journaler` 管理，
   崩溃后 `MDLog::replay` 重放已解析好的操作而不是原始请求；
   v22 的 MDS 日志不是 RocksDB。
5. v22 新增的 `MDSTable` 用 prepare/commit/rollback 三段式管理
   「需要多个 MDS 知道」的表（快照表），状态本身也存在 metadata pool。
6. 防脑裂靠的是 `MDSMap::state_transition_valid` 的状态机约束：
   standby-replay 只能退回 replay，不能直接变 active。
   老文章里的 `join_session` 机制在 v22 已经不存在。
7. capability 是 MDS 发给客户端的授权票据，分 auth / link / xattr / file 四类；
   lease 解决的是「缓存的数据还新鲜吗」，两者互补。
8. `.snap` 是客户端合成的假目录，服务端存的是 dentry 的 snapid 版本；
   它和 RADOS 快照是两回事，且不影响文件数据。
9. RGW 的元数据摊在一堆 `.rgw.*` 池里，桶索引对象叫 `.dir.<bucket_id>`；
   索引更新走 `cls_rgw` 的 prepare/complete 两阶段，靠 epoch 保证「后写赢」。
10. CephFS 把元数据集中到 MDS 换一致性，RGW 把元数据分散到多个池换扩展性；
    两者解决「跨对象原子性」的方式不同，一个用日志，一个用对象类。

## 11.15 v22 对照表

| 老文章里通常这么写 | v22（本树）实际是 |
| --- | --- |
| MDS 日志用 RocksDB 存 | 日志是 `Journaler` 写的 RADOS 对象；`grep rocksdb src/mds/` 零结果 |
| MDS 和客户端用 `join_session` / `MDSJoinMessage` 握手 | v22 没有 join 消息；改成 `MClientSession`（`CEPH_SESSION_OPEN`）会话模型 |
| MDS 用 `MDSMap` 管所有角色，`FSMap` 只是容器 | 两者都在，`FSMap::create_filesystem`（`src/mds/FSMap.cc:create_filesystem`）创建带 metadata_pool 的文件系统条目 |
| CephFS 快照是 RADOS 快照 | `.snap` 是客户端合成的假目录（`CEPH_SNAPDIR`），服务端存 dentry 的 snapid 版本 |
| 快照目录项要按 omap key 范围读 | `src/mds/CDir.cc:fetch` 仍是 FIXME，未实现 |
| `RGWProcess` + `ThreadPool` 是 RGW 唯一的请求模型 | beast + boost::asio 协程是默认（`rgw_beast_enable_async` 默认 true），旧模型仍在但不再是默认 |
| RGW 有 civetweb 前端 | civetweb 实现已删除，只剩 beast |
| RGW 的存储抽象是 `RGWSalRados` | 拆成三层：`rgw::sal::Driver` → `rgw::sal::StoreDriver` → `RadosStore`（`src/rgw/rgw_sal_store.h:StoreDriver`） |
| 桶索引对象叫 `<bucket_id>.dir` 或 `dir.<bucket_id>` | 叫 `.dir.<bucket_id>`，分片后是 `.dir.<bucket_id>.<gen>.<shard>`（`src/rgw/services/svc_bi_rados.cc:open_bucket_index`） |
| 桶索引默认 2 的幂次分片 | 默认 11（`src/rgw/rgw_zone_types.h:default_bucket_index_max_shards`），为了扩容时减少搬迁 |
| CephFS 的池叫 `cephfs_metadata` / `cephfs_data` | 名字由使用者定；vstart 建的是 `cephfs.a.meta` / `cephfs.a.data`（`src/vstart.sh`） |
| vstart 是 `src/vstart/vstart.py` | 已删除，换成了 bash 脚本 `src/vstart.sh`，参数用环境变量（`MON=3 OSD=1 MDS=1`） |
| RGW 的 `RGWObject` 是对象抽象 | 没有这个类；抽象是 `rgw::sal::Object` + `rgw::sal::StoreObject`，实现是 `RadosObject` / `RGWRados::Object` |
| MDS 的 `TABLE_ANCHOR` 锚点表已经能用 | `MDSRank::get_table_client` 对 `TABLE_ANCHOR` 返回 NULL（`src/mds/MDSRank.cc:get_table_client`），还没接上 |

### 11.15.1 源码入口清单

| 想弄清的事 | 先打开的文件 |
| --- | --- |
| MDS 的元数据落点 | `src/mds/CInode.cc:mark_dirty_rstat`、`src/mds/CDir.cc:_omap_commit_ops` |
| MDS 日志的读写 | `src/osdc/Journaler.h:Journaler`、`src/mds/MDLog.cc:shutdown` |
| 角色与故障转移 | `src/mds/MDSMap.cc:state_transition_valid`、`src/mds/MDSRank.cc:handle_mds_map` |
| 客户端能力与租约 | `src/client/Client.cc:send_cap`、`src/mds/Locker.cc:issue_client_lease` |
| 快照目录 | `src/client/Client.cc:add_update_inode`、`src/mds/Server.cc:handle_client_setvxattr` |
| RGW 请求路径 | `src/rgw/rgw_op.h:RGWGetObj`、`src/rgw/rgw_sal.h:Driver` |
| 桶索引事务 | `src/rgw/driver/rados/rgw_rados.cc:complete`、`src/cls/rgw/cls_rgw.cc:rgw_bucket_prepare_op` |
| 离线读 CephFS 元数据 | `src/tools/cephfs/cephfs-tool.cc`、`src/tools/cephfs/cephfs-journal-tool.cc` |

---

- 上一章：[10 librados 客户端库那一侧](../../L3-object-semantics/learning-path/10-librados客户端库那一侧.md)
- 下一章：[12 objclass / cls 与新架构](./12-objclass与新架构.md)
- 相关：[08 RADOS 对象语义](../../L3-object-semantics/learning-path/08-RADOS对象语义.md)
- 返回：[Ceph 源码学习之路](../../L1-getting-started/ceph源码学习之路.md)
