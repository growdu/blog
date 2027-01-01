---
description: "PostgreSQL 的逻辑复制（Logical Replication）自 10.0 起成为内核能力，基于 发布（Publication）/ 订阅（Subscription） 模型，把发布端表的 WAL 解码为逻辑变更（pgoutput 插件），由订阅端 apply worker 回放。"
---
# 逻辑复制：Docker 一键拉起集群

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿，使用 `docker.m.daocloud.io/library/postgres` 与 `docker compose` 起 publisher / subscriber，跑通 INSERT / UPDATE / DELETE 的实时同步 | 2026-09-01 |
| growdu | 2026-12-24 复查重写至深稿基准：按 REL_18_7 复核两端内核分工，修正三处种子结论（初始全量走 COPY 协议不是 INSERT…SELECT、CREATE PUBLICATION 的 wal_level 检查降级为警告、DSN 自检命令裸 @ 解析坏主机名），补 srsubstate 全状态机与 pg_hba 匹配规则等八处内核源码块，配拓扑、时序、排障三张图与分步核对清单 | 2026-12-24 |

> 本文是「PostgreSQL 逻辑复制系列」的搭建篇，重点不在原理拆解，而在「**用一条 `docker compose up -d` 把 publisher/subscriber 拉起来**」。配套源码版本：PostgreSQL 18.7（REL_18_7，本机 `/work/ai/cwork/postgres-rel18_7`，commit `f5c41f6681c`）；docker 配置与命令按官方 postgres 镜像文档口径。同系列相关前文：
>
> - [PostgreSQL 逻辑复制的 worker 模型：launcher、apply worker、tablesync worker 的进程拓扑](../postgresql-logical-replication-worker-model/index.html)——本文让这三个进程真的跑起来
> - [PostgreSQL 逻辑复制六视图监控深潜](../postgresql-logical-replication-monitoring/index.html)——第 5 节每条核对命令在那篇有完整口径

## 0. 先立问题：四个文件拉起来的集群，卡点都在哪

这套环境只要四个文件就能拉起来：一份 compose、两段 init 脚本、一条 `CREATE SUBSCRIPTION`。初学者卡住的不是文件，是背后的四个配合点：`wal_level` 不对时错在哪一层报；订阅端为什么必须先有同名表；初始全量走什么协议、中间会多出几个临时槽；`CREATE SUBSCRIPTION` 那串开关各自由内核哪段代码执行。

本文保留初稿全部实测过的配置与命令，逐段补上 REL_18_7 的内核证据。四个问题里有两个的答案要修正：`CREATE PUBLICATION` 在 18.7 只警告不报错，初始灌数走的是 COPY 协议不是 INSERT…SELECT。读过 worker 模型与监控两篇更好，没读过也能照跑。

## 1. 拓扑：两个容器各跑什么

compose 网络里两个容器平级，各自是一个完整的 postgres 实例。复制不是容器间的特殊通道，而是订阅端三个后台进程（launcher、apply worker、tablesync worker）与发布端 walsender 之间的一条标准连接：

```mermaid
flowchart TB
    subgraph PUBBOX["容器 pg-publisher（宿主端口 5433）"]
        PUBINST["postgres 实例 appdb<br/>wal_level=logical<br/>max_replication_slots=10"]
        PUB["PUBLICATION pub_app<br/>FOR TABLE app_user, app_order"]
        WS["walsender 进程<br/>application_name=sub_app"]
        SLOT["replication slot<br/>sub_slot_app<br/>plugin=pgoutput"]
        PUBINST --- PUB
        PUBINST --- WS
        WS --- SLOT
    end
    subgraph SUBBOX["容器 pg-subscriber（宿主端口 5434）"]
        SUBINST["postgres 实例 appdb<br/>同名表 app_user + app_order<br/>预先建好"]
        LAUNCH["logical replication launcher<br/>随实例常驻"]
        AW["apply worker<br/>常驻，回放变更"]
        TW["tablesync worker<br/>仅初始同步期存在"]
        SUBINST --- LAUNCH
        LAUNCH --> AW
        LAUNCH --> TW
    end
    AW -->|"START_REPLICATION SLOT sub_slot_app LOGICAL<br/>持续拉 pgoutput 变更流"| WS
    TW -->|"初始同步期 COPY … TO STDOUT<br/>结束后进程退出"| WS
```

工作目录建议放在 `/tmp/pg-logical-replication`，文件如下：

