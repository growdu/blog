"""契约测试：审校记录、进度索引与 docs/ 纯净性。

这些是 review/README.md 流程的「不可绕过」部分。规范写在纸上没有约束力，
能让人绕过规范的是「反正没人查」——所以这里把规范里最容易被绕过的几条
钉成断言：

1. 记录必须落在受审支柱目录下（审校范围不扩散）；
2. 记录必须齐全 README 模板的每个小节（半截记录等于没记录）；
3. 记录里引用的原文必须真实存在（原文改名了，记录就成了孤儿）；
4. 索引与记录目录必须双向一致（进度表不能骗人）；
5. 状态取值必须在状态机内，且「已合入」必须真有对应提交、该提交确实改了正文；
6. 「已合入」的记录不能还留着没销掉的待核事实；
7. docs/ 下不得出现审校记录——docs/ 会被 sync-hexo.py 发布成站点文章，
   内部流程漏到线上就是事故。
8. 契约检查本身不能依赖本机 git 配置——GitHub runner 和开发机的 git
   环境并不相同，本地全绿不代表 CI 全绿。
9. README 写明的图示阈值必须与检查器的常量一致——规范和实现不许各说一套，
   改了阈值忘了改文档（或反过来），审校的人就按着过时的数字判断。
"""

from __future__ import annotations

import atexit
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
REVIEW_ROOT = REPO_ROOT / "review"
DOCS_ROOT = REPO_ROOT / "docs"

STATES = ("待审", "审校中", "建议中", "已确认", "已合入")

# 事实待核的三种标记。契约测试认得它们，README 也必须写明它们——
# 规范与实现不许各说一套（README 里漏了一种标记，审校的人就照着写，
# 写出来的记录通不过契约测试）。
FACT_DONE = "- [x]"
FACT_NA = "- [不适用]"

# README 模板里的小节标题，一个都不能少。
TEMPLATE_SECTIONS = (
    "## 优先修改",
    "## 事实待核",
    "## 可补的技术证据或产物",
    "## 已确认的改动",
)

INDEX_ROW_RE = re.compile(r"^\|\s*\[([^\]]+)\]\(([^)]+)\)\s*\|(.*)\|\s*$")

# 范围分类文档：它记录了「哪些不是面向读者的技术文章」，是审校范围的依据。
SCOPE_DOC = REVIEW_ROOT / "scope" / "2026-11-14-scope-classification.md"
EXCLUDED_PATH_RE = re.compile(r"^- `(docs/[^`]+)`$", re.M)
# 转载稿：正文顶部标了来源，署名他人
REPRINT_MARKER_RE = re.compile(r"^> 来源:", re.M)


def excluded_paths() -> set[str]:
    """范围分类文档里排除在技术文章审校之外的路径。"""
    text = SCOPE_DOC.read_text(encoding="utf-8")
    section = text.split("## 排除清单", 1)[1]
    return set(EXCLUDED_PATH_RE.findall(section))


def mechanically_non_article(path: Path) -> bool:
    """机械判据认得出的非内容：目录页、代码仓库说明、转载稿、只有标题的未成稿。

    这几条判据是死的——新支柱、新目录页、新转载进来时就该被排除，所以要钉住。
    人工判断那一层（内部工作文档、速查类、非技术内容）在范围文档里，
    机器复算不了，也不该复算。
    """
    if path.name == "_index.md":
        return True
    # 代码仓库说明：文件名是 readme.md，所在的目录是一个代码工程目录。
    # 目录重排之前它们在 `docs/code/` 下；现在跟着合集搬到了
    # `source-tracks/engineering/L2-tooling/*-work/`，判据跟着搬。
    if path.name.lower() == "readme.md" and path.parent.name.endswith("-work"):
        return True
    text = path.read_text(encoding="utf-8", errors="replace")
    if REPRINT_MARKER_RE.search(text[:1200]):
        return True
    body = [line.strip() for line in text.split("\n")
            if line.strip() and line.strip() != "---"]
    if any(line.startswith("```") or line.startswith("|") for line in body):
        return False
    rest = "".join(line for line in body if not line.startswith("#"))
    return len(rest.replace(" ", "")) <= 10

# GitHub runner 的 git 环境：没有开发者的全局 git 配置，core.quotePath
# 取默认值（true）。开发机常常把它关掉，于是同一个提交在两台机器上
# 报出来的路径文本不一样——本地绿、CI 红就是这么来的。
#
# 模拟必须**真的**让全局配置失效。只设 GIT_CONFIG_GLOBAL 不够：那个变量
# git 2.32 才认，老版本上它是哑的，模拟等于没做，守卫就成了永远绿的摆设。
# 把 HOME 指向一个空目录才跨版本管用——全局配置本来就住在 ~/.gitconfig。
_CI_LIKE_HOME = tempfile.mkdtemp(prefix="review-ci-like-git-home-")
atexit.register(shutil.rmtree, _CI_LIKE_HOME, True)

CI_LIKE_GIT_ENV = {
    "HOME": _CI_LIKE_HOME,
    "XDG_CONFIG_HOME": _CI_LIKE_HOME,
    "GIT_CONFIG_NOSYSTEM": "1",
    # 新版 git 上这几项也管用，留着当双保险。
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "core.quotePath",
    "GIT_CONFIG_VALUE_0": "true",
}

# 子进程标记：契约检查会在子进程里再跑一遍自己，没有这个标记就会无限递归。
CHILD_MARKER = "REVIEW_RECORDS_CONTRACT_CHILD"


#: ``review/`` 下**不是**审校记录的文件。
#:
#: 审校记录是「一篇一记录」，格式由 ``review/README.md`` 的模板定死；
#: 但这个目录里本来就有几样别的东西——索引（INDEX.md）、规范（specs/）、
#: 计划（plans/）、范围划分（scope/）。它们都不是记录，所以这条豁免名单
#: 一直在长。
#:
#: ``description-drafts.md`` 是 2026-11-16 系列 1 新加的：它是
#: ``tools/draft-descriptions.py`` 起草的文章摘要的**复核表**，交给作者过目用，
#: 不是「对某一篇文章的审校记录」——没有原文路径、没有审校状态、也不进
#: INDEX.md 的进度表。把它算成记录，等于逼它长成一副记录的样子。
#:
#: ``archive/`` 是 2026-12-29 加的：文章重写前的**原稿存档**，留着逐节
#: 核对与回收（内容含未经核实的版本与机制描述，不作为上游行为依据）。
#: 它是正文，不是审校记录——没有原文路径、没有审校状态、也不进进度表。
#: 把它算成记录，等于逼一份存档长成一副记录的样子。
NON_RECORD_FILES = ("README.md", "INDEX.md")

