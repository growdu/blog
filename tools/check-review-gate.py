#!/usr/bin/env python3
"""出稿关卡：本次改动涉及的文章，必须已经有审校记录。

为什么存在
----------
``review/`` 有一套完整的规范与检查器，但它管的是「审过之后怎么写记录」，
不管「文章能不能没审就进主干」。实测的代价很直接：

* 全树 535 篇工作面里只审过 18 篇；
* 最近产出的六条赛道（llm-dev / redis / nginx / dpdk / pgvector / ceph）
  **一篇都没有审校记录** —— 出稿路径上根本没有这一关。

于是「AI 味浓」「主旨不明」「不知道该接着看哪篇」这些问题，
写完就进站了，审校只回头盯着存量。

这个脚本把那一关补上：**凡是本次改动新增或修改的文章，都必须已经有一条
审校记录**，且状态至少到「建议中」。

它管的是**本次改动**，不是全树
-------------------------------
存量 517 篇没有记录是存量债，不该让每一次提交都红。
所以判据是「这次动过的文章审没审过」，不是「全树审完没有」。

为什么「建议中」也算过
----------------------
审校有两段：产出建议（阶段 A）→ 确认后改正文（阶段 B）。
「建议中」说明**这篇已经被审过**，机器信号与七步流程都走过一遍，
只是作者还没逐条确认。确认与合入是后续的事，不该阻塞「文章进主干」——
否则「先审后写」会变成「先写后审」的反面，把流程逼成先合入再补审校。

用法::

    python3 tools/check-review-gate.py                  # 对比 origin/master
    python3 tools/check-review-gate.py --base HEAD~1
    python3 tools/check-review-gate.py --worktree-only  # 只看未提交的改动

退出码：0 = 都审过了；1 = 有文章没审过（打印清单）；2 = 用法错。

只读：不修改任何文件，也不往仓库里写东西。
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCS_PREFIX = "docs/"
REVIEW_ROOT = REPO_ROOT / "review"

#: 编译器排除的工程内部目录名（与 ``tools/sync-hexo.py`` 的同一份名单）。
#: 这些目录里的 ``.md`` 不是文章，不该被门禁管。
EXCLUDED_DIR_NAMES = frozenset(
    {
        "tests", "test", "fixtures", "plans", "pipeline",
        "build", "out", "_staging", "frames",
    }
)

#: 记录状态至少要到这一档，才算「这篇被审过」。
PASSING_STATUSES = ("建议中", "已确认", "已合入")

#: ``review/`` 下不是审校记录的文件。
NON_RECORD_NAMES = ("README.md", "INDEX.md", "description-drafts.md")


def git(*args: str) -> str:
    """跑一次 git；失败返回空串（调用方据此降级，不阻断）。"""
    try:
        out = subprocess.run(
            ["git", "-C", str(REPO_ROOT), *args],
            capture_output=True, encoding="utf-8", errors="replace",
        )
    except OSError:
        return ""
    if out.returncode != 0:
        return ""
    return out.stdout


def resolve_base(explicit: str | None) -> str | None:
    """定出比较的基点。定不出来就返回 None——那时不阻断。

    显式给的基点解析不了时（CI 传的 SHA 可能是全 0、或者分支已经没了），
    退回自动找，而不是直接放弃——放弃等于这道关卡悄悄失效。
    """
    if explicit and git("rev-parse", "--verify", f"{explicit}^{{commit}}"):
        return explicit
    for candidate in ("origin/master", "master", "HEAD~1"):
        if git("rev-parse", "--verify", f"{candidate}^{{commit}}"):
            return candidate
    return None


def changed_paths(base: str | None, worktree_only: bool) -> list[str]:
    """本次改动碰到的文件（新增或修改）。"""
    found: list[str] = []
    if not worktree_only and base:
        raw = git("diff", "--diff-filter=AM", "--name-only", "-z", f"{base}...HEAD")
        found.extend(raw.split("\0"))
    # 未提交的改动（暂存区 + 工作区）一律算
    raw = git("diff", "--diff-filter=AM", "--name-only", "-z", "HEAD")
    found.extend(raw.split("\0"))
    # 还没 git add 的新文件：``git diff`` 看不见它们（untracked 不参与 diff），
    # 而「刚写出来还没提交的文章」恰恰是最需要拦的那一种。
    raw = git("ls-files", "--others", "--exclude-standard", "-z")
    found.extend(raw.split("\0"))
    out: list[str] = []
    for path in found:
        path = path.strip()
        if path and path not in out:
            out.append(path)
    return out


def is_article(path: str) -> bool:
    """这篇是不是一篇面向读者的技术文章。"""
    if not path.startswith(DOCS_PREFIX) or not path.endswith(".md"):
        return False
    parts = Path(path).parts
    if parts[-1] == "_index.md":
        return False          # 目录页不是文章
    for part in parts[:-1]:
        if part.lower() in EXCLUDED_DIR_NAMES:
            return False      # 工程内部目录
    return True


def record_files() -> list[Path]:
    """``review/`` 下所有审校记录。"""
    out: list[Path] = []
    for path in REVIEW_ROOT.rglob("*.md"):
        if path.name in NON_RECORD_NAMES:
            continue
        if {"specs", "plans", "scope"} & set(path.parts):
            continue
        out.append(path)
    return out


def record_index() -> dict[str, str]:
    """原文路径 → 审校状态。"""
    index: dict[str, str] = {}
    for path in record_files():
        source = ""
        status = ""
        for line in path.read_text(encoding="utf-8", errors="replace").split("\n"):
            stripped = line.strip()
            if not source and stripped.startswith("- 原文："):
                source = stripped[len("- 原文："):].strip().strip("`")
            elif not status and stripped.startswith("- 审校状态："):
                status = stripped[len("- 审校状态："):].strip()
        if source:
            index[source] = status
    return index


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="出稿关卡：改过的文章必须审过")
    parser.add_argument("--base", help="比较的基点（默认 origin/master，回退 master / HEAD~1）")
    parser.add_argument("--worktree-only", action="store_true",
                        help="只看未提交的改动，不看分支上的提交")
    args = parser.parse_args(argv)

    base = resolve_base(args.base)
    if base is None and not args.worktree_only:
        print("定不出比较基点（git 不可用或仓库只有一个提交），跳过检查。")
        return 0

    paths = changed_paths(base, args.worktree_only)
    articles = [p for p in paths if is_article(p)]
    if not articles:
        print(f"本次改动没有涉及文章（基点 {base or '工作区'}），通过。")
        return 0

    index = record_index()
    offenders = []
    for article in articles:
        status = index.get(article)
        if status in PASSING_STATUSES:
            continue
        detail = "没有审校记录" if not status else f"审校状态是「{status}」"
        offenders.append((article, detail))

    if not offenders:
        print(f"本次改动涉及 {len(articles)} 篇文章，都有审校记录，通过。")
        return 0

    print(f"有 {len(offenders)} 篇改过的文章还没审校：\n")
    for article, detail in offenders:
        print(f"  {article}  —— {detail}")
    print("\n审校规范见 review/README.md。流程：")
    print("  1. python3 tools/review-check.py <文章>        # 机器信号")
    print("  2. 按 README 的七步流程判断，产出记录到")
    print("     review/source-tracks/<赛道>/<阶段>/<slug>.md（状态「建议中」）")
    print("  3. 记录与文章一起提交；确认后再按记录改正文（状态「已合入」）")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