```yaml
services:
  publisher:
    image: docker.m.daocloud.io/library/postgres:16
    container_name: pg-publisher
    hostname: pg-publisher
    environment:
      POSTGRES_USER: repuser
      POSTGRES_PASSWORD: reppass@2026
      POSTGRES_DB: appdb
    command: ["postgres", "-c", "wal_level=logical",
              "-c", "max_replication_slots=10", "-c", "max_wal_senders=10",
              "-c", "max_logical_replication_workers=10", "-c", "max_worker_processes=20",
              "-c", "shared_preload_libraries=", "-c", "listen_addresses=*"]
    ports:
      - "5433:5432"
    volumes:
      - publisher_data:/var/lib/postgresql/data
      - ./init-publisher.sh:/docker-entrypoint-initdb.d/01-init.sh:ro
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U repuser -d appdb"]
      interval: 5s
      timeout: 5s
      retries: 10

  subscriber:
    image: docker.m.daocloud.io/library/postgres:16
    container_name: pg-subscriber
    hostname: pg-subscriber
    environment:
      POSTGRES_USER: repuser
      POSTGRES_PASSWORD: reppass@2026
      POSTGRES_DB: appdb
      PUBLISHER_HOST: pg-publisher
    command: ["postgres", "-c", "wal_level=logical",
              "-c", "max_replication_slots=10", "-c", "max_logical_replication_workers=10",
              "-c", "max_worker_processes=20", "-c", "shared_preload_libraries=",
              "-c", "listen_addresses=*"]
    ports:
      - "5434:5432"
    volumes:
      - subscriber_data:/var/lib/postgresql/data
      - ./init-subscriber.sh:/docker-entrypoint-initdb.d/01-init.sh:ro
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U repuser -d appdb"]
      interval: 5s
      timeout: 5s
      retries: 10
    depends_on:
      publisher:
        condition: service_healthy

volumes:
  publisher_data:
  subscriber_data:
```

工程细节：`daocloud.io` 镜像源直连，无需 registry 代理；`listen_addresses=*` 让同网络容器能连入；`healthcheck` 用 `pg_isready`，`depends_on.condition: service_healthy` 才真正生效；宿主端口用 `5433 / 5434` 避开本地已有 PG。

`shared_preload_libraries=` 是显式清空——逻辑复制不依赖任何预加载库。

command 里的参数每个都有内核默认值兜底：

| 参数 | 内核默认 | 不设/设小的后果 |
| --- | --- | --- |
| `wal_level` | `replica`（`src/backend/utils/misc/guc_tables.c:ConfigureNamesEnum`） | 逻辑解码直接被拒（第 2.2 节） |
| `max_replication_slots` | 10（`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`） | 主槽与初始同步临时槽都占额度（第 7 节） |
| `max_wal_senders` | 10 | 每条复制连接占一个 walsender 进程 |
| `max_logical_replication_workers` | 4（`src/backend/replication/logical/launcher.c:max_logical_replication_workers`） | apply + tablesync 共用这个池（第 7 节） |
| `max_sync_workers_per_subscription` | 2（`ConfigureNamesInt`） | 初始同步的并行度上限 |
| `max_worker_processes` | 8 | 复制 worker 的后台进程余量 |

这串参数全是 `PGC_POSTMASTER`——改了必须重启容器（`docker compose down && docker compose up -d`），`pg_reload_conf()` 对它们无效。

## 2. publisher 侧：发布不是只有一句 CREATE PUBLICATION

`init-publisher.sh` 由官方镜像的 docker-entrypoint 在数据目录为空时自动执行（按文件名排序跑，这里命名 `01-init.sh`），做 5 件事：给 `repuser` 加 `REPLICATION` 属性、授 DML 权限、建测试表与种子数据、放行 `scram-sha-256`、创建发布。

```bash
#!/usr/bin/env bash
set -euo pipefail

echo "[publisher] init roles, schema, publication"

# 1) 复制账号 & 库内权限
psql -v ON_ERROR_STOP=1 -U repuser -d appdb <<'SQL'
ALTER ROLE repuser WITH REPLICATION PASSWORD 'reppass@2026';
GRANT ALL PRIVILEGES ON DATABASE appdb TO repuser;
GRANT ALL ON ALL TABLES    IN SCHEMA public TO repuser;
GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO repuser;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES    TO repuser;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON SEQUENCES TO repuser;
SQL

# 2) 表结构 (必须先于 CREATE PUBLICATION)
psql -v ON_ERROR_STOP=1 -U repuser -d appdb <<'SQL'
CREATE TABLE IF NOT EXISTS app_user (
    id          BIGSERIAL    PRIMARY KEY,
    username    VARCHAR(64)  NOT NULL UNIQUE,
    email       VARCHAR(128) NOT NULL,
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS app_order (
    id           BIGSERIAL    PRIMARY KEY,
    user_id      BIGINT       NOT NULL REFERENCES app_user(id),
    amount       NUMERIC(12,2) NOT NULL,
    remark       TEXT,
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT now()
);
SQL

# 3) 种子数据
psql -v ON_ERROR_STOP=1 -U repuser -d appdb <<'SQL'
INSERT INTO app_user(username, email) VALUES
    ('alice', 'alice@example.com'),
    ('bob',   'bob@example.com'),
    ('carol', 'carol@example.com')
ON CONFLICT DO NOTHING;
SQL

# 4) 让远端复制流量走 scram-sha-256
echo "host    all             repuser        0.0.0.0/0               scram-sha-256" >> /var/lib/postgresql/data/pg_hba.conf
echo "host    replication     repuser        0.0.0.0/0               scram-sha-256" >> /var/lib/postgresql/data/pg_hba.conf
psql -v ON_ERROR_STOP=1 -U repuser -d appdb -c "SELECT pg_reload_conf();"

# 5) 创建发布
psql -v ON_ERROR_STOP=1 -U repuser -d appdb <<'SQL'
DROP PUBLICATION IF EXISTS pub_app;
CREATE PUBLICATION pub_app FOR TABLE app_user, app_order;
SQL

echo "[publisher] publication:"
psql -U repuser -d appdb -c "SELECT pubname, puballtables FROM pg_publication;"
echo "[publisher] tables:"
psql -U repuser -d appdb -c "\dt"
```

