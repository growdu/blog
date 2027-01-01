---
description: "用 repmgr 搭建 PostgreSQL 一主一备：编译 repmgr、写 repmgr.conf、primary register、standby clone 与 register，并对照 PG 18 源码说明每一步背后发生了什么、怎么验证、有哪些坑。"
---
# repmgr搭建集群

这篇讲的是**用 repmgr 这个第三方工具**把 PostgreSQL 组成一主一备的复制集群。

repmgr 不在 PostgreSQL 内核里，它是 EDB 维护的一个外部套件，自己编译、自己装扩展、自己连库。

所以本文的引用分两类：讲 **PostgreSQL 自身机制**（WAL 级别、流复制、复制槽、standby.signal）的地方，行号取自 PostgreSQL 源码树 `REL_18_7`；讲 **repmgr 自身**（命令、参数、配置文件项）的地方，出处一律是 repmgr 官方文档。

## repmgr 在复制链路里的位置

PostgreSQL 自带的流复制是「一对多」的裸复制：`walsender` 从主库拉 WAL，备库的 `walreceiver` 通过 TCP 连上来收。

repmgr 做的事情是**在这个裸复制之上加一层控制面**：节点注册、克隆备库、监控、故障转移、切换。它不替代 PG 的复制协议。

也就是说，repmgr 下发的每一个动作，最后都落回 PostgreSQL 的复制命令上：

| repmgr 动作 | 落到 PG 的命令 | PG 侧入口 |
| --- | --- | --- |
| `standby clone` | `BASE_BACKUP` | `src/backend/backup/basebackup.c:SendBaseBackup` |
| `standby register` / 建槽 | `CREATE_REPLICATION_SLOT` | `src/backend/replication/walsender.c:CreateReplicationSlot` |
| 探测上下游 | `IDENTIFY_SYSTEM` | `src/backend/replication/walsender.c:IdentifySystem` |
| 备库收流 | `START_REPLICATION` | `src/backend/replication/walsender.c:StartReplication` |
| 提升为主 | `pg_promote()` | `src/backend/access/transam/xlogfuncs.c:pg_promote` |

这些命令的解析入口是 `exec_replication_command()`，它已经被并进 `walsender.c`（`src/backend/replication/walsender.c:exec_replication_command`），由 `src/backend/tcop/postgres.c:PostgresMain` 在普通后端的命令分发里调用。

换句话说：**主库必须先具备流复制能力，repmgr 才有事可做**。所以我们先看 PG 侧的前置条件。

## 编译

```shell
git clone git@github.com:EnterpriseDB/repmgr.git
```
检查pg是否安装，主要看pg_config在不在$PATH下面。

```shell
pg_config --help
```
然后使用如下命令编译

```shell
./configure
make
make install
```
repmgr5.3与pg15对应，使用其他对应关系有可能会编译报错，编译完成后repmgr会放在pg的二进制目录下。

上面这套步骤就是 repmgr 官方文档《Installing repmgr from source code》给出的做法：*Ensure `pg_config` for the target PostgreSQL version is in `$PATH`*，然后 `./configure && make install`。

因为 repmgr 编译期要靠 `pg_config` 去找 PostgreSQL 的头文件和库。`$PATH` 里那个 `pg_config` 属于哪个大版本，编出来的 repmgr 就绑哪个大版本——这就是「对应关系」说法的由来。

（原文写的是「repmgr5.3与pg15对应」。官方兼容性矩阵更精确：**PostgreSQL 15 从 repmgr 5.3.3 起才支持**，5.3.1 那格还标着「PostgreSQL 15 supported from repmgr 5.3.3」。）

版本对应表（出自 repmgr 文档 2.1.1 节 compatibility matrix）：

| repmgr 版本 | 支持的 PostgreSQL | 状态 |
| --- | --- | --- |
| 5.5.0 | 13, 14, 15, 16, 17 | 当前版本 |
| 5.4.1 | 10, 11, 12, 13, 14, 15 | 维护中 |
| 5.3.1 | 9.4 – 15 | 维护中 |
| 5.2 / 5.1 / 5.0 / 4.x / 3.x / 2.x | 更老 | 已停止维护 |

同一个文档的首页摘要写的是「for use with PostgreSQL 13 - PostgreSQL 18」，比矩阵表格多一格 18；两个数字都在官方文档里，以哪个为准请以你手上那份 repmgr 文档为准。

