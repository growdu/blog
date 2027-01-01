---
description: "从订阅套件六十五行的 006_rewrite.pl 读起，读到一套主备集群的多节点测试：prove 怎么跑、工具级断言三件套、PostgreSQL::Test::Cluster 的动词面、BackgroundPsql 的交互会话，附写一个节点级测试的最小骨架。"
tldr: "TAP 测试的阶梯：65 行的 006_rewrite.pl 给多节点的最小全貌；001_start_stop 教工具级断言三件套；019_replslot_limit 教 Cluster 的动词面——new/init/backup/init_from_backup/wait_for_catchup，每个动词背后是 Cluster.pm 的一个方法。等待用 poll_query_until，交互用 BackgroundPsql，依赖只留 IPC::Run。"
difficulty: 2
---

# TAP 与 PostgreSQL::Test：从一个六十行的文件读起

| 编写人 | 编写内容 | 编写时间 |
| --- | --- | --- |
| growdu | 初稿。以 `src/bin/pg_ctl/t/001_start_stop.pl` 与 `src/test/recovery/t/019_replslot_limit.pl` 两个真实文件为标本导读 TAP 测试：协议与跑法、工具级断言、Cluster 的动词面、等待与交互的正确姿势、依赖纪律，附写一个节点级测试的最小骨架。PostgreSQL 18（REL_18_7）为基准，行号锚点核于本机源码树。（2026-12-22 改稿：开头换成从 prove 打出的 TAP 行切入，重排章节，补一段可核的 TAP 输出流、两段逐字抄源码的样板、一张 019 拓扑流程图；结尾改成「跑一次 + 按现象排查」，删去开头那两段模板件） | 2026-12-22 |
| growdu | 2026-12-23 重写至深稿基准：开头改为全文亮出 65 行的 `006_rewrite.pl`，章节按文件段落推进（use → 节点 → 断言 → done）；补 Cluster.pm 的 new/init/start、safe_psql/poll_query_until/wait_for_catchup/wait_for_log、BackgroundPsql 横幅机制、SimpleTee 日志双写与 END 清理共二十余段逐字源码块，新增节点拓扑、TAP 运行组件关系、等待判定分支三张 mermaid，收尾改写 TAP 用例骨架清单 | 2026-12-23 |

> 本文是「测试框架与回归验证」系列 L22.3 的正文。前两篇的引擎各有一份「剧本」载体——SQL 加期望文件、spec 加排列。这一篇的载体是 Perl 脚本：从树里最短的一类 TAP 文件读起，一路读到多节点编排。

## 六十五行的全文

regress 的剧本是 SQL 加期望文件，isolation 的剧本是 spec，动辄上百行。TAP 这一侧有个别处给不了的方便：不少用例短到全文能贴进一篇文章。

`src/test/subscription/t/006_rewrite.pl` 就是其中一份——测的是「堆重写之后逻辑复制还能不能继续」，`ALTER TABLE ADD COLUMN NOT NULL DEFAULT` 会重写堆文件，行的物理位置全变，订阅端要照常收到变更。

全文连头带尾六十五行，标题里那个「六十行」的文件就是它。逐字抄在下面，建议先通读一遍再往下走：

```perl
# src/test/subscription/t/006_rewrite.pl:1-65

# Copyright (c) 2021-2025, PostgreSQL Global Development Group

# Test logical replication behavior with heap rewrites
use strict;
use warnings FATAL => 'all';
use PostgreSQL::Test::Cluster;
use PostgreSQL::Test::Utils;
use Test::More;

my $node_publisher = PostgreSQL::Test::Cluster->new('publisher');
$node_publisher->init(allows_streaming => 'logical');
$node_publisher->start;

my $node_subscriber = PostgreSQL::Test::Cluster->new('subscriber');
$node_subscriber->init;
$node_subscriber->start;

my $ddl = "CREATE TABLE test1 (a int, b text);";
$node_publisher->safe_psql('postgres', $ddl);
$node_subscriber->safe_psql('postgres', $ddl);

my $publisher_connstr = $node_publisher->connstr . ' dbname=postgres';

$node_publisher->safe_psql('postgres',
	"CREATE PUBLICATION mypub FOR ALL TABLES;");
$node_subscriber->safe_psql('postgres',
	"CREATE SUBSCRIPTION mysub CONNECTION '$publisher_connstr' PUBLICATION mypub;"
);

# Wait for initial sync to finish
$node_subscriber->wait_for_subscription_sync($node_publisher, 'mysub');

$node_publisher->safe_psql('postgres',
	q{INSERT INTO test1 (a, b) VALUES (1, 'one'), (2, 'two');});

$node_publisher->wait_for_catchup('mysub');

is( $node_subscriber->safe_psql('postgres', q{SELECT a, b FROM test1}),
	qq(1|one
2|two),
	'initial data replicated to subscriber');

# DDL that causes a heap rewrite
my $ddl2 = "ALTER TABLE test1 ADD c int NOT NULL DEFAULT 0;";
$node_subscriber->safe_psql('postgres', $ddl2);
$node_publisher->safe_psql('postgres', $ddl2);

$node_publisher->wait_for_catchup('mysub');

$node_publisher->safe_psql('postgres',
	q{INSERT INTO test1 (a, b, c) VALUES (3, 'three', 33);});

$node_publisher->wait_for_catchup('mysub');

is( $node_subscriber->safe_psql('postgres', q{SELECT a, b, c FROM test1}),
	qq(1|one|0
2|two|0
3|three|33),
	'data replicated to subscriber');

$node_subscriber->stop;
$node_publisher->stop;

done_testing();
```

单跑它只要一条命令，`PROVE_TESTS` 的值相对 `$(srcdir)` 写：

```shell
make -C src/test/subscription check PROVE_TESTS='t/006_rewrite.pl'
```

把六十五行按段落切开，就是后文各节的次序：

- `src/test/subscription/t/006_rewrite.pl`——use 块，四个模块各管一摊，对应「use 了什么」；
- `src/test/subscription/t/006_rewrite.pl:new`——两个节点 new、init、start，对应「节点怎么起」；
- `src/test/subscription/t/006_rewrite.pl:safe_psql`——建表、发布、订阅，`safe_psql` 的主场；
- `src/test/subscription/t/006_rewrite.pl:wait_for_subscription_sync` `wait_for_catchup` `wait_for_catchup` `src/test/subscription/t/006_rewrite.pl:wait_for_catchup`——四次等待，对应「等待类」；
- `safe_psql` `safe_psql`——全文仅有的两条断言，对应「断言怎么写」；
- `src/test/subscription/t/006_rewrite.pl:done_testing`——停库与 `done_testing`，对应「done、prove 与证明文件」。

值得先说破的是体量分配：全文六十五行里，`Test::More` 的断言只占两处，其余全在搭环境。工具级测试和前三套引擎一样，断言是最后一道工序，前面所有行都在把世界装出来。

## use 了什么

`src/test/subscription/t/006_rewrite.pl` 三个 use，加上 `src/test/subscription/t/006_rewrite.pl` 的 strict 与 warnings，一共五行。这不是作者的个人口味，是库的明文约定：