### 2.1 pg_hba 两行里藏着的匹配规则

`POSTGRES_USER` 建出的 `repuser` 本就是超级用户，`REPLICATION` 属性是冗余的——这行的价值是把语义写明，换普通账号部署时没有它，复制协议登录会被拒。

密码落库形式由 `password_encryption` 决定，PG 14 起默认 `scram-sha-256`（`src/backend/utils/misc/guc_tables.c:ConfigureNamesEnum`），所以 hba 里的 `scram-sha-256` 行能和角色的 SCRAM 验证器对上。

`replication` 关键字行不是给逻辑复制用的——物理流复制连接（不带 dbname）只能匹配它：

```c
// src/backend/libpq/hba.c:1003-1011
			/*
			 * physical replication walsender connections can only match
			 * replication keyword
			 */
			if (token_is_keyword(tok, "replication"))
				return true;
		}
		else if (token_is_keyword(tok, "all"))
			return true;
```

逻辑复制连接带着 `replication=database` 参数和真实 dbname（`src/backend/replication/libpqwalreceiver/libpqwalreceiver.c:libpqrcv_connect`），hba 匹配走普通数据库那一支。

`replication` 行对它永远跳过（`src/backend/libpq/hba.c:check_db`）。所以真正放行逻辑复制的是 `host all repuser …` 行，`host replication …` 行服务于物理复制与 `pg_basebackup`，留在这里是保底。

### 2.2 CREATE PUBLICATION 的检查已经降级为警告

种子初稿说「`wal_level` 不等于 logical 时 `CREATE PUBLICATION` 直接报错」。18.7 里这条错误挪了位置——发布创建本身只警告：

```c
// src/backend/commands/publicationcmds.c:968-973
	if (wal_level != WAL_LEVEL_LOGICAL)
		ereport(WARNING,
				(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
				 errmsg("\"wal_level\" is insufficient to publish logical changes"),
				 errhint("Set \"wal_level\" to \"logical\" before creating subscriptions.")));
```

硬拒绝留给真正要解码的那一步，walsender 建槽与起流前都会复查：

```c
// src/backend/replication/logical/logical.c:159-167
	if (wal_level < WAL_LEVEL_LOGICAL)
		ereport(ERROR,
				(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
				 errmsg("logical decoding requires \"wal_level\" >= \"logical\"")));

	if (MyDatabaseId == InvalidOid)
		ereport(ERROR,
				(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
				 errmsg("logical decoding requires a database connection")));
```

排障含义：发布建好不代表链路通。wal_level 忘改时，第一声真报错来自订阅端建槽那一刻，报文是 `logical decoding requires "wal_level" >= "logical"`——第 7 节判定图把它单独列了一支。

发布对象还有两条边界：`FOR TABLE` 显式清单不自动纳管后建的表，扩表要 `ALTER PUBLICATION … ADD TABLE` 配合订阅端 `REFRESH PUBLICATION`（第 8 节）；DDL 不进这条流，两端各自执行。

无主键表靠什么定位行是 [REPLICA IDENTITY 专题](../postgresql-replica-identity-full/index.html)的事，本文两张表都带主键，走默认档。

## 3. subscriber 侧：CREATE SUBSCRIPTION 一条语句做了什么

订阅端脚本做两件事：预建同名空表，然后建订阅。

```bash
#!/usr/bin/env bash
set -euo pipefail

PUBLISHER_HOST="${PUBLISHER_HOST:-pg-publisher}"
echo "[subscriber] waiting for publisher at ${PUBLISHER_HOST}:5432 ..."
for i in $(seq 1 60); do
    if pg_isready -h "${PUBLISHER_HOST}" -p 5432 -U repuser -d appdb >/dev/null 2>&1; then
        echo "[subscriber] publisher is up after ${i} tries"
        break
    fi
    sleep 2
done

# 本实例的本地权限
psql -v ON_ERROR_STOP=1 -U repuser -d appdb <<'SQL'
GRANT ALL PRIVILEGES ON DATABASE appdb TO repuser;
SQL

# 关键: subscriber 端必须预先存在同名表结构, 才能承接初始 copy_data 同步
psql -v ON_ERROR_STOP=1 -U repuser -d appdb <<'SQL'
CREATE TABLE IF NOT EXISTS app_user (
    id          BIGSERIAL    PRIMARY KEY,
    username    VARCHAR(64)  NOT NULL UNIQUE,
    email       VARCHAR(128) NOT NULL,
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS app_order (
    id           BIGSERIAL    PRIMARY KEY,
    user_id      BIGINT       NOT NULL REFERENCES app_user(id),
    amount       NUMERIC(12,2) NOT NULL,
    remark       TEXT,
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT now()
);
SQL

export PGPASSWORD='reppass@2026'

# 创建逻辑复制订阅 (核心步骤)
psql -v ON_ERROR_STOP=1 -U repuser -d appdb <<SQL
DROP SUBSCRIPTION IF EXISTS sub_app;
CREATE SUBSCRIPTION sub_app
    CONNECTION 'host=${PUBLISHER_HOST} port=5432 user=repuser password=reppass@2026 dbname=appdb'
    PUBLICATION pub_app
    WITH (copy_data = true, create_slot = true, enabled = true, slot_name = sub_slot_app);
SQL

echo "[subscriber] subscription:"
psql -U repuser -d appdb -c "SELECT subname, subenabled, subslotname, subpublications FROM pg_subscription;"
```