## 运行

### 主库

- 创建数据库

  ```shell
  initdb -D data -A trust -U system
  ```

- 运行数据库

  ```shell
  pg_ctl -D data -l data/pg.log start
  ```

- 连接数据库

  ```shell
  psql -U system -d postgres -p 5432
  ```

- 创建repmgr用户

  ```shell
  createuser -s repmgr
  createdb repmgr -O repmgr
  ```

  官方 quickstart 就是这两句：`createuser -s repmgr` 建超级用户，`createdb repmgr -O repmgr` 建元数据库。

  为什么必须是超级用户？`repmgr primary register` 会顺带安装 `repmgr` 扩展。

  官方文档在命令页写得很直白：*repmgr will attempt to install the repmgr extension as part of this command, however this will fail if the `repmgr` user is not a superuser*。

  扩展装好后建议把 search_path 也设上：

  ```sql
  ALTER USER repmgr SET search_path TO repmgr, "$user", public;
  ```

- 主库的复制参数

  官方 quickstart 给的是这一组：

  ```conf
  max_wal_senders = 10
  max_replication_slots = 10
  wal_level = 'hot_standby'
  hot_standby = on
  archive_mode = on
  archive_command = '/bin/true'
  ```

  `wal_level = 'hot_standby'` 是 PG 9.6 之前的写法；在 PG 18 里它已经被当作 `replica` 的别名。枚举表在 `src/backend/access/rmgrdesc/xlogdesc.c:wal_level_options`：

  ```c
  const struct config_enum_entry wal_level_options[] = {
  	{"minimal", WAL_LEVEL_MINIMAL, false},
  	{"replica", WAL_LEVEL_REPLICA, false},
  	{"archive", WAL_LEVEL_REPLICA, true},	/* deprecated */
  	{"hot_standby", WAL_LEVEL_REPLICA, true},	/* deprecated */
  	{"logical", WAL_LEVEL_LOGICAL, false},
  	{NULL, 0, false}
  };
  ```

  PG 18 写 `wal_level = replica` 就够了。低于 `replica` 意味着不写 WAL，宏 `XLogIsNeeded()` 直接为假（`src/include/access/xlog.h:XLogIsNeeded`），整套复制无从谈起。

  `max_wal_senders` 默认就是 10（`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`），是 `PGC_POSTMASTER` 级参数，改它必须重启。`max_replication_slots` 只有在 `repmgr.conf` 里把 `use_replication_slots` 设成 `true` 时才需要。

  这两个参数都是 `PGC_POSTMASTER`，含义见 `ConfigureNamesInt` 与 `src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`。

- 放开复制连接

  ```conf
  local   replication   repmgr                              trust
  host    replication   repmgr      127.0.0.1/32            trust
  host    replication   repmgr      192.168.1.0/24          trust
  ```

  官方 quickstart 给的就是这个形状（测试用的 `trust`，生产要换成 `scram-sha-256`）。

  复制的 `pg_hba.conf` 记录类型是 `replication`，它匹配的是带 `replication=database` 的连接，跟普通业务库连接是两套条目。

### repmgr.conf

必填四项，出自 repmgr 文档《Required configuration file settings》：

```conf
node_id=1
node_name='node1'
conninfo='host=node1 user=repmgr dbname=repmgr connect_timeout=2'
data_directory='/var/lib/postgresql/data'
```

`node_id` 是大于 0 的唯一整数；`node_name` 最长 63 个可打印 ASCII 字符，官方特别提醒**别用 `primary`、`standby1` 这种带角色的名字**，因为角色会变。

`conninfo` 是本节点的连接串，集群里所有节点都要能靠它连回本节点。`data_directory` 在 PG 实例没起来时用来定位数据目录。

常配的可选项：

| 参数 | 作用 |
| --- | --- |
| `pg_bindir` | `pg_ctl`/`pg_basebackup` 不在 `$PATH` 时指定其目录 |
| `replication_user` | 用哪个用户去做复制连接，默认取 `conninfo` 里的用户 |
| `location` | 机房/站点标识，故障转移时用它判断可见性 |
| `priority` | 提升优先级，默认 100；设为 0 表示永不被提升 |
| `use_replication_slots` | 是否使用物理复制槽，默认 no |
| `ssh_options` | 建议 `-q -o ConnectTimeout=10` |