```text
# src/test/perl/README:55-64

Test scripts in the t/ subdirectory of a suite are executed in alphabetical
order.

Each test script should begin with:

    use strict;
    use warnings FATAL => 'all';
    use PostgreSQL::Test::Cluster;
    use PostgreSQL::Test::Utils;
    use Test::More;
```

四个模块各管一摊。`Test::More` 出断言词：`is`、`ok`、`like` 这些都来自它，`ok` 行的编号也是它递增发的。

`Cluster` 出节点对象，后文的 init/start 全是它的方法；`Utils` 出命令级断言与工具函数。库自己还钉了一个版本下限：`use Test::More 0.98`，理由写在同一行注释里——要支持 subtests（`src/test/perl/PostgreSQL/Test/Utils.pm:qw`）。

`use warnings FATAL => 'all'` 值得单独一句：警告不是提示，是异常。写错了变量名，脚本当场死掉，不会带着脏状态跑出一片假绿。

还有一条顺带的约定藏在 README 那两行里：同一套件的 `t/` 脚本按字母序执行。全量跑 `make -C src/test/subscription check` 时，006 排在 001 到 005 后面；`PROVE_TESTS` 指名道姓时才单跑一个。

## 节点怎么起：new、init、start

`src/test/subscription/t/006_rewrite.pl:new` 六行，起了两个节点。动作只有三个动词：`new`、`init`、`start`，背后是 `Cluster.pm` 的三个方法。

`new` 先解决「这个节点用哪个端口」：不给 `port` 参数就走 `get_free_port()`（`src/test/perl/PostgreSQL/Test/Cluster.pm:new`）。

选号的逻辑在 `src/test/perl/PostgreSQL/Test/Cluster.pm:get_free_port`——先避开已注册节点占用的号，再 `can_bind` 探测，最后 `_reserve_port` 预留。哪怕走 Unix 套接字也先挑一个空闲 TCP 端口，注释说明了理由：Windows 上必须有，Unix 上图省心。

然后 new 把节点的家底写进一个 hash：

```perl
# src/test/perl/PostgreSQL/Test/Cluster.pm:1601-1614
	my $testname = basename($0);
	$testname =~ s/\.[^.]+$//;
	my $node = {
		_port => $port,
		_host => $host,
		_basedir =>
		  "$PostgreSQL::Test::Utils::tmp_check/t_${testname}_${name}_data",
		_name => $name,
		_logfile_generation => 0,
		_logfile_base =>
		  "$PostgreSQL::Test::Utils::log_path/${testname}_${name}",
		_logfile =>
		  "$PostgreSQL::Test::Utils::log_path/${testname}_${name}.log"
	};
```

对 006 而言，`publisher` 这个节点的数据目录是 `tmp_check/t_006_rewrite_publisher_data`，服务端日志是 `log/006_rewrite_publisher.log`——文件名的两段都来自这里：`006_rewrite` 是脚本名去扩展名（`Cluster.pm:new`），`publisher` 是 `new` 的入参。

最后 new 把节点塞进 `@all_nodes`（`src/test/perl/PostgreSQL/Test/Cluster.pm:new`），这个数组后面还有一笔账要算。

`init`（`src/test/perl/PostgreSQL/Test/Cluster.pm:init`）是真正干活的一步。核心是跑一次 initdb：

```perl
# src/test/perl/PostgreSQL/Test/Cluster.pm:640-651
	if (   $params{force_initdb}
		or defined $params{extra}
		or defined $self->{_install_path}
		or !defined $ENV{INITDB_TEMPLATE})
	{
		note("initializing database system by running initdb");
		PostgreSQL::Test::Utils::system_or_bail(
			'initdb', '--no-sync',
			'--pgdata' => $pgdata,
			'--auth' => 'trust',
			@{ $params{extra} });
	}
```

`--auth trust` 是 TAP 实例的认证底色：本地连接一律信任。

`--config-auth` 那一步（`src/test/perl/PostgreSQL/Test/Cluster.pm:init`）在非 SSPI 构建上其实什么都不做——`src/test/regress/pg_regress.c:regression_main` 里它只在 `ENABLE_SSPI` 且非 Unix 套接字时才动手，做完直接 `exit(0)`。

这段还有一个容易被扫过去的分支：环境变量 `INITDB_TEMPLATE` 指向一个现成模板时，init 可以直接 `cp -RPp` 拷目录，省掉 initdb（`src/test/regress/pg_regress.c:load_resultmap`）。

但只要传了 `extra` 参数就强制走真 initdb——006 的 publisher 没传 extra，能吃模板红利；后面 019 传了 `--wal-segsize=1`，就只能老老实实 initdb。

initdb 之后是往 `postgresql.conf` 追加测试专用的基线配置：

```perl
# src/test/perl/PostgreSQL/Test/Cluster.pm:686-693
	open my $conf, '>>', "$pgdata/postgresql.conf" or die $!;
	print $conf "\n# Added by PostgreSQL::Test::Cluster.pm\n";
	print $conf "fsync = off\n";
	print $conf "restart_after_crash = off\n";
	print $conf "log_line_prefix = '%m [%p] %q%a '\n";
	print $conf "log_statement = all\n";
	print $conf "log_replication_commands = on\n";
	print $conf "wal_retrieve_retry_interval = '500ms'\n";
```

每一行都能在读日志时兑现：`log_statement = all` 让你能在服务端日志里看到测试发过的每条 SQL；`restart_after_crash = off` 保证「测试亲手弄崩的节点不会自己爬起来」，崩溃语义由测试自己断言。

接着按参数分岔。006 的 publisher 传了 `allows_streaming => 'logical'`，subscriber 什么都没传，同一个方法给出两副配置：

```perl
# src/test/perl/PostgreSQL/Test/Cluster.pm:702-722
	if ($params{allows_streaming})
	{
		if ($params{allows_streaming} eq "logical")
		{
			print $conf "wal_level = logical\n";
		}
		else
		{
			print $conf "wal_level = replica\n";
		}
		print $conf "max_wal_senders = 10\n";
		print $conf "max_replication_slots = 10\n";
		print $conf "autovacuum_worker_slots = 3\n";
		print $conf "wal_log_hints = on\n";
		print $conf "hot_standby = on\n";
		# conservative settings to ensure we can run multiple postmasters:
		print $conf "shared_buffers = 1MB\n";
		print $conf "max_connections = 10\n";
		# limit disk space consumption, too:
		print $conf "max_wal_size = 128MB\n";
	}
```

没传的节点落到 `else` 分支：`wal_level = minimal`、`max_wal_senders = 0`（`postgresql.conf`）。订阅端不需要发 WAL，一发送器都不给。收尾时 `port` 与监听地址写进去（`postgresql.conf`），开了流复制的节点再补 `set_replication_conf`（实现在 `postgresql.conf`）。

`start`（`src/test/perl/PostgreSQL/Test/Cluster.pm:start`）比 init 短得多，两件事：起 postmaster，确认它真的活了。

