---
description: "pg_ctl 怎么启停 PostgreSQL：fork + exec /bin/sh 拉起 postmaster，靠 postmaster.pid 第 8 行的状态行握手等待，附 gdb 复现与常见坑。"
---
# pg_ctl

`pg_ctl` 是 PostgreSQL 的服务控制脚本。它做三件事：找到 `postgres` 可执行文件、把它拉起来、然后通过 `postmaster.pid` 确认它真的活下来了。

这篇文章沿着 `pg_ctl start` 和 `pg_ctl stop` 两条路径，把源码里每个动作和它对应的文件、信号、状态行对上。

## 环境与边界

本文针对 PostgreSQL 18.x（源码 `REL_18_7`，commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`）。行号全部取自这份源码树。

- 适用：Unix 平台下的 `pg_ctl start / stop / restart / status / reload / promote`。
- 前提：`-D` 指向一个已由 `initdb` 初始化过的数据目录。
- 不适用：Windows 上的 `pg_ctl register`（那是服务注册，路径完全不同）；容器里用 `docker stop` 也走不到这段代码。

## pg_ctl 在链路里的位置

| 命令 | 动作 | 关键源码位置 |
| --- | --- | --- |
| `start` | fork + exec 拉起 postmaster，轮询 pid 文件等它 ready | `src/bin/pg_ctl/pg_ctl.c:do_start` |
| `stop` | 读 pid 文件取 PID，发信号，等进程消失 | `src/bin/pg_ctl/pg_ctl.c:do_stop` |
| `restart` | 先 stop 再 start | `src/bin/pg_ctl/pg_ctl.c:do_restart` |
| `status` | 读 pid 文件并用信号 0 探活 | `src/bin/pg_ctl/pg_ctl.c:do_status` |

命令分发在 `main()`（`src/bin/pg_ctl/pg_ctl.c:main`）末尾，一个大 `switch` 把 `ctl_command` 映射到 `do_start()` / `do_stop()` 等函数。

## start：fork 之后为什么要绕一层 shell

`do_start()` 在 `src/bin/pg_ctl/pg_ctl.c:do_start`，流程很短：

```c
// src/bin/pg_ctl/pg_ctl.c:938-938
		old_pid = get_pgpid(false);
```

先探一下旧 pid 文件，只为了给一句警告——它**不会**阻止启动。之后 `read_post_opts()`（`src/bin/pg_ctl/pg_ctl.c:read_post_opts`）把 `postmaster.opts` 里的参数读出来拼进命令行。

`exec_path` 为空时，pg_ctl 会自己在 `PATH` 和编译时的安装目录里找 `postgres`：

```c
// src/bin/pg_ctl/pg_ctl.c:951-952
	if (exec_path == NULL)
		exec_path = find_other_exec_or_die(argv0, "postgres", PG_BACKEND_VERSIONSTR);
```

找不到就直接报错退出。这是 pg_ctl 与 postmaster 之间第一处耦合：**两者必须来自同一套编译产物**，否则 `PG_VERSION` 对不上。

然后进 `start_postmaster()`（`src/bin/pg_ctl/pg_ctl.c:start_postmaster`）。这个函数先 `fork()`，父进程返回子进程 PID，子进程里 `setsid()` 脱离原来的进程组，最后：

```c
// src/bin/pg_ctl/pg_ctl.c:497
	(void) execl("/bin/sh", "/bin/sh", "-c", cmd, (char *) NULL);
```

`cmd` 是这样拼的：

```c
// src/bin/pg_ctl/pg_ctl.c:494-495
		cmd = psprintf("exec \"%s\" %s%s < \"%s\" 2>&1",
					   exec_path, pgdata_opt, post_opts, DEVNULL);
```

注意 `exec` 这个 shell 内建命令——它让 `/bin/sh` 把自己替换成 `postgres`，**postmaster 的 PID 就是 pg_ctl fork 出来的那个子进程 PID**，不多一层。这样 `postmaster.pid` 里记的 PID 和 `pg_ctl` 拿到的 PID 是同一个。

为什么要绕 `/bin/sh`？源码注释说得很直接：命令行里有引号要处理，交给 shell 最省事。代价是多一层进程解析，收益是不用手写引号转义。

## 等待启动：postmaster.pid 的第 8 行

postmaster 起来后会写 `postmaster.pid`，里面第一行是 PID，第三行是启动时间，第八行是状态。行号常量定义在 `src/include/utils/pidfile.h:LOCK_FILE_LINE_PID`：

```c
// src/include/utils/pidfile.h:44
#define LOCK_FILE_LINE_PM_STATUS	8
```

pg_ctl 在 `wait_for_postmaster_start()`（`src/bin/pg_ctl/pg_ctl.c:wait_for_postmaster_start`）里反复读这个文件。它读满八行才开始解析：

```c
// src/bin/pg_ctl/pg_ctl.c:607-607
			numlines >= LOCK_FILE_LINE_PM_STATUS)
