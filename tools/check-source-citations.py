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

默认只查 ``docs/source-tracks/redis``。加 ``--docs`` 可以查别的赛道。

``--source`` 可以给多次 —— 一组文章里混着引用不同源码树的情况时用：

    python3 tools/check-source-citations.py \
        --source /work/ai/cwork/postgres-rel18_7 \
        --source /work/ai/cwork/openGauss-server \
        --docs docs/source-tracks/postgresql

**每条赛道要用哪棵源码树，别用错版本**（2026-12-06 实测）
----------------------------------------------------------
行号是**对着某个版本**写下来的 —— 用错版本核，出来的「失效引用」大半是假的。

============  ==========================================  ==========================
赛道          该用哪棵树                                    备注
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
============  ==========================================  ==========================

**每条赛道的一级目录名** —— 闸门只认 :data:`SRC_TREES` 里那批前缀，
源码树根下**别的**目录（``lib/``、``include/``、``module/`` …）里的路径
认不出来就**整条不查**：不报错，也不比内容 —— 那块代码从此没人核过。

所以每条赛道自己的一级目录名记在 :data:`TRACK_PREFIXES` 里，
**按 ``--docs`` 指向的目录自动套用**（见 :func:`_track_id`）。
不靠命令行上补 ``--extra-prefix`` —— 靠记性补的东西迟早会漏，
而漏了的后果是「闸门绿着，内容没人核」。

2026-12-07 实测：DPDK 赛道此前**从来没被核过**（``lib/`` / ``drivers/``
不在白名单里），闸门报「全部核对通过」；补上前缀后立刻报出一处真失效引用。

``/work/ai/cwork/postgres`` 主树是 **REL_19_BETA1**，而 postgresql 赛道的
代码块是按 **REL_18_7** 重写过的 —— 拿主树去核会报出 **989 处**失效引用，
其中绝大多数只是版本漂移。换成 REL_18_7 之后只剩 189 处。
那 189 处里的 184 处引的是 openGauss 的路径（``src/gausskernel/...``），
本机**没有 openGauss 树**，属于环境缺失，不是文章写错。

要重建那棵树：

    git -C /work/ai/cwork/postgres worktree add \
        --detach /work/ai/cwork/postgres-rel18_7 REL_18_7

``/work/ai/cwork/ceph`` 主树是 **v22.0.0 之后 1994 个提交**
（``v22.0.0-1994-g2a4f9fdbfd0``），而 ceph 赛道的代码块是按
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

**根级文件：``Makefile`` / ``Kconfig``**
------------------------------------
源码树**根目录**下的文件没有目录前缀（``Makefile:131-135``），而路径正则
长的是「一级目录 + / + 路径」—— 根级文件因此**认不出来**。
认不出来不等于报错：闸门只会把整个代码块**跳过**，那块代码从此没被核过。

2026-12-07 实测：内核树的 ``# Makefile:131-135``（D1 引外部模块那段）、
redis 的 ``# Makefile:1-2``、``# Makefile:113-116`` 三处全是这种。
redis 那两处一核就露出**真漂移** —— 文章引的是旧版 redis 的 Makefile，
注释文本早就改了，因为从来没被核过。

所以根级文件按赛道显式声明：

    # 内核树：--kernel-tree 自带 Makefile / Kconfig
    python3 tools/check-source-citations.py \\
        --source /work/ai/cwork/linux-v7.4-rc3 \\
        --docs docs/source-tracks/linux-kernel --kernel-tree

    # 别的树用 --root-file 点名
    python3 tools/check-source-citations.py \\
        --source /work/ai/cwork/redis \\
        --docs docs/source-tracks/redis --root-file Makefile