### 3.1 为什么必须先建表

种子初稿把预建表归因于「初始 copy_data 通过 INSERT…SELECT 灌数」。灌数方式确实不是 INSERT…SELECT（第 3.2 节），但预建表的理由更硬：apply 侧把发布端表映射到本地表时按「schema 名 + 表名」直接取 OID，取不到就地报错，没有建表分支：

```c
// src/backend/replication/logical/relation.c:417-424
								 lockmode, true);
		if (!OidIsValid(relid))
			ereport(ERROR,
					(errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
					 errmsg("logical replication target relation \"%s.%s\" does not exist",
							remoterel->nspname, remoterel->relname)));
		entry->localrel = table_open(relid, NoLock);
		entry->localreloid = relid;
```

`copy_data=true` 不会替你建表。列清单也要对得上：两边列数与顺序一致才能套列映射，类型不兼容在 COPY 时炸。

### 3.2 初始全量走 COPY 协议

初始同步的主角是 tablesync worker，它在发布端拼的不是 DML，而是一条 COPY 命令——普通表无行过滤器、无生成列时直接 `COPY 表名 (列清单) TO STDOUT`：

```c
// src/backend/replication/logical/tablesync.c:1172-1175
	if (lrel.relkind == RELKIND_RELATION && qual == NIL && !gencol_published)
	{
		appendStringInfo(&cmd, "COPY %s",
						 quote_qualified_identifier(lrel.nspname, lrel.relname));
```

中间的循环按列清单逐列拼参数，1194 起收口：

```c
// src/backend/replication/logical/tablesync.c:1194-1198
			appendStringInfoChar(&cmd, ')');
		}

		appendStringInfoString(&cmd, " TO STDOUT");
	}
```

带行过滤器（PUBLICATION 里的 `WHERE`）或生成列时换成 `COPY (SELECT …) TO STDOUT`，把过滤推进发布端的查询里。

订阅端拿到流后走本地 `COPY FROM`（`src/backend/replication/logical/tablesync.c:copy_table`）。「预建表」对齐的是本地 COPY 的目标表，「列清单」对齐的是这条 COPY 的列参数。

### 3.3 建订阅那一刻：槽在发布端落地

`create_slot=true` 时，槽在 DDL 语句内直接向发布端申请——这也解释了为什么它不许跑在显式事务块里（`src/backend/commands/subscriptioncmds.c:CreateSubscription`），槽跨事务存活，回滚不掉。

落点是 `walrcv_create_slot`，成功即打 NOTICE `created replication slot "sub_slot_app" on publisher`（`src/backend/commands/subscriptioncmds.c:CreateSubscription`）。

订阅主槽建槽用 `CRS_NOEXPORT_SNAPSHOT`，不导出快照——要快照的是第 4 节 tablesync 的临时槽。

`WITH` 四个开关的分工：`copy_data=true` 登记每张表为待同步并触发全量；`create_slot=true` 建主槽；`enabled=true` 允许 launcher 拉起 apply worker；`slot_name` 显式命名，运维诊断好认。

参数全集见[订阅参数全解](../../L12-commands/postgresql-logical-replication-options/index.html)。

## 4. 首次同步的时间线：从建订阅到 srsubstate 变 r

订阅建好之后、DML 持续复制之前，有一段「初始表同步」，完整时序如下：

```mermaid
sequenceDiagram
    participant DDL as CREATE SUBSCRIPTION
    participant L as launcher
    participant T as tablesync worker
    participant P as walsender
    participant K as 槽

    DDL->>P: CREATE_REPLICATION_SLOT sub_slot_app LOGICAL
    P->>K: 建主槽, CRS_NOEXPORT_SNAPSHOT
    P-->>DDL: NOTICE: created replication slot sub_slot_app
    DDL->>L: 每张表登记 srsubstate 为 i
    L->>T: 按 max_sync_workers_per_subscription 拉起 tablesync
    T->>P: 建临时槽 pg_subid_sync_relid_系统标识, CRS_USE_SNAPSHOT
    T->>P: START_REPLICATION, 复用临时槽
    T->>P: COPY public.app_user (id, username, email, created_at) TO STDOUT
    P->>T: 行数据流 (COPY 协议)
    T->>T: 本地 COPY FROM 灌表, srsubstate 由 d 转 f
    T->>L: 置 w 等待, apply 发 c 让它追赶
    T->>T: 追到同步点, 置 s, 删临时槽
    L->>L: apply 越过同步点 LSN, 置 r
```

每张表的状态落库在 `pg_subscription_rel.srsubstate`，一个 char。全部取值如下——种子初稿只列了 `i/d/s/r` 四个，`f` 和两个只在进程间传递、从不落库的中间态被漏了：

```c
// src/include/catalog/pg_subscription_rel.h:62-74
#define SUBREL_STATE_INIT		'i' /* initializing (sublsn NULL) */
#define SUBREL_STATE_DATASYNC	'd' /* data is being synchronized (sublsn
									 * NULL) */
#define SUBREL_STATE_FINISHEDCOPY 'f'	/* tablesync copy phase is completed
										 * (sublsn NULL) */
#define SUBREL_STATE_SYNCDONE	's' /* synchronization finished in front of
									 * apply (sublsn set) */
#define SUBREL_STATE_READY		'r' /* ready (sublsn set) */

/* These are never stored in the catalog, we only use them for IPC. */
#define SUBREL_STATE_UNKNOWN	'\0'	/* unknown state */
#define SUBREL_STATE_SYNCWAIT	'w' /* waiting for sync */
#define SUBREL_STATE_CATCHUP	'c' /* catching up with apply */
```