```

然后做三重校验：PID 要等于自己 fork 出来的那个（`src/bin/pg_ctl/pg_ctl.c:wait_for_postmaster_start`），启动时间不能早于 pg_ctl 自己启动的时刻（允许 2 秒时钟偏差），状态字符串要匹配：

```c
// src/bin/pg_ctl/pg_ctl.c:637-638
				if (strcmp(pmstatus, PM_STATUS_READY) == 0 ||
					strcmp(pmstatus, PM_STATUS_STANDBY) == 0)
```

`PM_STATUS_READY` 和 `PM_STATUS_STANDBY` 的定义在 `src/include/utils/pidfile.h:PM_STATUS_READY`。前者是正常可接受连接，后者是流复制备库在等待恢复目标——两者都算「启动完成」。

这中间还有一条兜底：如果子进程已经死了，就直接判失败（`POSTMASTER_FAILED`），不必干等到超时。这就是 `pg_ctl start` 失败时**立刻**返回而不是干等 60 秒的原因。

## stop：发信号，然后等进程消失

`do_stop()` 在 `src/bin/pg_ctl/pg_ctl.c:do_stop`。第一步是 `get_pgpid(false)`（`src/bin/pg_ctl/pg_ctl.c:get_pgpid`），它除了读第一行的 PID，还检查数据目录里有没有 `PG_VERSION`，用来判断「这个目录到底是不是一个集群」。

拿到 PID 后按 `-m` 选项发信号。默认是 `SIGINT`，对应 `fast` 模式：

```shell
$ pg_ctl -D data -m fast stop
```

三种模式的差别在于信号：fast 发 `SIGINT`（立刻断开会话），smart 发 `SIGTERM`（等会话自己断开），immediate 发 `SIGQUIT`（后端直接崩，代价是下次启动要恢复）。

发完信号就进 `wait_for_postmaster_stop()`（`src/bin/pg_ctl/pg_ctl.c:wait_for_postmaster_stop`），轮询 `/proc/<pid>` 是否还在。

## 用 gdb 跟一遍

下面是实际跟出来的会话。**这里的行号不是 PG 18 的行号**（PG 18 里是 `src/bin/pg_ctl/pg_ctl.c:start_postmaster`，`execl` 就在它里面），这段 transcript 来自更早的分支：

```shell
(gdb) c
Continuing.
[Attaching after Thread 0x7ffff7d80740 (LWP 2093) fork to child process 2100]
[New inferior 2 (process 2100)]
[Detaching after fork from parent process 2093]
[Inferior 1 (process 2093) detached]
waiting for server to start....[Thread debugging using libthread_db enabled]
Using host libthread_db library "/lib/x86_64-linux-gnu/libthread_db.so.1".
[Switching to Thread 0x7ffff7d80740 (LWP 2100)]

Thread 2.1 "pg_ctl" hit Breakpoint 2, start_postmaster () at pg_ctl.c:503
503             (void) execl("/bin/sh", "/bin/sh", "-c", cmd, (char *) NULL);
(gdb) ......p......cmd.
Undefined command: "pcmd".  Try "help".
(gdb) .. .p .cm.d
$1 = 0x55555556e140 "exec \"/usr/local/postgresql/bin/postgres\" -D \"data\"  < \"/dev/null\" 2>&1"
(gdb) ...........................