根级文件不进全局默认：``Makefile`` 这类名字太泛，全局认会把别的赛道的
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
#: 2026-12-04 为 nginx 赛道加进来 —— 它同样是**源码**，行号同样要能当场核对。
#: ``doc`` 排在最前：``doc/src/sgml/xxx.sgml`` 这种路径要整体匹配，
#: 否则正则会从中间的 ``src/`` 截断成 ``src/sgml/xxx.sgml``——
#: 那个路径在源码树里不存在（文档在 ``doc/`` 下），于是误报「文件不存在」。
#: ``contrib`` 是 PostgreSQL / openGauss 官方扩展的源码目录
#: （``contrib/pageinspect/``、``contrib/pg_stat_statements/`` …），
#: 2026-12-06 加进来：此前 contrib 引用**根本不被扫到**，
#: 等于那些行号从没被核过 —— 现在纳入核查范围。
SRC_TREES = r"(?:doc|src|contrib|deps|modules|scripts|tests|tools|utils|auto)"

#: Linux 内核树的一级目录。**默认不启用** —— 内核树的路径（``kernel/``、
#: ``drivers/``、``include/``、``arch/`` …）和上面那批前缀长得太像，
#: 全局加进去会让别的赛道（DPDK 用 ``lib/``、``drivers/``）的引用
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
#: Makefile 的那段就是如此）。redis 赛道的 ``# Makefile:1-2`` 同病。
#: 根级文件按赛道显式声明，不进全局默认：``Makefile`` 这类名字太泛，
#: 全局认会把别的赛道的引用误判成源码引用。
KERNEL_ROOT_FILES = ("Makefile", "Kconfig")

#: **每条赛道自己的一级目录名** —— 源码树根下那些目录里的路径，
#: 闸门得认，否则那一整片引用**一概不核**。
#:
#: 键是赛道 id（``docs/source-tracks/<id>/``），值是额外认的一级目录名。
#: 按 ``--docs`` 指向的目录**自动**套用（见 main() 里的 :func:`_track_id`），
#: 不靠人记得在命令行上补 ``--extra-prefix`` —— 靠记性补的东西迟早会漏，
#: 而漏了的后果是**闸门绿着，内容没人核**。
#:
#: 2026-12-07 加这张表是因为 DPDK 那条线踩出来的坑：
#: ``lib/`` / ``drivers/`` 不在 :data:`SRC_TREES` 里，于是 DPDK 赛道的
#: 源码引用**从来没被核过** —— 闸门报「全部核对通过」，绿得毫无意义。
#: 补上前缀后它立刻报出一处真失效引用（老文章里 ``rte_mempool_ring.c``
#: 搬家前的路径），已修。
#:
#: 这些名字**不进全局默认**：``lib`` / ``include`` / ``app`` 太泛，
#: 全局认会把别的赛道的引用拿去别的树里找 —— 找不到就误报。
TRACK_PREFIXES = {
    "dpdk": ("lib", "drivers", "examples", "app", "config"),
    "spdk": ("lib", "include", "module", "app", "mk", "test", "proto", "ocf"),
    # 2026-12-07：vLLM 赛道。树的顶层是 ``vllm/``（Python 包）与 ``csrc/``
    # （CUDA / C++ 算子），外加 ``rust/``、``examples/``、``benchmarks/`` …
    # —— 一个都不在 :data:`SRC_TREES` 里，不补就等于这条线的源码引用
    # **一概不核**（和 DPDK 当年一样，闸门会绿得毫无意义）。
    # ``tools/`` / ``tests/`` / ``utils/`` 已在全局默认里，不用重复列。
    "vllm": (
        "vllm", "csrc", "rust", "examples", "benchmarks",
        "cmake", "docker", "requirements", "docs",
    ),
}