#: ``review/`` 下**不是**审校记录的子目录。
NON_RECORD_DIRS = ("specs", "plans", "scope", "archive")


def record_files() -> list[Path]:
    return sorted(p for p in REVIEW_ROOT.rglob("*.md")
                  if p.name not in NON_RECORD_FILES
                  and not any(d in p.parts for d in NON_RECORD_DIRS))


def parse_record(path: Path) -> dict:
    """Pull the machine-readable lines out of a review record."""
    text = path.read_text(encoding="utf-8")
    info = {"source": "", "scope": "", "status": "", "text": text}
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped.startswith("- 原文："):
            info["source"] = stripped[len("- 原文："):].strip().strip("`")
        elif stripped.startswith("- 范围："):
            info["scope"] = stripped[len("- 范围："):].strip()
        elif stripped.startswith("- 审校状态："):
            info["status"] = stripped[len("- 审校状态："):].strip()
    return info


def section_text(text: str, heading: str) -> str:
    """正文里某个二级标题下的内容（到下一个二级标题为止）。

    不能用 ``split("##")`` 截——记录里出现三级标题（``###``）时会被
    提前截断，挂在后面的条目就看不见了。契约测试「看不见问题」比报错
    更糟，所以这里按标题层级逐行判断。
    """
    lines: list[str] = []
    inside = False
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped.startswith("## "):
            if inside:
                break
            inside = stripped == heading
            continue
        if inside:
            lines.append(line)
    return "\n".join(lines)


def fact_items(text: str) -> list[str]:
    """「事实待核」段落里的条目行。"""
    return [line.strip() for line in section_text(text, "## 事实待核").split("\n")
            if line.strip().startswith("- ")]


def open_fact_items(text: str) -> list[str]:
    """还没销掉的待核事实条目（既没标 [x]，也没标 [不适用]）。"""
    return [item for item in fact_items(text)
            if not item.startswith(FACT_DONE)
            and not item.startswith(FACT_NA)]


def naive_fact_items(text: str) -> list[str]:
    """标了「不适用」的待核事实条目。"""
    return [item for item in fact_items(text)
            if item.startswith(FACT_NA)]


def index_table() -> tuple[list[str], dict[Path, dict[str, str]]]:
    """进度表的表头与各行内容，按列名取值（不靠位置猜）。

    返回 ``(列名列表, {记录路径: {列名: 值}})``。
    """
    text = (REVIEW_ROOT / "INDEX.md").read_text(encoding="utf-8")
    columns: list[str] = []
    rows: dict[Path, dict[str, str]] = {}
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if cells and cells[0] == "记录":
            columns = cells
            continue
        match = INDEX_ROW_RE.match(stripped)
        if not match:
            continue
        assert columns, "review/INDEX.md 里找不到表头"
        assert len(cells) == len(columns), (
            f"索引行的列数与表头对不上：{stripped}")
        # cells[0] 是记录链接，与表头第一列「记录」一一对应。
        rows[(REVIEW_ROOT / match.group(2)).resolve()] = dict(zip(columns, cells))
    assert columns, "review/INDEX.md 里找不到表头"
    return columns, rows


def git(*args: str, extra_env: dict[str, str] | None = None) -> str:
    """Run git and return its stdout, decoded as UTF-8.

    The encoding is pinned on purpose: ``text=True`` follows the machine
    locale, and a runner with a POSIX locale would mangle the Chinese
    paths this file is about.  ``extra_env`` lets a caller reproduce a
    different machine's git configuration.
    """
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    result = subprocess.run(["git", *args], cwd=REPO_ROOT, env=env,
                            capture_output=True, encoding="utf-8",
                            errors="replace")
    return result.stdout


def history_is_shallow() -> bool:
    """Whether this checkout can see the whole commit history.

    A shallow clone (``git clone --depth 1``, which is what
    ``actions/checkout`` does by default) only carries the tip commit, so
    ``git log --all`` cannot show the merge commits of articles that were
    merged earlier.  Without the history, the check below cannot make a
    truthful verdict -- it must be skipped, not failed.
    """
    shallow = REPO_ROOT / ".git" / "shallow"
    if shallow.exists():
        return True
    result = subprocess.run(["git", "rev-parse", "--is-shallow-repository"],
                            cwd=REPO_ROOT, capture_output=True, text=True)
    return result.stdout.strip() == "true"


def merged_commit_for(slug: str) -> list[str]:
    """Commits whose subject is exactly ``docs(review): <slug>``."""
    out = git("log", "--format=%H%x00%s", "--all")
    shas = []
    for line in out.split("\n"):
        if "\x00" not in line:
            continue
        sha, subject = line.split("\x00", 1)
        if subject.strip() == f"docs(review): {slug}":
            shas.append(sha)
    return shas


#: 两轮搬家的表，按时间从早到晚排 —— 后一轮的「旧路径」正是前一轮的「新路径」。
MIGRATION_MOVES_FILES = (
    "data/migration/migration-moves-2026-11-17.json",
    "data/migration/migration-moves.json",
    # PostgreSQL 合集重排（2026-12-04，8 个系列 → 20 个系列）
    "data/migration/postgresql-track-moves.json",
)


def _migration_ancestors() -> dict[str, list[str]]:
    """新路径 → 它之前叫过的那些路径。

    两轮搬家接成一条链：2026-11-17 那一轮（`cluster/` → `distributed/`）
    和 2026-11-26 那一轮（`distributed/foundations/` → `distributed/L1-foundations/`）。
    一篇文章可能搬了两次 —— 它先叫 A，再叫 B，最后叫 C。查 C 的历史，
    A 和 B 都得认。
    """
    forward: dict[str, str] = {}
    for name in MIGRATION_MOVES_FILES:
        path = REPO_ROOT / name
        if not path.is_file():
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        # 新一轮迁移给的是 docs 相对的「旧路径 → 新路径」；前两轮给的是
        # 「文章 → 它搬到的位置」。两种形态都认。
        pairs = data.get("renames") or data["articles"]
        for old, new in pairs.items():
            if new:
                forward[old] = new
    reverse: dict[str, list[str]] = {}
    for old, new in forward.items():
        reverse.setdefault(new, []).append(old)
    return reverse


