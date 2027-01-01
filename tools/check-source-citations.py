#!/usr/bin/env python3
"""核对文章里的源码引用是不是真的。

**为什么要有这个工具**
----------------------
「Redis 源码内核」这条线（以及 DPDK、pgvector、nginx 那几条）卖的是一个承诺：
**每一行代码引用都能当场核对**。文章里写 ``src/dict.c:160``，
读者就能跳到那一行，看看到底是不是那么回事。

这个承诺一旦掺假，整条线就塌了 —— 读者核对第一行发现是错的，
后面所有行号就都不必看了。所以「行号对不对」不能靠人的自觉，
得有一道机器闸门。

**它查三件事**
--------------
1. **文件存在吗** —— 引用 ``src/foo.c:12``，``src/foo.c`` 得在源码树里。
2. **行号在范围内吗** —— 源码文件会变，引用一个越界的行号说明文章写于另一个版本。
3. **引用的代码片段对得上吗** —— 代码块里逐字抄的那几行，
   必须和源码对应行一致（忽略缩进差异）。这是最硬的一条：
   它挡住「行号对、但内容不是那么回事」。

**怎么用**
----------
    python3 tools/check-source-citations.py \
        --source /work/ai/cwork/redis \
        --docs docs/source-tracks/redis

默认只查 ``docs/source-tracks/redis``。加 ``--docs`` 可以查别的合集。

``--source`` 可以给多次 —— 一组文章里混着引用不同源码树的情况时用：

    python3 tools/check-source-citations.py \
        --source /work/ai/cwork/postgres-rel18_7 \
        --source /work/ai/cwork/openGauss-server \
        --docs docs/source-tracks/postgresql

**每个合集要用哪棵源码树，别用错版本**（2026-12-06 实测）
----------------------------------------------------------
行号是**对着某个版本**写下来的 —— 用错版本核，出来的「失效引用」大半是假的。

============  ==========================================  ==========================
合集          该用哪棵树                                    备注
============  ==========================================  ==========================
linux-kernel  ``linux-v7.4-rc3``                          文章按 v7.4-rc3 写
postgresql   ``postgres-rel18_7``                        文章按 REL_18_7 重写
pgvector      ``pgvector`` **加** ``postgres-rel18_7``     有几篇引的是 PG 的路径
ceph         ``ceph-v22.0.0``                             文章按 v22.0.0 写，主树已 +1994 提交
redis        主树即可
nginx        主树即可
dpdk         主树即可
spdk         ``/work/ai/cwork/spdk``                     文章按 27.01.0-pre 写
vllm         ``/work/ai/cwork/vllm``                     文章按 v0.35.0rc0-219-ge9316b5bd7 写（V1 引擎）
pytorch      ``/work/ai/cwork/pytorch``                  文章按 trunk 2.17.0a0（commit 6dfe25f39f8）写
============  ==========================================  ==========================

**每个合集的一级目录名** —— 闸门只认 :data:`SRC_TREES` 里那批前缀，
源码树根下**别的**目录（``lib/``、``include/``、``module/`` …）里的路径
认不出来就**整条不查**：不报错，也不比内容 —— 那块代码从此没人核过。

所以每个合集自己的一级目录名记在 :data:`TRACK_PREFIXES` 里，
**按 ``--docs`` 指向的目录自动套用**（见 :func:`_track_id`）。
不靠命令行上补 ``--extra-prefix`` —— 靠记性补的东西迟早会漏，
而漏了的后果是「闸门绿着，内容没人核」。

2026-12-07 实测：DPDK 合集此前**从来没被核过**（``lib/`` / ``drivers/``
不在白名单里），闸门报「全部核对通过」；补上前缀后立刻报出一处真失效引用。

``/work/ai/cwork/postgres`` 主树是 **REL_19_BETA1**，而 postgresql 合集的
代码块是按 **REL_18_7** 重写过的 —— 拿主树去核会报出 **989 处**失效引用，
其中绝大多数只是版本漂移。换成 REL_18_7 之后只剩 189 处。
那 189 处里的 184 处引的是 openGauss 的路径（``src/gausskernel/...``），
本机**没有 openGauss 树**，属于环境缺失，不是文章写错。

要重建那棵树：

    git -C /work/ai/cwork/postgres worktree add \
        --detach /work/ai/cwork/postgres-rel18_7 REL_18_7

``/work/ai/cwork/ceph`` 主树是 **v22.0.0 之后 1994 个提交**
（``v22.0.0-1994-g2a4f9fdbfd0``），而 ceph 合集的代码块是按
**v22.0.0** 写的 —— 拿主树去核会报出**十几处**失效引用，
那些是版本漂移，不是文章写错。换成 v22.0.0 树之后是 0 处。

要重建那棵树：

    git -C /work/ai/cwork/ceph worktree add \
        --detach /work/ai/cwork/ceph-v22.0.0 v22.0.0

退出码：``0`` = 全部对得上；``1`` = 有失效引用；``2`` = 用法或环境错。

**它读不懂「引用了哪个文件」时怎么办**
--------------------------------------
散文里写 ``src/dict.c:160`` —— 直接查。
代码块里抄了源码 —— 块首必须有 ``// src/xxx.c:起始行-结束行`` 这样的锚注释，
没有锚注释的代码块**不查**（那是示意代码，不是引用）。

锚注释的写法认这几种（2026-12-11 补齐）：

======================  ====================================================
写法                    说明
======================  ====================================================
``// src/x.c:10-20``    行内注释（最常见）
``# src/x.c:10-20``     脚本 / 配置里的注释
``/* src/x.c:10-20 */``  C 块注释 —— **postgresql 合集有 200 多处**
``// src/x.c:10（节选）`` 节选：只核行号在不在射程内，**不**逐字比
``/* foo.c:10 */``      **裸文件名**：没有目录前缀，按文件名在树里解析
``// src/x.c:10, 48``   一串行号：从好几处摘的，只核射程（等同节选）
======================  ====================================================

**块注释那一支此前根本不被认** —— 只认 ``//``/``#`` 的那些年，
postgresql 的两百多处 ``/* src/…:123 */`` 代码块**一块都没被核过**，
闸门却报「全部通过」。「认不出来」在这个闸门里是**静默**的：
不报错、不跳过提示，只是那块代码从此没人核。

所以加了 ``--audit-anchors`` 体检模式：把「像锚注释、但闸门认不出来」
的锚全端出来（路径带对、行号带对，就是收尾对不上的那些）。

**裸文件名那一支**（2026-12-11 补）—— libpq / pgbench / snapbuild 那几篇
的锚全是 ``fe-connect.c:820`` 这种光写文件名的，共 **100 多处**，此前同样
一块没被核过。现在闸门拿文件名去源码树里解析：**名字唯一**就当普通路径核；
**多处同名**不猜 —— 按失效引用报出来，让人补全目录前缀。
注意这**只对锚注释生效**：散文里的裸文件名行内引用照旧不查（那是
另一批活儿）。另外，显式声明的**根级文件**（``--root-file`` /
``TRACK_ROOT_FILES``）不走 basename 解析 —— ``setup.py`` 作为根级文件名
指的就是树根下那一个，与树里其余九个 ``setup.py`` 无关。

**根级文件：``Makefile`` / ``Kconfig``**
------------------------------------
源码树**根目录**下的文件没有目录前缀（``Makefile:131-135``），而路径正则
长的是「一级目录 + / + 路径」—— 根级文件因此**认不出来**。
认不出来不等于报错：闸门只会把整个代码块**跳过**，那块代码从此没被核过。

2026-12-07 实测：内核树的 ``# Makefile:131-135``（D1 引外部模块那段）、
redis 的 ``# Makefile:1-2``、``# Makefile:113-116`` 三处全是这种。
redis 那两处一核就露出**真漂移** —— 文章引的是旧版 redis 的 Makefile，
注释文本早就改了，因为从来没被核过。

所以根级文件按合集显式声明：

    # 内核树：--kernel-tree 自带 Makefile / Kconfig
    python3 tools/check-source-citations.py \\
        --source /work/ai/cwork/linux-v7.4-rc3 \\
        --docs docs/source-tracks/linux-kernel --kernel-tree

    # 别的树用 --root-file 点名；spdk / vllm / redis 已在 TRACK_ROOT_FILES
    # 按合集登记，不带参数也认
    python3 tools/check-source-citations.py \\
        --source /work/ai/cwork/redis \\
        --docs docs/source-tracks/redis --root-file Makefile

根级文件不进全局默认：``Makefile`` 这类名字太泛，全局认会把别的合集的
引用误判成源码引用。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

#: 源码树的根下有哪些子目录可以引用。
#: ``auto`` 是 nginx 的构建脚本目录（``auto/modules``、``auto/options`` …），
#: 2026-12-04 为 nginx 合集加进来 —— 它同样是**源码**，行号同样要能当场核对。
#: ``doc`` 排在最前：``doc/src/sgml/xxx.sgml`` 这种路径要整体匹配，
#: 否则正则会从中间的 ``src/`` 截断成 ``src/sgml/xxx.sgml``——
#: 那个路径在源码树里不存在（文档在 ``doc/`` 下），于是误报「文件不存在」。
#: ``contrib`` 是 PostgreSQL / openGauss 官方扩展的源码目录
#: （``contrib/pageinspect/``、``contrib/pg_stat_statements/`` …），
#: 2026-12-06 加进来：此前 contrib 引用**根本不被扫到**，
#: 等于那些行号从没被核过 —— 现在纳入核查范围。
SRC_TREES = r"\b(?:doc|src|contrib|deps|modules|scripts|tests|tools|utils|auto)"

#: ``node_modules`` 也是一级目录名 —— ``node_`` 是词字符，上面的 ``\b``
#: 挡得住「node_modules 被剪成 modules/」的截断（2026-12-12：blogging
#: 合集引 hexo 框架内部 ``node_modules/hexo/dist/...``，闸门此前把
#: ``node_`` 剪掉后报「文件不存在」，其实是真引用、真文件、真行号）。
#: 要**核查**这类第三方引用，还得让对应合集显式认这个前缀
#: （见 :data:`TRACK_PREFIXES` 的 ``blogging``）。
TRACK_EXTRA_PREFIXES = ("node_modules",)

#: Linux 内核树的一级目录。**默认不启用** —— 内核树的路径（``kernel/``、
#: ``drivers/``、``include/``、``arch/`` …）和上面那批前缀长得太像，
#: 全局加进去会让别的合集（DPDK 用 ``lib/``、``drivers/``）的引用
#: 被拿去内核树里找 —— 找不到就误报「源码文件不存在」。
#: 所以走 ``--extra-prefix`` 按次显式加，见 main()。
KERNEL_TREES = (
    "kernel", "drivers", "include", "arch", "mm", "fs", "block",
    "net", "init", "lib", "sound", "ipc", "crypto", "security",
    "Documentation", "firmware", "virt", "certs",
    # 2026-12-06：L7「内核工程实践」那三篇开始引 `rust/`（Rust for Linux）
    # 与 `io_uring/` 下的源码 —— 这两个目录此前不在白名单里，那些引用
    # **从来没被核过**，和 contrib 当年的情况一样。现在纳入核查范围。
    "rust", "io_uring",
)

#: Linux 内核树**根目录**下的文件。2026-12-07 加进来。
#:
#: 根级文件没有目录前缀，而正则里的路径长这样：「一级目录 + / + 路径」。
#: 于是 ``# Makefile:131-135`` 这种锚**认不出来** —— 认不出来不等于报错，
#: 闸门只会把整个代码块**跳过**，那块代码从此没被核过（D1 引内核根
#: Makefile 的那段就是如此）。redis 合集的 ``# Makefile:1-2`` 同病。
#: 根级文件按合集显式声明，不进全局默认：``Makefile`` 这类名字太泛，
#: 全局认会把别的合集的引用误判成源码引用。
KERNEL_ROOT_FILES = ("Makefile", "Kconfig")

#: **每个合集自己的一级目录名** —— 源码树根下那些目录里的路径，
#: 闸门得认，否则那一整片引用**一概不核**。
#:
#: 键是合集 id（``docs/source-tracks/<id>/``），值是额外认的一级目录名。
#: 按 ``--docs`` 指向的目录**自动**套用（见 main() 里的 :func:`_track_id`），
#: 不靠人记得在命令行上补 ``--extra-prefix`` —— 靠记性补的东西迟早会漏，
#: 而漏了的后果是**闸门绿着，内容没人核**。
#:
#: 2026-12-07 加这张表是因为 DPDK 那条线踩出来的坑：
#: ``lib/`` / ``drivers/`` 不在 :data:`SRC_TREES` 里，于是 DPDK 合集的
#: 源码引用**从来没被核过** —— 闸门报「全部核对通过」，绿得毫无意义。
#: 补上前缀后它立刻报出一处真失效引用（老文章里 ``rte_mempool_ring.c``
#: 搬家前的路径），已修。
#:
#: 这些名字**不进全局默认**：``lib`` / ``include`` / ``app`` 太泛，
#: 全局认会把别的合集的引用拿去别的树里找 —— 找不到就误报。
TRACK_PREFIXES = {
    "dpdk": ("lib", "drivers", "examples", "app", "config"),
    "spdk": ("lib", "include", "module", "app", "mk", "test", "proto", "ocf"),
    # 2026-12-07：vLLM 合集。树的顶层是 ``vllm/``（Python 包）与 ``csrc/``
    # （CUDA / C++ 算子），外加 ``rust/``、``examples/``、``benchmarks/`` …
    # —— 一个都不在 :data:`SRC_TREES` 里，不补就等于这条线的源码引用
    # **一概不核**（和 DPDK 当年一样，闸门会绿得毫无意义）。
    # ``tools/`` / ``tests/`` / ``utils/`` 已在全局默认里，不用重复列。
    "vllm": (
        "vllm", "csrc", "rust", "examples", "benchmarks",
        "cmake", "docker", "requirements", "docs",
    ),
    # 2026-12-14：PyTorch 合集。树的顶层是 ``torch/``（Python 包与各子系统
    # 的 C++ 侧）、``aten/``（张量库本体 ATen）与 ``c10/``（最底层核心：
    # TensorImpl / DispatchKey / Dispatcher / allocator 接口）——
    # 一个都不在 :data:`SRC_TREES` 里，不补就等于这条线的源码引用
    # **一概不核**（和 DPDK 当年一样）。``functorch/``、``caffe2/``、
    # ``test/`` 先一并认进，后续文章引到哪片就核到哪片。
    "pytorch": (
        "torch", "aten", "c10", "functorch", "caffe2", "test",
    ),
    # 2026-12-12：blogging 合集引的是 hexo 框架内部（node_modules/hexo/
    # 由 package-lock 钉版本，行号在本仓库的依赖树里是稳定的）。
    "blogging": TRACK_EXTRA_PREFIXES,
    # 2026-12-18：ebpf 合集。源码树是 DeepFlow（/work/ai/cwork/deepflow），
    # 顶层是 ``agent/``（Rust 工程 + eBPF 探针子树）、``server/``（后端）、
    # ``message/``、``cli/``、``docs/``、``manifests/`` —— 一个都不在
    # :data:`SRC_TREES` 里，不补就等于这条线的源码引用**一概不核**
    # （和 DPDK 当年一样，闸门会绿得毫无意义）。
    "ebpf": (
        "agent", "server", "message", "cli", "docs", "manifests",
    ),
}

#: 每个合集的**根级文件**名 —— 跟 :data:`TRACK_PREFIXES` 一个道理，
#: 按合集显式声明，不进全局默认（``Makefile`` 这类名字太泛）。
#:
#: SPDK 树的根级 ``Makefile`` 定义了整个构建的顶层目录清单
#: （``DIRS-y += lib`` / ``module`` / ``app`` …），L1 那篇「编译与代码地图」
#: 引的就是它。根级文件没有目录前缀，路径正则长的是「一级目录 + / + 路径」，
#: 认不出来 → 闸门会把整个代码块**跳过**，那块代码从此没人核过。
TRACK_ROOT_FILES = {
    "spdk": ("Makefile",),
    # 2027-01-01：redis 合集正文行号改成符号锚之后，根级 ``Makefile`` 的引用从
    # ``Makefile:113-116`` 变成了 ``Makefile:build`` / ``Makefile:SUBDIRS`` ——
    # 不登记的话这十来处行内符号引用闸门整个看不见（静默绿）。按合集登记，
    # 与 spdk 同一机制；docstring 里 ``--root-file Makefile`` 的手工写法仍然有效。
    "redis": ("Makefile",),
    # vLLM 的构建入口全在根级：``pyproject.toml``（依赖与构建后端）、
    # ``setup.py`` / ``CMakeLists.txt``（CUDA 扩展怎么编）。L1 那篇
    # 「编译与代码地图」引的就是它们。
    "vllm": (
        "pyproject.toml", "setup.py", "CMakeLists.txt", "MANIFEST.in",
        "mkdocs.yaml", "rust-toolchain.toml",
    ),
}


def _track_id(docs_root: Path) -> str | None:
    """从文章目录反推合集 id：``docs/source-tracks/<id>/…`` → ``<id>``。"""
    parts = docs_root.resolve().parts
    if "source-tracks" in parts:
        i = parts.index("source-tracks")
        if i + 1 < len(parts):
            return parts[i + 1]
    return None


def _path_alts(extra_prefixes=None, root_files=None):
    """路径正则的两条分支：带一级目录前缀的、以及加上裸文件名的。

    ``extra_prefixes`` 是**这次额外认的**一级目录名（Linux 内核树用
    ``kernel`` / ``drivers`` / ``include`` …）。它只影响本次运行 ——
    别的合集照旧只认 :data:`SRC_TREES` 那一批。

    ``root_files`` 是这次额外认的**根级文件**名（内核树的 ``Makefile``、
    ``Kconfig``）。它们没有目录前缀，得在路径正则里单独开一条分支。
    """
    trees = SRC_TREES
    extras = [p for p in (extra_prefixes or []) if p]
    if extras:
        trees = r"(?:" + SRC_TREES + r"|" + "|".join(re.escape(p) for p in extras) + r")"
    roots = [f for f in (root_files or []) if f]
    path_alt = r"(?:" + trees + r"/[A-Za-z0-9_./-]+"
    if roots:
        path_alt += r"|(?:" + "|".join(re.escape(f) for f in roots) + r")"
    path_alt += r")"
    #: **裸文件名**：``heapam.c:1496`` 这种没有目录前缀的写法。
    #:
    #: 文章里有一批锚只写了文件名（libpq / pgbench / snapbuild 那几篇、
    #: vLLM 代码地图里的 ``setup.py``）。目录前缀是漏写的，不是含糊的 ——
    #: 文件名在树里**唯一**时「哪个文件」并无歧义，闸门拿 basename 去源码树里
    #: 解析（见 :meth:`Checker._bare_name_candidates`）；树里**多处同名**时不猜，
    #: 按失效引用报出来，让人补全前缀。
    BARE_FILE = (r"[A-Za-z_][\w.-]*\.(?:c|cc|cpp|h|hpp|hxx|py|pyi|rs|go|sql"
                 r"|toml|yaml|yml|json|js|ts)")
    path_full = r"(?:" + path_alt + r"|" + BARE_FILE + r")"
    return path_alt, path_full


def build_inline_patterns(extra_prefixes=None, root_files=None):
    """散文里的两种引用：**符号锚**（要核）与**行号**（只体检）。

    2026-12-30 起，正文里的行号引用逐步改成符号锚
    （``src/dict.c:160`` → ``src/dict.c:dictAdd``）—— 代码已经贴在文章里，
    函数名就在眼前，行号是多余的。改成符号锚之后**不能让它变成静默跳过**：
    认不出来的引用在这个闸门里等于没核过。所以这里给符号锚开一条行内分支，
    核「文件在不在、符号在不在文件里」；行号那一支留着，只往
    :attr:`Checker.inline_line_findings` 里记，供 ``--audit-inline-lines``
    端出「正文里还没清的残留」。

    与锚注释不同，行内符号引用**认裸文件名**（``worker.c:symbol``）——
    正文里那批裸文件名行号引用改成符号锚之后，不认就等于把这批引用
    悄悄放过去。
    """
    _path_alt, path_full = _path_alts(extra_prefixes, root_files)
    inline_symbol = re.compile(
        r"(?P<path>" + path_full + r")"
        r":(?P<symbol>[A-Za-z_][A-Za-z0-9_]*)"
        r"(?![A-Za-z0-9_])")
    inline_line = re.compile(
        r"(?P<path>" + path_full + r")"
        r":(?P<start>\d+)(?:-(?P<end>\d+))?")
    return inline_symbol, inline_line


#: 散文里**只剩冒号和行号**的引用：``（`:1184`）``、``| `:4325` |``。
#:
#: 「行号在哪个文件」写在前面一句或表格的「文件」行里，正文只留 ``:1184``。
#: 2026-12-30 迁移时发现 postgresql / ceph / spdk 那几篇里有 **1500 多处**
#: 这种写法 —— 只认 ``path:行号`` 的体检会整批漏掉它们，于是「正文已清干净」
#: 是个假绿。所以单独给它一条正则，体检模式一并端出来。
INLINE_BARE_LINE = re.compile(r"`:\d+(?:-\d+)?`")


def build_patterns(extra_prefixes=None, root_files=None):
    """按本次要查的源码树，编出「行内引用」与「锚注释」两套正则。

    ``extra_prefixes`` / ``root_files`` 的含义见 :func:`_path_alts`。
    """
    path_alt, path_full = _path_alts(extra_prefixes, root_files)
    #: 散文里的行内引用只认**带目录前缀**的（裸文件名那一支只给锚注释，
    #: 见 :func:`_path_alts` 里 ``BARE_FILE`` 的说明）。
    inline_ref = re.compile(
        r"(?P<path>" + path_alt + r")"
        r":(?P<start>\d+)(?:-(?P<end>\d+))?"
    )
    #: 锚注释的**注释头**：``//``、``#``（脚本 / 配置）、``/*``（C 块注释）。
    #:
    #: ``/*`` 这一支是 2026-12-11 补的 —— postgresql 合集有 **200 多处**
    #: 用 ``/* src/backend/main/main.c:201 */`` 标锚，而正则只认 ``//``/``#``。
    #: 认不出来不等于报错：闸门**整个块跳过**，于是那两百多块代码
    #: **从来没被核过**，闸门照样报绿 —— 这正是「绿得没有意义」的那一类。
    COMMENT_HEAD = r"(?://|#|/\*)"
    #: 块注释的**收尾**（``*/``）。行内注释没有收尾，故为可选。
    COMMENT_TAIL = r"(?:\*/)?"
    #: 锚注释的行号部分：``12``、``12-20``，或者**一串**（``12, 48, 96``）。
    #: 一串行号意味着「这一块是从好几处摘的」—— 那不是逐字抄录，
    #: 只核每个行号在不在射程内即可。
    ANCHOR_LINES = (
        r":(?P<start>\d+)(?:-(?P<end>\d+))?"
        r"(?P<more>(?:,\s*\d+)*)"
    )
    #: 锚注释后面可以跟一句**说明文字**
    #: （``/* src/x.c:1811 - 节选 CAC 决断 */``）。说明文字不能吃掉
    #: ``*/`` —— 那是块注释的收尾。
    NOTE = r"(?P<note>(?:(?!\*/).)*)"
    #: 普通锚的说明文字里**不许**出现「节选」—— 那属于节选分支。
    NOTE_PLAIN = r"(?P<note>(?:(?!节选)(?!\*/).)*)"
    anchor = re.compile(
        r"^\s*" + COMMENT_HEAD + r"\s*(?P<path>" + path_full + r")"
        + ANCHOR_LINES +
        r"\s*" + NOTE_PLAIN + r"\s*" + COMMENT_TAIL + r"\s*$"
    )
    #: **节选**锚注释：``// kernel/fork.c:916（节选，省略了中间几行）``。
    #:
    #: 有些代码块是**摘录**而不是**逐字抄录** —— 里面留着 ``/* ... */``
    #: 的省略号、作者自己加的中文注释、为了讲课重排过的语句。
    #: 这类块**本来就不该**跟源码逐字比：它要讲的是结构，不是原文。
    #:
    #: 硬套逐字核对会逼着文章把讲义改成原文（可读性就没了），
    #: 或者干脆不写锚注释（那行号就再也没被核过）。所以这里给它一个
    #: **明说的**身份：标了「节选」的块，只核对「这个文件在这个行号
    #: 存在」，**不**核对逐字一致 —— 而行号本身照样在射程内。
    #:
    #: 「节选」标记有三种写法，语料里三种都出现过：
    #:
    #: ==========================  ===========================================
    #: 写法                        出处
    #: ==========================  ===========================================
    #: ``（节选，省略了中间几行）``  全角括号（linux-kernel / ceph / spdk）
    #: ``(节选,省略了中间几行)``    半角括号（postgresql）
    #: `` - 节选 ``                没有括号（postgresql）
    #: ==========================  ===========================================
    #:
    #: 此前只认全角那一种 —— 半角的两处**既没被当成节选，也没被当成
    #: 普通锚**：整个块没被核过。现在三种都认。
    ELIDED_MARKER = (
        r"(?:[（(]\s*节选[^）)]*\s*[）)]?|[-—–]?\s*节选)"
    )
    anchor_elided = re.compile(
        r"^\s*" + COMMENT_HEAD + r"\s*(?P<path>" + path_full + r")"
        + ANCHOR_LINES +
        r"\s*(?P<marker>" + ELIDED_MARKER + r")\s*" + NOTE +
        r"\s*" + COMMENT_TAIL + r"\s*$"
    )
    #: **符号锚**：``// src/backend/catalog/storage.c:CreateTableSpace``。
    #:
    #: 有些引用指的是**函数/结构体**，不是某一行 —— 行号对不上是常事，
    #: 但「这个文件里有没有这个东西」是可以核的。以前这种锚闸门认不出来，
    #: 于是那一块**从来没被核过**。现在认：文件得在，符号也得在文件里。
    anchor_symbol = re.compile(
        r"^\s*" + COMMENT_HEAD + r"\s*(?P<path>" + path_full + r")"
        r":(?P<symbol>[A-Za-z_][A-Za-z0-9_]*)"
        r"\s*" + NOTE_PLAIN + r"\s*" + COMMENT_TAIL + r"\s*$"
    )
    #: 「像是锚注释、但闸门认不出来」的形状 —— 供 ``--audit-anchors`` 用。
    #:
    #: 认不出来的锚是最危险的一种：它**不报错**（闸门当没看见），
    #: 于是那一块代码悄悄失去核查。用它把「半认得」的锚揪出来：
    #: 凡是**路径带对、冒号也在**、就是行号那截认不出的，一律列出来。
    anchor_like = re.compile(
        r"^\s*" + COMMENT_HEAD + r"\s*(?P<path>" + path_full + r"):"
    )
    return inline_ref, anchor, anchor_elided, anchor_symbol, anchor_like

#: 代码围栏
FENCE = re.compile(r"^\s*```")

#: 一行代码归一化：只留非空白的字符，用于比较「抄对了没有」。
#: 缩进、引号里的空格、尾随空白都不算差异。
def _norm(line: str) -> str:
    return re.sub(r"\s+", "", line)


def _more_numbers(raw: str | None) -> tuple[int, ...]:
    """锚注释里**多出来的**那些行号（``path:12, 48, 96``）。

    一串行号意味着「这一块是从好几处摘的」—— 摘录不是逐字抄录，
    只核每个行号在不在射程内即可（见 :func:`build_patterns`）。
    """
    if not raw:
        return ()
    return tuple(int(x) for x in re.findall(r"\d+", raw))


def _strip_comments(line: str) -> str:
    """去掉行里的 ``/* … */`` 注释 —— 文章给源码加的中文注释就是这么加的。"""
    return re.sub(r"/\*.*?\*/", "", line)


def _strip_line_comment(line: str) -> str:
    """去掉行尾的 ``// …`` 注释 —— 文章给源码行加讲解也常用这种。

    字符串字面量里的 ``//``（``"http://…"``）不是注释，不能剪：
    一路数引号，落在字符串外头的第一个 ``//`` 才算注释开头。
    """
    in_str = False
    escaped = False
    for i, ch in enumerate(line):
        if escaped:
            escaped = False
        elif in_str and ch == "\\":
            escaped = True
        elif ch == '"':
            in_str = not in_str
        elif not in_str and line.startswith("//", i):
            return line[:i]
    return line


def _loose_match(article: str, source: str) -> bool:
    """宽松地对上两行：文章那行可能是源码那行**加了行尾注释**。

    只认一种放宽：把文章那行的 ``/* … */`` 与行尾 ``// …`` 都去掉之后
    **完全一样**（缩进不算 —— 归一化时就去掉了）。前缀匹配不认：那太松，
    一行短的能套上一行长的，匹配结果会离谱（把 70 行外的代码认成同一段）。

    ``//`` 这一支是 2026-12-11 补的：opengauss-csn 那篇的讲义注释全是
    ``// 本地事务 commit → 分配 CSN`` 这种行尾形式，只有 ``/* */``
    那一种放宽时，这些行在源码里**永远定位不到** —— 于是那篇的块
    没法被机械修锚，也进不了「节选」的射程核对。
    """
    a = _norm(_strip_comments(_strip_line_comment(article)))
    s = _norm(_strip_comments(_strip_line_comment(source)))
    if not a or not s:
        return False
    return a == s


def _leading_identifier(text: str) -> str:
    """一行代码里**第一个**标识符（函数名之类）。

    用来判断「文章抄的这一行，是不是区间里那个函数的声明」。
    """
    m = re.search(r"[A-Za-z_][A-Za-z0-9_]*\s*\(", text)
    return m.group(0).rstrip("( \t") if m else ""


def _rebuild_anchor(raw: str, span: str, elided: bool) -> str:
    """把锚注释里的行号换掉 —— 别的（路径、说明、注释头）一个字不动。"""
    m = re.search(r":\d+(?:-\d+)?", raw)
    if not m:
        return raw
    ins = span + ("（节选）" if elided else "")
    return raw[:m.start()] + ":" + ins + raw[m.end():]


def _block_end(lines: list[str], start_idx: int, limit: int = 2000) -> int:
    """从 ``start_idx``（0 基）往后找这个 ``{ … }`` 块的结束行（1 基行号）。

    用于「摘录」锚：既然引的是某个函数，就把这个函数的**整个范围**
    标出来 —— 读者点过去看到的正是被引的那一段。

    括号计数是近似的：字符串与注释里的括号会被先抹掉。抹不干净的
    （比如宏里的大括号）会让范围偏大，但偏大总比指错地方强。
    """
    depth = 0
    opened = False
    limit_idx = min(len(lines), start_idx + limit)
    for i in range(start_idx, limit_idx):
        text = _strip_comments(lines[i])
        text = re.sub(r'"(?:\\.|[^"\\])*"', '""', text)
        text = re.sub(r"'(?:\\.|[^'\\])*'", "''", text)
        for ch in text:
            if ch == "{":
                depth += 1
                opened = True
            elif ch == "}":
                depth -= 1
                if opened and depth <= 0:
                    return i + 1
    return start_idx + 1


def _block_start(lines: list[str], idx: int) -> int:
    """``idx``（0 基）所在的 ``{ … }`` 块**从哪一行开始**（1 基行号）。

    从文件头一路数括号：``idx`` 之前最后一次「括号深度归零」的地方，
    就是这个块的开头。

    还要往回**带上函数签名** —— C 里 ``{`` 常常单独占一行，签名在上面
    好几行（「函数头」那几行也是被引的内容的一部分）。
    """
    depth = 0
    opened = False
    start = 1
    for i in range(min(idx + 1, len(lines))):
        text = _strip_comments(lines[i])
        text = re.sub(r'"(?:\\.|[^"\\])*"', '""', text)
        text = re.sub(r"'(?:\\.|[^'\\])*'", "''", text)
        for ch in text:
            if ch == "{":
                if not opened:
                    opened = True
                    start = i + 1
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth <= 0:
                    opened = False
                    depth = 0
    # 往回带上签名行
    i = start - 2  # 0 基
    while i >= 0:
        text = lines[i].strip()
        if not text or text.startswith(("*", "/*", "//", "#")):
            break
        if text.endswith((";", "{", "}", ":")):
            break
        start = i + 1
        i -= 1
    return start


def _brace_blocks(lines: list[str]) -> list[tuple[int, int]]:
    """文件里所有 ``{ … }`` 块 —— ``[(开括号行, 闭括号行)]``，都是 1 基行号。

    比 ``_block_start`` / ``_block_end`` 那套「从某行往后数括号」稳：
    往后数只能回答「从这儿开始的块到哪儿结束」，回答不了
    「某一行**罩在**哪个块里」—— 而摘录块要的正是后者。
    """
    stack: list[int] = []
    out: list[tuple[int, int]] = []
    for i, raw in enumerate(lines, start=1):
        text = _strip_comments(raw)
        text = re.sub(r'"(?:\\.|[^"\\])*"', '""', text)
        text = re.sub(r"'(?:\\.|[^'\\])*'", "''", text)
        for ch in text:
            if ch == "{":
                stack.append(i)
            elif ch == "}" and stack:
                out.append((stack.pop(), i))
    return out


def _enclosing_block(blocks: list[tuple[int, int]],
                     line: int) -> tuple[int, int] | None:
    """罩住 ``line`` 的**最内层**块。

    ``line`` 落在块的开括号那一行上也算数 —— 「这个 ``{`` 属于哪段」
    是常问的问题。
    """
    cands = [b for b in blocks if b[0] <= line <= b[1]]
    if not cands:
        return None
    return min(cands, key=lambda b: b[1] - b[0])


def _outermost_block(blocks: list[tuple[int, int]],
                     line: int) -> tuple[int, int] | None:
    """罩住 ``line`` 的**最外层**块 —— 也就是它所属的**函数体**。

    C 文件里顶层的 ``{ … }`` 就是函数体（文件级的代码不在任何块里），
    所以「最外层块」约等于「这段代码属于哪个函数」。
    """
    cands = [b for b in blocks if b[0] <= line <= b[1]]
    if not cands:
        return None
    return max(cands, key=lambda b: b[1] - b[0])


def _read_source(path: Path) -> list[str] | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None


class Checker:
    def __init__(self, source_roots: list[Path], docs_root: Path,
                 extra_prefixes=None, root_files=None):
        self.source_roots = source_roots
        self.docs_root = docs_root
        #: 这次显式声明的**根级文件**名（``Makefile`` / ``setup.py``）。
        #: 它们没有目录前缀，指的**就是树根下那一个文件** —— 不能落到
        #: 裸文件名的 basename 解析里去（``setup.py`` 在树里有很多个，
        #: 但作为根级文件名时只指根下那一个）。
        self.root_files: set[str] = {f for f in (root_files or []) if f}
        (self.inline_ref, self.anchor, self.anchor_elided,
         self.anchor_symbol, self.anchor_like) = build_patterns(
            extra_prefixes, root_files)
        (self.inline_symbol, self.inline_line) = build_inline_patterns(
            extra_prefixes, root_files)
        self._cache: dict[str, list[tuple[Path, list[str]]]] = {}
        self._repo_paths: set[str] = set()
        self.problems: list[tuple[Path, int, str]] = []
        #: 「看着像锚、闸门认不出来」的锚 —— 只在 ``--audit-anchors`` 时报。
        self.audit_findings: list[tuple[Path, int, str]] = []
        #: 正文里**还没清掉的行号引用** —— 只在 ``--audit-inline-lines`` 时报。
        #: 行号引用本身照旧核（``inline_ref``）；这里记的是「该改成符号锚了」。
        self.inline_line_findings: list[tuple[Path, int, str]] = []
        #: 扫过的代码块：``(文档, 块首行号, 锚, 块内各行, 是不是节选, 锚行号, 锚原文)``。
        #: 供 :meth:`anchor_fix_lines` 算「锚该改成什么」。
        self.blocks: list[tuple] = []
        #: 裸文件名锚（``heapam.c:12``）的解析缓存：``名字 -> [(根, 相对路径)]``。
        self._bare_maps: dict[Path, dict[str, list[str]]] = {}
        #: 裸文件名在**所有树里**解析出多个文件的名字 —— 不猜，报给人。
        self._bare_ambiguous: dict[str, list[str]] = {}

    # -- 源码侧 -----------------------------------------------------------
    def source_candidates(self, rel: str) -> list[tuple[Path, list[str]]]:
        """这个路径在**哪些**源码树里存在？返回 [(根目录, 文件内容)]。

        合集里有一篇文章（openGauss 并行解码）引的是 openGauss 的源码树，
        路径是 ``src/gausskernel/...``；同一目录下还有引 PostgreSQL 源码的。
        所以「源码树」是**一组**根目录，不是一个。

        而且有些文件**两棵树都有**（``src/include/c.h``、``src/include/replication/logical.h``），
        内容却不同 —— 所以「这个引用对不对」要问的是：
        **在至少一棵树上对不对**。

        裸文件名（没有 ``/``，见 :func:`build_patterns` 的 ``BARE_FILE``）
        按名字在树里解析：**唯一**就按找到的路径核（跨树的正常多版本比较
        照旧生效）；**多处同名**不猜 —— 记进 :attr:`_bare_ambiguous`，
        由报错文案告诉人补全前缀。
        """
        if "/" not in rel and rel not in self.root_files:
            return self._bare_name_candidates(rel)
        if rel not in self._cache:
            found: list[tuple[Path, list[str]]] = []
            for root in self.source_roots:
                lines = _read_source(root / rel)
                if lines is not None:
                    found.append((root, lines))
            self._cache[rel] = found
        return self._cache[rel]

    def _bare_name_candidates(self, name: str) -> list[tuple[Path, list[str]]]:
        """按**文件名**在所有源码树里解析裸文件名锚的落点。

        找到**一个**相对路径 → 逐树读它（两棵树都有同一文件时,
        「在至少一棵树上行号在范围内就算过」的老规矩照用）；
        找到**多个** → 不猜，标成歧义，调用方按「文件不存在」处理，
        文案里会说清是「多处同名」。
        """
        rels: list[str] = []
        for root in self.source_roots:
            rels.extend(self._bare_index(root).get(name, []))
        if len(set(rels)) > 1:
            self._bare_ambiguous[name] = sorted(set(rels))
            return []
        if not rels:
            return []
        found: list[tuple[Path, list[str]]] = []
        for root in self.source_roots:
            lines = _read_source(root / rels[0])
            if lines is not None:
                found.append((root, lines))
        return found

    def _bare_index(self, root: Path) -> dict[str, list[str]]:
        """一棵树里「文件名 → 相对路径列表」的索引，建一次整棵树扫一遍。"""
        idx = self._bare_maps.get(root)
        if idx is None:
            idx = {}
            for p in sorted(root.rglob("*")):
                if p.is_file():
                    idx.setdefault(p.name, []).append(
                        str(p.relative_to(root)))
            self._bare_maps[root] = idx
        return idx

    def _missing_msg(self, rel: str, what: str) -> str:
        """「文件没了」的报错文案 —— 裸文件名歧义时要说清是**同名多处**。"""
        rels = self._bare_ambiguous.get(rel)
        if rels:
            shown = ", ".join(rels[:3]) + ("…" if len(rels) > 3 else "")
            return ("裸文件名不唯一：{} 在源码树里对应 {} 个文件（{}）"
                    "—— 锚里补全目录前缀。（{}）".format(rel, len(rels), shown, what))
        return "源码文件不存在：{}（{}）".format(rel, what)

    def source_lines(self, rel: str) -> list[str] | None:
        """第一棵含有该文件的树的内容（老接口，保留给只关心「文件在不在」的调用方）。"""
        candidates = self.source_candidates(rel)
        return candidates[0][1] if candidates else None

    def is_repo_path(self, rel: str) -> bool:
        """这个路径指的是**本仓库**的文件（不是源码树里的）？

        文章里偶尔会引用本仓库的工具或测试（例如 ``tools/build-learning-path.py``）。
        那些路径在源码树里当然不存在 —— 但它们不是失效的源码引用，不该报。
        """
        if rel in self._repo_paths:
            return True
        if (REPO_ROOT / rel).exists():
            self._repo_paths.add(rel)
            return True
        return False

    def check_range(self, doc: Path, line_no: int, rel: str,
                    start: int, end: int, what: str,
                    extras: tuple[int, ...] = ()) -> bool:
        if self.is_repo_path(rel):
            return True
        candidates = self.source_candidates(rel)
        if not candidates:
            self.problems.append(
                (doc, line_no, self._missing_msg(rel, what)))
            return False
        # 有多棵源码树时：**在至少一棵树上行号在范围内**就算过。
        oob = []
        extra_oob: tuple[Path, int, int] | None = None
        for root, lines in candidates:
            if start < 1 or start > len(lines):
                oob.append((root, len(lines)))
                continue
            if end is not None:
                if end < start:
                    oob.append((root, len(lines)))
                    continue
                if end > len(lines):
                    oob.append((root, len(lines)))
                    continue
            # 一串行号的锚（``path:12, 48, 96``）：每个都得在射程内。
            bad_extra = next((x for x in extras if x < 1 or x > len(lines)), None)
            if bad_extra is not None:
                extra_oob = (root, len(lines), bad_extra)
                continue
            return True
        if extra_oob is not None:
            root, total, bad = extra_oob
            self.problems.append(
                (doc, line_no,
                 "行号越界（多行锚）：{}:{}（文件只有 {} 行）—— {}".format(
                     rel, bad, total, what)))
            return False
        root, total = oob[0]
        if end is not None and end < start:
            self.problems.append(
                (doc, line_no,
                 "行号区间反了：{}:{}-{} —— {}".format(
                     rel, start, end, what)))
            return False
        # 2026-12-06 修：越界时把**区间**整段报出来。
        # 原来只报 start，于是「src/msg/msg_fmt.h:15-27（文件只有 26 行）」
        # 被说成「行号越界：msg_fmt.h:15」—— 15 明明在射程内，
        # 越界的是**结尾**那个 27。报出来的是错的行号，排查的人会被带偏。
        if end is not None and end > total:
            self.problems.append(
                (doc, line_no,
                 "行号越界：{}:{}-{}（文件只有 {} 行，**结尾**越界）—— {}".format(
                     rel, start, end, total, what)))
            return False
        self.problems.append(
            (doc, line_no,
             "行号越界：{}:{}（文件只有 {} 行）—— {}".format(
                 rel, start, total, what)))
        return False

    # -- 文档侧 -----------------------------------------------------------
    def check_symbol(self, doc: Path, line_no: int, rel: str, symbol: str,
                     prefix: bool = False) -> None:
        """核「这个文件里有没有这个符号」。

        符号锚（``path:CreateTableSpace``）指的是**函数/结构体**而不是某一行 ——
        行号对不上是常事，但「文件在不在、东西在不在」是可以核的。

        2026-12-30 收紧：此前是**子串**搜索（``symbol in line``），
        ``LockAcquires`` 在 ``LockAcquire`` 面前照样「存在」。正文行号
        改成符号锚之后，符号引用会变成主力形态 —— 一个靠子串搜索的
        守卫等于永远绿，比没有守卫更坏。所以要求**标识符边界**。

        ``prefix=True`` 是给 ``heapam_xlog.h:XLH_*`` 这种**一族宏**的写法留的：
        核「文件里有没有以它开头的标识符」，而不是要求存在一个叫 ``XLH_`` 的东西。
        """
        if self.is_repo_path(rel):
            return
        candidates = self.source_candidates(rel)
        if not candidates:
            self.problems.append(
                (doc, line_no, self._missing_msg(
                    rel, "符号锚 {}".format(symbol + ("*" if prefix else "")))))
            return
        tail = r"" if prefix else r"(?![A-Za-z0-9_])"
        pattern = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(symbol) + tail)
        for _root, lines in candidates:
            if any(pattern.search(line) for line in lines):
                return
        if prefix:
            self.problems.append(
                (doc, line_no,
                 "源码文件里没有以它开头的符号：{}:{}*".format(rel, symbol)))
            return
        self.problems.append(
            (doc, line_no, "源码文件里没有这个符号：{}:{}".format(rel, symbol)))

    def check_doc(self, doc: Path) -> None:
        text = doc.read_text(encoding="utf-8")
        lines = text.splitlines()

        in_fence = False
        fence_lines: list[tuple[int, str]] = []  # (行号, 内容)
        fence_start = 0
        anchor: tuple[str, int, int | None, tuple[int, ...]] | None = None
        anchor_line = 0
        anchor_raw = ""

        for idx, raw in enumerate(lines, start=1):
            if FENCE.match(raw):
                if not in_fence:
                    in_fence = True
                    fence_lines = []
                    fence_start = idx
                    anchor = None
                    anchor_line = 0
                    anchor_raw = ""
                    elided = False
                else:
                    # 收尾：校验这个代码块
                    in_fence = False
                    if anchor is not None:
                        self.blocks.append((doc, fence_start, anchor,
                                            fence_lines, elided, anchor_line,
                                            anchor_raw))
                        self._check_block(doc, fence_start, anchor, fence_lines,
                                          elided)
                continue

            if in_fence:
                fence_lines.append((idx, raw))
                if anchor is None:
                    m = self.anchor.match(raw)
                    if m:
                        end = int(m.group("end")) if m.group("end") else None
                        anchor = (m.group("path"), int(m.group("start")), end,
                                  _more_numbers(m.group("more")))
                        anchor_line, anchor_raw = idx, raw
                        # 一串行号（``path:12, 48, 96``）本身就说明这不是逐字
                        # 抄录 —— :data:`ANCHOR_LINES` 的 docstring 是这么写的，
                        # 但此前只有「节选」分支把这个语义兑现了：普通锚带着
                        # 一串行号照样去逐字比，必然比不上。现在补齐。
                        elided = bool(m.group("more"))
                    else:
                        # 2026-12-06 修：标了「节选」的锚注释此前**匹配不上**
                        # 普通锚正则（它多一段「（节选…）」），于是 `elided`
                        # 这个标志永远是 False —— 那些块不是被当成节选放过，
                        # 而是**整个没被查**：既没比内容，也没查行号在不在射程内。
                        # docstring 里承诺的「只核对文件与行号存在」根本没兑现。
                        # 现在显式认它：命中就记下 elided=True。
                        me = self.anchor_elided.match(raw)
                        if me:
                            end = int(me.group("end")) if me.group("end") else None
                            anchor = (me.group("path"), int(me.group("start")), end,
                                      _more_numbers(me.group("more")))
                            anchor_line, anchor_raw = idx, raw
                            # 标了「节选」的、或者引了好几处的：都只核射程。
                            elided = bool(me.group("marker")) or bool(me.group("more"))
                        else:
                            # 符号锚：``path:CreateTableSpace`` —— 核「文件里
                            # 有没有这个东西」。以前认不出来，那一块从没被核过。
                            ms = self.anchor_symbol.match(raw)
                            if ms:
                                self.check_symbol(doc, idx, ms.group("path"),
                                                  ms.group("symbol"))
                    # 认不出来的「像锚的注释」：路径对、行号对，就是收尾
                    # 对不上（少个括号、多个逗号、注释头写歪了……）。
                    # 这类锚**不报错**，闸门当没看见 —— 那一块就此没人核。
                    # 平时收进 audit_findings，--audit-anchors 才端出来。
                    if anchor is None and self.anchor_like.match(raw):
                        if (not self.anchor.match(raw)
                                and not self.anchor_elided.match(raw)
                                and not self.anchor_symbol.match(raw)):
                            ml = self.anchor_like.match(raw)
                            hint = ("（裸文件名锚：补全目录前缀才能核）"
                                    if "/" not in (ml.group("path") or "") else "")
                            self.audit_findings.append(
                                (doc, idx, "锚注释认不出来{}（这块代码没被核）：{}".format(
                                    hint, raw.strip())))
                continue

            # 散文里的行内引用
            for m in self.inline_ref.finditer(raw):
                rel = m.group("path")
                start = int(m.group("start"))
                end = int(m.group("end")) if m.group("end") else None
                self.check_range(doc, idx, rel, start, end, "行内引用")
            # 散文里的**符号锚**（``src/dict.c:dictAdd``）—— 2026-12-30 起
            # 正文行号逐步改成这种形态，认不出来就等于这批引用没人核过。
            for m in self.inline_symbol.finditer(raw):
                # ``heapam_xlog.h:XLH_*`` 指的是「一族宏」，核前缀而不是整名。
                wildcard = raw[m.end():m.end() + 1] == "*"
                self.check_symbol(doc, idx, m.group("path"), m.group("symbol"),
                                  prefix=wildcard)
            # 还没清掉的正文行号 —— 只记不报（``--audit-inline-lines`` 才端出来）。
            # 这一支**认裸文件名**：正文里 ``worker.c:1496`` 那种漏了目录前缀的
            # 引用，``inline_ref`` 不认，可它照样是该清的正文行号。
            for m in self.inline_line.finditer(raw):
                self.inline_line_findings.append(
                    (doc, idx, "正文里还有行号引用（该改成符号锚）：{}".format(
                        m.group(0))))
            # 只剩冒号和行号的（``（`:1184`）``）—— 文件写在前面一句里，
            # 只认 ``path:行号`` 的话这 1500 多处会整批漏掉。
            for m in INLINE_BARE_LINE.finditer(raw):
                self.inline_line_findings.append(
                    (doc, idx,
                     "正文里还有行号引用（该删掉或改成符号锚）：{}".format(
                         m.group(0))))

    def _check_block(self, doc: Path, block_start: int,
                     anchor: tuple[str, int, int | None, tuple[int, ...]],
                     block: list[tuple[int, str]],
                     elided: bool = False) -> None:
        """代码块的内容要和锚注释指向的源码逐字一致（忽略缩进）。

        有多棵源码树时，**在任意一棵树上逐字对得上**就算过 ——
        同一路径在两棵树里内容不同，文章引的是哪棵就核对哪棵。

        标了「节选」的块只核对**行号在射程内**：它是摘录、不是逐字抄录，
        比内容没有意义（见 :func:`build_patterns` 里那段说明）。
        """
        rel, start, end, extras = anchor
        if elided:
            self.check_range(doc, block_start, rel, start, end, "节选锚注释",
                             extras)
            self._check_elided_lines(doc, block_start, rel, start, end, block)
            return
        candidates = self.source_candidates(rel)
        if not candidates:
            self.problems.append(
                (doc, block_start, self._missing_msg(rel, "代码块锚注释")))
            return

        # 去掉代码块里的锚注释行本身，以及空行
        code = [(no, txt) for no, txt in block
                if not self.anchor.match(txt) and not self.anchor_elided.match(txt)]
        code = [(no, txt) for no, txt in code if txt.strip()]

        best_mismatch: tuple[int, str, str] | None = None
        best_total = 0
        # 2026-12-11 修：没有写结束行号时，射程要按**抄了几行**推 ——
        # 原来按 len(block) 推，而 len(block) 把**锚注释自己那一行**也算进去了，
        # 于是射程恒定多出一行，源码里那段就多出一行非空，比对必然对不上。
        # （代码块里的锚注释行已经被剔掉了，所以行数得按 code 算。）
        stop = end if end is not None else start + len(code) - 1
        for root, lines in candidates:
            if start < 1 or stop > len(lines):
                continue
            expected = lines[start - 1:stop]
            # 期望区间里的空行跳过
            expected = [t for t in expected if t.strip()]
            if len(code) != len(expected):
                best_mismatch = None
                best_total = len(expected)
                continue
            mismatch = None
            for (no, txt), want in zip(code, expected):
                if _norm(txt) != _norm(want):
                    mismatch = (no, txt.strip()[:100], want.strip()[:100])
                    break
            if mismatch is None:
                return  # 逐字对上了 —— 过
            if best_mismatch is None:
                best_mismatch = mismatch
        # 一棵树都没对上
        if best_mismatch is not None:
            no, txt, want = best_mismatch
            self.problems.append(
                (doc, no,
                 "代码块与源码不一致：{}:{}\n      文章：{}\n      源码：{}{}".format(
                     rel, start, txt, want, self._true_range_hint(rel, code, start))))
            return
        # 2026-12-11 修：这条消息原来**打的是行号，不是行数** ——
        # 「源码那 {} 行有 {} 行非空」里第二个 {} 传的是 stop（行号），
        # 读的人只会更迷惑。现在把「这段有几行非空」和「真身在哪」都打出来。
        self.problems.append(
            (doc, block_start,
             "代码块与源码行数对不上：{}:{} 抄了 {} 行，源码 {}..{} 那段只有 {} 行非空{}".format(
                 rel, start, len(code), start, stop, best_total,
                 self._true_range_hint(rel, code, start))))

    def _check_elided_lines(self, doc: Path, line_no: int, rel: str,
                            start: int, end: int | None,
                            block: list[tuple[int, str]]) -> None:
        """节选块：核对「引到的那几行，还在不在锚指的那个区间里」。

        节选块**不**逐字比（作者简化过、折过行），但它引的那几行
        **要是还在区间里**，就说明区间指对了地方。

        只核**在源码里唯一**的那几行 —— 一行 ``{`` 在源码里有几百处，
        拿它做判断没有意义。
        """
        code = [txt for (_no, txt) in block
                if not self.anchor.match(txt) and not self.anchor_elided.match(txt)
                and txt.strip()]
        if not code:
            return
        outside = self._elided_outside(rel, start, end, block)
        if outside:
            stop = end if end is not None else start + len(code) - 1
            span = ("{}-{}".format(start, stop) if end is not None
                    else "{} 起".format(start))
            self.problems.append(
                (doc, line_no,
                 "节选块里引的行不在锚指的区间里：{}:{}（区间是 {}）".format(
                     rel, outside[0], span)))

    def _elided_outside(self, rel: str, start: int, end: int | None,
                        block: list[tuple[int, str]]) -> list[int]:
        """节选块里「落在锚指区间之外」的引文行 —— 它们的源码行号。

        只算**在源码里唯一**的落点 —— 一行 ``{`` 在源码里有几百处，
        拿它做判断没有意义。

        「区间里提到同一个函数」的落点**不算越界**：那是函数的**声明处**
        （文章抄的是声明那一行的写法，实现却在区间里）。
        """
        code = [txt for (_no, txt) in block
                if not self.anchor.match(txt) and not self.anchor_elided.match(txt)
                and txt.strip()]
        if not code:
            return []
        for _root, lines in self.source_candidates(rel):
            hits = []
            for txt in code:
                matched = [i for i, line in enumerate(lines, start=1)
                           if _loose_match(txt, line)]
                if len(matched) == 1:
                    hits.append((matched[0], txt))
            if not hits:
                continue
            stop = end if end is not None else start + len(code) - 1
            outside = []
            for hit, txt in hits:
                # 没有写结束行号的节选锚：只有下界算数（上界是按块长
                # 推出来的，而摘录本来就比原文短，推不出准的上界）。
                if hit >= start and (end is None or hit <= end):
                    continue
                name = _leading_identifier(txt)
                if name and any(name in line
                                for line in lines[start - 1:stop]):
                    continue
                outside.append(hit)
            return outside
        return []

    def elided_range_fix_lines(self, doc: Path) -> list[tuple[int, str, str]]:
        """扫出「节选锚的区间差了几行，该往哪边挪」—— ``[(行号, 旧, 新)]``。

        节选锚的区间是**手写**的，差一行是常事（多半是漏了函数签名的
        那一行，或者多算了一行）。这类偏差是机械的：把越界的引文行
        并进区间就行。

        只在偏差**很小**时改（差 ≤ 5 行）：差得远说明区间指错了地方，
        那是另一回事，得人来看。
        """
        fixes: list[tuple[int, str, str]] = []
        for (d, _fence_start, anchor, block, elided, anchor_line,
             anchor_raw) in self.blocks:
            if d != doc or not elided or anchor is None or not anchor_line:
                continue
            rel, start, end, extras = anchor
            if extras:
                continue
            outside = self._elided_outside(rel, start, end, block)
            if not outside:
                continue
            new_start = min([start] + outside)
            new_end = end if end is not None else None
            if new_end is not None:
                new_end = max([end] + outside)
                if (new_start == start and new_end == end):
                    continue
                if (start - new_start > 5 or new_end - end > 5):
                    continue
            else:
                if start - new_start > 5:
                    continue
                new_end = start
            span = ("{}".format(new_start) if new_start == new_end
                    else "{}-{}".format(new_start, new_end))
            # 只换行号 —— 锚里原有的「（节选，省略了中间几行）」这类说明留着。
            new_raw = _rebuild_anchor(anchor_raw, span, False)
            if new_raw != anchor_raw:
                fixes.append((anchor_line, anchor_raw, new_raw))
        return fixes

    def _true_range_hint(self, rel: str, code: list[tuple[int, str]],
                         claimed: int) -> str:
        """这段代码在源码里**真正**待在哪 —— 给出可照抄的锚。

        2026-12-11 加：行号漂移（写文章时源码还没动 / 动过几行）占了失效引用
        的大头，一处一处手改太慢。把原文在源码里定位出来、给出正确区间，
        修锚就成了一件机械活。
        """
        found = self.true_range(rel, code, claimed)
        if not found:
            return ""
        start, stop = found
        return "\n      真身大概在 {}:{}-{}（照这个改锚）".format(rel, start, stop)

    def true_range(self, rel: str, code: list[tuple[int, str]],
                   claimed: int) -> tuple[int, int] | None:
        """在源码里定位文章抄的那几行 —— 返回 (起始行, 结束行)。

        源码里的空行会被跳过（文章里也跳了），所以定位的是**非空行**的
        首尾；行号仍然是源码里的真实行号。
        """
        if not code:
            return None
        want = [_norm(txt) for _, txt in code]
        for _root, lines in self.source_candidates(rel):
            pairs = [(i + 1, t) for i, t in enumerate(lines) if t.strip()]
            hits = []
            for j in range(len(pairs) - len(want) + 1):
                if all(_norm(pairs[j + k][1]) == want[k] for k in range(len(want))):
                    hits.append((pairs[j][0], pairs[j + len(want) - 1][0]))
            if not hits:
                continue
            # 取离原锚最近的一处 —— 漂移通常只差几行
            return min(hits, key=lambda h: abs(h[0] - claimed))
        return None

    def excerpt_fix_lines(self, doc: Path) -> list[tuple[int, str, str]]:
        """扫出「这段是摘录，锚该写成什么」—— ``[(行号, 旧锚行, 新锚行)]``。

        摘录长什么样：文章把源码**简化过**（删掉几行、折了行尾、
        留了 ``...``），于是抄的那几行在源码里**找不全**。这种块
        逐字核对没有意义 —— 但它们此前既没被标成节选，也没被核过。

        怎么认：**头一行**在源码里找得到（去掉行尾注释后完全一样）
        → 那这段是从那个函数/结构体里摘的 → 锚指向**那个块**
        （连同它的收尾），并明写「（节选）」。

        这样闸门对这类块仍然有话可说：文件在不在、区间在不在射程内；
        读者点过去看到的也正是被引的那个函数。
        """
        fixes: list[tuple[int, str, str]] = []
        for (d, _fence_start, anchor, block, elided, anchor_line,
             anchor_raw) in self.blocks:
            if d != doc or elided or anchor is None or not anchor_line:
                continue
            rel, start, end, extras = anchor
            if extras:
                continue
            code = [(no, txt) for no, txt in block
                    if not self.anchor.match(txt) and not self.anchor_elided.match(txt)]
            code = [(no, txt) for no, txt in code if txt.strip()]
            if not code:
                continue
            # 现在这个区间逐字对得上 → 这块没坏，不碰。
            if self._verbatim_ok(rel, start, end, code):
                continue
            # 抄得准的那种归 anchor_fix_lines；抄得全的那种归 elided_fix_lines。
            if self.true_range(rel, code, start):
                continue
            if self._loose_span(rel, code):
                continue
            head = code[0][1]
            span = self._excerpt_span(rel, code, start)
            if not span:
                continue
            first, last = span
            new_raw = _rebuild_anchor(anchor_raw,
                                      "{}-{}".format(first, last), True)
            if new_raw != anchor_raw:
                fixes.append((anchor_line, anchor_raw, new_raw))
        return fixes

    def _excerpt_span(self, rel: str, code: list[tuple[int, str]],
                      claimed: int) -> tuple[int, int] | None:
        """摘录块的范围：抄的那几行**落在源码的哪个函数里**。

        做法：先把每一行在源码里**唯一**的落点找出来（唯一 —— 落点不
        唯一的行不作数，一行 ``{`` 在源码里有几百处）；再按落点**所属的
        函数**分组（顶层 ``{ … }`` 就是函数体）；哪个函数罩住了最多
        的落点，它就是被引的那个函数，锚指向它的**整个范围**。

        为什么指「整个函数」而不是「抄到的那几行」：文章抄的是**改写过**
        的代码（把几个 case 并成一行、加了中文注释、省略了几行），
        逐字对不上是指望不上的。指整个函数才诚实 —— 读者点过去看到的
        正是被引的那一段（这个仓库里已有的节选锚就是这么标的，
        比如 ``latch.c:62-114（节选）`` 罩住的是整个 ``InitLatch``）。

        这比「拿头一行去猜」稳：文章的代码块常常是「声明处的那一行 +
        实现处的正文」拼的（头一行在文件前部的声明处，函数体在后面
        的定义处），只看头一行会指到声明上。
        """
        candidates = self.source_candidates(rel)
        if not candidates:
            return None
        best: tuple[tuple[int, int], tuple[int, int]] | None = None
        for _root, lines in candidates:
            blocks = _brace_blocks(lines)
            per_line = []
            for _no, txt in code:
                matched = [i for i, line in enumerate(lines, start=1)
                           if _loose_match(txt, line)]
                if len(matched) == 1:
                    per_line.append(matched[0])
            if not per_line:
                continue
            # 按「所属函数」分组：一段摘录基本都出自同一个函数。
            groups: dict[tuple[int, int], list[int]] = {}
            file_level: list[int] = []
            for m in per_line:
                key = _outermost_block(blocks, m)
                if key is None:
                    # 不在任何块里 —— 可能是**函数签名行**（签名在 ``{``
                    # 之前，本来就不在块里），也可能是文件级的东东
                    # （宏、typedef、结构体定义）。
                    # 签名行往下几行就是那个函数体 —— 按它归组。
                    nxt = [b for b in blocks if 0 < b[0] - m <= 6]
                    if nxt:
                        key = min(nxt, key=lambda b: b[0])
                    else:
                        file_level.append(m)
                        continue
                groups.setdefault(key, []).append(m)
            spans: list[tuple[int, int]] = []
            for key, ms in groups.items():
                open_line = key[0]
                stop = _block_end(lines, open_line - 1)
                first = _block_start(lines, open_line - 1)
                if stop < first or stop - first > 4000:
                    continue
                # 落点得**真的在这个范围里**，否则是猜错了函数。
                inside = sum(1 for m in ms if first <= m <= stop)
                if inside < len(ms):
                    continue
                spans.append((inside, first, stop))
            if file_level:
                spans.append((len(file_level), min(file_level), max(file_level)))
            for inside, first, stop in spans:
                score = (inside, -abs(first - claimed))
                if best is None or score > best[0]:
                    best = (score, (first, stop))
        if not best:
            return None
        first, stop = best[1]
        # 摘录有时**跨了好几个地方**（一个结构体 + 一个函数）。
        # 把那些落在区间之外的引文行也**并进区间** —— 区间要罩住
        # 这一段实际引到的全部内容，否则读者点过去看不到尾。
        for _root, lines in self.source_candidates(rel):
            extra = []
            for _no, txt in code:
                matched = [i for i, line in enumerate(lines, start=1)
                           if _loose_match(txt, line)]
                if len(matched) != 1:
                    continue
                hit = matched[0]
                if first <= hit <= stop:
                    continue
                name = _leading_identifier(txt)
                if name and any(name in line for line in lines[first - 1:stop]):
                    continue  # 同一个函数的声明处 —— 不算
                extra.append(hit)
            if extra:
                # 跨得太远（> 500 行）就不是「同一段摘录」了 —— 硬拉成一个
                # 区间会指到一大片不相干的代码。这种留给人看。
                if max(extra) - min(extra) <= 500:
                    first = min(first, min(extra))
                    stop = max(stop, max(extra))
            break
        return (first, stop)

    def elided_fix_lines(self, doc: Path) -> list[tuple[int, str, str]]:
        """扫出「这段其实是节选，锚该写成什么」—— ``[(行号, 旧锚行, 新锚行)]``。

        有一类代码块，文章**故意**改过源码：加了中文注释、调了缩进、
        省略了几行（``...``）。它们不是逐字抄录，逐字核对对它们没有意义
        —— 但它们此前既没被标成节选，也没被核过，闸门对它们无话可说。

        这里把它们**认出来**：文章抄的那几行在源码里按顺序找得到
        （允许中间跳过几行、允许文章多加了行尾注释）→ 那它就是这一段的
        摘录 → 锚改成「覆盖这段的区间」并**明说**是节选。

        这样闸门对这类块仍然有话可说：文件在不在、区间在不在射程内。
        """
        fixes: list[tuple[int, str, str]] = []
        for (d, _fence_start, anchor, block, elided, anchor_line,
             anchor_raw) in self.blocks:
            if d != doc or elided or anchor is None or not anchor_line:
                continue
            rel, start, end, extras = anchor
            if extras:
                continue
            code = [(no, txt) for no, txt in block
                    if not self.anchor.match(txt) and not self.anchor_elided.match(txt)]
            code = [(no, txt) for no, txt in code if txt.strip()]
            if not code:
                continue
            # 现在这个区间逐字对得上 → 这块没坏，不碰。
            if self._verbatim_ok(rel, start, end, code):
                continue
            # 逐字对得上的那种是「抄错了行号」，归 anchor_fix_lines 管，
            # 这里不碰（否则会把本来能改准的块降级成节选）。
            if self.true_range(rel, code, start):
                continue
            span = self._loose_span(rel, code)
            if not span:
                continue
            first, last = span
            new_raw = _rebuild_anchor(anchor_raw,
                                      "{}-{}".format(first, last), True)
            if new_raw != anchor_raw:
                fixes.append((anchor_line, anchor_raw, new_raw))
        return fixes

    def _loose_span(self, rel: str, code: list[tuple[int, str]]) -> tuple[int, int] | None:
        """在源码里按顺序定位文章抄的那几行（宽松匹配）。

        宽松在哪：文章给源码行加了行尾中文注释、把缩进调了 —— 这些都
        认。找不到就是找不到（那种得人来看），不硬凑。
        """
        for _root, lines in self.source_candidates(rel):
            src = [(i + 1, t) for i, t in enumerate(lines) if t.strip()]
            pos = 0
            first = last = None
            ok = True
            for _no, txt in code:
                found = None
                for j in range(pos, len(src)):
                    if _loose_match(txt, src[j][1]):
                        found = j
                        break
                if found is None:
                    ok = False
                    break
                if first is None:
                    first = src[found][0]
                last = src[found][0]
                pos = found + 1
            if ok and first is not None:
                # 区间必须**贴得住**：文章抄了 N 行、区间却跨了上百行，
                # 那多半是把不相干的代码认成了一段 —— 这种宁可不认。
                if (last - first + 1) > len(code) * 2 + 10:
                    return None
                return (first, last)
        return None

    def anchor_fix_lines(self, doc: Path) -> list[tuple[int, str, str]]:
        """扫出「这个锚该改成什么」—— ``[(行号, 现在的锚行, 该成的锚行)]``。

        行号漂移是**机械活**：文章抄的那几行在源码里能定位到，锚就改对了。
        供 ``tools/fix-source-anchors.py`` 改稿用（改的是 ``docs/`` 母稿，
        不是产物）。

        **只动真的坏了的锚**：现在这个区间逐字对得上的一律不碰 ——
        定位函数会跳过源码里的空行，于是「区间头多带了一行空行」也会
        被算成漂移；那种锚本来就没坏，改它只是白改。
        """
        fixes: list[tuple[int, str, str]] = []
        for (d, _fence_start, anchor, block, elided, anchor_line,
             anchor_raw) in self.blocks:
            if d != doc or elided or anchor is None or not anchor_line:
                continue
            rel, start, end, extras = anchor
            if extras:
                continue
            code = [(no, txt) for no, txt in block
                    if not self.anchor.match(txt) and not self.anchor_elided.match(txt)]
            code = [(no, txt) for no, txt in code if txt.strip()]
            if not code:
                continue
            if self._verbatim_ok(rel, start, end, code):
                continue
            found = self.true_range(rel, code, start)
            if not found:
                continue
            new_start, new_stop = found
            if (new_start, new_stop) == (start, end if end is not None else start):
                continue
            span = ("{}".format(new_start) if new_start == new_stop
                    else "{}-{}".format(new_start, new_stop))
            new_raw = _rebuild_anchor(anchor_raw, span, False)
            if new_raw != anchor_raw:
                fixes.append((anchor_line, anchor_raw, new_raw))
        return fixes

    def _verbatim_ok(self, rel: str, start: int, end: int | None,
                     code: list[tuple[int, str]]) -> bool:
        """现在这个区间**逐字对得上**吗（也就是：这块其实没坏）。"""
        stop = end if end is not None else start + len(code) - 1
        for _root, lines in self.source_candidates(rel):
            if start < 1 or stop > len(lines):
                continue
            expected = [t for t in lines[start - 1:stop] if t.strip()]
            if len(expected) != len(code):
                continue
            if all(_norm(a) == _norm(b)
                   for (_no, a), b in zip(code, expected)):
                return True
        return False


def main() -> int:
    parser = argparse.ArgumentParser(
        description="核对文章里的源码引用")
    parser.add_argument("--source", action="append", default=None,
                        metavar="DIR",
                        help="源码树根目录；可以给多次（一篇文章引不同源码树时用）")
    parser.add_argument("--docs", default="docs/source-tracks/redis",
                        help="要检查的文章目录（相对仓库根）")
    parser.add_argument("--quiet", action="store_true",
                        help="只报结果，不逐条打印通过的引用")
    parser.add_argument("--extra-prefix", action="append", default=None,
                        metavar="DIR",
                        help=("额外认的一级目录名，可给多次。Linux 内核树用 "
                              "--kernel-tree 一步到位"))
    parser.add_argument("--kernel-tree", action="store_true",
                        help=("按 Linux 内核树的一级目录扩展可识别的引用前缀"
                              "（kernel / drivers / include / arch …），"
                              "并认下根级文件（Makefile / Kconfig）"))
    parser.add_argument("--root-file", action="append", default=None,
                        metavar="NAME",
                        help=("额外认的源码树根级文件名，可给多次"
                              "（例如 redis 合集的 Makefile）"))
    parser.add_argument("--audit-anchors", action="store_true",
                        help=("体检模式：只报「像锚注释、但闸门认不出来」的锚。"
                              "认不出来的锚不报错、闸门当没看见 —— 那一块代码"
                              "就此没人核，所以要专门端出来看。"))
    parser.add_argument("--audit-inline-lines", action="store_true",
                        help=("体检模式：只报**正文里还没清掉的行号引用**。"
                              "2026-12-30 起正文行号逐步改成符号锚，这个模式"
                              "是迁移的验收手段，也是防回潮的守卫。不用源码树。"))
    args = parser.parse_args()

    extra = list(args.extra_prefix or [])
    roots = list(args.root_file or [])
    if args.kernel_tree:
        extra.extend(KERNEL_TREES)
        roots.extend(KERNEL_ROOT_FILES)

    sources = args.source or ["/work/ai/cwork/redis"]
    source_roots: list[Path] = []
    if not (args.audit_anchors or args.audit_inline_lines):
        # 体检模式不碰源码（它只问「锚注释认不认得出」/「正文还有没有行号」），
        # 所以没装源码树也能跑。
        for one in sources:
            root = Path(one)
            if not root.is_dir():
                print("源码树不存在：{}".format(root), file=sys.stderr)
                return 2
            source_roots.append(root)

    docs_root = Path(args.docs)
    if not docs_root.is_absolute():
        docs_root = REPO_ROOT / docs_root
    if not docs_root.is_dir():
        print("文章目录不存在：{}".format(docs_root), file=sys.stderr)
        return 2

    docs = sorted(p for p in docs_root.rglob("*.md") if p.name != "_index.md")
    if not docs:
        print("文章目录里没有文章：{}".format(docs_root), file=sys.stderr)
        return 2

    # 这个合集**自己的一级目录名**自动补上 —— 补的是「源码树根下那些
    # 目录里的路径也得被认」，不然那一整片引用压根不扫，闸门绿得没有意义。
    track = _track_id(docs_root)
    if track:
        extra.extend(p for p in TRACK_PREFIXES.get(track, ()) if p not in extra)
        roots.extend(f for f in TRACK_ROOT_FILES.get(track, ()) if f not in roots)

    checker = Checker(source_roots, docs_root, extra, roots)
    for doc in docs:
        checker.check_doc(doc)

    if args.audit_inline_lines:
        if checker.inline_line_findings:
            print("发现 {} 处正文行号引用（该改成符号锚）：\n".format(
                len(checker.inline_line_findings)))
            for path, line, msg in checker.inline_line_findings:
                rel = path.relative_to(REPO_ROOT) if REPO_ROOT in path.parents else path
                print("  {}:{}: {}".format(rel, line, msg))
            print()
            print("共检查 {} 篇文章。".format(len(docs)))
            return 1
        print("{} 篇文章的正文里没有残留的行号引用。".format(len(docs)))
        return 0

    if args.audit_anchors:
        # 体检模式只谈锚注释 —— 核对内容是另一件事，别混在一张单子里。
        if checker.audit_findings:
            print("发现 {} 处认不出来的锚注释（这些代码块**没被核过**）：\n".format(
                len(checker.audit_findings)))
            for path, line, msg in checker.audit_findings:
                rel = path.relative_to(REPO_ROOT) if REPO_ROOT in path.parents else path
                print("  {}:{}: {}".format(rel, line, msg))
            print()
            print("共检查 {} 篇文章。".format(len(docs)))
            return 1
        print("{} 篇文章的锚注释全都认得出来（没有藏着没核的代码块）。".format(
            len(docs)))
        return 0

    if checker.problems:
        print("发现 {} 处失效引用：\n".format(len(checker.problems)))
        for path, line, msg in checker.problems:
            rel = path.relative_to(REPO_ROOT) if REPO_ROOT in path.parents else path
            print("  {}:{}: {}".format(rel, line, msg))
        print()
        print("共检查 {} 篇文章。".format(len(docs)))
        return 1

    print("{} 篇文章的源码引用全部核对通过。".format(len(docs)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
