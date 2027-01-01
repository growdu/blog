---
description: "repmgr 是 EDB 维护的 PostgreSQL 复制管理工具，由 repmgr 命令行与 repmgrd 守护进程组成。本文讲清节点分类、选举机制、扩展元数据表，并对照 PG 18 源码说明每个动作最终落到内核的哪条复制命令。"
---
# repmgr

本文讲 repmgr 这个第三方工具：它怎么给 PostgreSQL 集群的节点分类、故障转移时按什么规则选主、元数据存在哪张表里，以及每个动作最终落到 PG 18 内核的哪条复制命令。

repmgr用于管理 PostgreSQL 服务器集群内的复制和故障转移。repmgr 支持并增强了 PostgreSQL 的内置流复制，它提供了一个单一的读/写主服务器和一个或多个只读备用服务器。

repmgr 流复制管理工具对 PostgreSQL 集群节点的管理是基于分布式的管理方式。集群每个节点都具备一个 repmgr.conf 配置文件，用来记录本节点的 ID、节点名称、连接信息、数据库的 PGDATA 目录等配置参数。在完成参数配置后，就可以通过 repmgr 命令实现对集群节点的 “**一键式**” 部署。

其架构如下图![](./pgsql_image/repmgr_structure.png)

集群节点部署完成后，每个节点都可通过 repmgrd 守护进程来监控节点数据库状态；每个节点元数据表可独立维护，这些元数据表将记录所有集群节点的信息。

## repmgr 在复制链路里的位置

repmgr 本身**不实现复制协议**。它是 PostgreSQL 内核流复制之上的一层控制面：所有数据搬运都还是 `walsender` 和 `walreceiver` 在做，repmgr 只负责「编排 + 元数据 + 选主」。

本文针对 PostgreSQL 18.x（源码树 `REL_18_7`）。repmgr 官方文档 5.5.0 首页的摘要写的是 *for use with PostgreSQL 13 - PostgreSQL 18*，版本边界以那份文档为准。

repmgr 的每个动作，最终都落回内核的复制命令上。命令的分发入口是 `exec_replication_command()`，它已经被并进 `src/backend/replication/walsender.c:exec_replication_command`，由 `src/backend/tcop/postgres.c:PostgresMain` 在普通后端的命令分发里调用：

```c
					if (am_walsender)
					{
						if (!exec_replication_command(query_string))
							exec_simple_query(query_string);
					}
					else
						exec_simple_query(query_string);
// src/backend/tcop/postgres.c:4768-4774
```

`exec_replication_command()` 解析出命令类型后走一条 switch 分支，四个最常被 repmgr 用到的分支长这样（`src/backend/replication/walsender.c:exec_replication_command`）：

```c
	switch (cmd_node->type)
	{
		case T_IdentifySystemCmd:
			cmdtag = "IDENTIFY_SYSTEM";
			set_ps_display(cmdtag);
			IdentifySystem();
			EndReplicationCommand(cmdtag);
			break;

		case T_ReadReplicationSlotCmd:
			cmdtag = "READ_REPLICATION_SLOT";
			set_ps_display(cmdtag);
			ReadReplicationSlot((ReadReplicationSlotCmd *) cmd_node);
			EndReplicationCommand(cmdtag);
			break;

		case T_BaseBackupCmd:
			cmdtag = "BASE_BACKUP";
			set_ps_display(cmdtag);
			PreventInTransactionBlock(true, cmdtag);
			SendBaseBackup((BaseBackupCmd *) cmd_node, uploaded_manifest);
			EndReplicationCommand(cmdtag);
			break;

		case T_CreateReplicationSlotCmd:
			cmdtag = "CREATE_REPLICATION_SLOT";
			set_ps_display(cmdtag);
			CreateReplicationSlot((CreateReplicationSlotCmd *) cmd_node);
			EndReplicationCommand(cmdtag);
			break;
// src/backend/replication/walsender.c:2155-2184
```

对照表如下，repmgr 的子命令、内核命令、源码入口三列一一对应：

