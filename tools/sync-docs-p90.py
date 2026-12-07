"""按母稿实况刷新 EV-06 的 p90 常量。

用法（在仓库根跑）：
    .venv/bin/python tools/sync-docs-p90.py [--dry-run]

EV-06 说的是「长版母稿的字数阈值 = 母稿语料的 p90」。
这个数是**从 docs/ 语料实测出来的**，语料一长一短它就变 ——
而它被写在三份手写的事实源里：

* tests/test_podcast_spec.py 的 EV_DRAFT_P90；
* publish/spec/08-站点IP骨架.md 的 EV-06 行与末尾的断言行；
* publish/spec/09-长视频三档.md 的 EV-06 行与「（当前 …）」那一句。

本仓库已经因为手改漏刷过好几次（review/plans/2026-11-17-内容分类与结构重构.md
里记着每一次刷新：语料 620 → 630 → 631 → … → 825 篇，p90 改了十几次）。
每次加文章都要手工改五处，改漏一个就是一条红测试。

所以把机械的那半做成脚本：**语料变了跑一遍，几个地方一起改**。

口径与 tests/test_podcast_spec.py 完全一致（那边是断言，这边是算）：

* 语料 = git ls-files docs/ 里已登记的 *.md（工作区里别人还没提交的
  草稿不算 —— 那既不属于任何一个 commit，也没在干净检出上复现不了）；
* 正文 = 剥掉 front matter 的全文；
* 字数 = 去掉所有空白后的字符数；
* p90 = 排序后取第 int(n * 0.9) 个。

**这个脚本只改「当前值」那几处。** 规格里还留着 p90 的**变更史**
（每次刷新追加一句：什么时候、因为哪几篇、p90 变成多少）——
那是叙述，由人写，脚本不碰。
"""
from __future__ import annotations

import argparse
import pathlib
import re
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parents[1]
TEST = REPO / "tests" / "test_podcast_spec.py"
SPEC_IP = REPO / "publish" / "spec" / "08-站点IP骨架.md"
SPEC_TIERS = REPO / "publish" / "spec" / "09-长视频三档.md"


def tracked_docs_md() -> list[pathlib.Path]:
    """docs/ 下**已入库**的 Markdown（与测试同一套口径）。"""
    out = subprocess.run(
        ["git", "ls-files", "-z", "--", "docs/"],
        cwd=REPO, capture_output=True, check=True,
    )
    names = [n for n in out.stdout.decode("utf-8").split("\0") if n.endswith(".md")]
    return [REPO / n for n in names]


def body_of(path: pathlib.Path) -> str:
    text = path.read_text(encoding="utf-8", errors="replace")
    return re.sub(r"^---\n[\s\S]*?\n---\n", "", text)


def dense_chars(text: str) -> int:
    return len(re.sub(r"\s+", "", text))


def p90() -> tuple[int, int]:
    lengths = sorted(dense_chars(body_of(p)) for p in tracked_docs_md())
    return lengths[int(len(lengths) * 0.9)], len(lengths)


def current_constant() -> int | None:
    m = re.search(r"EV_DRAFT_P90 = (\d+)", TEST.read_text(encoding="utf-8"))
    return int(m.group(1)) if m else None


def sub_all(path: pathlib.Path, pattern: str, repl: str) -> int:
    text = path.read_text(encoding="utf-8")
    new, n = re.subn(pattern, repl, text)
    if n:
        path.write_text(new, encoding="utf-8")
    return n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true",
                    help="只报实测值与将要改的地方，不写文件")
    args = ap.parse_args()

    value, count = p90()
    old = current_constant()
    old_pretty = "{:,}".format(old) if old is not None else "?"
    new_pretty = "{:,}".format(value)
    print("语料 {} 篇，p90 = {}（常量现为 {}）".format(count, new_pretty, old_pretty))

    if old == value:
        print("常量与实测一致，不用改。")
        return 0

    if args.dry_run:
        print("（dry-run：没写文件）")
        return 0

    if old is None:
        print("读不出旧常量，先手工核对。", file=sys.stderr)
        return 1

    n = sub_all(TEST, r"EV_DRAFT_P90 = \d+", "EV_DRAFT_P90 = {}".format(value))

    # 规格 08：EV-06 行里的「**≥ 旧值**」「**p90 = 旧值**」，末尾断言行里的
    # 「断言 p90 == 旧值」。这三处说的都是**当前值**。
    #
    # 表格单元格里的星号是**转义**过的（`\*\*≥ 29,680\*\*`），所以除了裸星号
    # 那两种写法，还要各配一份转义写法 —— 2026-12-07 就是漏了转义那一份：
    # 脚本只报了「已刷新 3 处」，规格 08 的 EV-06 行其实还留着旧值，
    # 守卫 tests/test_podcast_spec.py 当场判红才发现。
    #
    # 一处转义星号在正则里是 `\\\*`（三个反斜杠）。写成两个反斜杠的 `\\*`
    # 会变成「零个或多个反斜杠」—— 看着像对，其实悄悄匹配不上，所以抽成常量。
    # 替换用 lambda：repl 里带反斜杠会被 re.sub 当成转义序列再解释一遍。
    esc = r"\\\*"
    old = re.escape(old_pretty)
    swap = lambda m: m.group(0).replace(old_pretty, new_pretty)

    def refresh(path, patterns):
        hits = 0
        for pattern in patterns:
            hits += sub_all(path, pattern, swap)
        return hits

    n += refresh(SPEC_IP, (
        r"\*\*≥ {}\*\*".format(old),
        r"\*\*p90 = {}\*\*".format(old),
        r"p90 == {}".format(old),
        r"{0}{0}≥ {1}{0}{0}".format(esc, old),
        r"{0}{0}p90 = {1}{0}{0}".format(esc, old),
    ))

    # 规格 09：EV-06 行里的「母稿字数 ≥ 旧值」，以及「（当前 **旧值**）」——
    # 后者是转义写法，同样各配一份。
    n += refresh(SPEC_TIERS, (
        r"母稿字数 ≥ {}".format(old),
        r"（当前 \*\*{}\*\*）".format(old),
        r"（当前 {0}{0}{1}{0}{0}）".format(esc, old),
    ))

    print("已刷新 {} 处（测试常量 + 两份规格）。".format(n))
    print("提醒：规格里的 p90 **变更史**由人补一句 —— "
          "这次是因为哪些文章、语料从几篇变成几篇。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