`repmgr.conf` 不要放在 PGDATA 里，否则重装 PG 时会被覆盖掉。

### 注册主库

```shell
repmgr -f /etc/repmgr.conf primary register
```

输出大致是这样：

```
INFO: connecting to primary database...
NOTICE: attempting to install extension "repmgr"
NOTICE: "repmgr" extension successfully installed
NOTICE: primary node record (id: 1) registered
```

先跑 `--dry-run` 只查前置条件最省事；`-F/--force` 用来覆盖已存在的节点记录。这个命令还会往 `repmgr.events` 里写 `cluster_created` 和 `primary_register` 两条事件。

注册完可以查元数据表：

```sql
SELECT * FROM repmgr.nodes;
```

### 备库

备库**不要**先 `initdb`，只要把目标数据目录建出来、属主设成 postgres、权限设成 `0700`。repmgr 会往这个目录里放主库的副本；如果目录里已经有了一个 PG 实例，repmgr 会拒绝执行。

先干跑一遍看前置条件：

```shell
repmgr -h node1 -U repmgr -d repmgr -f /etc/repmgr.conf standby clone --dry-run
```

```
NOTICE: checking for available walsenders on source node (2 required)
INFO: sufficient walsenders available on source node (2 required)
NOTICE: standby will attach to upstream node 1
INFO: all prerequisites for "standby clone" are met
```

注意 **2 required**：repmgr 用 `pg_basebackup -X stream` 做克隆，备份期间要额外开一条 walsender 把 WAL 流过来，所以主库的 `max_wal_senders` 要比备库数多留一个。

去掉 `--dry-run` 实跑：

```shell
repmgr -h node1 -U repmgr -d repmgr -f /etc/repmgr.conf standby clone
```

它实际执行的就是 `pg_basebackup -l "repmgr base backup" -D <datadir> -h node1 -U repmgr -X stream`。

**PG 侧发生了什么**：`pg_basebackup` 走的是复制协议里的 `BASE_BACKUP` 命令，服务端入口是 `src/backend/backup/basebackup.c:SendBaseBackup`；`-X stream` 让备库在备份期间另开一条 `START_REPLICATION` 连接同步 WAL。

`-R/--write-recovery-conf`（`src/bin/pg_basebackup/pg_basebackup.c:main`）会额外写恢复配置。写什么、写到哪，由 `WriteRecoveryConfig()` 决定（`src/fe_utils/recovery_gen.c:WriteRecoveryConfig`）：

- PG 12 及以后追加到 `postgresql.auto.conf`；
- 同时在数据目录里创建一个**空的** `standby.signal`（`src/fe_utils/recovery_gen.c:WriteRecoveryConfig`）。

`standby.signal` 的作用是告诉 PG「这个数据目录是备库，要进流复制模式」。PG 启动时读它，standby 优先于 recovery.signal，代码注释在 `src/backend/access/transam/xlogrecovery.c:readRecoverySignalFile`。

备库起来之后，startup 进程会去请 walreceiver 干活。

链路是 `src/backend/access/transam/xlogrecovery.c:WaitForWALToBecomeAvailable` 调 `RequestXLogStreaming()`，postmaster 再 fork 出 walreceiver 进程。

前者在 `src/backend/replication/walreceiverfuncs.c:RequestXLogStreaming`，后者在 `src/backend/postmaster/postmaster.c:LaunchMissingBackgroundProcesses`。

### 注册备库并验证

```shell
repmgr -f /etc/repmgr.conf standby register
```

```
NOTICE: standby node "node2" (ID: 2) successfully registered
```

`standby register` 默认会等 30 秒备库可用再报错，`--wait-start` 可以调这个超时（0 表示不限）；`--wait-sync` 会等节点记录同步回备库再退出。

验证分三层：

```shell
repmgr -f /etc/repmgr.conf cluster show
```

```
 ID | Name  | Role    | Status    | Upstream | Location | Priority | Timeline | Connection string
----+-------+---------+-----------+----------+----------+----------+----------+-----------------------------------------
 1  | node1 | primary | * running |          | default  | 100      | 1        | host=db_node1 dbname=repmgr user=repmgr
 2  | node2 | standby |   running | node1    | default  | 100      | 1        | host=db_node2 dbname=repmgr user=repmgr
```