def historical_source_paths(source: str) -> set[str]:
    """一篇文章在目录迁移**之前**的路径（没有搬过家就是空集）。

    「已合入」的证据是**当时的提交**——提交改的是旧路径。目录重排把
    文章搬了家之后，提交里的路径并不会跟着变：只认新路径，就会把
    「文章搬了家」误判成「合入记录是假的」。所以核对时新旧路径都认，
    而且两轮搬家的旧路径都认 —— 一篇文章搬了两次，它有过两个旧名字。
    """
    if not source.startswith("docs/"):
        return set()
    reverse = _migration_ancestors()
    out: set[str] = set()
    seen: set[str] = set()
    stack = [source[len("docs/"):]]
    while stack:
        node = stack.pop()
        for old in reverse.get(node, []):
            if old in seen:
                continue
            seen.add(old)
            out.add("docs/" + old)
            stack.append(old)
    return out


def accepted_source_paths(source: str) -> set[str]:
    """一篇原文在提交里可能以哪些路径出现。"""
    return {source} | historical_source_paths(source)


def changed_paths(sha: str, *, extra_env: dict[str, str] | None = None) -> list[str]:
    """The raw paths a commit touched.

    ``git show --name-only`` C-quotes non-ASCII pathnames unless
    ``core.quotePath`` is false -- and that setting lives in the
    machine's git config: a developer often has it off, a CI runner
    keeps the default (true).  The same commit then reports
    ``docs/source-tracks/distributed/L1-foundations/分布式一致性协议.md`` on one machine and
    ``"docs/source-tracks/distributed/L1-foundations/\\350\\276\\205..."`` on the other, so comparing the
    record's path against that output matches on one machine and not on
    the other.  ``-z`` pins the output to raw bytes with NUL separators,
    independent of any git configuration.
    """
    out = git("show", "--name-only", "--pretty=format:", "-z", sha,
              extra_env=extra_env)
    return [p for p in out.split("\0") if p]


def test_records_live_under_the_articles_own_pillar():
    """记录必须放在原文所属的支柱目录下。

    审校范围从四支柱扩到全树之后，「范围不扩散」这条约束换了个形式：
    不再是「柱子得在白名单里」，而是「记录必须跟着原文的目录走」——
    拿到一份记录，顺着目录就知道它对应 `docs/` 下哪个位置。
    """
    for path in record_files():
        rel = path.relative_to(REVIEW_ROOT)
        pillar = rel.parts[0]
        assert (DOCS_ROOT / pillar).is_dir(), f"{rel} 的支柱目录在 docs/ 下不存在"
        source = parse_record(path)["source"]
        assert source.startswith(f"docs/{pillar}/"), (
            f"{rel} 的原文 {source} 不在自己的支柱目录下")


def test_record_has_all_template_sections():
    for path in record_files():
        text = path.read_text(encoding="utf-8")
        for section in TEMPLATE_SECTIONS:
            assert section in text, f"{path.name} 缺少小节 {section}"


def test_record_source_file_exists():
    for path in record_files():
        info = parse_record(path)
        assert info["source"], f"{path.name} 没写原文路径"
        source = REPO_ROOT / info["source"]
        assert source.exists(), f"{path.name} 的原文不存在: {info['source']}"


def test_index_matches_record_directory():
    index = REVIEW_ROOT / "INDEX.md"
    assert index.exists(), "缺少 review/INDEX.md"
    listed = set()
    for line in index.read_text(encoding="utf-8").split("\n"):
        match = INDEX_ROW_RE.match(line.strip())
        if not match:
            continue
        listed.add((REVIEW_ROOT / match.group(2)).resolve())
    on_disk = {p.resolve() for p in record_files()}
    assert listed == on_disk, (
        f"索引与记录不一致：索引多 {sorted(str(p) for p in listed - on_disk)}，"
        f"索引缺 {sorted(str(p) for p in on_disk - listed)}"
    )


def test_record_status_is_valid():
    for path in record_files():
        info = parse_record(path)
        assert info["status"] in STATES, f"{path.name} 的状态非法: {info['status']}"


def test_merged_record_has_a_matching_commit():
    if history_is_shallow():
        pytest.skip("浅克隆看不到历史，跳过「已合入提交」检查")
    for path in record_files():
        info = parse_record(path)
        if info["status"] != "已合入":
            continue
        slug = path.stem
        shas = merged_commit_for(slug)
        assert shas, f"{slug} 标了已合入，但没有 docs(review): {slug} 提交"
        touched = False
        accepted = accepted_source_paths(info["source"])
        for sha in shas:
            if accepted & set(changed_paths(sha)):
                touched = True
        assert touched, f"{slug} 的合入提交没有改动 {info['source']}"


def test_merged_record_has_no_open_facts():
    """已合入的记录不能还留着「与本次改动相关」的未核事实。

    三种写法算销掉：
    - ``- [x] ...``   已核实，依据写在条目里
    - ``- [不适用] ...`` 该事实涉及的正文本次没改，原文保留，不构成合入阻塞
    - 空段落          没有待核事实

    仍算未销掉的是普通的 ``- ...`` 条目。
    """
    for path in record_files():
        info = parse_record(path)
        if info["status"] != "已合入":
            continue
        text = path.read_text(encoding="utf-8")
        open_items = open_fact_items(text)
        assert not open_items, f"{path.name} 仍留着未核实的待核事实: {open_items}"


def test_docs_tree_has_no_review_leakage():
    """docs/ 会被发布成站点文章，审校记录绝不能漏进去。"""
    offenders = [p for p in DOCS_ROOT.rglob("*")
                 if p.is_dir() and p.name in ("review", "reviews")]
    assert not offenders, f"docs/ 下出现了审校目录: {offenders}"
    records = [p for p in DOCS_ROOT.rglob("*.md")
               if p.name.startswith("审校") or "审校记录" in p.name]
    assert not records, f"docs/ 下出现了审校记录: {records}"


def has_git_conflict_block(text: str) -> bool:
    """文本里有没有一整块 Git 冲突标记。

    三个标记齐了才算——单看一行 ``=======`` 会误伤 Markdown 的
    setext 标题下划线（标题下面一行 ``=======`` 那是 H1）。

    这是单元级的判据，供上面那条守卫用。
    """
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if not line.startswith("<<<<<<< "):
            continue
        for j in range(i + 1, len(lines)):
            if lines[j].startswith(">>>>>>> "):
                if any(l == "=======" for l in lines[i + 1:j]):
                    return True
                break
    return False


def test_docs_tree_has_no_git_conflict_markers():
    """docs/ 会被发布成站点文章，Git 冲突标记绝不能留在里面。

    冲突标记是**工作目录的残留**：合并没解干净就提交了，标记跟着进
    仓库，再被 sync-hexo.py 原样发布到线上——读者看到的是一段
    ``<<<<<<< HEAD`` 和两份重复的代码。

    真有一篇：``docs/source-tracks/linux/L3-kernel-internals/`` 下那篇
    指北，两处冲突块从一次旧合并起就一直留在文件里，别的合集都没有。

    只查 ``docs/``——``source/_posts/`` 是 sync-hexo.py 生成出来的产物、
    被 gitignore 掉了，守卫断言的必须是**入库的事实**。
    """
    offenders = [p.relative_to(REPO_ROOT).as_posix()
                 for p in sorted(DOCS_ROOT.rglob("*.md"))
                 if has_git_conflict_block(
                     p.read_text(encoding="utf-8", errors="replace"))]
    assert not offenders, f"docs/ 下有文件留着 Git 冲突标记: {offenders}"


