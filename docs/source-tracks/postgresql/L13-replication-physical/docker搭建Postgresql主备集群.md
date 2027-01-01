---
description: "用 docker-compose 拉起 PostgreSQL 一主一备：补齐 wal_level / max_wal_senders / primary_conninfo 的源码依据、pg_basebackup -R 到底写了什么、容器化的坑，以及怎么验证复制真的通了。"
---
# docker搭建Postgresql主备集群

原文给的是一套最小可用的 docker-compose 主备方案：主库一个容器、`pg_basebackup` 拉一份数据目录、备库再起一个容器。

这套步骤本身是能跑通的，但它把几件关键事压成了「改一行配置」。本文在保留原文全部步骤的基础上，补上这些配置在 PostgreSQL 源码里的依据，以及容器化环境特有的坑。

行号出处统一为 PostgreSQL 源码树 `REL_18_7`（commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）。

## 搭建主库

docker-compose.yaml配置文件如下：

```yaml
version: "3.1"
services:
  postgres:
    image: postgres:12.8
    container_name: pg_master
    restart: always
    environment:
      POSTGRES_USER: postgres
      POSTGRES_PASSWORD: postgres
      POSTGRES_DB: postgres
    volumes:
      - ~/pg_data:/var/lib/postgresql/data
    ports:
      - 5432:5432
networks: {}
```
将Postgresql主库的数据文件保存到~/pg_data目录下并映射到容器内部,然后启动容器：

```shell
docker-compose up -d
```
在主库数据目录下执行如下命令：

```shell
echo "host    replication     all             0.0.0.0/0                 trust" >> ~/pg_data/pg_hba.conf
```
同时修改postgresql.conf文件的如下内容：

```shell
wal_level= replica
```
修改完成后重启主库容器：

```shell
docker-compose restart
```

## 备库配置

先使用pg_basebackup命令备份主库的数据，请注意pg_basebackup的版本应该与主库容器内的版本一致，不然会备份失败。比如主库的版本是12.8，备份时也需要使用12.8的pg_basebackup。

```shell
pg_basebackup -h 192.168.80.20 -p 5432 -U postgres -w -Fp -Xs -Pv -R -D ~/pg_data_slave
```
备份完成后新建docker-compose-slave.yaml文件，填入如下内容：

```yaml
version: "3.1"
services:
  postgres:
    image: postgres:12.8
    container_name: pg_slave
    restart: always
    environment:
      POSTGRES_USER: postgres
      POSTGRES_PASSWORD: postgres
      POSTGRES_DB: postgres
    volumes:
      - ~/pg_data_slave:/var/lib/postgresql/data
    ports:
      - 54322:5432
networks: {}
```
修改完成后，启动备库容器。

```shell
docker-compose up -d -f docker-compose-slave.yaml
```

## 为什么 `wal_level=replica` 就够

`wal_level` 决定 PostgreSQL 往 WAL 里写多少东西。枚举定义在 `src/backend/access/rmgrdesc/xlogdesc.c:wal_level_options`：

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

`archive` 和 `hot_standby` 都标了 `deprecated`，在 PG 18 里它们已经被并入 `replica`。原文写 `wal_level= replica`（等号后面多一个空格是笔误，实际应写 `wal_level = replica`）。

低于 `replica` 意味着大部分变更不写 WAL，编译期宏直接短路（`src/include/access/xlog.h:XLogIsNeeded`）：

```c
#define XLogIsNeeded() (wal_level >= WAL_LEVEL_REPLICA)
```

`wal_level` 是 `PGC_POSTMASTER` 级参数，定义在 `src/backend/utils/misc/guc_tables.c:ConfigureNamesEnum`，改完必须**完整重启**实例，`reload` 不生效。原文用 `docker-compose restart` 是对的。

同样属于 `PGC_POSTMASTER` 的还有 `max_wal_senders`（`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`），默认 10，作用是「同时允许多少个 walsender 进程连上来发 WAL」。每接一个备库占一个；`pg_basebackup -Xs` 期间还要额外占一个，所以主库要按「备库数 + 1」来配。

`hot_standby` 默认就是 `true`（`src/backend/utils/misc/guc_tables.c:ConfigureNamesBool`），它管的是备库能不能接受只读查询。

## pg_hba.conf 里那行 replication 到底匹配什么

原文追加的这行：

```
host    replication     all             0.0.0.0/0                 trust
```

`replication` 在这里是**伪数据库名**，匹配的是带 `replication=database` 属性的连接，也就是 walsender/walreceiver 用的那种连接。它跟 `host all all ...` 是两套独立条目，两边都要放行。

`0.0.0.0/0` 配 `trust` 意思是「任何来源都不用密码就能建立复制连接」。这是演示配置，生产环境至少要换成 `scram-sha-256` 并限制网段。