`w/c` 两态只活在内存里，`pg_subscription_rel` 里查不到；状态机推进路径就画在第 4 节开头的时序图里。

为什么不 COPY 完直接 `r`？COPY 期间发布端还在进新事务，COPY 结束那一刻表数据停在某一个 LSN，订阅端要先追平增量。

所以先落 `f`，把同步点记下来进入 `w` 等待，apply 通知 `c` 后拿 tablesync 槽追流（`src/backend/replication/logical/tablesync.c:LogicalRepSyncTableStart`），追平后置 `s` 并删临时槽退出（`process_syncing_tables_for_sync`）。

最后一步 `s` → `r` 由 apply worker 翻：同步推进越过 tablesync 记下的 LSN 时，`rstate->state` 置 `SUBREL_STATE_READY`（`src/backend/replication/logical/tablesync.c:process_syncing_tables_for_apply`），这张表才并入常规变更流。

临时槽名字格式固定为 `pg_<订阅oid>_<表oid>_<系统标识>`（`tablesync.c:ReplicationSlotNameForTablesync`）。初始同步期在发布端 `pg_replication_slots` 里它与 `sub_slot_app` 并存——两张表、默认两个并发 tablesync，槽数峰值 1 + 2。

worker 半路崩了会按 `d` 态先删残留槽再重 COPY（`src/backend/replication/logical/tablesync.c:LogicalRepSyncTableStart`）。

docker 日志里 apply 与 tablesync 启动各打一条 LOG（`src/backend/replication/logical/worker.c:InitializeLogRepWorker`），本实验两张表从建订阅到全量 `r` 约 5–10 秒。

## 5. 起来之后核对什么：两端各看什么

### 启动

```bash
cd /tmp/pg-logical-replication
docker compose up -d
docker compose ps
```

启动后大约 5–10 秒两端 healthcheck 全绿。

### Publisher 端

```bash
docker exec -e PGPASSWORD=reppass@2026 pg-publisher \
    psql -U repuser -d appdb -c "SELECT * FROM pg_publication;"
docker exec -e PGPASSWORD=reppass@2026 pg-publisher \
    psql -U repuser -d appdb -c "SELECT slot_name, plugin, slot_type, database, active, restart_lsn FROM pg_replication_slots;"
docker exec -e PGPASSWORD=reppass@2026 pg-publisher \
    psql -U repuser -d appdb -c "SELECT pid, usename, application_name, client_addr, state, sync_state, write_lsn, replay_lsn FROM pg_stat_replication;"
```

部署实测输出（节选）：

```
  oid  | pubname | pubowner | puballtables | pubinsert | pubupdate | pubdelete | pubtruncate | pubviaroot
-------+---------+----------+--------------+-----------+-----------+-----------+-------------+------------
 16412 | pub_app |       10 | f            | t         | t         | t         | t           | f
  slot_name   |  plugin  | slot_type | database | active | restart_lsn
--------------+----------+-----------+----------+--------+-------------
 sub_slot_app | pgoutput | logical   | appdb    | t      | 0/1979E08
 pid | usename | application_name | client_addr |   state   | sync_state | write_lsn | replay_lsn
-----+---------+------------------+-------------+-----------+------------+-----------+------------
  96 | repuser | sub_app          | 172.21.0.3  | streaming | async      | 0/1979E40 | 0/1979E40
```

`puballtables = f` 印证 `FOR TABLE` 显式清单，四个 `pubinsert/update/delete/truncate = t` 是 `publish` 默认值。

`active = t` 加 `plugin = pgoutput` 说明有 walsender 正挂在槽上解码。

`application_name = sub_app` 不是巧合：apply worker 把订阅名作为 `fallback_application_name` 传进连接（`src/backend/replication/logical/worker.c:run_apply_worker`）。

落到连接参数的动作在 `src/backend/replication/libpqwalreceiver/libpqwalreceiver.c:libpqrcv_connect`。初始同步期这张视图会多出以临时槽名命名的行。

`write_lsn / replay_lsn` 的值来自订阅端定期反馈——apply worker 把本地 flush 位置编进一条 `'r'` 消息发回，这就是 `pg_stat_replication` 上 replay 位置的唯一来源：

```c
// src/backend/replication/logical/worker.c:3901-3908
	get_flush_position(&writepos, &flushpos, &have_pending_txes);

	/*
	 * No outstanding transactions to flush, we can report the latest received
	 * position. This is important for synchronous replication.
	 */
	if (!have_pending_txes)
		flushpos = writepos = recvpos;
```

中间是防回退的钳位与「没什么可上报就早退」的判断（略），然后拼回复包：

```c
// src/backend/replication/logical/worker.c:3937-3942
	pq_sendbyte(reply_message, 'r');
	pq_sendint64(reply_message, recvpos);	/* write */
	pq_sendint64(reply_message, flushpos);	/* flush */
	pq_sendint64(reply_message, writepos);	/* apply */
	pq_sendint64(reply_message, now);	/* sendTime */
	pq_sendbyte(reply_message, requestReply);	/* replyRequested */
```