```perl
# src/test/perl/PostgreSQL/Test/Cluster.pm:1131-1162
	BAIL_OUT("node \"$name\" is already running") if defined $self->{_pid};

	print("### Starting node \"$name\"\n");

	# Temporarily unset PGAPPNAME so that the server doesn't
	# inherit it.  Otherwise this could affect libpqwalreceiver
	# connections in confusing ways.
	local %ENV = $self->_get_env(PGAPPNAME => undef);

	# Note: We set the cluster_name here, not in postgresql.conf (in
	# sub init) so that it does not get copied to standbys.
	# -w is now the default but having it here does no harm and helps
	# compatibility with older versions.
	$ret = PostgreSQL::Test::Utils::system_log(
		'pg_ctl', '--wait',
		'--pgdata' => $self->data_dir,
		'--log' => $self->logfile,
		'--options' => "--cluster-name=$name",
		'start');

	if ($ret != 0)
	{
		print "# pg_ctl start failed; see logfile for details: "
		  . $self->logfile . "\n";

		# pg_ctl could have timed out, so check to see if there's a pid file;
		# otherwise our END block will fail to shut down the new postmaster.
		$self->_update_pid(-1);

		BAIL_OUT("pg_ctl start failed") unless $params{fail_ok};
		return 0;
	}
```

三处值得停一下。其一，`--wait`：`pg_ctl` 要等到 postmaster 就绪才返回，start 返回即实例可用。

其二，`cluster_name` 走 `--options` 传而不写进 postgresql.conf，注释给了理由——写进 conf 会被 `init_from_backup` 连带拷到备库，备库的名字就错了。

其三，失败即 `BAIL_OUT`：环境装不起来，后面没有任何断言值得跑，整个文件立刻按失败收场。

起来之后 `_update_pid`（`src/test/perl/PostgreSQL/Test/Cluster.pm:_update_pid`）读 `postmaster.pid` 验明正身，顺手往日志里打一行你能认出来的记号：

```perl
# src/test/perl/PostgreSQL/Test/Cluster.pm:1499-1514
	if (open my $pidfile, '<', $self->data_dir . "/postmaster.pid")
	{
		chomp($self->{_pid} = <$pidfile>);
		close $pidfile;

		# If we aren't sure what to expect, validate the PID using kill().
		# This protects against stale PID files left by crashed postmasters.
		if ($is_running == -1 && kill(0, $self->{_pid}) == 0)
		{
			print
			  "# Stale postmaster.pid file for node \"$name\": PID $self->{_pid} no longer exists\n";
			$self->{_pid} = undef;
			return;
		}

		print "# Postmaster PID for node \"$name\" is $self->{_pid}\n";
```

拿不准状态时（`$is_running == -1`）先用 `kill 0` 验证进程还活着，防的是崩溃留下的陈旧 pid 文件。排查「节点没起来」时，日志里搜 `Postmaster PID` 就是搜这行。

至此 006 的两个节点都活着。它们的关系值得画出来——同一个方法 `init`，参数不同，长出的角色就不同：

```mermaid
flowchart LR
    subgraph PUB["publisher：init(allows_streaming => 'logical')"]
        C1["wal_level = logical<br/>max_wal_senders = 10"]
        W["walsender 进程<br/>按 mypub 解码 WAL"]
    end
    subgraph SUB["subscriber：init（无参数）"]
        C2["wal_level = minimal<br/>max_wal_senders = 0"]
        AP["apply worker<br/>把变更落回本地表"]
    end
    C1 --> W
    W -- "mysub 复制流" --> AP
    AP --> C2
```

备库在这个库里没有专门的类——它就是第二个 `Cluster` 对象，区别只在你给它什么参数、往哪个方向接线。

## 断言怎么写

环境装完，轮到断言。TAP 的断言词分三族：`Test::More` 的原生词（`is`/`ok`/`like`）、`Utils` 与 `Cluster` 的命令级包装（`command_ok` 一族、三件套）、以及等待类（`poll_query_until` 一族）。006 用到了前两族里各一样，第三族全是。

### 发一条 SQL：safe_psql 与 psql

`safe_psql`、`safe_psql`、`src/test/subscription/t/006_rewrite.pl:safe_psql` 反复出现的是 `safe_psql`（`src/test/perl/PostgreSQL/Test/Cluster.pm:safe_psql`）。它的实现只有一层糖：

```perl
# src/test/perl/PostgreSQL/Test/Cluster.pm:2000-2025
sub safe_psql
{
	my ($self, $dbname, $sql, %params) = @_;

	local %ENV = $self->_get_env();

	my ($stdout, $stderr);

	my $ret = $self->psql(
		$dbname, $sql,
		%params,
		stdout => \$stdout,
		stderr => \$stderr,
		on_error_die => 1,
		on_error_stop => 1);

	# psql can emit stderr from NOTICEs etc
	if ($stderr ne "")
	{
		print "#### Begin standard error\n";
		print $stderr;
		print "\n#### End standard error\n";
	}

	return $stdout;
}
```

两层意思。第一，`on_error_die => 1` 加 `on_error_stop => 1`：SQL 一错，测试当场死，不存在「带病跑完」——safe 这个词的含义就在这。第二，stderr 不吞：NOTICE 之类的输出原样打进日志，前后用 `####` 括起来，你在日志里搜 `#### Begin standard error` 就能定位哪条语句吐了话。

被包着的 `psql` 才是干活的，它给 psql 的参数定死了输出形状：`--no-psqlrc --no-align --tuples-only --quiet`，SQL 从 stdin 进（`src/test/perl/PostgreSQL/Test/Cluster.pm:psql`）。

对 006 里那条 `is()` 断言，这个形状就是断言成立的前提：`--no-align --tuples-only` 让 `SELECT a, b FROM test1` 的输出是 `1|one` 加换行 `2|two`，与脚本里 `qq(...)` 的期望串逐字符可比。脱离这个形状，`is` 的比较就没意义——期望串里那个 `|` 分隔符由此而来。

`psql` 与 `safe_psql` 的分工一句话说清：要结果、按失败即停走，用 safe 版；要自己处置失败（比如断言「失败长什么样」），用裸版拿返回码。006 全程只用 safe 版，因为它的断言全是「应当发生的事」。

连库的字符串也有讲究。`Cluster.pm:append_conf` 的 `my $publisher_connstr = $node_publisher->connstr . ' dbname=postgres'`——`connstr` 不带库名时只返回 `port=N host=H`（`Cluster.pm:connstr`），库名由调用侧补上。

CREATE SUBSCRIPTION 的 CONNECTION 串要嵌在 SQL 文本里，所以这里拼的是纯字符串而不是靠环境变量——环境变量只对进程有效，写进 SQL 的连接串只能自己拼。

### 工具级三件套：不碰实例的那一族

safe_psql 之外，`Utils` 还养着一族不吃实例的断言，站在 006 的对立面。标本换成 `src/bin/pg_ctl/t/001_start_stop.pl`（一百二十行），它的开头是全套件都能抄的骨架：