| repmgr 动作 | 内核复制命令 | PG 18 源码入口 |
| --- | --- | --- |
| `standby clone` 探测上游 | `IDENTIFY_SYSTEM` | `src/backend/replication/walsender.c:IdentifySystem` |
| `standby clone` 拉基础备份 | `BASE_BACKUP` | `src/backend/backup/basebackup.c:SendBaseBackup` |
| `standby register` 建物理槽 | `CREATE_REPLICATION_SLOT` | `src/backend/replication/slotfuncs.c:pg_create_physical_replication_slot` |
| 备库收流 | `START_REPLICATION` | `src/backend/replication/walsender.c:StartReplication` |
| `standby promote` | `pg_promote()` | `src/backend/access/transam/xlogfuncs.c:pg_promote` |

## repmgr 节点分类

repmgr 官方文档 1.1 节把概念分得很清楚，其中几个是理解 repmgr 的前提：

| 概念 | 含义 |
| --- | --- |
| replication cluster | 通过流复制连起来的 PostgreSQL 服务器网络 |
| node | 集群里的一台 PostgreSQL 服务器 |
| upstream node | 备库连上去收流的那个节点，可以是主库，也可以是另一台备库（级联复制） |
| failover | 主库挂了，把合适的备库提升成新主库 |
| switchover | 计划内维护，需要可控地把主备角色对调 |
| fencing | 提升新主之后必须把旧主隔离掉，否则会裂脑 |

落到元数据表上，节点有四种类型。repmgr 5.5 的扩展 SQL 里 `repmgr.nodes` 的 `type` 列有这条 CHECK 约束：

```sql
  type             TEXT        NOT NULL CHECK (type IN('primary','standby','witness','bdr')),
```

- **primary**：唯一的可写节点。
- **standby**：只读副本，从 upstream node 收流。
- **witness**：见证节点，**不属于复制集群**，只存一份 repmgr 元数据副本，用来在跨机房场景下提供「第三票」。
- **bdr**：双向复制节点类型，repmgr 里保留了这条枚举值。

见证节点的官方定义是：*a normal PostgreSQL instance which is not part of the streaming replication cluster*。

它的用途是在故障转移时提供证据，证明**是主库本身不可用**，而不是两个机房之间断了网络。

官方文档强调了一条硬约束：见证节点绝不能和集群里任何节点装在同一台物理机上，否则主机故障会把它一起带走，那票就白投了。

## repmgr 选举原理

自动故障转移是 repmgrd 的活。官方文档 12.3 节给出的判定顺序是 **LSN > Priority > Node_ID**：

1. 先比 LSN。收 WAL 位置靠后的节点优先，理由是它的数据最新。
2. LSN 相同则比 `priority`（默认 100，**数值大的优先**）。官方文档补充了一句边界：`priority` 只在「有两个及以上候选」时才参与比较；`priority=0` 则永远不会被提升，哪怕没有别的候选。
3. priority 也相同则比 `node_id`，**小的优先**。

repmgrd 侧的判定代码长这样（repmgr 仓库 `repmgrd-physical.c`，`get_failover_candidate()` 一带）：

```c
			/* get node's last receive LSN - if "higher" than current winner, current node is candidate */
			cell->node_info->last_wal_receive_lsn = sibling_replication_info.last_wal_receive_lsn;

			log_info(_("last receive LSN for sibling node \"%s\" (ID: %i) is: %X/%X"),
					 cell->node_info->node_name,
					 cell->node_info->node_id,
					 format_lsn(cell->node_info->last_wal_receive_lsn));

			/* compare LSN */
			if (cell->node_info->last_wal_receive_lsn > candidate_node->last_wal_receive_lsn)
			{
```

LSN 相同之后落到 priority 与 node_id 的比较：

```c
				if (cell->node_info->priority > candidate_node->priority)
				{
					log_info(_("node \"%s\" (ID: %i) has higher priority (%i) than current candidate \"%s\" (ID: %i) (%i)"),
							 cell->node_info->node_name,
							 cell->node_info->node_id,
							 cell->node_info->priority,
							 candidate_node->node_name,
							 candidate_node->node_id,
							 candidate_node->priority);

					candidate_node = cell->node_info;
				}
				else if (cell->node_info->priority == candidate_node->priority)
				{
					if (cell->node_info->node_id < candidate_node->node_id)
					{
						log_info(_("node \"%s\" (ID: %i) has same priority but lower node_id than current candidate \"%s\" (ID: %i)"),
								 cell->node_info->node_name,
								 cell->node_info->node_id,
								 candidate_node->node_name,
								 candidate_node->node_id);

						candidate_node = cell->node_info;
					}
				}
```

`priority=0` 的处理在同一个文件更早的位置：