反馈最长间隔是 `wal_receiver_status_interval`，默认 10 秒（`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`）——下一张输出里两个时间戳每 10 秒跳一次的原因。

### Subscriber 端

```bash
docker exec -e PGPASSWORD=reppass@2026 pg-subscriber \
    psql -U repuser -d appdb -c "SELECT * FROM pg_subscription;"
docker exec -e PGPASSWORD=reppass@2026 pg-subscriber \
    psql -U repuser -d appdb -c "SELECT pid, relid::regclass AS table, received_lsn, last_msg_send_time, last_msg_receipt_time FROM pg_stat_subscription;"
```

```
 oid  | subdbid | subskiplsn | subname | subowner | subenabled | subtwophasestate | subpublications
-------+---------+------------+---------+----------+------------+------------------+-----------------
 16410 |   16384 | 0/0        | sub_app |       10 | t          | d                | {pub_app}
 pid | table | received_lsn |      last_msg_send_time       |     last_msg_receipt_time
-----+-------+--------------+-------------------------------+-------------------------------
  82 |       | 0/1979E40    | 2026-08-31 08:59:26.799086+00 | 2026-08-31 08:59:26.799119+00
```

`subtwophasestate = d` 不是「进行中」，是枚举里的 DISABLED（`src/include/catalog/pg_subscription.h:LOGICALREP_TWOPHASE_STATE_DISABLED`）——本文没开 `two_phase`；开了的订阅先落 `p`（PENDING），全部表 `r` 之后才翻 `e`（ENABLED）。

`relid` 为空说明这行是 apply worker；`received_lsn` 与发布端 `replay_lsn` 同步推进、时间戳持续更新，就是链路活着的判据。

## 6. 端到端验证：INSERT / UPDATE / DELETE / 外键表

```bash
# 1) INSERT
docker exec -e PGPASSWORD=reppass@2026 pg-publisher \
    psql -U repuser -d appdb -c "INSERT INTO app_user(username, email) VALUES('dave', 'dave@example.com');"
docker exec -e PGPASSWORD=reppass@2026 pg-subscriber \
    psql -U repuser -d appdb -c "SELECT id, username, email FROM app_user WHERE username='dave';"

# 2) UPDATE
docker exec -e PGPASSWORD=reppass@2026 pg-publisher \
    psql -U repuser -d appdb -c "UPDATE app_user SET email='alice.new@example.com' WHERE username='alice';"
docker exec -e PGPASSWORD=reppass@2026 pg-subscriber \
    psql -U repuser -d appdb -c "SELECT email FROM app_user WHERE username='alice';"

# 3) DELETE
docker exec -e PGPASSWORD=reppass@2026 pg-publisher \
    psql -U repuser -d appdb -c "DELETE FROM app_user WHERE username='carol';"
docker exec -e PGPASSWORD=reppass@2026 pg-subscriber \
    psql -U repuser -d appdb -c "SELECT count(*) FROM app_user WHERE username='carol';"

# 4) INSERT app_order
docker exec -e PGPASSWORD=reppass@2026 pg-publisher \
    psql -U repuser -d appdb -c "INSERT INTO app_order(user_id, amount, remark) VALUES(2, 299.50, 'order-dave');"
docker exec -e PGPASSWORD=reppass@2026 pg-subscriber \
    psql -U repuser -d appdb -c "SELECT id, user_id, amount, remark FROM app_order;"

# 5) 复制延迟
docker exec -e PGPASSWORD=reppass@2026 pg-subscriber \
    psql -U repuser -d appdb -c "SELECT now() - last_msg_receipt_time AS apply_lag FROM pg_stat_subscription;"
```

部署实测里两端内容几秒后完全一致（节选，`frank` 是验证期额外插入的一行）：

```
[subscriber] app_user
 id | username |         email
----+----------+-----------------------
  1 | alice    | alice.new@example.com
  2 | bob      | bob@example.com
  4 | frank    | frank@example.com
  5 | dave     | dave@example.com
(4 rows)

[subscriber] app_order
 id | user_id | amount |   remark
----+---------+--------+------------
  1 |       2 | 299.50 | order-dave

    apply_lag
-----------------
 00:00:02.307543
```

第 4 步的 `app_order` 行值得单独看：`user_id=2` 指向 bob，订阅端外键能落住，是因为变更按发布端提交顺序整体回放——发布端先有 bob 才有这张订单，订阅端回放顺序一致，外键不拦。

### 6.1 不要在订阅端直接写：两边各有一处会炸

一是主键冲突。订阅端的 `BIGSERIAL` 序列有自己的起点，本地 `INSERT` 拿到的 `id` 很可能与复制来的行撞上：

```
ERROR:  duplicate key value violates unique constraint "app_user_pkey"
DETAIL:  Key (id)=(1) already exists.
```

二是更隐蔽的序列漂移：逻辑复制不复制序列变更，解码器收集变更时直接跳过序列关系：

```c
// src/backend/replication/logical/reorderbuffer.c:2380-2381
					if (relation->rd_rel->relkind == RELKIND_SEQUENCE)
						goto change_done;
```

订阅端的序列只按本地使用量增长，`nextval()` 发号与发布端分叉。这解释了「订阅端可写」为什么不是这套机制的默认假设，双向复制要靠 `origin` 过滤加对序列的独立处理。

