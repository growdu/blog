"""诊断结构、码表与汇总输出（详设 §4.5、§6.4）。

Diagnostic 是引擎所有校验/发现环节的统一报告单元：稳定 code、severity、
file + json_path 定位、message 与 fix_hint。CLI 汇总按 severity 降序、
file 升序排列；存在 error 则退出码 1（``--strict`` 时 warning 也算失败）。

码表与详设 §6.4 同步维护（「编号在本文档维护，实现与码表同步提交」）：
前缀分域 CFG/DISC/ORG/REL/VIEW/KNO/LINK/PLAN。PR-2 仅启用 CFG 域，
其余码先注册不触发——触发方按开发计划节奏逐域落地。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}
Severity = str  # "error" | "warning" | "info"（保持 3.10+ Literal 语义即可）

_CODE_RE = re.compile(r"^[A-Z]+-\d{3}$")

# 合法域前缀（详设 §6.4 前缀分域）。域外码大概率是拼写错误，
# 构造时直接拒绝，防诊断本身成为新的暗账。
KNOWN_DOMAINS = frozenset(
    {"CFG", "DISC", "ORG", "REL", "VIEW", "KNO", "LINK", "PLAN"})

# 码表（详设 §6.4）：code → (severity, 含义)。含义用于 CLI 汇总里
# 对 message 的补充与 --only 过滤提示；severity 是该码的默认级别。
CODE_TABLE: dict[str, tuple[str, str]] = {
    "CFG-001": ("error", "schema 校验失败（类型/必填/枚举）"),
    "CFG-002": ("warning", "未知字段（第一版不阻塞）"),
    "CFG-003": ("warning", "废弃字段（旧键仍可用，报新键名）"),
    "CFG-004": ("warning", "长 note（>200 字符；迁移历史文本应移入设计/迁移文档）"),
    "DISC-001": ("error", "front matter 解析失败"),
    "DISC-002": ("warning", "标题回退到文件名"),
    "DISC-201": ("warning", "日期落到 2024-01-01 兜底（疑似未提交即构建）"),
    "ORG-001": ("info", "内容文件未命中任何路径组织规则（允许；新内容模型不要求每篇必归类）"),
    "ORG-002": ("warning", "命中旧版 fallback_stage（迁移对照专用）"),
    "ORG-003": ("error", "子阶段无命中且无兜底"),
    "ORG-010": ("error", "catch_all 非末位"),
    "ORG-011": ("warning", "dead rule"),
    "ORG-012": ("info", "兄弟规则重叠（顺序短路语义下允许）"),
    "ORG-013": ("error", "无效规则（path_exact 不在语料/目录事实、路径形式非法、正则语法错误）"),
    "ORG-014": ("warning", "未知 topic 引用（规则产出的 topic id 不在已声明主题表）"),
    "REL-001": ("error", "关系端点悬空（引用不存在的文档规范路径）"),
    "VIEW-001": ("error", "视图引用不存在的文档路径"),
    "VIEW-002": ("error", "同一页面入口重复注册"),
    "VIEW-003": ("warning", "排序值冲突"),
    "LINK-001": ("error", "页面链接落点不存在"),
    "PLAN-001": ("error", "permalink 冲突（同日期同 slug）"),
    "PLAN-002": ("error", "资产目标路径冲突（同目标不同源）"),
}


@dataclass(frozen=True, slots=True)
class Diagnostic:
    """一条诊断。file 是仓库相对路径；json_path 形如
    ``data/learning-path.json 的 tracks[3].stages[1].match[0]`` 对应
    ``tracks[3].stages[1].match[0]``（相对该文件根）。"""

    code: str
    severity: str
    file: str
    message: str
    json_path: str | None = None
    fix_hint: str = ""

    def __post_init__(self) -> None:
        if not _CODE_RE.match(self.code):
            raise ValueError(f"诊断码不符合 <域>-<三位数字> 形式: {self.code!r}")
        if self.code.split("-", 1)[0] not in KNOWN_DOMAINS:
            raise ValueError(
                f"未知诊断域: {self.code!r}（合法域: {sorted(KNOWN_DOMAINS)}）")
        if self.severity not in SEVERITY_ORDER:
            raise ValueError(f"非法 severity: {self.severity!r}")

    def render(self) -> str:
        """单行人读输出：``[error] CFG-001 file::path message (fix: ...)``。"""
        loc = self.file if self.json_path is None else f"{self.file}::{self.json_path}"
        line = f"[{self.severity}] {self.code} {loc} {self.message}"
        if self.fix_hint:
            line += f" (fix: {self.fix_hint})"
        return line

    def ci_annotation(self, repo_root: Path | None = None) -> str:
        """GitHub Actions 注解格式（详设 §6.4）：
        ``::error file=...,line=N::CODE: message``。

        line 由 resolve_line 对文件文本做 best-effort 定位；找不到时取 1。
        """
        path = Path(repo_root or ".") / self.file if repo_root else Path(self.file)
        line_no = resolve_line(path, self.json_path)
        return (
            f"::{self.severity} file={self.file},line={line_no}"
            f"::{self.code}: {self.message}"
        )


def resolve_line(path: Path, json_path: str | None) -> int:
    """按 json_path 的最末端键/下标片段在文件文本里 best-effort 找行号。

    只做字符串定位，不做完整解析——诊断汇总的高频路径上不值得为此
    保序解析整份 JSON。找不到返回 1。
    """
    if json_path is None or not path.is_file():
        return 1
    # 取路径里最后一个具名键做 needle（如 tracks[3].stages[1].match[0]
    # → "match"）；下标数字命中面太宽，不合适当检索词。
    names = re.findall(r"[A-Za-z_][A-Za-z0-9_-]*", json_path)
    if not names:
        return 1
    needle = names[-1]
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return 1
    for i, line in enumerate(text.splitlines(), start=1):
        if needle in line:
            return i
    return 1


def filter_diagnostics(
    diagnostics: list[Diagnostic], only: str | None
) -> list[Diagnostic]:
    """``--only CODE[,CODE]`` 过滤。条目可以是完整码（``ORG-010``）或域
    前缀（``CFG``）；前缀匹配按 ``<条目>`` 或 ``<条目>-`` 边界进行。"""
    if not only:
        return list(diagnostics)
    selectors = [s.strip() for s in only.split(",") if s.strip()]

    def selected(d: Diagnostic) -> bool:
        # 边界匹配：完整码相等，或域前缀后跟 "-"（CFG 不许吃掉 CFGX-001）。
        return any(
            d.code == s or d.code.startswith(s + "-") for s in selectors
        )

    return [d for d in diagnostics if selected(d)]


def sort_diagnostics(diagnostics: list[Diagnostic]) -> list[Diagnostic]:
    """CLI 汇总顺序：severity 降序（error 最先）、file 升序、码升序。"""
    return sorted(
        diagnostics,
        key=lambda d: (
            SEVERITY_ORDER[d.severity],
            d.file,
            d.code,
            d.json_path or "",
        ),
    )


def exit_code(diagnostics: list[Diagnostic], strict: bool = False) -> int:
    """详设 §6.3：存在 error → 1；``--strict`` 下 warning 也算失败；否则 0。"""
    if any(d.severity == "error" for d in diagnostics):
        return 1
    if strict and any(d.severity == "warning" for d in diagnostics):
        return 1
    return 0


def format_summary(
    diagnostics: list[Diagnostic], repo_root: Path | None = None
) -> str:
    """全部诊断的人读汇总（已排序），空列表返回空串。"""
    lines = [d.render() for d in sort_diagnostics(diagnostics)]
    text = "\n".join(lines)
    if repo_root is not None and lines:
        # 注解行跟在人读输出后，供 Actions 高亮（本地终端忽略即可）。
        text += "\n" + "\n".join(
            d.ci_annotation(repo_root) for d in sort_diagnostics(diagnostics)
        )
    return text
