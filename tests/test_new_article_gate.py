"""门禁测试：2026-12-21 之后落笔的新文章，形状类信号必须为零。

为什么要有这道门
----------------
「信号」是提示，「门禁」是判决。AIF-03（超长段落）、AIF-06（加粗过饱和）、
SKELETON-01（同系列骨架复读）、EVID-01（证据密度不足）、PRAISE-01（赞美无据）
这五条，判的是**产出方式**，不是内容对错——老文章带着这些问题活了很多年，
补起来是另一笔工程债，硬性回溯只会让门禁变成人人喊假的噪声。

所以门禁只管新文章：**从某个日子之后第一次提交的文章，必须一次过。**
老文章豁免，新文章不容许「先这样，回头再改」。

怎么算「新文章」
----------------
用 git 的添加记录（``--diff-filter=A``）取首次落笔的日期，再用
``--follow`` 回溯内容本身的历史——文件被改名或搬过家时，内容的老账要算它的，
不然一次批量改名会把一堆老文章伪装成新文章混进门禁。

目录页（``_index.md`` / ``README.md``）不在门禁里：它们是索引不是文章，
``review/scope/2026-11-14-scope-classification.md`` 早就把它们排除在审校范围外。

边界条件
--------
* 浅克隆（``fetch-depth: 1``）时 git 没有历史，门禁**跳过**而不是失败——
  CI 的 site-guard 用 ``fetch-depth: 0``，本地开发也是全历史。
* 门禁日期写成常量，不是相对今天——相对今天会让门禁随日历漂移，
  半年后没人说得清哪批稿子该受管。
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOL = REPO_ROOT / "tools" / "review-check.py"
DOCS = REPO_ROOT / "docs"

#: 门禁生效日：这天之后第一次落笔的文章必须过。
GATE_START = "2026-12-21"

#: 参与门禁的信号。都是判「产出方式」的，不是判事实对错的。
GATED_RULES = (
    "AIF-03",      # 超长段落
    "AIF-06",      # 加粗过饱和
    "SKELETON-01",  # 同系列骨架复读
    "EVID-01",     # 证据密度不足
    "PRAISE-01",   # 赞美无据
)

#: 目录页不在审校范围内，也不进门禁。
INDEX_NAMES = ("_index.md", "README.md")


def load_tool():
    spec = importlib.util.spec_from_file_location("review_check_gate", TOOL)
    module = importlib.util.module_from_spec(spec)
    sys.modules["review_check_gate"] = module
    spec.loader.exec_module(module)
    return module


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        # ``core.quotePath=false``：中文路径原样输出，不转义成八进制，
        # 否则门禁拿到的是一串 ``\346\200\273``，文件根本打不开。
        ["git", "-c", "core.quotePath=false", *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        cwd=REPO_ROOT,
    )


def history_is_shallow() -> bool:
    """浅克隆没有历史，门禁查不出「谁是新文章」。"""
    out = git("rev-parse", "--is-shallow-repository")
    return out.stdout.strip() == "true"


def added_paths() -> dict[str, str]:
    """返回 {相对路径: 首次添加日期}。

    走全历史再在 Python 里比日期，不用 ``--since``——``--since=2026-12-21``
    这种只给日期的写法会被 git 按 UTC 当天零点解释，差几个小时就把当天的
    提交整批漏掉。日期在本地比，才是「哪天落笔」。
    """
    out = git("log", "--diff-filter=A", "--name-only",
              "--format=%x00%cd", "--date=short", "--", "docs")
    added: dict[str, str] = {}
    date = ""
    for line in out.stdout.split("\n"):
        if line.startswith("\x00"):
            date = line[1:].strip()
            continue
        path = line.strip()
        if not path or not date:
            continue
        added.setdefault(path, date)
    return added


def content_birth(path: str) -> str:
    """文件内容第一次出现的日期——改名搬家的老内容算它的老账。"""
    out = git("log", "--follow", "--diff-filter=A",
              "--format=%cd", "--date=short", "--", path)
    dates = [line.strip() for line in out.stdout.split("\n") if line.strip()]
    return min(dates) if dates else ""


def new_articles() -> list[Path]:
    """门禁管到的新文章清单。"""
    if history_is_shallow():
        return []
    result = []
    for rel, date in sorted(added_paths().items()):
        if date < GATE_START:
            continue
        if Path(rel).name in INDEX_NAMES:
            continue
        if not rel.endswith(".md"):
            continue  # 文章旁边的图片、SVG 等附件不是稿子，不进散文规则
        path = REPO_ROOT / rel
        if not path.exists():
            continue  # 已经删掉的稿子
        birth = content_birth(rel)
        if birth and birth < GATE_START:
            continue  # 改名或搬家过来的老文章
        result.append(path)
    return result


def test_the_gate_actually_has_files_to_check():
    """门禁不能空转——清单空了说明取数逻辑坏了。"""
    if history_is_shallow():
        return
    assert new_articles(), (
        f"{GATE_START} 之后应该还有新文章，门禁却一篇都没取到——"
        "git 取数或 --follow 回溯出问题了"
    )


def test_new_articles_pass_the_shape_gates():
    """新文章必须一次过：形状类信号为零。"""
    if history_is_shallow():
        return
    module = load_tool()
    offences = []
    for path in new_articles():
        doc = module.load_doc(path, docs_root=DOCS)
        module.check_doc(doc)
        for signal in doc.signals:
            if signal.rule not in GATED_RULES:
                continue
            offences.append(
                f"{path.relative_to(REPO_ROOT)}:{signal.line} "
                f"[{signal.rule}] {signal.detail}"
            )
    assert not offences, (
        "新文章没过形状门禁（老文章豁免，新文章不容许先这样）：\n"
        + "\n".join(offences)
    )


def test_gate_rules_are_all_registered():
    """门禁里列的信号，检查器得真的认——别写了个不存在的规则名守空门。"""
    source = TOOL.read_text(encoding="utf-8")
    missing = [r for r in GATED_RULES if f'"{r}"' not in source]
    assert not missing, f"门禁列了检查器不认的信号：{missing}"