```perl
# src/bin/pg_ctl/t/001_start_stop.pl:11-19
my $tempdir = PostgreSQL::Test::Utils::tempdir;
my $tempdir_short = PostgreSQL::Test::Utils::tempdir_short;

program_help_ok('pg_ctl');
program_version_ok('pg_ctl');
program_options_handling_ok('pg_ctl');

command_exit_is([ 'pg_ctl', 'start', '--pgdata' => "$tempdir/nonexistent" ],
	1, 'pg_ctl start with nonexistent directory');
```

三件套的实现集中在 `src/test/perl/PostgreSQL/Test/Utils.pm:program_help_ok`。以 `program_help_ok` 为例：

```perl
# src/test/perl/PostgreSQL/Test/Utils.pm:927-949
sub program_help_ok
{
	local $Test::Builder::Level = $Test::Builder::Level + 1;
	my ($cmd) = @_;
	my ($stdout, $stderr);
	print("# Running: $cmd --help\n");
	my $result = IPC::Run::run [ $cmd, '--help' ],
	  '>' => \$stdout,
	  '2>' => \$stderr;
	ok($result, "$cmd --help exit code 0");
	isnt($stdout, '', "$cmd --help goes to stdout");
	is($stderr, '', "$cmd --help nothing to stderr");

	# This value isn't set in stone, it reflects the current
	# convention in use.  Most output actually tries to aim for 80.
	my $max_line_length = 95;
	my @long_lines = grep { length > $max_line_length } split /\n/, $stdout;
	is(scalar @long_lines, 0, "$cmd --help maximum line length")
	  or diag("These lines are too long (>$max_line_length):\n",
		join("\n", @long_lines));
	return;
}
```

一次 `--help` 折成四条断言：退出码 0、stdout 非空、stderr 为空、没有超 95 列的长行（阈值在 `program_help_ok()`，断言在 `Utils.pm:program_help_ok`）。`program_version_ok` 同样三件，少了行宽检查；`program_options_handling_ok` 断言未知参数返回非零并往 stderr 打错误。

`command_exit_is` 是最朴素的一个：先 `print` 一行 `# Running:`，`IPC::Run::start` 跑命令，`finish` 之后取退出码交给 `is`（`src/test/perl/PostgreSQL/Test/Utils.pm:command_exit_is`）。

Windows 配旧版 IPC::Run 时要改用 `full_results` 取码，注释里连 issue 号都写着。

三件套的 print 不是废话——`# Running: ...` 按 TAP 协议是注释行，落进日志后，你能按顺序对出每条断言当时跑的是哪条命令。`local $Test::Builder::Level` 同理：让失败报告定位到调用方那一行，而不是包装函数自己。

工具级测试的断言大多就这么朴素，复杂度全在「把环境装出来」那一步。001 从 `src/bin/pg_ctl/t/001_start_stop.pl:command_ok` 才真正 initdb 一套实例，`src/bin/pg_ctl/t/001_start_stop.pl` 引入的 `PostgreSQL::Test::Cluster` 到那时才开始干活。

两族之间的桥也真实存在：`src/bin/pg_ctl/t/003_promote.pl` 前半是 `command_fails_like`（对着一个不存在的数据目录断言报错文本），后半立刻换到节点侧——`new` 建 `Cluster`、`init_from_backup` 用 `init_from_backup` 铺出备库。它中间这一段把「节点级命令包装」用得最典型：

```perl
# src/bin/pg_ctl/t/003_promote.pl:42-52
command_ok(
	[
		'pg_ctl',
		'--pgdata' => $node_standby->data_dir,
		'--no-wait', 'promote'
	],
	'pg_ctl --no-wait promote of standby runs');

ok( $node_standby->poll_query_until(
		'postgres', 'SELECT NOT pg_is_in_recovery()'),
	'promoted standby is not in recovery');
```

Cluster 上同名包装（`src/test/perl/PostgreSQL/Test/Cluster.pm:command_ok`）与 Utils 版的差别只有一处：先 `local %ENV = $self->_get_env()` 把 `PGHOST`/`PGPORT` 指到本节点，再转手调 Utils。

同一份命令，落在哪个节点由环境定——`_get_env`（`src/test/perl/PostgreSQL/Test/Cluster.pm:_get_env`）的全部工作就是 `(%ENV, PGHOST => ..., PGPORT => ...)` 这一行加 install_path 的路径修正。

### 等待类：条件驱动的四种形态

006 里有四次等待，两种形态。

006 的 `wait_for_subscription_sync`（`src/test/subscription/t/006_rewrite.pl:wait_for_subscription_sync`）管初始表同步，三处 `wait_for_catchup` 管增量追平。前者其实分两步走：

```perl
# src/test/perl/PostgreSQL/Test/Cluster.pm:3461-3483
	# Wait for all tables to finish initial sync.
	print "Waiting for all subscriptions in \"$name\" to synchronize data\n";
	my $query =
	  qq[SELECT count(1) = 0 FROM pg_subscription_rel WHERE srsubstate NOT IN ('r', 's');];
	if (!$self->poll_query_until($dbname, $query))
	{
		# Fetch additional detail for debugging purposes
		$query = qq[SELECT * FROM pg_subscription_rel];
		my $details = $self->safe_psql($dbname, $query);
		diag qq(Last pg_subscription_rel contents:
${details});
		croak "timed out waiting for subscriber to synchronize data";
	}

	# Then, wait for the replication to catchup if required.
	if (defined($publisher))
	{
		croak 'subscription name must be specified' unless defined($subname);
		$publisher->wait_for_catchup($subname);
	}

	print "done\n";
	return;
```

先轮询 `pg_subscription_rel` 直到没有非 ready/syncdone 的表，再回头在 publisher 上等 catchup——006 的 `Cluster.pm:config_data` 传了 `$node_publisher`，所以这一行实际是两步都在做。后面三个 `wait_for_catchup('mysub')` 就只有追平这一步。

所有等待类的地基是 `poll_query_until`（`src/test/perl/PostgreSQL/Test/Cluster.pm:poll_query_until`）：

```perl
# src/test/perl/PostgreSQL/Test/Cluster.pm:2692-2722
	$expected = 't' unless defined($expected);    # default value

	my $cmd = [
		$self->installed_command('psql'), '--no-psqlrc',
		'--no-align', '--tuples-only',
		'--dbname' => $self->connstr($dbname)
	];
	my ($stdout, $stderr);
	my $max_attempts = 10 * $PostgreSQL::Test::Utils::timeout_default;
	my $attempts = 0;

	while ($attempts < $max_attempts)
	{
		my $result = IPC::Run::run $cmd,
		  '<' => \$query,
		  '>' => \$stdout,
		  '2>' => \$stderr;

		chomp($stdout);
		chomp($stderr);

		if ($stdout eq $expected && $stderr eq '')
		{
			return 1;
		}

		# Wait 0.1 second before retrying.
		usleep(100_000);

		$attempts++;
	}
```

期望值默认 `'t'`，所以调用侧只写「什么算真」。上限是 `10 * timeout_default`，`timeout_default` 取自 `PG_TEST_TIMEOUT_DEFAULT`，缺省 180 秒（`src/test/perl/PostgreSQL/Test/Utils.pm`），也就是最多一千八百次、每次间隔 0.1 秒。