```c
	/* node priority is set to zero - don't become a candidate, and lose by default */
	if (local_node_info.priority <= 0)
	{
		log_notice(_("this node's priority is %i so will not be considered as an automatic promotion candidate"),
				   local_node_info.priority);

		return ELECTION_LOST;
	}
```

`priority` 写在 `repmgr.conf` 里，但官方文档 13.1 节特别标注：改 `priority` 这类参数要走 `repmgr standby register --force`，因为它们要落到 `repmgr.nodes` 表里才能对全集群可见，**改完还得重启 repmgrd**。

### 触发故障转移之前的三道关卡

选举不是「连不上就提升」。repmgrd 要先过三关：

**第一关：重连重试。** 官方文档 13.1 节给的默认值是 `reconnect_attempts`（默认 6 次）和 `reconnect_interval`（默认 10 秒）。也就是说主库挂了以后，备库先老老实实重连 **6 次 × 10 秒 ≈ 60 秒**，才考虑故障转移。这段时间是业务自己感知到的「切换窗口」下限。

**第二关：位置一致性。** 跨机房场景下，repmgr 4 引入的 `location` 参数用来做「机房可见性」判定。官方文档 12.2 节说得很直接：如果当前主库所在 location 还有别的节点活着，repmgrd 就认定是**网络中断**而不是主库故障，此时**不提升任何其他 location 的节点**，只进入 degraded monitoring 模式等主库回来。

**第三关：主库可见性共识。** 更复杂的拓扑里，部分备库连不上主库但连得上其它备库。这时（repmgr 4.4 起，需 `primary_visibility_consensus=true` 且**所有节点都配**）repmgrd 会去问每个兄弟节点「你最后一次看到主库是什么时候」，只要有节点说「刚刚还看到」，就判定主库还活着，取消选举：

```
 [2019-05-17 05:36:12] [NOTICE] node 3 last saw primary node 1 second(s) ago, considering primary still visible
 [2019-05-17 05:36:12] [NOTICE] node 4 last saw primary node 0 second(s) ago, considering primary still visible
 [2019-05-17 05:36:12] [NOTICE] 2 nodes can see the primary
 [2019-05-17 05:36:12] [NOTICE] cancelling failover as some nodes can still see the primary
```

### 提升动作在内核里怎么落地

repmgr 判定完要提升某个备库，最终调用的是内核的 `pg_promote()`（`src/backend/access/transam/xlogfuncs.c:pg_promote`）。官方文档 6 章说：从 PostgreSQL 12 起 repmgr 优先用 `pg_promote()`，没有权限就回退到 `pg_ctl promote`。

`pg_promote()` 本身不直接改状态，而是**创建一个 promote 信号文件**。之后由 startup 进程在恢复循环里检查这个文件（`src/backend/access/transam/xlogrecovery.c:CheckForStandbyTrigger`）：

```c
static bool
CheckForStandbyTrigger(void)
{
	if (LocalPromoteIsTriggered)
		return true;

	if (IsPromoteSignaled() && CheckPromoteSignal())
	{
		ereport(LOG, (errmsg("received promote request")));
		RemovePromoteSignalFiles();
		ResetPromoteSignaled();
		SetPromoteIsTriggered();
		return true;
	}

	return false;
}
// src/backend/access/transam/xlogrecovery.c:4497-4513
```

`RemovePromoteSignalFiles()` 就是 `unlink(PROMOTE_SIGNAL_FILE)`（`src/backend/access/transam/xlogrecovery.c:RemovePromoteSignalFiles`）。

信号文件被消费掉之后，恢复流程走 `FinishWalRecovery()`（`src/backend/access/transam/xlogrecovery.c:FinishWalRecovery`），节点从「恢复中」变成「可写」。

`pg_ctl promote` 走的是同一条路：它在数据目录下创建 `promote` 文件（`src/bin/pg_ctl/pg_ctl.c:do_promote`）。所以两种提升方式在 PG 18 里最终是同一个机制。

## repmgr工具

repmgr主要由两个执行程序组成，一个为repmgr，另一个repmgrd。

- repmgr

  repmgr 是一个执行管理任务的命令行工具，方便进行 PostgreSQL 服务器集群的管理。具备以下功能特点：

  - 主从切换
  - 设置备用服务器
  - promote设备
  - 显示复制集群中服务器状态