`*` 表示本节点就是当前命令所在的节点；`!` 表示实际角色与元数据不符；`?` 表示连不上。

再看 PG 自己的视图（备库上）：

```sql
SELECT * FROM pg_stat_wal_receiver;
```

主库上看发送侧：

```sql
SELECT pid, application_name, state, sent_lsn, write_lsn, flush_lsn, replay_lsn FROM pg_stat_replication;
```

`state = streaming` 才算真连上了。这两个视图的实现分别在 `src/backend/replication/walreceiver.c:pg_stat_get_wal_receiver` 和 `src/backend/replication/walsender.c:ProcessStandbyReplyMessage`。

最后用 `pg_controldata` 看集群状态：

```shell
pg_controldata -D /var/lib/postgresql/data | grep -E "cluster state|recovery ending"
```

```
Database cluster state:           in archive recovery
Minimum recovery ending location: 0/7000538
```

`in archive recovery` 说明备库处于恢复中。输出字段定义见 `main()` 与 `src/bin/pg_controldata/pg_controldata.c:main`。

## 取舍与代价

| 方案 | 代价 | 适用场景 |
| --- | --- | --- |
| 裸流复制 + 脚本 | 自己写监控、切换、fencing | 单机/双节点、已有运维体系 |
| repmgr | 多一个外部守护进程 + 一套元数据库，节点间要互通 SSH（切换时） | 传统一主多备机房架构 |
| Patroni + etcd | 要维护 etcd 集群，架构更重 | 已经是 K8s/云原生的团队 |

选复制槽还是 `wal_keep_size`？`wal_keep_size`（`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`）是「保留最近 N MB WAL」，备库掉线超过这个窗口就追不上，只能重新做基础备份；复制槽是「按备库的实际消费位置保留」，备库掉线多久就留多久，代价是主库磁盘被拖住。

`use_replication_slots=true` 时，主库的 `max_replication_slots` 必须大于等于接入的备库数，否则建槽直接报错：`replication slots can only be used if "max_replication_slots" > 0`（`slot.c:CheckSlotRequirements` 附近）。

## 坑与校验

1. **`pg_config` 指向错版本**。`$PATH` 里如果同时有 pg15 和 pg18 的 `pg_config`，编出来的 repmgr 绑的是先找到的那个。先跑 `pg_config --version` 确认。

2. **`repmgr` 用户不是超级用户**。扩展装不上时，`repmgr primary register` 会直接失败。官方给的替代方案是手动先装扩展，或者在命令上加 `--superuser` 指定另一个超级用户。

3. **备库目录已经 initdb 过**。repmgr 拒绝往已有 PG 实例的目录里克隆。要重来就先把目录清空，权限 `0700`。

4. **节点记录没同步回备库**。`repmgr standby register` 之后，备库的 `repmgr.nodes` 可能还没更新，这时在备库上启动 repmgrd 会出问题。加 `--wait-sync=60` 等它同步完。

5. **`wal_level` 没提到 `replica` 就重启**。这个参数是 `PGC_POSTMASTER`（`src/backend/utils/misc/guc_tables.c:ConfigureNamesEnum`），改完必须重启；忘记重启的话备库起来会直接拒绝建槽，报 `replication slots can only be used if "wal_level" >= "replica"`。

6. **别用带角色的 node_name**。`standby1` 变成主库之后名字会骗人，官方文档专门为此写了警告。

## 小结

repmgr 集群的骨架是四件事：主库 PG 参数到位、`repmgr.conf` 写全、`primary register` 建元数据、`standby clone` + `standby register` 把备库拉进来。

所有复制行为最终仍由 PG 内核的 `walsender`/`walreceiver` 完成，repmgr 只负责编排和元数据。验证时不要只信 `repmgr cluster show`，再对着 `pg_stat_replication` 和 `pg_stat_wal_receiver` 确认 `streaming` 状态，才算真的通了。

## reference

1. repmgr 官方文档（当前版本）：https://repmgr.org/docs/current/index.html
2. repmgr 源码：https://github.com/EnterpriseDB/repmgr
3. PostgreSQL 18 源码树（本文行号出处）：`REL_18_7`