注意两个判定是合取：stdout 等于期望且 stderr 为空——查询报错时 stderr 非空，循环不会误判成「还没到」，只会继续等或最后超时。

超时的死法也有讲究：先 `diag` 出查询、期望、最后一次的实际输出与 stderr（`src/test/perl/PostgreSQL/Test/Cluster.pm:poll_query_until`），再返回 0。失败现场直接铺在你眼前。

`wait_for_catchup` 在这层地基上拼了一条具体的查询：

```perl
# src/test/perl/PostgreSQL/Test/Cluster.pm:3325-3357
	print "Waiting for replication conn "
	  . $standby_name . "'s "
	  . $mode
	  . "_lsn to pass "
	  . $target_lsn . " on "
	  . $self->name . "\n";
	# Before release 12 walreceiver just set the application name to
	# "walreceiver"
	my $query = qq[SELECT '$target_lsn' <= ${mode}_lsn AND state = 'streaming'
         FROM pg_catalog.pg_stat_replication
         WHERE application_name IN ('$standby_name', 'walreceiver')];
	if (!$self->poll_query_until('postgres', $query))
	{
		if (PostgreSQL::Test::Utils::has_wal_read_bug)
		{
			# Mimic having skipped the test file.  If >0 tests have run, the
			# harness won't accept a skip; otherwise, it won't accept
			# done_testing().  Force a nonzero count by running one test.
			ok(1, 'dummy test before skip for filesystem bug');
			carp "skip rest: timed out waiting for catchup & filesystem bug";
			done_testing();
			exit 0;
		}
		else
		{
			# Fetch additional detail for debugging purposes
			$query = qq[SELECT * FROM pg_catalog.pg_stat_replication];
			my $details = $self->safe_psql('postgres', $query);
			diag qq(Last pg_stat_replication contents:
${details});
			croak "timed out waiting for catchup";
		}
	}
```

判据是 `pg_stat_replication` 里那条连接的 `${mode}_lsn` 越过目标且 `state = 'streaming'`——不只是「连着」，还要「在追」。

目标 LSN 没给时自己取：先问 `pg_is_in_recovery()`，备库取 `replay`，主库取 `write`；`mode` 缺省 `replay`，合法值 sent/write/flush/replay，传错直接 croak（`src/test/perl/PostgreSQL/Test/Cluster.pm:wait_for_catchup`）。

`application_name IN (..., 'walreceiver')` 那一项是给 12 之前的版本留的兼容。

超时分支里藏着一个值得单独记的机关：`has_wal_read_bug` 命中时（个别文件系统组合的真实内核缺陷），不报失败，而是补一条哑测试再 `done_testing` + `exit 0`——注释说得明白，harness 不收「零断言的 skip」，也不收「断言之后又补的 skip」，只能先跑一条凑数再把整个文件按通过收掉。环境级缺陷由此与测试失败区分开。

第三种形态是等日志。`wait_for_log`（`src/test/perl/PostgreSQL/Test/Cluster.pm:wait_for_log`）拿正则扫服务端日志：

```perl
# src/test/perl/PostgreSQL/Test/Cluster.pm:3500-3519
	my ($self, $regexp, $offset) = @_;
	$offset = 0 unless defined $offset;

	my $max_attempts = 10 * $PostgreSQL::Test::Utils::timeout_default;
	my $attempts = 0;

	while ($attempts < $max_attempts)
	{
		my $log =
		  PostgreSQL::Test::Utils::slurp_file($self->logfile, $offset);

		return $offset + length($log) if ($log =~ m/$regexp/);

		# Wait 0.1 second before retrying.
		usleep(100_000);

		$attempts++;
	}

	croak "timed out waiting for match: $regexp";
```

返回值是整份日志的长度——设计给链式调用：把返回值存下来，下一次 `wait_for_log` 从那里接着扫，上一段匹配过的旧日志不会重复入账。底层是 `slurp_file`（`src/test/perl/PostgreSQL/Test/Utils.pm:slurp_file`）的偏移量参数，`seek` 到指定字节再读。

四种形态凑齐了。它们的适用面按「你在等什么」分：

| 你在等什么 | 用哪个 | 判据落在哪 |
| --- | --- | --- |
| 通用条件成真 | `poll_query_until` | 一条 SQL 的输出等于期望串 |
| 备库/订阅追上某个 LSN | `wait_for_catchup` | `pg_stat_replication` 的 mode_lsn 与 state |
| 初始表同步完成 | `wait_for_subscription_sync` | `pg_subscription_rel` 无未同步表 |
| 日志出现某段文字 | `wait_for_log` | 服务端日志的正则命中 |

把 `wait_for_catchup` 从入口到出口的分支画全：

```mermaid
flowchart TB
    A["wait_for_catchup(standby, mode, target_lsn)"] --> B{"mode 给了吗"}
    B -- "没给" --> C["mode = replay"]
    B -- "给了" --> D{"mode 在 sent/write/flush/replay 里"}
    D -- "不在" --> E["croak：unknown mode"]
    D -- "在" --> F{"target_lsn 给了吗"}
    C --> F
    F -- "没给" --> G["问自己 pg_is_in_recovery()：<br/>备库取 replay_lsn，主库取 write_lsn"]
    F -- "给了" --> H["poll_query_until：<br/>SELECT target <= mode_lsn AND state = 'streaming'<br/>FROM pg_stat_replication<br/>WHERE application_name IN (名字, walreceiver)"]
    G --> H
    H -- "命中" --> I["print done<br/>返回"]
    H -- "一千八百次没命中" --> J{"has_wal_read_bug"}
    J -- "是" --> K["补一条哑测试 + done_testing + exit 0<br/>整个文件按通过收"]
    J -- "否" --> L["diag pg_stat_replication 全文<br/>croak：timed out"]
```

这些方法共享一条纪律：条件驱动，不猜时间。固定 sleep 在这套库里几乎绝迹，原因是数量级——poll_query_until 每次只歇 0.1 秒、最多等 180 秒，机器快慢都不会误判；sleep(3) 那类写法既不够也不稳，还把「永远追不上」的真失败伪装成「慢」。

## 多节点：019 的骨架

单节点之外，多节点编排的标本选 `src/test/recovery/t/019_replslot_limit.pl`。它开头这十二行是整套编排的起手式：

```perl
# src/test/recovery/t/019_replslot_limit.pl:15-26
# Initialize primary node, setting wal-segsize to 1MB
my $node_primary = PostgreSQL::Test::Cluster->new('primary');
$node_primary->init(allows_streaming => 1, extra => ['--wal-segsize=1']);
$node_primary->append_conf(
	'postgresql.conf', qq(
min_wal_size = 2MB
max_wal_size = 4MB
log_checkpoints = yes
));
$node_primary->start;
$node_primary->safe_psql('postgres',
	"SELECT pg_create_physical_replication_slot('rep1')");
```