def _naive_changed_paths(sha: str, *, extra_env: dict[str, str] | None = None) -> list[str]:
    """The pre-fix way of reading a commit's paths: no ``-z``.

    Kept here so the guard can prove the hazard is real instead of only
    asserting the happy path.
    """
    out = git("show", "--name-only", "--pretty=format:", sha, extra_env=extra_env)
    return [line for line in out.split("\n") if line]


def _chinese_records_with_a_merge_commit() -> list[Path]:
    """中文路径、且已经有合入提交的记录。

    只挑「有合入提交」的：这条守卫验的是「从提交里读路径」这一步，
    还没合入的记录没有提交可比，混进来只会让守卫误报。
    """
    return [p for p in record_files()
            if not p.stem.isascii() and parse_record(p)["source"]
            and merged_commit_for(p.stem)]


def test_changed_paths_are_raw_even_when_git_quotes_non_ascii_paths():
    """单元：取「提交改了哪些文件」不能受 git 的路径转义影响。

    ``git show --name-only`` 默认把非 ASCII 路径 C 转义成
    ``"docs/source-tracks/distributed/L1-foundations/\\350\\276\\205..."``，除非 ``core.quotePath`` 是 false。
    那是**每台机器自己的** git 配置：开发机常关掉，CI runner 保持默认。
    两边对同一个提交给出的文本不同，路径比对必然一边成一边败。

    所有「中文路径 + 已合入」的记录都过一遍——只查第一条的话，
    新增一条记录就可能挑到另一条，覆盖面看着变宽、实际没变。
    """
    chinese = _chinese_records_with_a_merge_commit()
    assert chinese, "没有带中文路径且已合入的记录，测不到路径转义这个坑"
    for record in chinese:
        info = parse_record(record)
        accepted = accepted_source_paths(info["source"])
        for sha in merged_commit_for(record.stem):
            paths = changed_paths(sha, extra_env=CI_LIKE_GIT_ENV)
            assert accepted & set(paths), (
                f"{info['source']} 不在提交的改动列表里：{paths}")


def test_the_ci_like_git_environment_really_breaks_the_naive_path_reading():
    """单元：CI 样的 git 环境确实会让「不带 -z 的路径读取」失败。

    没有这一条，上面那条守卫可能是**空转**的：如果这个环境其实并不
    转义路径，那么 ``changed_paths`` 改不改都一样，守卫就成了永远绿
    的摆设——这正是「守卫从被测代码取阈值」之外的另一种自证。
    """
    record = _chinese_records_with_a_merge_commit()[0]
    info = parse_record(record)
    sha = merged_commit_for(record.stem)[0]
    naive = _naive_changed_paths(sha, extra_env=CI_LIKE_GIT_ENV)
    accepted = accepted_source_paths(info["source"])
    assert not (accepted & set(naive)), (
        "CI 样的 git 环境没有转义非 ASCII 路径，上一条守卫测不到东西")
    raw = changed_paths(sha, extra_env=CI_LIKE_GIT_ENV)
    assert accepted & set(raw), (
        f"{info['source']} 不在带 -z 的改动列表里：{raw}")


def test_readme_documents_the_fact_markers_the_contract_enforces():
    """单元：README 得写明契约认得的那几种标记。

    README 是审校的人照着写的规范，契约测试是机器照着判的。两边各说
    一套时，人照规范写出来的记录反而过不了自己的测试。
    """
    readme = (REVIEW_ROOT / "README.md").read_text(encoding="utf-8")
    for marker in (FACT_DONE, FACT_NA):
        assert marker in readme, f"README 里没写明事实待核的标记 {marker!r}"


def test_fact_items_survive_a_subheading_inside_the_section():
    """单元：事实待核段落里出现三级标题时，后面的条目不能被漏掉。

    截段落时按 ``split("##")`` 的话，``###`` 会被当成二级标题的起点，
    挂在它下面的未销掉条目就整段消失——契约测试「看不见问题」比报错
    更糟。
    """
    text = (
        "# 标题\n\n"
        "## 事实待核\n\n"
        "- [x] 已核实\n\n"
        "### 补充说明\n\n"
        "- 还没销掉的条目\n\n"
        "## 下一节\n\n"
        "- 不该被算进来的条目\n"
    )
    items = fact_items(text)
    assert "- 还没销掉的条目" in items, "三级标题后面的条目被漏掉了"
    assert "- 不该被算进来的条目" not in items, "跨小节的条目被算进来了"


def test_index_counts_match_the_records():
    """进度表里的「待确认」必须等于记录里真没销掉的条目数。

    进度表是给人看进度的，数字跟记录对不上就是在骗人。已合入的记录
    「待确认」必须是 0；标了「不适用」的条目单列一栏——事实本身还没
    核实，但本次改动没碰它，不该混进「待确认」里卡住合并。
    """
    columns, rows = index_table()
    assert "待确认" in columns, "进度表少了「待确认」列"
    assert "不阻塞" in columns, "进度表少了「不阻塞」列"
    for path in record_files():
        info = parse_record(path)
        text = path.read_text(encoding="utf-8")
        open_items = open_fact_items(text)
        naive_items = naive_fact_items(text)
        row = rows[path.resolve()]
        assert row["待确认"] == str(len(open_items)), (
            f"{path.name} 的待确认数对不上：索引写 {row['待确认']}，"
            f"记录里真没销掉的有 {len(open_items)} 条")
        assert row["不阻塞"] == str(len(naive_items)), (
            f"{path.name} 的「不适用」数对不上：索引写 {row['不阻塞']}，"
            f"记录里有 {len(naive_items)} 条")
        if info["status"] == "已合入":
            assert not open_items, (
                f"{path.name} 标了已合入，却还有 {len(open_items)} 条没销掉")


def count_warn_signals(report: dict) -> int:
    """检查器报告里 warn 级信号的条数。

    info 级（STR-*/MET-* 那些结构提示）不计入——进度表里的「信号」
    列记的是 warn。把结构提示混进来，这一列就换了口径，两种数字
    摆在一起没法比。
    """
    return sum(1 for s in report.get("signals", []) if s.get("severity") == "warn")


