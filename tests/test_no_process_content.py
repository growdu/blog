"""过程内容守卫：文章里只留最终内容，不写编写过程与开发过程。

**背景**
------
2026-12-31：ceph 总入口文里留着「**进度**：16 章全部写完（01…16）」，
linux-kernel 总入口文留着「01、02、03、04、05 已写完……主线 30 章到此齐了」，
还有文章末尾的「下一章是 10 并发与锁（尚未写）」、空章节下的「待补充完善。」
读者要的是这条线讲了什么，不是作者写到了第几章。

**契约**（agent.md §4 规则 12）
--------
1. `docs/source-tracks/` 下的文章正文（围栏代码块之外）不许出现三类形状：
   编写进度、待补占位与未写内容预告、本仓库自己的内部件。
2. 守卫本身要会报警：每种形状塞进一段文本，检测函数必须报出来
   （否则它只是一段永远绿的代码）。
3. 技术义不许被误伤：「已写完的 WAL 日志」「全部写完 | write_event」
   「尚未写入目标库」「待写集合」「复制进度」「未完成的 fence」
   「源码里的 TODO 注释」都不是过程内容 —— 靠形状排除，不靠词表。
4. **豁免要被守住**：`platform-meta` 与 `blogging` 两个合集讲的就是本仓库
   自己，内部件名是它们的正题（目录级豁免）；`tests/test_*.py` 只逐文件豁免
   「讲别的项目、提它自己的测试文件」的文章，且被豁免的文件必须真的命中该形状。

**唯一不受本守卫约束的**是 H1 之后那张「编写人 / 编写内容 / 编写时间」表 ——
它是入库的编写记录（agent.md §5.1 第 3 条），本守卫的形状不覆盖它。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TRACKS = REPO / "docs" / "source-tracks"

# 讲的就是本仓库自己的两个合集：内部件名是它们的正题，不当过程内容。
INTERNAL_TRACKS = {"platform-meta", "blogging"}

# 逐文件豁免（相对 TRACKS）：讲别的项目时提它自己的测试文件是正当的。
EXEMPT_FILES = {
    Path("ai-stack/L2-repos/03_aiv从母稿到成片.md"): "讲的是 aiv 项目，`tests/test_seams.py` 是它自己的守卫",
}

# (正则, 说明, 用来验红的样例行)。按形状匹配，不按词。
SHAPES: list[tuple[str, str, str]] = [
    (r"\*\*进度\*\*", "正文的「进度」标签", "> **进度**：16 章全部写完（01、02）"),
    (r"[\d、~]+\s*已写完", "章节「已写完」的进度罗列", "> 01、02、03 已写完（架构与数据路径一站）；"),
    (r"\d+\s*章全部写完", "「N 章全部写完」", "16 章全部写完"),
    (r"尚未写(?![入字])", "「尚未写」（不含「尚未写入 / 尚未写字」）", "下一章是 10 并发与锁（尚未写）。"),
    (r"待补充完善", "「待补充完善」占位", "待补充完善。"),
    (r"待写。", "句末「待写」占位", "追踪器生命周期（`user/tracer.c`）待写。"),
    (r"\|\s*待补\s*\|", "表格里的「待补」列", "| L | 主题 | 文档数 | 我的深度 | 待补 |"),
    (r"\d+\s*篇必写", "「N 篇必写」的写作计划", "| L3 | 优化层 | 0 | ★ | **3 篇必写** |"),
    (r"data/learning-path\.json", "本仓库的数据文件", "> 每一站对应 `data/learning-path.json` 里的一条规则"),
    (r"tests/test_\w+\.py", "本仓库的测试文件", "站不能是空的（见仓库里的 `tests/test_learning_path.py`）"),
    (r"CI 会拦", "本仓库的 CI", "站不能是空的，那是 CI 会拦的事。"),
]

# 技术义的反例：这些必须一条都报不出来，否则守卫就是在误伤。
TECHNICAL_SAMPLES = [
    "把在线的已写完的WAL日志复制出来",
    "| `0` | 全部写完 | `write_event` 继续取下一条消息 |",
    "外部程序若尚未写入目标库就退出",
    "写完发现页又脏了，就把它退回「待写」集合",
    "把当前所有待写 WAL 一起刷掉",
    "复制的进度推进被安排在同一个临界区里",
    "等「已被调度但未完成」的 fence",
    "每写完一页就算一次进度",
    "/* TODO: block userspace mapping of io register */",
]

FENCE = re.compile(r"^\s*(```|~~~)")


def prose_lines(text: str) -> list[tuple[int, str]]:
    """围栏之外的正文行，带 1 起始的行号。"""
    out: list[tuple[int, str]] = []
    fenced = False
    for no, line in enumerate(text.splitlines(), 1):
        if FENCE.match(line):
            fenced = not fenced
            continue
        if not fenced:
            out.append((no, line))
    return out


def find_process_content(text: str) -> list[str]:
    hits: list[str] = []
    for no, line in prose_lines(text):
        for pattern, label, _ in SHAPES:
            if re.search(pattern, line):
                hits.append(f"{no}: {label} —— {line.strip()}")
    return hits


def article_files() -> list[Path]:
    files = []
    for path in sorted(TRACKS.rglob("*.md")):
        if path.relative_to(TRACKS).parts[0] in INTERNAL_TRACKS:
            continue
        files.append(path)
    return files


def test_每种形状都能被检测出来():
    for pattern, label, sample in SHAPES:
        hits = find_process_content(sample)
        assert hits, f"形状没被认出来，守卫对「{label}」是假绿：{sample}"


def test_技术义不被误伤():
    for sample in TECHNICAL_SAMPLES:
        hits = find_process_content(sample)
        assert not hits, f"技术义被误判成过程内容：{sample} → {hits}"


def test_围栏里的内容不扫():
    text = "正文一行。\n\n```c\n/* TODO: 尚未写完 */\n待补充完善。\n```\n\n正文又一行。\n"
    assert not find_process_content(text)


def test_文章里没有过程内容():
    offenders: list[str] = []
    for path in article_files():
        rel = path.relative_to(TRACKS)
        if rel in EXEMPT_FILES:
            continue
        hits = find_process_content(path.read_text(encoding="utf-8"))
        if hits:
            offenders.append(f"{rel}:\n  " + "\n  ".join(hits))
    assert not offenders, "文章里留着编写过程 / 开发过程内容：\n" + "\n".join(offenders)


def test_豁免是逐文件且被守住():
    for rel, reason in EXEMPT_FILES.items():
        path = TRACKS / rel
        assert path.exists(), f"豁免指向的文件不存在，该删掉这条豁免：{rel}"
        assert find_process_content(path.read_text(encoding="utf-8")), (
            f"豁免的文件其实没命中任何形状，豁免是多余的：{rel}（{reason}）"
        )
    assert len(EXEMPT_FILES) <= 3, "豁免是逐文件列举的，不许变成目录级放宽"