对比 006 又多了一层：`append_conf`（`src/test/perl/PostgreSQL/Test/Cluster.pm:append_conf`）往 conf 追加任意参数，`extra => ['--wal-segsize=1']` 把 WAL 段压到 1MB——这个测试要观察段被回收，段大就等不起。

往后是同一条链的不同环节：`src/test/recovery/t/019_replslot_limit.pl:backup` 发起备份，`new` 新建第二个节点，`init_from_backup` 用备份把它铺成备库，`start` 启动它，`wait_for_catchup` 等它追上，`advance_wal` 推进 WAL 段。

```mermaid
flowchart TB
    A["init 主库 --wal-segsize=1"] --> B["建复制槽 rep1"]
    B --> C["backup my_backup"]
    C --> D["init_from_backup 铺出 standby_1"]
    D --> E["wait_for_catchup"]
    E --> F["advance_wal + CHECKPOINT"]
    F --> G["查 pg_replication_slots.wal_status"]
```

`src/test/recovery/t/019_replslot_limit.pl:advance_wal` 的 `advance_wal`（`src/test/perl/PostgreSQL/Test/Cluster.pm:advance_wal`）是个值得记的小机关：

```perl
# src/test/perl/PostgreSQL/Test/Cluster.pm:3828-3843
sub advance_wal
{
	my ($self, $num) = @_;

	# Advance by $n segments (= (wal_segment_size * $num) bytes).
	# pg_switch_wal() forces a WAL flush, making pg_logical_emit_message()
	# safe to use in non-transactional mode.
	for (my $i = 0; $i < $num; $i++)
	{
		$self->safe_psql(
			'postgres', qq{
			SELECT pg_logical_emit_message(false, '', 'foo');
			SELECT pg_switch_wal();
			});
	}
}
```

想「白推 WAL」不产生有意义的数据，用 `pg_logical_emit_message` 发一条哑消息再切段——注释还点破了顺序：`pg_switch_wal` 强制刷 WAL，这让哑消息用非事务模式也安全。测试想推进状态机时，靠的是这类真实会产生 WAL 的动作，不是伪装。

## Cluster 的动词面

对照方法表读，每个动词背后是 `Cluster.pm` 的一个方法：

| 动作 | 方法 | 落点 |
| --- | --- | --- |
| 建一套实例 | `init` | `src/test/perl/PostgreSQL/Test/Cluster.pm:init` |
| 备份 | `backup` | `src/test/perl/PostgreSQL/Test/Cluster.pm:backup` |
| 用备份铺第二个节点 | `init_from_backup` | `src/test/perl/PostgreSQL/Test/Cluster.pm:init_from_backup` |
| 起 | `start` | `src/test/perl/PostgreSQL/Test/Cluster.pm:start` |
| 停 | `stop` | `src/test/perl/PostgreSQL/Test/Cluster.pm:stop` |
| 提升 | `promote` | `src/test/perl/PostgreSQL/Test/Cluster.pm:promote` |
| 发一条 SQL 拿结果 | `safe_psql` | `src/test/perl/PostgreSQL/Test/Cluster.pm:safe_psql` |
| 要原始返回码 | `psql` | `src/test/perl/PostgreSQL/Test/Cluster.pm:psql` |
| 起一个后台会话 | `background_psql` | `src/test/perl/PostgreSQL/Test/Cluster.pm:background_psql` |
| 等备库追上 | `wait_for_catchup` | `src/test/perl/PostgreSQL/Test/Cluster.pm:wait_for_catchup` |
| 推进 WAL | `advance_wal` | `src/test/perl/PostgreSQL/Test/Cluster.pm:advance_wal` |

`safe_psql` 失败即中止测试；`psql` 返回原始结构，由你自己处置——除非要断言「失败长什么样」，否则一律用 safe 版。

表里没列的 `lsn` 也常被测试直接用：insert/flush/write/receive/replay 五种模式各映射到一个 LSN 函数（`src/test/perl/PostgreSQL/Test/Cluster.pm:lsn`），`wait_for_catchup` 没给目标 LSN 时自己取的值就出自这里。

## 会话开着的那一支：BackgroundPsql

等待类方法管「另一个进程把事做完」。还有一类行为发生在会话没关的窗口里：一个 psql 会话开着事务不动，另一个会话做操作，观察前者收到什么。这类用例要的是 `PostgreSQL::Test::BackgroundPsql`。

入口只有 `Cluster` 上的 `background_psql`（`src/test/perl/PostgreSQL/Test/Cluster.pm:background_psql`），它拼好 psql 参数后转手建对象：

```perl
# src/test/perl/PostgreSQL/Test/Cluster.pm:2351-2367
	my @psql_params = (
		$self->installed_command('psql'),
		'--no-psqlrc', '--no-align',
		'--tuples-only', '--quiet',
		'--dbname' => $psql_connstr,
		'--file' => '-');

	$params{on_error_stop} = 1 unless defined $params{on_error_stop};
	$params{wait} = 1 unless defined $params{wait};
	$timeout = $params{timeout} if defined $params{timeout};

	push @psql_params, '--set' => 'ON_ERROR_STOP=1' if $params{on_error_stop};
	push @psql_params, @{ $params{extra_params} }
	  if defined $params{extra_params};

	return PostgreSQL::Test::BackgroundPsql->new(0, \@psql_params, $timeout,
		$params{wait});
```

BackgroundPsql 自己的构造函数第一件事是验明调用者：`caller` 的包不是 `Cluster` 子类就直接 `die`，会话超时缺省取 `timeout_default`（`src/test/perl/PostgreSQL/Test/BackgroundPsql.pm:new`）。

会话进程由 `IPC::Run::start` 拉起（`src/test/perl/PostgreSQL/Test/BackgroundPsql.pm:new`），交互式会话挂 PTY，后台会话接管道。

真正有意思的是「怎么知道 psql 连上了」——`wait_connect`（`src/test/perl/PostgreSQL/Test/BackgroundPsql.pm:wait_connect`）往会话里塞了一条探针：

```perl
# src/test/perl/PostgreSQL/Test/BackgroundPsql.pm:157-175
	my $banner = "background_psql: ready";
	my $banner_match = qr/$banner\r?\n/;
	$self->{stdin} .= "\\echo '$banner'\n\\warn '$banner'\n";
	$self->{run}->pump()
	  until ($self->{stdout} =~ /$banner_match/
		  && $self->{stderr} =~ /$banner_match/)
	  || $self->{timeout}->is_expired;

	note "connect output:\n",
	  explain {
		stdout => $self->{stdout},
		stderr => $self->{stderr},
	  };

	# clear out banners
	$self->{stdout} = '';
	$self->{stderr} = '';

	die "psql startup timed out" if $self->{timeout}->is_expired;
```

`\echo` 走 stdout、`\warn` 走 stderr，两边都等到才算连上——注释里说破动机：连接失败在这里就被抓住，调用方不用自己处理。窗口期的断言靠 `query`（`src/test/perl/PostgreSQL/Test/BackgroundPsql.pm:query`）往这个活会话里发语句，它同样靠横幅判断「这条语句执行完了」：