def run_checker(source: str) -> dict:
    """对单个文件跑一遍检查器，返回它那一篇的报告。"""
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "tools" / "review-check.py"), source, "--json"],
        cwd=REPO_ROOT, capture_output=True, encoding="utf-8", errors="replace")
    assert result.returncode == 0, result.stdout + result.stderr
    docs = json.loads(result.stdout)["docs"]
    assert len(docs) == 1, f"{source} 应当只产出一份报告，实得 {len(docs)}"
    return docs[0]


def test_count_warn_signals_ignores_info_level_signals():
    """单元：「信号」列只数 warn，info 级结构提示不算。"""
    report = {"signals": [
        {"rule": "AIF-03", "severity": "warn"},
        {"rule": "AIF-05", "severity": "warn"},
        {"rule": "STR-01", "severity": "info"},
        {"rule": "STR-02", "severity": "info"},
        {"rule": "MET-01", "severity": "info"},
    ]}
    assert count_warn_signals(report) == 2
    assert count_warn_signals({"signals": []}) == 0
    assert count_warn_signals({}) == 0
    # 级别缺失的条目不能被当成 warn 算进去
    assert count_warn_signals({"signals": [{"rule": "X"}]}) == 0


def test_index_signal_counts_match_the_checker():
    """集成：索引里的「信号」列必须是检查器实跑出来的 warn 条数。

    「信号」这一列是手写的。别的列（待确认、不阻塞）都有测试盯着，
    只有它没人管——改一篇正文、写错一个数字，进度表就在骗人，
    而且是那种没人会去核对的骗人。

    正文在系列 B 被改过之后，这一列必须跟着改：信号数变了，
    索引不跟着变，就说明进度表记的不是这篇的现状。
    """
    columns, rows = index_table()
    assert "信号" in columns, "进度表少了「信号」列"
    for path in record_files():
        source = parse_record(path)["source"]
        actual = count_warn_signals(run_checker(source))
        row = rows[path.resolve()]
        assert row["信号"] == str(actual), (
            f"{path.name} 的信号数对不上：索引写 {row['信号']}，"
            f"检查器实跑 {actual} 条（{source}）")


def scope_bucket_table() -> dict[str, int]:
    """范围文档「五个桶」表里的 篇数，形如 ``{'1 非内容': 99, ...}``。"""
    text = SCOPE_DOC.read_text(encoding="utf-8")
    section = text.split("## 五个桶", 1)[1].split("## ", 1)[0]
    counts: dict[str, int] = {}
    for line in section.split("\n"):
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 3:
            continue
        label, count = cells[0], cells[2]
        if re.match(r"^\d\s", label) and count.isdigit():
            counts[label] = int(count)
    return counts


def scope_bucket_sections() -> dict[str, tuple[int, list[str]]]:
    """范围文档里每个 ``### 桶 N`` 小节 → (标题写的篇数, 该桶列出的路径)。"""
    text = SCOPE_DOC.read_text(encoding="utf-8")
    sections: dict[str, tuple[int, list[str]]] = {}
    for match in re.finditer(
            r"^### (桶 \d+ [^（(\n]+)[（(](\d+) 篇[）)]\n(.*?)(?=^### |\Z)",
            text, re.M | re.S):
        label = match.group(1)[len("桶 "):]
        paths = re.findall(r"^- `(docs/[^`]+)`$", match.group(3), re.M)
        sections[label] = (int(match.group(2)), paths)
    return sections


def test_index_excluded_count_matches_the_scope_list():
    """索引里写的「共 N 篇已排除」必须等于范围文档排除清单的实际条数。

    这个数字是对外的承诺——它决定审校工作量有多大。桶 4（转载稿）单独
    拆出来那年，桶 3 少了 9 篇、桶 4 多了 17 篇，净变化是 +8；索引却按
    「旧数 + 17」写了下来，和真实的排除数差了 9。
    """
    index = (REVIEW_ROOT / "INDEX.md").read_text(encoding="utf-8")
    match = re.search(r"共\s*(\d+)\s*篇已排除", index)
    assert match, "review/INDEX.md 里找不到「共 N 篇已排除」这句话"
    stated = int(match.group(1))
    actual = len(excluded_paths())
    assert stated == actual, (
        f"索引说共 {stated} 篇已排除，范围文档的排除清单里实际有 {actual} 条")


def test_scope_bucket_counts_are_self_consistent():
    """范围文档的桶数必须自洽。

    同一件事在三个地方各写了一遍：桶表里的「篇数」、每个 ``### 桶 N``
    小节标题里的「（N 篇）」、以及该小节里实际列出的路径条数。任何一处
    对不上，「审校范围是 418 篇」这个结论就不可信了。
    """
    table = scope_bucket_table()
    sections = scope_bucket_sections()
    assert table, "范围文档里读不到「五个桶」表"
    assert sections, "范围文档里读不到桶小节"

    excluded_total = 0
    for label, count in table.items():
        if label.startswith("5 "):
            # 桶 5 是「全集减排除清单」，没有自己的小节，条目是算出来的。
            continue
        assert label in sections, f"桶表里的「{label}」在正文里没有对应小节"
        heading_count, paths = sections[label]
        assert heading_count == count, (
            f"桶「{label}」标题写 {heading_count} 篇，桶表写 {count} 篇")
        assert len(paths) == count, (
            f"桶「{label}」标题写 {count} 篇，小节里实际列了 {len(paths)} 条")
        excluded_total += count

    assert excluded_total == len(excluded_paths()), (
        f"五个桶相加 {excluded_total}，排除清单里实际有 {len(excluded_paths())} 条")

    technical = table.get("5 技术文章")
    assert technical is not None, "桶表里找不到「5 技术文章」"
    # 全树总数从文件系统数出来，不写死：docs/ 下增删一篇文章（合并两篇
    # 同标题的、删掉一篇重复的），范围文档就得跟着更新——写死 621 的话，
    # 真相会漂在测试里，下次有人照着旧数字改文档就对不上了。
    actual_total = sum(1 for _ in DOCS_ROOT.rglob("*.md"))
    assert excluded_total + technical == actual_total, (
        f"五桶 {excluded_total} + 技术文章 {technical} = "
        f"{excluded_total + technical}，不是全树 {actual_total} 篇")

    prose = SCOPE_DOC.read_text(encoding="utf-8")
    work = re.search(r"审校工作面\s*=\s*(\d+)\s*篇", prose)
    assert work, "范围文档里找不到「审校工作面 = N 篇」这句话"
    assert int(work.group(1)) == technical, (
        f"范围文档说审校工作面 {work.group(1)} 篇，桶表里的技术文章是 {technical} 篇")

    index = (REVIEW_ROOT / "INDEX.md").read_text(encoding="utf-8")
    stated = re.search(r"面向读者的技术文章\*\*（(\d+) 篇）", index)
    assert stated, "review/INDEX.md 里找不到「面向读者的技术文章（N 篇）」"
    assert int(stated.group(1)) == technical, (
        f"索引说技术文章 {stated.group(1)} 篇，桶表里是 {technical} 篇")