```

这段输出解释了三件事：

- `fork to child process 2100` 对应 `src/bin/pg_ctl/pg_ctl.c:start_postmaster` 的 `fork()`，gdb 跟进了子进程。
- 断点落在 `execl` 上，说明 postmaster 是被 exec **替换**出来的，不是另起的进程——这正是 `/bin/sh` 里那个 `exec` 的作用。
- `cmd` 的内容 `exec "..." -D "data" < "/dev/null" 2>&1` 就是 `start_postmaster()` 拼出来的字符串。

在 PG 18 上复核：

```shell
gdb --args ./pg_ctl -D data -l data/logfile start
(gdb) b pg_ctl.c:497
(gdb) run
(gdb) p cmd
$1 = 0x7fffffffde00 "exec \".../postgres\" -D \"data\" < \"/dev/null\" 2>&1"
```

## 取舍：pg_ctl 还是 systemd

| 方案 | 优点 | 代价 | 适用场景 |
| --- | --- | --- | --- |
| `pg_ctl` | 不需要 root、不依赖发行版打包、行为可预测 | 没有崩溃自动重启、日志轮转要自己接 | 开发机、容器内、嵌入式部署 |
| `systemd` | 自动重启、`Type=notify` 语义干净、日志进 journald | 依赖 unit 文件，容器里通常多余 | 生产裸机 / VM |
| 直接 `kill` | 最快 | 容易留下半开的 WAL、拿不到优雅关闭 | 不建议 |

pg_ctl 最大的价值是把「等 postmaster 真正 ready」这件事做对了。systemd 的 `Type=notify` 走的是另一套协议：postmaster 在真正能接受连接时向 systemd 发 `sd_notify`。两者目标相同，但 `pg_ctl` 不需要额外守护进程。

如果你的场景是「拉起来就行，崩了再说」，`pg_ctl start -W`（不等 ready）比默认行为更快。

## 坑与校验

**坑一：拿 `pg_ctl` 的 PID 当 postmaster 的 PID。** 中间那层 `/bin/sh` 用的是 `exec`，所以 PID 确实一致；但如果你自己用 `sh -c "postgres ..."` 手工起服务而没有 `exec`，PID 就对不上了，`pg_ctl stop` 会找不到进程。

**坑二：pid 文件是陈的。** 机器断电后 `postmaster.pid` 会留在原地。

`pg_ctl status` 会用 `kill(pid, 0)` 探活（`src/bin/pg_ctl/pg_ctl.c:postmaster_is_alive`），发现 PID 已经被系统回收，就报「not running」。注意 `postmaster_is_alive()` 特意把 EPERM 当成「不是我们的进程」——PID 被别的用户占用了。

**坑三：以为 `pg_ctl start` 失败就一定是配置错。** 也可能是数据目录损坏，或者 `postmaster.pid` 里的状态行停在 `starting` 没更新。

校验启动结果，最直接的是看 pid 文件第八行：

```shell
$ cat data/postmaster.pid
1234
/data
1700000000
5432
/tmp
localhost
5432001
ready
```

倒数第二行是共享内存 key，最后一行是状态。注意状态串是定长的（`ready   ` 带补齐空格），所以 `cat` 出来看着有空格。

再确认进程和连接：

```shell
$ pg_ctl -D data status
pg_ctl: server is running (PID: 1234)
$ psql -h /tmp -d postgres -c "select pg_backend_pid(), pg_postmaster_start_time();"
```

排查启动失败时，`pg_ctl -l` 指定的日志文件是第一手证据：

```shell
$ pg_ctl -D data -l data/logfile start
$ tail -50 data/logfile
```

日志里如果出现 `FATAL:` 开头的行，直接看那一行后面的 `HINT:`。把日志贴给 gdb 之前，先确认日志时间戳和这次启动对得上——旧日志会误导判断。

## 小结

`pg_ctl` 的机制可以概括成四步：**fork → setsid → exec shell → 轮询 pid 文件第八行**。

- `src/bin/pg_ctl/pg_ctl.c:do_start` 是 start 的入口，`src/bin/pg_ctl/pg_ctl.c:start_postmaster` 是真正的拉起动作。
- `start_postmaster()` 是那个 `execl`，`start_postmaster()` 是被执行的命令行。
- `src/bin/pg_ctl/pg_ctl.c:wait_for_postmaster_start` 是握手等待，`src/include/utils/pidfile.h:LOCK_FILE_LINE_PM_STATUS` 定义了状态行在第几行。
- `src/bin/pg_ctl/pg_ctl.c:do_stop` 是 stop 的入口，发完信号再轮询进程消失。

掌握了这条链，`postmaster.pid` 这个文件就不再是个黑盒——它每一行都有明确的含义和来源。