追加配置后要 `docker-compose restart` 才会重新加载 `pg_hba.conf`——`pg_hba.conf` 是 `SIGHUP` 级参数，reload 就够，但容器里 restart 更省事。

## `pg_basebackup -R` 到底做了什么

原文命令里的 `-R` 是关键。它对应 `--write-recovery-conf`，处理代码在 `src/bin/pg_basebackup/pg_basebackup.c:main`：

```c
			case 'R':
				writerecoveryconf = true;
				break;
```

真正写文件的是 `WriteRecoveryConfig()`（`src/fe_utils/recovery_gen.c:WriteRecoveryConfig`）。它做两件事：

1. 把 `primary_conninfo` 等参数追加进目标目录的 `postgresql.auto.conf`（PG 12 及以后；PG 11 及更早是 `recovery.conf`）；
2. 在目标目录创建一个**空的** `standby.signal`（`src/fe_utils/recovery_gen.c:WriteRecoveryConfig`）。

```c
	if (!use_recovery_conf)
	{
		snprintf(filename, MAXPGPATH, "%s/%s", target_dir, "standby.signal");
		cf = fopen(filename, "w");
		if (cf == NULL)
			pg_fatal("could not create file \"%s\": %m", filename);

		fclose(cf);
	}
```

`standby.signal` 是「这个数据目录是备库，请进流复制模式」的开关。PG 启动时读它，standby 优先于 recovery.signal，注释在 `src/backend/access/transam/xlogrecovery.c:readRecoverySignalFile`。

**没有 `standby.signal`，PG 会按普通库启动**，容器起得来、psql 连得上，但根本没有 walreceiver，备库只是一份静止的快照。

备库启动后，startup 进程请求流复制：`src/backend/access/transam/xlogrecovery.c:WaitForWALToBecomeAvailable` 调 `RequestXLogStreaming()`（`src/backend/replication/walreceiverfuncs.c:RequestXLogStreaming`）。

postmaster fork 出 walreceiver（`src/backend/postmaster/postmaster.c:LaunchMissingBackgroundProcesses`）。

walreceiver 再去连主库并发起 `START_REPLICATION`（`src/backend/replication/walreceiver.c:WalReceiverMain`）。

## 容器化环境特有的四个坑

### 1. compose 文件里的 `~` 不会被展开

`docker-compose` 自己解析 YAML，不经过 shell，所以 `~/pg_data` 会被当成**字面量**路径 `~/pg_data`，而不是你的家目录。

解决：写绝对路径。

```yaml
    volumes:
      - /Users/growduduan/pg_data:/var/lib/postgresql/data
```

### 2. 数据目录属主

官方镜像里 postgres 用户是 uid 999。宿主机上 `~/pg_data` 必须让容器内的 999 能读写，否则 postgres 进程起不来，报 `could not create lock file`。

```shell
sudo chown -R 999:999 ~/pg_data
```

### 3. `POSTGRES_PASSWORD` 只在首次初始化生效

镜像的 entrypoint 只在数据目录**为空**时跑 `initdb` 并用这些环境变量建库。目录一旦有内容，改环境变量也不会重建用户密码。想重来只能删目录重来。

### 4. 端口映射的方向

备库 `54322` 是为了不和主库的 `5432` 在宿主机上撞车。但备库要连的是**主库**，所以 `primary_conninfo` 里必须写主库在宿主机上的地址：`192.168.80.20`，而不是 `pg_slave` 或 `54322`。

## 验证：复制到底通没通

容器起得来不代表复制通了。按这个顺序查：

**第一步，主库上看发送侧：**

```sql
SELECT pid, application_name, client_addr, state,
       sent_lsn, write_lsn, flush_lsn, replay_lsn
  FROM pg_stat_replication;
```

有记录且 `state = streaming` 才算连上。空表说明备库根本没建立连接。

**第二步，备库上看接收侧：**

```sql
SELECT pid, status, receive_start_lsn, received_tsn, received_tli,
       last_msg_send_time, last_msg_receipt_time, slot_name, sender_host
  FROM pg_stat_wal_receiver;
```

`status` 应当是 `streaming`。这个视图的实现是 `pg_stat_get_wal_receiver()`（`src/backend/replication/walreceiver.c:pg_stat_get_wal_receiver`）。

**第三步，看备库是不是真的在恢复：**

```shell
docker exec pg_slave pg_controldata -D /var/lib/postgresql/data | grep -E "cluster state|recovery ending"
```

```
Database cluster state:           in archive recovery
Minimum recovery ending location: 0/7000538
```

`in archive recovery` 是备库状态的判据，字段定义见 `src/bin/pg_controldata/pg_controldata.c:main`。集群状态字符串在 `pg_controldata` 里由 `pg_control` 的 state 字段翻译而来。