# --- 逐合集分布表 ----------------------------------------------------------

# 「内容库首页」是 docs/source-tracks/_index.md 在表里的名字——它不是一条
# 合集，是合集树本身。
TRACK_HOME = "内容库首页"

# 表里四个桶列，顺序就是桶 1..桶 4。
TRACK_TABLE_BUCKET_COLUMNS = ("非内容", "速查操作", "非技术", "转载")


def scope_track_table() -> dict[str, dict[str, int]]:
    """范围文档「逐合集分布」表 → {合集: {列名: 数}}。"""
    text = SCOPE_DOC.read_text(encoding="utf-8")
    section = text.split("## 逐合集分布", 1)[1].split("\n## ", 1)[0]
    columns = (["总数"] + list(TRACK_TABLE_BUCKET_COLUMNS)
               + ["技术文章", "warn", "DEP-00"])
    out: dict[str, dict[str, int]] = {}
    for line in section.split("\n"):
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) != len(columns) + 1:
            continue
        name = cells[0].replace("**", "")
        if name in ("合集", "---"):
            continue
        out[name] = {col: int(value.replace(",", "").replace("**", ""))
                      for col, value in zip(columns, cells[1:])}
    return out


def docs_by_track() -> dict[str, list[str]]:
    """docs/ 全树按合集归类（仓库相对路径）。"""
    out: dict[str, list[str]] = {}
    for path in sorted(DOCS_ROOT.rglob("*.md")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        parts = rel.split("/")
        if len(parts) >= 3 and parts[1] == "source-tracks":
            name = TRACK_HOME if parts[2] == "_index.md" else parts[2]
        elif len(parts) >= 2:
            name = parts[1]
        else:
            name = "（其它）"
        out.setdefault(name, []).append(rel)
    return out


@pytest.fixture(scope="session")
def checker_reports() -> dict[str, dict]:
    """检查器对 docs/ 全树的报告：source → 报告。跑一次，全会话复用。"""
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "tools" / "review-check.py"),
         "docs", "--json"],
        cwd=REPO_ROOT, capture_output=True, encoding="utf-8", errors="replace")
    assert result.returncode == 0, result.stdout + result.stderr
    return {d["source"]: d for d in json.loads(result.stdout)["docs"]}


def test_scope_track_distribution_matches_reality(checker_reports):
    """「逐合集分布」表的每一列都必须能重算出来。

    这张表记的是审校工作量：每个合集有多少篇非内容、多少篇要复审、
    有多少条 warn、几篇还没写够深度。**这些列没人盯着**——桶数有契约
    测试管，它没有——于是它可以悄悄过期：正文改一篇、目录搬一次，
    表里的数就还是旧的，而读起来照样通顺。

    真发生过一次：``88880c22`` 给十三个系列目录页各加了一张
    「这一段分几块」的表，postgresql 的 DEP-00 少一篇、warn 少一条，
    表里的数从此是旧的，没有任何测试会红。
    """
    table = scope_track_table()
    assert table, "范围文档里读不到「逐合集分布」表"
    assert "合计" in table, "「逐合集分布」表没有合计行"
    rows = {name: row for name, row in table.items() if name != "合计"}

    by_track = docs_by_track()
    assert set(rows) == set(by_track), (
        "表里的合集和 docs/ 下的合集对不上：表里多出 %s，docs/ 里多出 %s"
        % (sorted(set(rows) - set(by_track)), sorted(set(by_track) - set(rows))))

    sections = scope_bucket_sections()
    bucket_paths = {}
    for i, col in enumerate(TRACK_TABLE_BUCKET_COLUMNS, start=1):
        label = next((l for l in sections if l.startswith("%d " % i)), None)
        assert label is not None, f"范围文档里找不到桶 {i} 的小节"
        bucket_paths[col] = set(sections[label][1])

    for track, row in rows.items():
        rels = by_track[track]
        assert row["总数"] == len(rels), (
            f"{track} 的总数对不上：表写 {row['总数']}，docs/ 下实际 {len(rels)} 篇")
        for col in TRACK_TABLE_BUCKET_COLUMNS:
            actual = sum(1 for r in rels if r in bucket_paths[col])
            assert row[col] == actual, (
                f"{track} 的「{col}」对不上：表写 {row[col]}，实际 {actual} 篇")
        tech = len(rels) - sum(row[c] for c in TRACK_TABLE_BUCKET_COLUMNS)
        assert row["技术文章"] == tech, (
            f"{track} 的技术文章对不上：表写 {row['技术文章']}，"
            f"总数减四个桶是 {tech}")
        warn = sum(count_warn_signals(checker_reports[r]) for r in rels)
        assert row["warn"] == warn, (
            f"{track} 的 warn 数对不上：表写 {row['warn']}，检查器实跑 {warn} 条")
        dep0 = sum(1 for r in rels
                   if checker_reports[r].get("depth", {}).get("DEP-00", 0))
        assert row["DEP-00"] == dep0, (
            f"{track} 的 DEP-00 对不上：表写 {row['DEP-00']}，检查器实跑 {dep0} 篇")

    for col, value in table["合计"].items():
        actual = sum(row[col] for row in rows.values())
        assert value == actual, (
            f"合计行的「{col}」对不上：表写 {value}，各合集相加 {actual}")


def test_scope_exclusion_list_points_at_existing_files():
    """排除清单里的路径必须真实存在——清单悬空了，范围就说不清。"""
    assert SCOPE_DOC.exists(), f"缺少范围分类文档 {SCOPE_DOC}"
    for rel in sorted(excluded_paths()):
        assert (REPO_ROOT / rel).exists(), f"排除清单里的路径不存在: {rel}"


def test_mechanical_non_articles_are_all_excluded():
    """机械判据认出的非内容必须都在排除清单里。

    新增支柱、新目录页进来时，这条测试会提醒把它加进排除清单，
    免得把站点导航页也按技术深度五要素去审。
    """
    excluded = excluded_paths()
    missing = [p.relative_to(REPO_ROOT).as_posix()
               for p in sorted(DOCS_ROOT.rglob("*.md"))
               if mechanically_non_article(p)
               and p.relative_to(REPO_ROOT).as_posix() not in excluded]
    assert not missing, f"机械判据认出的非内容没进排除清单: {missing}"