```perl
# src/test/perl/PostgreSQL/Test/BackgroundPsql.pm:266-272
	my $banner = "background_psql: QUERY_SEPARATOR $query_cnt:";
	my $banner_match = qr/$banner\r?\n/;
	$self->{stdin} .= "$query\n;\n\\echo '$banner'\n\\warn '$banner'\n";
	$self->{run}->pump()
	  until ($self->{stdout} =~ /$banner_match/
		  && $self->{stderr} =~ /$banner_match/)
	  || $self->{timeout}->is_expired;
```

psql 的协议里没有「语句结束」信号，库就自己造一个：每条语句后面追加 `\echo` 加计数器横幅，横幅出现在输出里就是这条语句收尾了。计数器让多次 query 的横幅互不混淆，也便于对着日志数。

还有一支是「等会话的输出出现某段字」：`query_until`（`src/test/perl/PostgreSQL/Test/BackgroundPsql.pm:query_until`）发完语句不等结束横幅，改等调用方给的正则：

```perl
# src/test/perl/PostgreSQL/Test/BackgroundPsql.pm:334-345
	my ($self, $until, $query) = @_;
	my $ret;
	local $Test::Builder::Level = $Test::Builder::Level + 1;

	$self->{timeout}->start() if (defined($self->{query_timer_restart}));
	$self->{stdin} .= $query;

	pump_until($self->{run}, $self->{timeout}, \$self->{stdout}, $until);

	die "psql query timed out" if $self->{timeout}->is_expired;

	$ret = $self->{stdout};
```

`pump_until` 是 `Utils` 提供的轮询原语（`src/test/perl/PostgreSQL/Test/Utils.pm:pump_until`），BackgroundPsql 开头显式 `qw(pump_until)` 引进来（`src/test/perl/PostgreSQL/Test/BackgroundPsql.pm`）——等待这块没有第二套实现，同一条纪律贯穿两层。

真实用例在 recovery 套件：`background_psql` 的注释写明要在提升之前打开后台会话，`src/test/recovery/t/035_standby_logical_decoding.pl:background_psql` 才真正调 `background_psql`。

那个用例顺手也示范了注入点的挂法（`035_standby_logical_decoding.pl:safe_psql` 起的 `injection_points_attach`）——注入框架本身在 L16 已拆过：[injection points 的机制与运行时观察](../../L16-utils/postgresql-injection-points/index.md)，这里到链接为止。

## done、prove 与证明文件

`src/test/subscription/t/006_rewrite.pl:stop` 两个 stop，`src/test/subscription/t/006_rewrite.pl:done_testing` 一行 `done_testing()`，文件收尾。README 对收尾同样有明文：

```text
# src/test/perl/README:78-80

Each test script should end with:

	done_testing();
```

`done_testing` 让 `Test::More` 按实际跑过的断言数补计划行。006 全文只有两条断言，所以它的 TAP 流一共三行——`ok` 行的文本就是 `is()` 的断言名（`src/test/subscription/t/006_rewrite.pl` 两处），这两行是从文件推出来的，不是抄运行输出：

```text
ok 1 - initial data replicated to subscriber
ok 2 - data replicated to subscriber
1..2
```

`prove` 把每个文件的流折成一行状态，末尾给出 Files/Tests 计数；协议薄到没有自建框架的锁定。但「ok 行怎么到 prove 手里」值得拆开，因为这里藏着一个容易误解的双轨制。`Utils` 初始化时把 STDOUT/STDERR 整个劫持到日志文件：

```perl
# src/test/perl/PostgreSQL/Test/Utils.pm:216-237
	# Open the test log file, whose name depends on the test name.
	$test_logfile = basename($0);
	$test_logfile =~ s/\.[^.]+$//;
	$test_logfile = "$log_path/regress_log_$test_logfile";
	open my $testlog, '>', $test_logfile
	  or die "could not open STDOUT to logfile \"$test_logfile\": $!";

	# Hijack STDOUT and STDERR to the log file
	open(my $orig_stdout, '>&', \*STDOUT) or die $!;
	open(my $orig_stderr, '>&', \*STDERR) or die $!;
	open(STDOUT, '>&', $testlog) or die $!;
	open(STDERR, '>&', $testlog) or die $!;

	# The test output (ok ...) needs to be printed to the original STDOUT so
	# that the 'prove' program can parse it, and display it to the user in
	# real time. But also copy it to the log file, to provide more context
	# in the log.
	my $builder = Test::More->builder;
	my $fh = $builder->output;
	tie *$fh, "PostgreSQL::Test::SimpleTee", $orig_stdout, $testlog;
	$fh = $builder->failure_output;
	tie *$fh, "PostgreSQL::Test::SimpleTee", $orig_stderr, $testlog;
```

代码注释自己就是文档：普通 `print`（Cluster 的 `### Starting node`、`#### Begin standard error`、`Waiting for ...`）只落日志；`Test::More` 的 ok 行与失败输出经 `SimpleTee` 双写——一份给 prove 实时解析，一份进日志。

所以你在终端看到的流比日志干净得多：终端是纯 TAP，日志才是全量现场。文件名的出处就在 `src/test/perl/PostgreSQL/Test/Utils.pm:basename`，`regress_log_006_rewrite` 这个名字由此而来。

一次运行里各组件的关系如下：

```mermaid
flowchart TB
    MK["make check<br/>PROVE_TESTS = t/006_rewrite.pl"] --> PR["prove<br/>PG_PROVE_FLAGS：-I src/test/perl/ -I srcdir"]
    PR --> PL["perl 进程跑 006_rewrite.pl"]
    PL --> INIT["Utils 初始化：<br/>建 tmp_check 与 log 目录<br/>STDOUT/STDERR 劫持到日志<br/>Test::More 输出接 SimpleTee"]
    INIT --> TM["Test::More 记断言<br/>ok 行与计划行 1..2"]
    TM --> TEE["SimpleTee"]
    TEE --> OUT["原始 stdout：prove 实时解析"]
    TEE --> RLOG["tmp_check/log/regress_log_006_rewrite"]
    PL --> N1["Cluster publisher"]
    PL --> N2["Cluster subscriber"]
    N1 --> D1["t_006_rewrite_publisher_data"]
    N1 --> L1["log/006_rewrite_publisher.log"]
    N2 --> D2["t_006_rewrite_subscriber_data"]
    N2 --> L2["log/006_rewrite_subscriber.log"]
    PL --> END["END 块：<br/>teardown_node 停节点<br/>全绿才 clean_node"]
```

脚本退出时还有最后一笔账，`Cluster` 的 END 块（`src/test/perl/PostgreSQL/Test/Cluster.pm`）逐节点收尾：

```perl
# src/test/perl/PostgreSQL/Test/Cluster.pm:1924-1947
END
{

	# take care not to change the script's exit value
	my $exit_code = $?;

	foreach my $node (@all_nodes)
	{
		# During unclean termination (which could be a signal or some
		# other failure), we're not sure that the status of our nodes
		# has been correctly set up already, so try and update it to
		# improve our chances of shutting them down.
		$node->_update_pid(-1) if $exit_code != 0;

		# If that fails, don't let that foil other nodes' shutdown
		$node->teardown_node(fail_ok => 1);

		# skip clean if we are requested to retain the basedir
		next if defined $ENV{'PG_TEST_NOCLEAN'};

		# clean basedir on clean test invocation
		$node->clean_node
		  if $exit_code == 0 && PostgreSQL::Test::Utils::all_tests_passing();
	}
```