#: 每条赛道的**根级文件**名 —— 跟 :data:`TRACK_PREFIXES` 一个道理，
#: 按赛道显式声明，不进全局默认（``Makefile`` 这类名字太泛）。
#:
#: SPDK 树的根级 ``Makefile`` 定义了整个构建的顶层目录清单
#: （``DIRS-y += lib`` / ``module`` / ``app`` …），L1 那篇「编译与代码地图」
#: 引的就是它。根级文件没有目录前缀，路径正则长的是「一级目录 + / + 路径」，
#: 认不出来 → 闸门会把整个代码块**跳过**，那块代码从此没人核过。
TRACK_ROOT_FILES = {
    "spdk": ("Makefile",),
    # vLLM 的构建入口全在根级：``pyproject.toml``（依赖与构建后端）、
    # ``setup.py`` / ``CMakeLists.txt``（CUDA 扩展怎么编）。L1 那篇
    # 「编译与代码地图」引的就是它们。
    "vllm": (
        "pyproject.toml", "setup.py", "CMakeLists.txt", "MANIFEST.in",
        "mkdocs.yaml", "rust-toolchain.toml",
    ),
}


def _track_id(docs_root: Path) -> str | None:
    """从文章目录反推赛道 id：``docs/source-tracks/<id>/…`` → ``<id>``。"""
    parts = docs_root.resolve().parts
    if "source-tracks" in parts:
        i = parts.index("source-tracks")
        if i + 1 < len(parts):
            return parts[i + 1]
    return None