另一类冲突在 apply 侧：本地改了行、发布端再 UPDATE 同一行而订阅端找不到行身份时，apply 报错停住。

报错上下文由 `apply_error_callback` 拼出「processing remote data … for replication target relation …」（`src/backend/replication/logical/worker.c:apply_error_callback`）——看到这个前缀就是 apply 回放炸的，不是本地写炸的。

## 7. 排障判定：从症状到根因的一条路

复制的故障有层次：先连接，再槽，再 worker，再数据：

```mermaid
flowchart TB
    ROOT["订阅不干活: 数据不过去"] --> Q1{"CREATE SUBSCRIPTION 或日志报什么?"}
    Q1 -->|"could not connect<br/>to the publisher"| F1["连接层: 容器互通<br/>pg_isready 探测 / pg_hba / 密码"]
    Q1 -->|"logical decoding requires<br/>wal_level >= logical"| F2["wal_level 忘改: POSTMASTER 参数<br/>改完必须重启容器"]
    Q1 -->|"could not create<br/>replication slot"| F3["槽容量: max_replication_slots<br/>或同名槽已存在"]
    Q1 -->|"无报错但表不动"| Q2{"pg_subscription_rel<br/>srsubstate 卡在哪?"}
    Q2 -->|"i 不动"| F4["worker 没起来: out of logical<br/>replication worker slots"]
    Q2 -->|"d 报错"| F5["COPY 失败: target relation<br/>does not exist = 预建表缺失"]
    Q2 -->|"r 但数据不动"| Q3{"发布端<br/>pg_replication_slots.active"}
    Q3 -->|"f"| F6["apply 掉线: docker logs<br/>看 wal_receiver_timeout 断连"]
    Q3 -->|"t"| F7["DML 没发布: 表在 pub_app<br/>清单里吗 / DDL 不复制"]
```

各支的内核出处：连接失败第一现场在订阅端（`src/backend/commands/subscriptioncmds.c:CreateSubscription`，apply 侧重连在 `src/backend/replication/logical/worker.c:run_apply_worker`）。

「could not create replication slot」是订阅端转述发布端报错（`src/backend/replication/libpqwalreceiver/libpqwalreceiver.c:libpqrcv_create_slot`）。

槽满的原句 `all replication slots are in use` 与 worker 池满的 `out of logical replication worker slots` 分别在 `src/backend/replication/slot.c:ReplicationSlotCreate` 与 `launcher.c:logicalrep_worker_launch`。

后者是 WARNING 不是 ERROR，launcher 记条日志就返回，订阅端表面平静，表永远停在 `i`。

单表进度与发布端余量各一条查询：

```sql
-- 订阅端: 每张表的同步状态
SELECT s.subname, sr.srrelid::regclass AS table, sr.srsubstate
  FROM pg_subscription s
  JOIN pg_subscription_rel sr ON sr.srsubid = s.oid;

-- 发布端: 槽是否活跃、堆积到哪
SELECT slot_name, plugin, active, active_pid, restart_lsn, confirmed_flush_lsn
  FROM pg_replication_slots;
```

`restart_lsn` 是槽还能往回读的起点，`confirmed_flush_lsn` 是订阅端确认消费到的位置——两者之差就是槽在攒的 WAL，这条差值把第 8 节最重的一个坑接了出来。

## 8. 常见坑的内核注脚

1. **订阅端没有同名表**：`copy_data=true` 不建表，tablesync 在 COPY 前取本地表映射就报错（第 3.1 节源码）。修法：预建表，列清单对齐。
2. **`wal_level` 不是 logical**：`CREATE PUBLICATION` 只 WARNING（第 2.2 节），硬报错在订阅端建槽时。修法：改 `wal_level=logical` 并重启容器。
3. **槽位不够**：主槽 + 初始同步临时槽都占 `max_replication_slots`，多订阅多表场景要重算。
4. **worker 池不够**：`max_logical_replication_workers` 默认 4，apply + tablesync 共用；超出只在 launcher 日志 WARNING。初始同步慢先查这条日志。
5. **删除/停用顺序**：先 `ALTER SUBSCRIPTION sub_app DISABLE;`，`active` 落回 `f` 再动槽；`DROP SUBSCRIPTION` 默认连远端槽一起删，连不上要 `SET (slot_name = NONE)` 解绑。
6. **DDL 不复制**：表结构变更两端各执行，顺序有时序讲究，见[分区表 DDL 同步专题](../postgresql-logical-replication-ddl-trigger-apply-worker/index.html)。
7. **闲置槽攒 WAL**：订阅端停机后槽钉着 `restart_lsn`，发布端 `pg_wal` 只涨不掉。PG 18 给了 `idle_replication_slot_timeout`（默认 0 关闭，`src/backend/utils/misc/guc_tables.c:ConfigureNamesInt`），超时把闲置槽标失效释放 WAL——测试环境建议开，生产想清楚再开，失效后的订阅要重建。
8. **扩发布的表不自动生效**：`ALTER PUBLICATION pub_app ADD TABLE …;` 后要订阅端 `REFRESH PUBLICATION`，新表按 `copy_data` 设置决定补不补全量。

## 9. publisher 端 DSN：一个 @ 引出的解析规则

部署完成后，发布端连接串如下：