**第四步，做一笔写入看延迟：**

```sql
-- 主库
CREATE TABLE t_probe(id int);
INSERT INTO t_probe VALUES (1);
-- 备库（只读）
SELECT * FROM t_probe;
```

能查到就说明 WAL 已经从主库流到备库并回放了。

## 切主与重建备库

主库挂了以后提升备库：

```sql
SELECT pg_promote(true, 60);
```

`pg_promote()` 的实现入口在 `src/backend/access/transam/xlogfuncs.c:pg_promote`，它在数据目录里写下 `promote` 信号文件，startup 进程读到后结束恢复、切换时间线、转为可写。

也可以在容器里走 `pg_ctl promote`：

```shell
docker exec pg_master pg_ctl -D /var/lib/postgresql/data promote
```

注意：**提升之后原主库不会自动变成备库**，它仍然是一份独立数据目录，硬接回去会分叉。要把它变回备库，必须用新主库重新做一次 `pg_basebackup`，或者用 `pg_rewind`。

## 取舍与代价

| 方案 | 代价 | 适用场景 |
| --- | --- | --- |
| 纯容器 compose（本文） | 宿主机上还要装一份同版本 PG 客户端；没有自动故障转移 | 本地开发、演示环境 |
| compose + repmgrd | 多一套元数据库与守护进程，节点间要互通 SSH | 需要自动切主的测试环境 |
| Kubernetes + Patroni | 要维护 etcd，架构最重 | 生产多可用区 |

本文这套方案还有一个结构性限制：**复制是异步的**，主库 `COMMIT` 返回时备库未必已经落盘。真要零数据丢失，得上同步复制（`synchronous_commit = remote_apply` + `synchronous_standby_names`），那又是另一套配置。

另外，原文没建**复制槽**。没有槽的话，备库停机期间主库会按 `wal_keep_size` 回收 WAL；超过这个窗口备库就追不上，只能重做基础备份。要用槽就在主库上：

```sql
SELECT pg_create_physical_replication_slot('slot_slave');
```

然后在备库的 `primary_conninfo` 旁边加 `primary_slot_name = 'slot_slave'`。槽的 WAL 保留上限由 `max_slot_wal_keep_size` 控制（`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`）。

## 坑与校验

1. **`pg_basebackup` 版本必须和服务端匹配**。客户端会检查服务端主版本，超出范围直接 `pg_fatal("incompatible server version %s")`（`src/bin/pg_basebackup/pg_basebackup.c:BaseBackup`）。所以 PG 12 的 `pg_basebackup` 备不了 PG 18 的库，反过来虽然能过这个检查，但数据目录格式对不上。

2. **`-R` 漏了就会变成「假备库」**。没有 `standby.signal`，备库不会启动 walreceiver。判断方法：`ls ~/pg_data_slave/standby.signal` 要存在。

3. **`primary_conninfo` 写错主机名**。容器之间可以用 compose 服务名互通（同一网络），但宿主机上的 `pg_basebackup` 只能走宿主机 IP。

4. **`wal_level` 改完没重启**。它是 `PGC_POSTMASTER`，`docker-compose restart` 之后要确认 `SHOW wal_level;` 真的返回 `replica`。

5. **备库不是只读的**。PG 13 之前备库默认允许写，容易产生分叉。PG 13+ 靠 `default_transaction_read_only` 控制，容器里别去动它。

6. **`docker-compose down -v` 会连数据卷一起删**。`-v` 是删卷不是删容器，误用就没了。清理单个容器用 `docker-compose rm -sf pg_slave`。

7. **复制槽会拖住主库磁盘**。建了槽就一定要配 `max_slot_wal_keep_size`，否则备库长时间不连，主库磁盘会被 WAL 撑满。槽相关的检查在 `src/backend/replication/slot.c:ReplicationSlotAcquire`。

## 小结

这套 compose 方案能成立，靠的是四件事：主库 `wal_level` 提到 `replica`、`pg_hba.conf` 放开 `replication` 条目、`pg_basebackup -R` 写好 `primary_conninfo` 并落下 `standby.signal`、备库容器把主库地址写对。

验证别只看容器状态，按 `pg_stat_replication` → `pg_stat_wal_receiver` → `pg_controldata` → 实际写读四步走一遍，才能确认复制是真的通了。

## reference

1. PostgreSQL 18 源码树（本文行号出处）：`REL_18_7`
2. PostgreSQL 官方文档 · 流复制：https://www.postgresql.org/docs/current/runtime-config-replication.html
3. PostgreSQL 官方文档 · pg_basebackup：https://www.postgresql.org/docs/current/app-pgbasebackup.html