- repmgrd

  repmgrd 是一个守护进程，它主动监视复制集群中的服务器并支持以下任务：

  - 记录和监控复制集群信息
  - 故障检查和故障转移
  - 集群事件通知

repmgrd 要能跑起来，`postgresql.conf` 里必须加上 `shared_preload_libraries = 'repmgr'`，官方文档 13.1 节写明改这个参数需要重启 PostgreSQL。

自动故障转移还要求 `repmgr.conf` 里配齐三项（官方文档 13.1.1 节）：`failover`、`promote_command`、`follow_command`。典型配置是：

```conf
failover=automatic
promote_command='/usr/bin/repmgr standby promote -f /etc/repmgr.conf --log-to-file'
follow_command='/usr/bin/repmgr standby follow -f /etc/repmgr.conf --log-to-file'
```

`failover=manual` 则让 repmgrd 只监控不自动切换。上游断掉时不采取任何故障转移动作，改为写一条 `standby_disconnect_manual` 事件通知，等人工介入。

## repmgr扩展

为了有效地管理复制集群，repmgr 需要将集群中节点的相关信息存储在 repmgr 专用数据库表中。此架构由 repmgr 扩展自动创建，该扩展在初始化由 repmgr 管理的集群（repmgr primary register）的第一步中安装，并包含以下对象：

- Tables：
  - `repmgr.events`: records events of interest
  - `repmgr.nodes`: 复制集群中每个节点的连接和状态信息
  - `repmgr.monitoring_history`: repmgrd 写入的历史备用监控信息
- Views：
  - `repmgr.show_nodes`: 基于 `repmgr.nodes` 表，另外显示服务器上游节点的名称
  - `repmgr.replication_status`: 当启用 repmgrd 的监控时，显示每个 standby 的监控状态。repmgr 元数据信息可以存储在已有的数据库或在自己的专用数据库。

repmgr 5.5 的扩展 SQL 里，`repmgr.nodes` 的完整列定义是这样的：

```sql
CREATE TABLE repmgr.nodes (
  node_id          INTEGER     PRIMARY KEY,
  upstream_node_id INTEGER     NULL REFERENCES nodes (node_id) DEFERRABLE,
  active           BOOLEAN     NOT NULL DEFAULT TRUE,
  node_name        TEXT        NOT NULL,
  type             TEXT        NOT NULL CHECK (type IN('primary','standby','witness','bdr')),
  location         TEXT        NOT NULL DEFAULT 'default',
  priority         INT         NOT NULL DEFAULT 100,
  conninfo         TEXT        NOT NULL,
  repluser         VARCHAR(63) NOT NULL,
  slot_name        TEXT        NULL,
  config_file      TEXT        NOT NULL
);
```

从这张表能读出不少设计意图：

- `upstream_node_id` 是自引用外键，且是 **DEFERRABLE**。级联复制拓扑（A 连 B 连 C）要靠延迟外键才能建得起来。
- `priority` 的 DEFAULT 就是 **100**，与官方文档 13.1.2 节说的默认优先级一致。
- `location` 的 DEFAULT 是 `'default'`，对应文档 12.2 节里「未设置 location 时所有节点属于同一机房」的语义。
- `slot_name` 可空。`use_replication_slots=no`（默认）时这一列就是 NULL。

`repmgr.show_nodes` 视图就是 `repmgr.nodes` 自连接一次，把 `upstream_node_id` 翻译成上游节点名：

```sql
CREATE VIEW repmgr.show_nodes AS
   SELECT n.node_id,
          n.node_name,
          n.active,
          n.upstream_node_id,
          un.node_name AS upstream_node_name,
          n.type,
          n.priority,
          n.conninfo
     FROM repmgr.nodes n
LEFT JOIN repmgr.nodes un
       ON un.node_id = n.upstream_node_id;
```

### 监控数据怎么来

`repmgr.monitoring_history` 记录每个 standby 的历史监控数据。写入节奏由 `monitor_interval_secs` 控制，官方文档 14.4 节说**默认 2 秒**写一次。

官方文档在这里给了一个很实在的提醒：开了 `monitoring_history=true` 之后，`repmgr.monitoring_history` 表的内容会**跟着复制到所有挂着的备库**，等于制造了一股持续的小流量。要掐掉它就得把表改成 UNLOGGED：

```sql
ALTER TABLE repmgr.monitoring_history SET UNLOGGED;
```

代价是切换之后备库上就没有历史监控数据了，`repmgr.replication_status` 视图在备库上也会失效。