停节点无条件做（`new` 时塞进 `@all_nodes` 的那笔账在这里还）；删数据目录有条件——退出码为 0 且所有断言都过。失败时目录留在原地供你验尸，`PG_TEST_NOCLEAN` 则无条件保留（`src/test/perl/README`）。

临时目录同理：`Utils` 的 `tempdir`（`src/test/perl/PostgreSQL/Test/Utils.pm:tempdir`）建在 `tmp_check` 下，`CLEANUP` 参数同样受 `PG_TEST_NOCLEAN` 翻转。

prove 那一侧的接线在 `src/Makefile.global.in`：

```makefile
# src/Makefile.global.in:492-504
define prove_check
echo "# +++ tap check in $(subdir) +++" && \
rm -rf '$(CURDIR)'/tmp_check && \
$(MKDIR_P) '$(CURDIR)'/tmp_check && \
cd $(srcdir) && \
   TESTLOGDIR='$(CURDIR)/tmp_check/log' \
   TESTDATADIR='$(CURDIR)/tmp_check' \
   $(with_temp_install) \
   PGPORT='6$(DEF_PGPORT)' top_builddir='$(CURDIR)/$(top_builddir)' \
   PG_REGRESS='$(CURDIR)/$(top_builddir)/src/test/regress/pg_regress' \
   share_contrib_dir='$(abs_top_builddir)/tmp_install$(datadir)/$(datamoduledir)' \
   $(PROVE) $(PG_PROVE_FLAGS) $(PROVE_FLAGS) $(if $(PROVE_TESTS),$(PROVE_TESTS),t/*.pl)
endef
```

环境变量 `TESTLOGDIR`/`TESTDATADIR` 正是 `Utils` 初始化里 `tmp_check` 与 `log` 的来源（`src/test/perl/PostgreSQL/Test/Utils.pm`）。

加载路径由 `src/Makefile.global.in` 统一给：`-I $(top_srcdir)/src/test/perl/ -I $(srcdir)`——所以任何脚本 `use PostgreSQL::Test::Cluster` 都能命中，套件自带的辅助模块（recovery 的 `RewindTest` 这类）靠第二段 `-I $(srcdir)`。

跑哪些文件由 `src/Makefile.global.in` 决定：`PROVE_TESTS` 优先，否则 `t/*.pl`。没开 `--enable-tap-tests` 时整套退化成一句提示（`src/Makefile.global.in`）。

各工具自己的一行挂接看 `src/bin/pg_ctl/Makefile:check`：

```makefile
# src/bin/pg_ctl/Makefile:49-50
check:
	$(prove_check)
```

跟前两套引擎一样，新测试接入是数据不是代码——建 `t/` 目录放脚本，Makefile 挂一行。也跟前两套一样，`prove` 的终端输出通常不足以诊断问题，日志文件才是正本（`src/test/perl/README`）。

失败之后按现象查，别从头翻：

| 现象 | 先查哪一件 |
| --- | --- |
| 只知道红了，不知道红在哪条 | `tmp_check/log/regress_log_<脚本名>`，脚本自己的 stdout 都在这里（路径由 `src/test/perl/PostgreSQL/Test/Utils.pm` 拼） |
| 实例没起来 | `tmp_check/log/<脚本名>_<节点名>.log`，服务端日志在 `src/test/perl/PostgreSQL/Test/Cluster.pm:new` 拼出来后缀 `.log` |
| 一直等到超时 | 等待条件写窄了或写宽了。`src/test/perl/README` 说单个操作默认超时 180 秒，慢机器可调 `PG_TEST_TIMEOUT_DEFAULT` |
| 只在 Windows 红 | 换行与文件权限。`src/test/perl/README` 说数据目录会留在原地，权限模式自己看 |

单跑一个文件的命令同开头那一条，换 `PROVE_TESTS` 的文件名即可——001 在 `src/bin/pg_ctl`，019 在 `src/test/recovery`。

## 依赖纪律

整套 TAP 库唯一的非核心依赖是 `IPC::Run`（`src/test/perl/PostgreSQL/Test/Utils.pm`），库自己的 README 明文要求不得引入其他非核心模块（`src/test/perl/README`）。

这不是洁癖。TAP 测试要在所有支持平台跑得起来，包括 Perl 生态贫乏的 Windows；依赖面每宽一分，某个平台的 CI 就多一分「环境装不上」的失败。`BackgroundPsql` 也守这条线：它多要的只有 `pump_until`，而那是 `Utils` 自己的函数，不算引入。

依赖只有一个，坑却有一处细节。`IPC::Run` 内部缓存了命令到路径的映射，测试跨多套安装（`install_path` 参数）时，光改 `$ENV{PATH}` 不够——`installed_command`（`src/test/perl/PostgreSQL/Test/Cluster.pm:installed_command`）的注释专门交代了这件事。本文不展开，写跨版本测试时记得它。

集群管理库建在 `IPC::Run` 的进程编排能力上，其余全部用核心模块拼。相比 regress 与 isolation，这套设施的代价是样板更长——一个多节点用例要先把拓扑搭起来才能写第一行断言。回报是它能覆盖前两套够不到的行为面：跨实例的时序、工具的退出码、进程的生老病死。

## 写 TAP 用例的骨架清单

按本文的推进次序，写一个节点级 TAP 文件要过六道：

1. **抄对 use 块**。五行照 `src/test/perl/README` 的约定，一个都别省；`warnings FATAL` 是让你早死不是让你难堪。
2. **先写动词序列再填断言**。new → init（想清楚 `allows_streaming` 给不给）→ start → 操作 → 等待，先跑通「装、起、做、等」，再回头埋 `is()`。环境装不起来就 `BAIL_OUT`，别让测试在坏环境里跑出假红。
3. **断言名写行为不写步骤**。它要进 TAP 流、要进失败报告，给人看。
4. **等待全部条件驱动**。`poll_query_until` 及其上层封装够用；固定 sleep 只在文档写明的地方出现（比如 001 里给 Windows 留的那一处）。
5. **读日志的断言记下偏移量**。`wait_for_log` 返回新长度，链着用，别把上一段的旧日志算进来。
6. **失败现场先翻两处**：`regress_log_<脚本名>` 与 `<脚本名>_<节点名>.log`，顺序照 `src/test/perl/README` 说的来。

给一处工具行为找样板：工具行为看 `src/bin/*/t/`，复制恢复看 `src/test/recovery/t/`，逻辑复制看 `src/test/subscription/t/`——同名行为几乎必有先例。

还有一类行为前三套引擎都够不到：正常流程永远走不到的内核路径——错误恢复分支、资源耗尽、罕见时序。够到它们要靠把钩子预先装进内核，读下一篇：[test modules：测试自用的内核设施](../testing-modules-facilities/index.md)。