```text
# 容器内 / 同一 docker-compose 网络
postgresql://repuser:reppass%402026@pg-publisher:5432/appdb

# 宿主机（端口已映射为 5433）
postgresql://repuser:reppass%402026@127.0.0.1:5433/appdb

```

密码里的 `@` 必须百分号编码成 `%40`，这是 libpq 的解析规则：URI 凭证段从 scheme 后开始扫，碰到第一个 `@` 就停（`fe-connect.c:conninfo_uri_parse_options`）。裸写 `reppass@2026` 时密码被截成 `reppass`，剩下的 `pqConnectOptions2` 被当主机名解析，连接直接失败。

种子初稿的自检命令就栽在这里——`PGPASSWORD` 救不了它，URI 里显式给出的参数优先级高于环境变量：

```bash
PGPASSWORD='reppass@2026' psql \
  "postgresql://repuser:reppass%402026@127.0.0.1:5433/appdb" \
  -c "SELECT 1 AS ok, current_setting('wal_level') AS wal_level;"
```

预期输出：

```
 ok | wal_level
----+-----------
  1 | logical
```

`wal_level = logical` 确认拿到的是发布端本体。key=value 风格（`host=… password=reppass@2026 …`）没有这个坑，密码原样写即可。

## 10. 从零到复制跑通：分步核对清单

按顺序执行，每步有一条可判定的观察值。任何一步不符，回第 7 节判定图找分支。

| 步 | 动作 | 预期观察 |
| --- | --- | --- |
| 1 | `mkdir /tmp/pg-logical-replication`，落 compose + 两个 init 脚本 | 四个文件就位 |
| 2 | `docker compose up -d` | 两容器 created，随后 healthy |
| 3 | `docker compose ps` | 两行 STATUS 含 `(healthy)` |
| 4 | 发布端查 `pg_publication` | `pub_app` |
| 5 | 发布端查 `pg_replication_slots` | `sub_slot_app`，`active = t` |
| 6 | 订阅端查 `pg_subscription` | `sub_app`，`subenabled = t` |
| 7 | 订阅端查 `pg_subscription_rel` | 两行 `srsubstate` 都是 `r` |
| 8 | 订阅端 `SELECT count(*) FROM app_user;` | 3（alice/bob/carol） |
| 9 | 发布端 INSERT dave，2 秒后订阅端查 | 订阅端可见同 id 行 |
| 10 | 订阅端查 `pg_stat_subscription` 的 lag | 秒级，随时间归零 |

最容易卡的是第 5 步 `active = f`（回判定图 Q3 看 `docker logs pg-subscriber`）与第 7 步停在 `i` 或 `d`（F4/F5 分支查 worker 池与预建表）。这份清单走完，环境就是「发布端可写、订阅端跟住」的最小闭环。

## 同系列前文

- [PostgreSQL 逻辑复制表的生命周期：从 `pg_replication_slots` 到 `pg_subscription_rel` 的全景图](../../L08-catalog/postgresql-logical-replication-tables-lifecycle/index.html)
- [PostgreSQL 逻辑复制的 worker 模型：launcher、apply worker、tablesync worker 的进程拓扑](../postgresql-logical-replication-worker-model/index.html)
- [PostgreSQL 逻辑复制 streaming 与 spill：从 reorderbuffer 到 `<subid>-<xid>.changes` 的全程真相](../postgresql-logical-replication-streaming-spill/index.html)
- [PostgreSQL 逻辑复制订阅参数全解：从 run_as_owner 到 disable_on_error](../../L12-commands/postgresql-logical-replication-options/index.html)
- [PostgreSQL 逻辑复制 spill 文件深度拆解：写-读-清 三阶段与 TPC-C 100WH 增长模型](../postgresql-logical-replication-spill-deep-dive/index.html)
- [PostgreSQL 逻辑复制与分区表：DDL 同步与 apply worker 启动](../postgresql-logical-replication-with-partitioned-tables/index.html)
- [PostgreSQL 逻辑复制之 `publish_via_partition_root` 深度解析](../../L08-catalog/postgresql-logical-replication-publish-via-partition-root/index.html)
- [PostgreSQL 逻辑复制分区表 INSERT 流程：从 publisher 一行到 subscriber 叶分区的全程](../postgresql-logical-replication-partitioned-insert-flow/index.html)
- [PostgreSQL 逻辑复制 DDL 触发 apply worker：分区表同步全链路](../postgresql-logical-replication-ddl-trigger-apply-worker/index.html)
- [PostgreSQL 逻辑复制六视图监控深潜：`pg_stat_replication` × `pg_stat_subscription` × `pg_stat_replication_slots`](../postgresql-logical-replication-monitoring/index.html)
- [PostgreSQL 逻辑复制 ReorderBuffer × 事务全解：从 `SnapBuild` 到 `ReorderBufferTXN`](../postgresql-logical-replication-reorderbuffer-transaction/index.html)

## 下一篇

环境跑通只是第一步，下一步自然问「这条流能扛多大」：[逻辑复制：性能与速率基准](../postgresql-logical-replication-throughput-benchmark/index.html)接着本文讲测量——为什么内核仓库没有现成的 benchmark 工具、怎么设计测量模型、该盯哪些指标。

刚搭好的 compose 环境正好当它的实验台；压测时盯第 4 节那张状态机的状态分布，判断「慢」是慢在 COPY、追平还是 apply。