还有一个容易被忽略的点：`repmgr.nodes`、`repmgr.events`、`repmgr.monitoring_history` 三张表在扩展 SQL 里都跟着 `pg_extension_config_dump()`，也就是说它们是**随 pg_dump 一起导出**的。备份恢复时元数据会跟着走，这正是「元数据可独立维护」能成立的原因。

## 备库收流的完整链路

repmgr 配好之后，备库真正开始收流要走一遍内核流程。这条链路和 repmgr 无关，但了解它才能判断「repmgr 说连上了，PG 是不是真的在收」。

链路起点在 startup 进程。它在恢复循环里判断需要拉流时，调 `RequestXLogStreaming()`（`src/backend/access/transam/xlogrecovery.c:WaitForWALToBecomeAvailable`）：

```c
						curFileTLI = tli;
						SetInstallXLogFileSegmentActive();
						RequestXLogStreaming(tli, ptr, PrimaryConnInfo,
											 PrimarySlotName,
											 wal_receiver_create_temp_slot);
// src/backend/access/transam/xlogrecovery.c:3916-3920
```

`RequestXLogStreaming()` 本体在 `src/backend/replication/walreceiverfuncs.c:RequestXLogStreaming`，它把连接串、槽名、起始 LSN 塞进共享内存的 `WalRcvData`，并把状态改成 `WALRCV_STARTING`，然后请 postmaster 拉进程。

postmaster 侧在 `src/backend/postmaster/postmaster.c:LaunchMissingBackgroundProcesses` fork 出 walreceiver：

```c
			WalReceiverPMChild = StartChildProcess(B_WAL_RECEIVER);
```

walreceiver 进程入口是 `WalReceiverMain()`（`src/backend/replication/walreceiver.c:WalReceiverMain`）。它从共享内存取回参数，然后建连。

`walrcv_connect()`（`src/backend/replication/walreceiver.c:WalReceiverMain`）实际调用的是 libpq 版的实现 `libpqrcv_connect()`（`src/backend/replication/libpqwalreceiver/libpqwalreceiver.c:libpqrcv_connect`）。

连上之后发 `START_REPLICATION`，服务端进入 `StartReplication()`，walreceiver 侧进入 `walrcv_startstreaming()`（`src/backend/replication/walreceiver.c:WalReceiverMain`）。

想确认这条链路真的跑通了，看两个视图就够了。主库上：

```sql
SELECT pid, application_name, state, sent_lsn, write_lsn, flush_lsn, replay_lsn
  FROM pg_stat_replication;
```

`state = streaming` 才算真连上。这个视图定义在 `src/backend/catalog/system_views.sql`，底层是 `pg_stat_get_wal_senders()`（`src/backend/replication/walsender.c:pg_stat_get_wal_senders`）。

备库上：

```sql
SELECT pid, status, receive_start_lsn, written_lsn, flushed_lsn, slot_name
  FROM pg_stat_wal_receiver;
```

视图定义在 `src/backend/catalog/system_views.sql`，底层是 `pg_stat_get_wal_receiver()`（`src/backend/replication/walreceiver.c:pg_stat_get_wal_receiver`）。

## 取舍与代价

repmgr 不是唯一的选项。把它和另外两条路放在一起比：

| 方案 | 代价 | 适用场景 |
| --- | --- | --- |
| 裸流复制 + 自己写脚本 | 监控、选主、fencing 全要自己实现 | 双节点、已有成熟运维体系 |
| repmgr | 多一个外部守护进程、一套元数据库、一个见证实例 | 传统一主多备机房，要跨机房仲裁 |
| Patroni + etcd | 要额外维护 etcd 集群，架构更重 | 已经在 K8s / 云原生体系里 |

相比之下 repmgr 的优势是**轻**：不需要外部一致性存储，见证节点就是一个普通 PG 实例。代价是仲裁能力弱——见证节点只能投一票，官方文档 12.2 节自己也承认这种做法 *does not scale well*，节点一多就得改用 `location` 方案。

节点选型的取舍也有讲究。用**复制槽**还是 `wal_keep_size`？复制槽按备库实际消费位置保留 WAL，备库掉线多久留多久，代价是主库磁盘被拖住；`wal_keep_size` 是「保留最近 N MB」，备库掉线超过这个窗口就追不上，只能重新做基础备份。repmgr 这边通过 `use_replication_slots=true` 打开开关。