def test_reviewed_articles_are_inside_the_review_scope():
    """审校记录的原文不许落在排除清单里——非内容不按五要素审。"""
    excluded = excluded_paths()
    for path in record_files():
        source = parse_record(path)["source"]
        assert source not in excluded, (
            f"{path.name} 的原文 {source} 在排除清单里，不是面向读者的技术文章")


def test_contract_file_passes_in_a_ci_like_git_environment():
    """集成：把整套契约检查放进「像 CI runner 一样」的 git 环境里再跑一遍。

    CI runner 没有开发者的全局 git 配置，core.quotePath 取默认 true；
    开发机常常关掉它。这条测试把两者拉平：契约检查在 CI 样的环境里
    也必须全绿。否则就是「本地绿、CI 红」，而 CI 红了没人看得到原因。
    """
    if os.environ.get(CHILD_MARKER) == "1":
        pytest.skip("子进程里不再递归跑这份契约")
    env = os.environ.copy()
    env[CHILD_MARKER] = "1"
    env.update(CI_LIKE_GIT_ENV)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_review_records.py", "-q"],
        cwd=REPO_ROOT, capture_output=True, encoding="utf-8", errors="replace",
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr


# --- README 与检查器不许各说一套 ----------------------------------------


def load_checker():
    """Import tools/review-check.py as a module (it is a script, not a package)."""
    spec = importlib.util.spec_from_file_location(
        "review_check", REPO_ROOT / "tools" / "review-check.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["review_check"] = module
    spec.loader.exec_module(module)
    return module


# README 的图示阈值表里，每一行对应检查器的一个常量。
# (规则编号, 行内关键词, 常量名)
README_FIG_ROWS = (
    ("FIG-01", "框数", "MERMAID_MAX_NODES"),
    ("FIG-01", "步数", "MERMAID_MAX_PATH"),
    ("FIG-01", "支线", "MERMAID_MAX_FANOUT"),
    ("FIG-01", "mindmap", "MERMAID_MAX_MINDMAP_LINES"),
    ("FIG-02", "离图的距离", "FIGURE_REF_MAX_DISTANCE"),
)


def readme_figure_thresholds() -> dict[str, int]:
    """README 阈值表 → {常量名: 阈值}。"""
    text = (REVIEW_ROOT / "README.md").read_text(encoding="utf-8")
    found: dict[str, int] = {}
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped.startswith("| `FIG-"):
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if len(cells) < 3:
            continue
        rule, metric, threshold = cells[0], cells[1], cells[2]
        match = re.search(r"超过\s*(\d+)", threshold)
        assert match, f"阈值列没写清数字：{stripped}"
        for want_rule, keyword, const in README_FIG_ROWS:
            if rule == f"`{want_rule}`" and keyword in metric:
                assert const not in found, f"{const} 在 README 里出现了两次"
                found[const] = int(match.group(1))
    return found


def test_readme_figure_thresholds_match_the_checker():
    """单元：README 写的图示阈值必须等于检查器里的常量。

    两边各说一套时，审校的人按 README 判断「15 个框算多」，
    检查器却按另一个数报信号——同一篇文章，两套结论。
    """
    module = load_checker()
    stated = readme_figure_thresholds()
    for _, _, const in README_FIG_ROWS:
        assert const in stated, f"README 阈值表里找不到 {const} 那一行"
        actual = getattr(module, const)
        assert stated[const] == actual, (
            f"{const} 漂移了：README 写 {stated[const]}，检查器是 {actual}")
    # 反过来：检查器里改出一个新阈值，README 没跟上也要报出来
    assert len(stated) == len(README_FIG_ROWS), (
        f"README 阈值表只认出 {len(stated)} 行，应有 {len(README_FIG_ROWS)} 行")


def test_readme_documents_the_readability_dimensions():
    """单元：README 得写明趣味性、布局、可读、简洁这四条要求。

    这四条机械上判不了，全靠人。规范里不写，审校时就没有依据——
    「读起来闷」不是一个可以提给作者的意见。
    """
    readme = (REVIEW_ROOT / "README.md").read_text(encoding="utf-8")
    assert "## 可读性、布局与图表" in readme, "README 少了「可读性、布局与图表」一节"
    for keyword in ("有趣", "布局合理", "可读", "简洁"):
        assert keyword in readme, f"README 没写明「{keyword}」这条要求"
    # 问题类别：审校记录里的「优先修改」条目要靠它归类
    for category in ("结构", "表达", "事实", "图表", "可读性"):
        assert category in readme, f"README 的问题类别表里少了「{category}」"


#: 审校记录里必须有人写的三个字段。
#:
#: 「机器能判的不让人写」——但这三个机器判不了：读者是谁、这篇解决什么、
#: 全文靠什么串起来，都要人来答。它们空着，记录就只是一张空壳。
THESIS_FIELDS = ("目标读者", "一句话定位", "核心判断")


def record_field(path: Path, label: str) -> str:
    """取记录里 ``- <label>：`` 的值，跨行的续行也算。

    字段值可以折行（上一行以逗号结尾，下一行缩进接着写），只看单行
    会把续行丢掉——「读者是谁」恰恰经常写在第二行。
    """
    lines = path.read_text(encoding="utf-8").split("\n")
    prefix = f"- {label}："
    for index, line in enumerate(lines):
        if not line.strip().startswith(prefix):
            continue
        parts = [line.strip()[len(prefix):].strip()]
        for follow in lines[index + 1:]:
            stripped = follow.strip()
            if not stripped:
                break
            if follow.startswith((" ", "\t")) and not stripped.startswith(("- ", "#")):
                parts.append(stripped)
                continue
            break
        return " ".join(p for p in parts if p).strip()
    return ""


def test_records_state_their_thesis_and_reader():
    """单元：目标读者 / 一句话定位 / 核心判断不能空着。

    「主旨明确」这件事机器判不了（读者是人是机器判的），但**写没写**
    能判。空着就是没想清楚，而没想清楚的文章不该被标成「已合入」。
    """
    for path in record_files():
        for label in THESIS_FIELDS:
            value = record_field(path, label)
            assert value, (
                f"{path.name} 的「{label}」是空的——"
                f"先想清楚这篇写给谁、解决什么、靠什么串起来，再审")


def test_readme_documents_the_reader_friendly_requirements():
    """单元：README 得写明读者友好度的五项要求。

    审校是给人看的：读者多半第一次接触这个主题，文章得负责把他带过去。
    这五项要求不写进规范，审校时就没有依据，「读起来闷」「不知道该接着
    看什么」都不是可以提给作者的意见。
    """
    readme = (REVIEW_ROOT / "README.md").read_text(encoding="utf-8")
    assert "## 读者友好度" in readme, "README 少了「读者友好度」一节"
    for keyword in ("通俗易懂", "循序渐进", "引人入胜", "主旨明确", "引出下一篇"):
        assert keyword in readme, f"README 没写明「{keyword}」这条要求"
    # 「引出下一篇」靠系列目录页的章节表判定，规范里必须说清真相源
    assert "_index.md" in readme, (
        "README 没写明「下一篇」按哪张表判定（系列目录页的章节表）")


def test_readme_says_length_is_not_a_quality_proxy():
    """单元：README 必须写明「长度不是质量代理」。

    仓库里有一条 5000 字的篇幅守卫。守卫本身只管「短得没法读」，
    但它一旦被当成质量指标，就会逼着把速查表灌成深挖文——而实测数据
    （扩写批次的加粗密度反而更低、句长更自然）说明灌水不是 AI 味的来源。
    规范里不写清这一点，下一个人还会拿字数当质量。
    """
    readme = (REVIEW_ROOT / "README.md").read_text(encoding="utf-8")
    assert "长度不是质量代理" in readme, (
        "README 没写明「长度不是质量代理」——篇幅守卫只管下限，不判质量")


def test_problem_categories_include_guidance():
    """单元：问题类别里要有「引导」这一类。

    「读者读完不知道该接着看哪篇」原来塞在「可读性」里，于是它跟
    「排版好不好看」混在一起，审校时被当成美观问题而不是断链问题。
    单列一类，它才有自己的位置。
    """
    readme = (REVIEW_ROOT / "README.md").read_text(encoding="utf-8")
    assert "引导" in readme, "README 的问题类别表里少了「引导」"


def test_readme_aif_06_threshold_matches_the_checker():
    """单元：README 写的加粗密度阈值必须等于检查器里的常量。

    阈值是实测标定出来的，不是拍的。README 是人照着看的，检查器是机器
    照着判的——两边各说一套，同一篇文章就有两套结论。
    """
    module = load_checker()
    readme = (REVIEW_ROOT / "README.md").read_text(encoding="utf-8")
    stated = None
    for line in readme.split("\n"):
        stripped = line.strip()
        if not stripped.startswith("| `AIF-06`"):
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        match = re.search(r"超过\s*([\d.]+)", cells[2])
        assert match, f"阈值列没写清数字：{stripped}"
        stated = float(match.group(1))
        break
    assert stated is not None, "README 的阈值表里没有 AIF-06 那一行"
    assert stated == module.BOLD_PER_PARAGRAPH, (
        f"BOLD_PER_PARAGRAPH 漂移了：README 写 {stated}，"
        f"检查器是 {module.BOLD_PER_PARAGRAPH}")


def test_readme_states_the_tail_window():
    """单元：README 得写明「结尾窗口」是多少行。

    窗口宽度是作者判断「我的引出语算不算在结尾」时的依据。
    规范里不写，人就只能猜检查器到底看多远。
    """
    module = load_checker()
    readme = (REVIEW_ROOT / "README.md").read_text(encoding="utf-8")
    match = re.search(r"结尾最后\s*(\d+)\s*行", readme)
    assert match, "README 没写明「结尾窗口」是多少行"
    assert int(match.group(1)) == module.TAIL_LINES, (
        f"TAIL_LINES 漂移了：README 写 {match.group(1)}，"
        f"检查器是 {module.TAIL_LINES}")


# README 的「产出方式」阈值表里，每一行对应检查器的一个常量。
# (行内关键词, 常量名, 单位)
README_OUTPUT_ROWS = (
    ("同系列内用同一个骨架件的篇数占比", "SKELETON_MIN_RATIO", "ratio"),
    ("用同一个骨架件的最少篇数", "SKELETON_MIN_ARTICLES", "int"),
    ("判定「技术类」的源码锚点下限", "EVID_ANCHOR_MIN", "int"),
    ("带可核实事实的句子占比", "EVID_MIN_FACT_RATIO", "ratio"),
)


def readme_output_thresholds() -> dict[str, float]:
    """README「产出方式」阈值表 → {常量名: 阈值}。"""
    text = (REVIEW_ROOT / "README.md").read_text(encoding="utf-8")
    found: dict[str, float] = {}
    for line in text.split("\n"):
        stripped = line.strip()
        if not (stripped.startswith("| `SKELETON-01`")
                or stripped.startswith("| `EVID-01`")
                or stripped.startswith("| `PRAISE-01`")):
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if len(cells) < 3:
            continue
        metric, threshold = cells[1], cells[2]
        for keyword, const, unit in README_OUTPUT_ROWS:
            if keyword not in metric:
                continue
            assert const not in found, f"{const} 在 README 里出现了两次"
            if unit == "ratio":
                match = re.search(r"(\d+)%", threshold)
                assert match, f"百分比阈值没写清：{stripped}"
                found[const] = int(match.group(1)) / 100
            else:
                match = re.search(r"(\d+)", threshold)
                assert match, f"阈值没写清数字：{stripped}"
                found[const] = int(match.group(1))
    return found


def test_readme_output_thresholds_match_the_checker():
    """单元：README 写的产出方式阈值必须等于检查器里的常量。

    SKELETON 的 40%、EVID 的 12%、锚点的 10 处——这几条是实测标定出来的，
    不是拍的。README 是人照着看的，检查器是机器照着判的，
    两边各说一套，同一篇文章就有两套结论。
    """
    module = load_checker()
    stated = readme_output_thresholds()
    for _, const, _ in README_OUTPUT_ROWS:
        assert const in stated, f"README 阈值表里找不到 {const} 那一行"
        actual = getattr(module, const)
        assert stated[const] == actual, (
            f"{const} 漂移了：README 写 {stated[const]}，"
            f"检查器是 {actual}")


def test_readme_documents_the_output_way_signals():
    """单元：README 得写明这三条信号盯的是「产出方式」，不是字面。

    前六条 AIF 规则量的是字面特征，这三条量的是文章怎么长出来的。
    规范里不区分，人就会拿字面干净当结论——「它没报 AI 味信号」
    不等于「它不是模子」。
    """
    readme = (REVIEW_ROOT / "README.md").read_text(encoding="utf-8")
    for rule in ("SKELETON-01", "EVID-01", "PRAISE-01"):
        assert rule in readme, f"README 里没提到 {rule}"
    assert "产出方式" in readme, "README 没把三条信号归到「产出方式」名下"
    assert "换一副形状" in readme, (
        "README 没写「同一天写的第二篇起必须换一副形状」这条硬规矩")