def build_patterns(extra_prefixes=None, root_files=None):
    """按本次要查的源码树，编出「行内引用」与「锚注释」两套正则。

    ``extra_prefixes`` 是**这次额外认的**一级目录名（Linux 内核树用
    ``kernel`` / ``drivers`` / ``include`` …）。它只影响本次运行 ——
    别的赛道照旧只认 :data:`SRC_TREES` 那一批。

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
    inline_ref = re.compile(
        r"(?P<path>" + path_alt + r")"
        r":(?P<start>\d+)(?:-(?P<end>\d+))?"
    )
    anchor = re.compile(
        r"^\s*(?://|#)\s*(?P<path>" + path_alt + r")"
        r":(?P<start>\d+)(?:-(?P<end>\d+))?\s*$"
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
    anchor_elided = re.compile(
        r"^\s*(?://|#)\s*(?P<path>" + path_alt + r")"
        r":(?P<start>\d+)(?:-(?P<end>\d+))?\s*（节选[^）]*）\s*$"
    )
    return inline_ref, anchor, anchor_elided

#: 代码围栏
FENCE = re.compile(r"^\s*```")

#: 一行代码归一化：只留非空白的字符，用于比较「抄对了没有」。
#: 缩进、引号里的空格、尾随空白都不算差异。
def _norm(line: str) -> str:
    return re.sub(r"\s+", "", line)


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
        self.inline_ref, self.anchor, self.anchor_elided = build_patterns(
            extra_prefixes, root_files)
        self._cache: dict[str, list[tuple[Path, list[str]]]] = {}
        self._repo_paths: set[str] = set()
        self.problems: list[tuple[Path, int, str]] = []

    # -- 源码侧 -----------------------------------------------------------
    def source_candidates(self, rel: str) -> list[tuple[Path, list[str]]]:
        """这个路径在**哪些**源码树里存在？返回 [(根目录, 文件内容)]。

        赛道里有一篇文章（openGauss 并行解码）引的是 openGauss 的源码树，
        路径是 ``src/gausskernel/...``；同一目录下还有引 PostgreSQL 源码的。
        所以「源码树」是**一组**根目录，不是一个。

        而且有些文件**两棵树都有**（``src/include/c.h``、``src/include/replication/logical.h``），
        内容却不同 —— 所以「这个引用对不对」要问的是：
        **在至少一棵树上对不对**。
        """
        if rel not in self._cache:
            found: list[tuple[Path, list[str]]] = []
            for root in self.source_roots:
                lines = _read_source(root / rel)
                if lines is not None:
                    found.append((root, lines))
            self._cache[rel] = found
        return self._cache[rel]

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
                    start: int, end: int, what: str) -> bool:
        if self.is_repo_path(rel):
            return True
        candidates = self.source_candidates(rel)
        if not candidates:
            self.problems.append(
                (doc, line_no, "源码文件不存在：{}（{}）".format(rel, what)))
            return False
        # 有多棵源码树时：**在至少一棵树上行号在范围内**就算过。
        oob = []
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
            return True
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
    def check_doc(self, doc: Path) -> None:
        text = doc.read_text(encoding="utf-8")
        lines = text.splitlines()

        in_fence = False
        fence_lines: list[tuple[int, str]] = []  # (行号, 内容)
        fence_start = 0
        anchor: tuple[str, int, int] | None = None

        for idx, raw in enumerate(lines, start=1):
            if FENCE.match(raw):
                if not in_fence:
                    in_fence = True
                    fence_lines = []
                    fence_start = idx
                    anchor = None
                    elided = False
                else:
                    # 收尾：校验这个代码块
                    in_fence = False
                    if anchor is not None:
                        self._check_block(doc, fence_start, anchor, fence_lines,
                                          elided)
                continue

            if in_fence:
                fence_lines.append((idx, raw))
                if anchor is None:
                    m = self.anchor.match(raw)
                    if m:
                        end = int(m.group("end")) if m.group("end") else None
                        anchor = (m.group("path"), int(m.group("start")), end)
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
                            anchor = (me.group("path"), int(me.group("start")), end)
                            elided = True
                continue

            # 散文里的行内引用
            for m in self.inline_ref.finditer(raw):
                rel = m.group("path")
                start = int(m.group("start"))
                end = int(m.group("end")) if m.group("end") else None
                self.check_range(doc, idx, rel, start, end, "行内引用")

    def _check_block(self, doc: Path, block_start: int,
                     anchor: tuple[str, int, int | None],
                     block: list[tuple[int, str]],
                     elided: bool = False) -> None:
        """代码块的内容要和锚注释指向的源码逐字一致（忽略缩进）。

        有多棵源码树时，**在任意一棵树上逐字对得上**就算过 ——
        同一路径在两棵树里内容不同，文章引的是哪棵就核对哪棵。

        标了「节选」的块只核对**行号在射程内**：它是摘录、不是逐字抄录，
        比内容没有意义（见 :func:`build_patterns` 里那段说明）。
        """
        rel, start, end = anchor
        if elided:
            self.check_range(doc, block_start, rel, start, end, "节选锚注释")
            return
        candidates = self.source_candidates(rel)
        if not candidates:
            self.problems.append(
                (doc, block_start, "源码文件不存在：{}（代码块锚注释）".format(rel)))
            return

        # 去掉代码块里的锚注释行本身，以及空行
        code = [(no, txt) for no, txt in block
                if not self.anchor.match(txt) and not self.anchor_elided.match(txt)]
        code = [(no, txt) for no, txt in code if txt.strip()]

        best_mismatch: tuple[int, str, str] | None = None
        best_total = 0
        stop = end if end is not None else start + len(block) - 1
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
                 "代码块与源码不一致：{}:{}\n      文章：{}\n      源码：{}".format(
                     rel, start, txt, want)))
            return
        self.problems.append(
            (doc, block_start,
             "代码块与源码行数对不上：{}:{} 抄了 {} 行，源码那 {} 行有 {} 行非空".format(
                 rel, start, len(code), start, stop, best_total)))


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
                              "（例如 redis 赛道的 Makefile）"))
    args = parser.parse_args()

    extra = list(args.extra_prefix or [])
    roots = list(args.root_file or [])
    if args.kernel_tree:
        extra.extend(KERNEL_TREES)
        roots.extend(KERNEL_ROOT_FILES)

    sources = args.source or ["/work/ai/cwork/redis"]
    source_roots: list[Path] = []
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

    # 这条赛道**自己的一级目录名**自动补上 —— 补的是「源码树根下那些
    # 目录里的路径也得被认」，不然那一整片引用压根不扫，闸门绿得没有意义。
    track = _track_id(docs_root)
    if track:
        extra.extend(p for p in TRACK_PREFIXES.get(track, ()) if p not in extra)
        roots.extend(f for f in TRACK_ROOT_FILES.get(track, ()) if f not in roots)

    checker = Checker(source_roots, docs_root, extra, roots)
    for doc in docs:
        checker.check_doc(doc)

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