另外要提醒的是 `standby clone` 会占**两条** walsender 连接：一条做 `BASE_BACKUP`，另一条用 `-X stream` 在备份期间并行拉 WAL。官方文档明确写了这一点，并且说 repmgr 会在克隆前检查连接数够不够，`--dry-run` 可以先查。所以主库的 `max_wal_senders` 要比备库数多留一个。

## 坑与校验

1. **`priority` 改了不生效**。`priority` 写在 `repmgr.conf` 里不够，它要落到 `repmgr.nodes` 表才能对全集群可见。改完必须跑 `repmgr standby register --force`，**然后重启 repmgrd**。官方文档 13.1.7 节专门列了哪些参数属于这一类：`node_id`、`node_name`、`data_directory`、`location`、`priority`。

2. **重连窗口被低估**。故障转移不是主库一挂就发生。默认 `reconnect_attempts=6`、`reconnect_interval=10`，要等约 60 秒才开始选主。压测切换时间时把这 60 秒算进去。

3. **只信 `repmgr cluster show` 会骗人**。`cluster show` 测的是「从当前节点能不能连上各个节点」，官方文档在命令页里写得很明确：*Node availability is tested by connecting from the node where repmgr cluster show is executed, and does not necessarily imply the node is down*。最终要对着 `pg_stat_replication` 确认 `streaming`。

4. **`node_name` 别带角色**。官方文档专门为此写了警告。备库变成主库之后名字还在骗人，脚本里按名字判断角色的逻辑会错。

5. **见证节点不能和集群节点同机**。这条不是建议，是正确性前提。同机意味着主机故障时见证节点一起没了，仲裁直接失效。

6. **建槽报错要看两个不同的限制**。`max_replication_slots` 不够时报 `replication slots can only be used if "max_replication_slots" > 0`；`wal_level` 不够时报 `replication slots can only be used if "wal_level" >= "replica"`（`src/backend/replication/slot.c:CheckSlotRequirements`）。这两个参数都是 `PGC_POSTMASTER`，改完必须重启（`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`）。

7. **监控表会制造复制流量**。`monitoring_history=true` 默认开着，`monitoring_history` 表每 2 秒写一次并跟着复制。不想要这股流量就 `ALTER TABLE repmgr.monitoring_history SET UNLOGGED;`。

8. **repmgr 扩展装不上**。`repmgr primary register` 会顺带装扩展，扩展安装需要超级用户权限。官方文档的 quickstart 因此把 `repmgr` 用户建成超级用户。不想给超级用户的话，得手动先装扩展，或者用 `-S/--superuser` 指定另一个超级用户。

## 小结

repmgr 的骨架是三件事：节点元数据落在 `repmgr.nodes` 这张表里，`repmgrd` 按 LSN → priority → node_id 选主，选举前先过重连、location 可见性、主库可见性共识三道关。

它做的所有复制动作，最后都落回 PG 内核的 `IDENTIFY_SYSTEM`、`BASE_BACKUP`、`CREATE_REPLICATION_SLOT`、`START_REPLICATION` 四条命令上，而提升的本质是创建一个 promote 信号文件，由 startup 进程消费。

验证的时候不要只看 repmgr 自己的输出，对着 `pg_stat_replication` 和 `pg_stat_wal_receiver` 确认 `streaming` 状态，才算真的通了。

# reference

1. http://www.it120.vip/yq/6164.html
2. https://blog.csdn.net/zhaowenzhong/article/details/80774466
3. repmgr 官方文档 5.5.0：https://www.repmgr.org/docs/current/index.html
4. repmgr 官方文档 1.1 Concepts：https://www.repmgr.org/docs/current/repmgr-concepts.html
5. repmgr 官方文档 12 Automatic failover：https://www.repmgr.org/docs/current/repmgrd-automatic-failover.html
6. repmgr 官方文档 13 repmgrd setup and configuration：https://www.repmgr.org/docs/current/repmgrd-configuration.html
7. repmgr 官方文档 14.4 Storing monitoring data：https://www.repmgr.org/docs/current/repmgrd-monitoring.html
8. repmgr 官方文档 repmgr standby promote：https://www.repmgr.org/docs/current/repmgr-standby-promote.html
9. repmgr 源码：https://github.com/EnterpriseDB/repmgr
10. PostgreSQL 18 源码树（本文行号出处）：`REL_18_7`
