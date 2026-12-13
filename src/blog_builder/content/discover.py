"""文档发现与固有事实（详设 §5.2）。

从内容根目录（迁移期 = ``docs/``，开发计划 §1 接线决策）递归收集
``.md`` / ``.html`` / ``.htm``，解析出平台无关的固有事实（标题、日期、
front matter 标量、语料展平 slug），产出 ``DocumentRecord`` 列表与
``Diagnostic`` 列表。本模块**不**推断页面归属、不改写正文、不写任何
文件——归类属 content/organization（PR-4），改写属 adapter（PR-7）。

移植正本（语义原样保留，逐函数对照）：
- ``tools/sync-hexo.py`` 的 ``split_fm`` / ``_fm_scalar`` /
  ``_fm_indented_scalar`` / ``_fm_list`` / ``_front_matter_title`` /
  ``extract_title`` / ``fallback_title`` / ``git_date`` /
  ``is_excluded_dir`` / ``prune_excluded_dirs``；
- ``tools/build-knowledge.py`` 的 ``flatten_walk`` / ``doc_slug``。

## 排除规则（完整清单，逐条对照 sync-hexo L2167-2212 的发布扫描）

1. **点前缀目录整棵不进**：``.pytest_cache`` / ``.venv`` / ``.git`` 等
   构建产物（sync-hexo L2173 的隐藏目录守卫）；
2. **内部工程目录整棵不进**（``EXCLUDED_DIR_NAMES``，大小写不敏感）：
   ``tests`` ``test`` ``fixtures`` ``plans`` ``pipeline`` ``build``
   ``out`` ``_staging`` ``frames``——与 ``build-learning-path.py`` 和
   ``build-knowledge.py`` 的同名集合三处一致，少一个，多出来的文章就
   成了「没归类」的噪声；
3. **点前缀文件跳过**（sync-hexo L2178）；
4. **扩展名白名单**：只收 ``.md`` / ``.html`` / ``.htm``（图片等资产
   由 ``copy_images`` 单独搬运，不是文档）。

注意：现状链**没有**「``_`` 前缀目录整棵排除」的通用规则——``_`` 前缀
只有 ``_index.*`` 被当作目录元数据（``kind=index``）和 ``_staging`` 走
工程目录名单两条路；``node_modules`` 也不在排除名单里（它在仓库根，
不在 docs/ 下，扫描不到）。以上两条是简报措辞与现状的差异，按现状移植。

## ``kind`` 判定

见 ``model.py`` 模块 docstring（``_index.*`` → index；fm 声明顶层
``layout:`` → page；其余 → post；asset 留给模型词表）。假设：现状语料
没有任何 docs/ 文档声明顶层 ``layout:``（grep 验证），所以扫描结果与
sync-hexo 的「全部当 post」一致；page 规则为未来的独立页面提供落点。

## front matter 解析

沿用 ``split_fm`` 的行为（无 YAML 依赖的自研解析器保持不动，避免行为
漂移，详设 §5.2）。解析失败（``---`` 开头却闭不上块的文档——split_fm
会静默把全文当正文，Hexo 也会把它的开头当 front matter 吃掉）→
``DISC-001`` error，该文档仍记为**占位记录**（fm 相关字段留空、标题走
回退链），不静默跳过。读取失败（IO/UTF-8 解码）同样不静默跳过：记为
占位记录 + ``DISC-001``（码表里最接近的既注册码，message 写明真实原因）。

## 日期（详设 §2.3-1，必须原样保留）

``date-overrides`` 覆盖值（rel_path 命中即短路）> git 全分支最早提交
（``--all --reverse`` 取最早一行；对 ``index.md`` 页面束额外尝试父目录
单文件等历史路径候选，候选清单照抄 ``git_date``：``docs/<rel>``、
``<rel>``、以及 index.md 的 ``docs/<parent>.md`` / ``<parent>.md``）>
兜底 ``2024-01-01 00:00:00`` + ``date_source=fallback``（触发
``DISC-201`` warning——「未提交即构建会被钉在兜底日期」的守卫）。输出
去时区偏移的墙钟字符串（规避 Hexo 在 UTC 容器里双重套用偏移导致跨零点
日期漂移）。overrides 表由调用方传入（键 = 相对内容根的 POSIX 路径，
与 ``data/date-overrides.json`` 的键格式一致），discover 自己不读 data/。

历史路径候选的 ``docs/`` 前缀取自内容根目录名：迁移期内容根恒为
``docs/``，与 ``git_date`` 硬编码的字符串逐字节一致；内容根换名（正文
搬迁到 ``content/``）时前缀随之，语义不变。

## 标题

front matter ``title`` > 正文首个 ``#`` heading（``extract_title``）>
文件名回退（``fallback_title``，``index.md`` 回退到页面束目录名）；
``.html`` / ``.htm`` 走 ``process_html`` 的 ``<title>`` 标签链（html
不做 front matter 解析——``process_html`` 从不解析 fm）。文件名回退 →
``DISC-002`` warning。

## 语料展平（flat_slug）

``flatten_walk`` / ``doc_slug`` 的「目录路径 → 扁平 slug」语义：
``index.md`` → ``父目录/包名``；``.html`` / ``.htm`` → stem 加 ``-html``
后缀（没有才加）；其余 → stem。``_index.*`` 不进语料（``flatten_walk``
跳过），其 ``flat_slug`` 恒为空串。
"""

from __future__ import annotations

import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from blog_builder.content.model import DateSource, DocumentRecord, Kind
from blog_builder.diagnostics import Diagnostic

__all__ = [
    "DISC_FALLBACK_DATE_CODE",
    "DISC_FM_PARSE_ERROR_CODE",
    "DISC_TITLE_FALLBACK_CODE",
    "DOCUMENT_EXTENSIONS",
    "EXCLUDED_DIR_NAMES",
    "FALLBACK_DATE",
    "INDEX_BASENAMES",
    "doc_slug",
    "extract_title",
    "fallback_title",
    "is_excluded_dir",
    "looks_like_unterminated_fm",
    "prune_excluded_dirs",
    "scan_content",
    "split_fm",
]

DOCUMENT_EXTENSIONS = (".md", ".html", ".htm")

#: 目录元数据文件名（``kind=index``）。``process`` L1638、
#: ``process_html`` L1729、``flatten_walk`` L91 三处一致。
INDEX_BASENAMES = frozenset({"_index.md", "_index.html", "_index.htm"})

#: 内部工程目录（§4.3 的路径排除规则）：路径中任意一级目录名命中即排除，
#: 大小写不敏感。**只排除目录，不排除任何文件名**——初版排除 README.md，
#: 实测误伤过几个目录下的内容资产。与 sync-hexo / build-learning-path /
#: build-knowledge 的同名集合保持一致；改为配置驱动属后续 PR
#: （详设 §2.2 目标态），PR-3 先照抄现状。
EXCLUDED_DIR_NAMES = frozenset(
    {
        "tests",
        "test",
        "fixtures",
        "plans",
        "pipeline",
        "build",
        "out",
        "_staging",
        "frames",
    }
)

#: 日期兜底（详设 §2.3-1）：无 git 历史、无覆盖时钉在 2024-01-01。
FALLBACK_DATE = "2024-01-01 00:00:00"

DISC_FM_PARSE_ERROR_CODE = "DISC-001"
DISC_TITLE_FALLBACK_CODE = "DISC-002"
DISC_FALLBACK_DATE_CODE = "DISC-201"

# ---------------------------------------------------------------------------
# 目录排除（移植 sync-hexo is_excluded_dir / prune_excluded_dirs）
# ---------------------------------------------------------------------------


def is_excluded_dir(name: str) -> bool:
    """Whether a directory name is an internal engineering directory (§4.3)."""
    return name.lower() in EXCLUDED_DIR_NAMES


def prune_excluded_dirs(dirs: list[str]) -> list[str]:
    """Drop excluded directories from an ``os.walk`` ``dirs`` list, in place.

    剪掉目录（而不是跳过文件）是对的：被排除的目录**整棵**不进产物——
    文章、分类、图都不进。
    """
    dirs[:] = [d for d in dirs if not is_excluded_dir(d)]
    return dirs


# ---------------------------------------------------------------------------
# front matter 解析（移植 sync-hexo split_fm / _fm_scalar / _fm_indented_scalar
# / _fm_list / _front_matter_title）
# ---------------------------------------------------------------------------


def split_fm(content: str) -> tuple[str | None, str]:
    """Return (fm_text, body). fm_text=None if no front matter."""
    m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n", content, re.DOTALL)
    if m:
        return m.group(1), content[m.end():]
    m = re.match(r"^---\r?\n---\r?\n", content)
    if m:
        return "", content[m.end():]
    return None, content


def looks_like_unterminated_fm(content: str) -> bool:
    """``---`` 开头却闭不上 front matter 块（split_fm 静默吞掉的情形）。

    split_fm 对这种文件返回 ``(None, content)``——全文当正文继续跑，
    Hexo 则会把开头当 front matter 解析。现状链两处都静默，这里显式报
    ``DISC-001``。开头的 ``---`` 若不是独立一行（``^---\\r?\\n``）不算。
    """
    return bool(re.match(r"^---\r?\n", content)) and split_fm(content)[0] is None


def _fm_scalar(fm: str | None, key: str) -> str | None:
    """Raw text of a top-level ``key: value`` line in ``fm``.

    Returns ``None`` when the key is absent or carries no value.  The value
    comes back verbatim (quotes included) so the passthrough is byte-exact.
    """
    if not fm:
        return None
    for raw in fm.split("\n"):
        if not raw.strip() or raw[:1] in (" ", "\t"):
            continue
        head, sep, tail = raw.partition(":")
        if sep and head.strip() == key:
            value = tail.strip()
            return value or None
    return None


def _fm_indented_scalar(fm: str | None, key: str) -> str | None:
    """Raw content of the first indented, non-list line under ``key:``.

    作者把列表写成**缩进标量**时（``categories:`` 下面缩进的一个值），
    ``_fm_list`` 认不出列表（没有 ``- `` 前缀），``_fm_scalar`` 又因为
    这一行尾部是空的而认不到值——两个都返回 ``None``，这个字段就会
    **静默消失**。这里按 passthrough_block 的取值链把它捞回来。
    """
    if not fm:
        return None
    under_key = False
    for raw in fm.split("\n"):
        if not raw.strip():
            continue
        if raw[:1] in (" ", "\t"):
            if not under_key:
                continue
            stripped = raw.strip()
            if stripped.startswith("- "):
                continue  # 列表形态，交给 _fm_list
            return stripped
        head, sep, tail = raw.partition(":")
        under_key = bool(sep) and head.strip() == key and not tail.strip()
    return None


def _fm_list(fm: str | None, key: str) -> list[str] | None:
    """Raw items of a top-level ``key:`` + ``  - item`` block in ``fm``.

    Returns ``None`` when the key is absent or carries a scalar value.
    Items come back verbatim (quotes included).  PR-3 的内容模型不消费
    列表（content_topics/content_labels 属 PR-4）；保留它是为了与
    adapter（PR-7）共享同一套解析函数，语义不漂移。
    """
    if not fm:
        return None
    items: list[str] = []
    list_key = None
    for raw in fm.split("\n"):
        if not raw.strip():
            continue
        if raw[:1] in (" ", "\t"):
            stripped = raw.strip()
            if list_key == key and stripped.startswith("- "):
                items.append(stripped[2:].strip())
            continue
        head, sep, tail = raw.partition(":")
        if sep and head.strip() == key and not tail.strip():
            list_key = key
        else:
            list_key = None
    return items or None


def _unquote_scalar(value: str) -> str:
    """把 front matter 标量的原始文本解成真实值。

    **为什么不能按第一个引号切**：生成出来的 front matter 是
    ``title: "AI 能\\"创造\\"吗？"``——里面的引号被 YAML 转义过。
    按 ``[^"']+`` 取值会在**第一个**引号处停下。三种写法都要认：双引号
    串（带转义）、单引号串（``''`` 是转义的单引号）、裸标量（引号只算
    正文的一部分，`` #`` 之后是 YAML 注释）。

    逻辑逐行取自 sync-hexo ``_front_matter_title`` L673-694。
    """
    if value.startswith('"'):
        # 双引号串：走到**没有被转义**的那个收尾引号为止。
        out = []
        i = 1
        while i < len(value):
            ch = value[i]
            if ch == "\\" and i + 1 < len(value):
                out.append(value[i + 1])
                i += 2
                continue
            if ch == '"':
                break
            out.append(ch)
            i += 1
        return "".join(out).strip()
    if value.startswith("'"):
        end = value.find("'", 1)
        while end != -1 and value[end + 1: end + 2] == "'":
            end = value.find("'", end + 2)
        return (value[1:end] if end != -1 else value[1:]).replace("''", "'").strip()
    # 裸标量：` #` 之后是 YAML 注释，不算值的一部分。
    return re.split(r"\s+#", value, maxsplit=1)[0].strip()


def _fm_scalar_value(fm: str | None, key: str) -> str | None:
    """front matter 里 ``key`` 的真实值（``_fm_scalar`` → 缩进兜底 → 去引号）。

    是 sync-hexo ``_front_matter_title``（L656-694）的按键推广：取值链
    用 ``_fm_scalar``（顶层 ``key: value``，值逐字保留）而不是那个专用
    正则——对 ``title :`` 这类冒号前带空格的写法更宽容，其余三种取值
    形态（双引号转义、单引号转义、裸标量注释）语义逐行一致。
    """
    raw = _fm_scalar(fm, key)
    if raw is None:
        raw = _fm_indented_scalar(fm, key)
    if raw is None:
        return None
    raw = raw.strip()
    if not raw:
        return None
    return _unquote_scalar(raw)


def _fm_raw_scalars(fm: str | None) -> dict[str, str]:
    """顶层标量键 → 原始值（逐字保留引号，供 adapter 字节级透传）。

    取值链与 ``passthrough_block``（sync-hexo L792-825）逐条一致：
    ``_fm_scalar`` → ``_fm_indented_scalar``；列表形态（``key:`` +
    ``  - item``）不是标量，不进 ``fm_raw``（内容列表属 PR-4 的
    ``content_labels``）。
    """
    if not fm:
        return {}
    out: dict[str, str] = {}
    for raw in fm.split("\n"):
        if not raw.strip() or raw[:1] in (" ", "\t"):
            continue
        head, sep, _tail = raw.partition(":")
        if not sep:
            continue
        key = head.strip()
        if not key or key in out:
            continue
        value = _fm_scalar(fm, key)
        if value is None:
            value = _fm_indented_scalar(fm, key)
        if value is not None:
            out[key] = value
    return out


# ---------------------------------------------------------------------------
# 标题（移植 sync-hexo extract_title / fallback_title / process_html 的
# <title> 链）
# ---------------------------------------------------------------------------


def extract_title(content: str) -> str | None:
    """正文首个 ``#`` 一级 heading（``^# `` 精确一级，``## `` 不算）。"""
    m = re.search(r"^#\s+(.+)$", content, re.MULTILINE)
    return m.group(1).strip() if m else None


def fallback_title(rel_path: str) -> str:
    """文件名回退标题；页面束（``index.md``）回退到父目录名。

    sync-hexo 原实现接收绝对路径，但只用到 basename/dirname——换成
    相对内容根的 POSIX 路径结果逐字节一致。
    """
    base = os.path.splitext(os.path.basename(rel_path))[0]
    if base == "index":
        return os.path.basename(os.path.dirname(rel_path))
    return base


_HTML_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


def html_title(html_text: str) -> str | None:
    """``<title>`` 标签内容（大小写不敏感，剥掉内层标签）；没有则 None。

    逐行取自 ``process_html`` L1737-1747。
    """
    m = _HTML_TITLE_RE.search(html_text)
    if not m:
        return None
    inner = re.sub(r"<[^>]+>", "", m.group(1)).strip()
    return inner or None


# ---------------------------------------------------------------------------
# 语料展平（移植 build-knowledge flatten_walk / doc_slug）
# ---------------------------------------------------------------------------


def flat_slug_for(rel_path: str, kind: Kind) -> str:
    """「目录路径 → 扁平 slug」（``flatten_walk`` L93-107 逐条对照）。

    ``index.md`` → ``父目录/包名``；``.html`` / ``.htm`` → stem（没有
    ``-html`` 后缀就加上）；其余 → stem。``_index.*`` 不进语料
    （``flatten_walk`` 明确跳过），``kind=index`` 的记录恒为空串。
    原实现返回 dict（展平冲突时后者静默覆盖）；这里逐文档产出，冲突
    检出属 plan/validate 域。
    """
    if kind == "index":
        return ""
    fdir, name = os.path.split(rel_path)
    ext = os.path.splitext(name)[1].lower()
    if name == "index.md":
        slug = os.path.basename(fdir)
        parent = os.path.dirname(fdir)
        return f"{parent}/{slug}" if parent else slug
    stem = os.path.splitext(name)[0]
    if ext in (".html", ".htm") and not stem.endswith("-html"):
        stem = f"{stem}-html"
    return f"{fdir}/{stem}" if fdir else stem


def doc_slug(rel_flat: str, stage_dir: str) -> str:
    """文章的稳定 id：剥掉合集目录前缀，斜杠换连字符。

    逐行取自 ``build-knowledge.doc_slug`` L111-129。**原实现的两个分支
    实际效果相同**（``tail[0] == stage_dir`` 与否都取 ``tail[1]``），
    ``stage_dir`` 参数按调用点签名保留；其 docstring 的示例
    （``source-tracks/postgresql/L03-storage/pgsql_page`` + 系列目录
    ``L03-storage`` → ``pgsql_page``）与实际输出
    （``L03-storage-pgsql_page``——只剥掉合集段）不符，这里照抄行为
    而不是照抄示例。剥不掉前缀就退回全 rel 的连字符形式——id 只求
    稳定唯一，不求好看。``DocumentRecord.flat_slug`` 用展平 rel，
    知识树 id 由消费方（PR-4/5）拿它调本函数。
    """
    s = rel_flat
    prefix = "source-tracks/"
    if s.startswith(prefix):
        rest = s[len(prefix):]
        tail = rest.split("/", 1)
        if len(tail) == 2 and tail[0] == stage_dir:
            s = tail[1]
        elif len(tail) == 2:
            s = tail[1]
    s = s.replace("/", "-")
    return s or "untitled"


# ---------------------------------------------------------------------------
# 日期（移植 sync-hexo git_date，详设 §2.3-1）
# ---------------------------------------------------------------------------


def _repo_root_of(content_root: Path) -> Path | None:
    """内容根所在 git 仓库的根目录；不在仓库里（或 git 不可用）返回 None。

    git_date 的候选路径全部按仓库根相对（``docs/<rel>`` 是仓库根视角），
    git 调用统一 ``cwd=repo_root``——sync-hexo 隐式依赖「脚本从仓库根
    运行」，这里把它显式化。
    """
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            cwd=content_root,
        )
    except Exception:
        return None
    if r.returncode != 0:
        return None
    out = r.stdout.strip()
    return Path(out) if out else None


def _date_candidates(rel_path: str, root_name: str) -> list[str]:
    """git 历史路径候选（照抄 ``git_date`` L588-593 的候选清单）。

    文件从仓库根迁进 docs/、有些又从单文件转成页面束（dir/index.md），
    只查当前路径会把搬家 commit 当成发布日期。候选：``<root>/<rel>``、
    ``<rel>``（仓库根时期的旧路径）；``index.md`` 额外尝试父目录单文件
    ``<root>/<parent>.md`` / ``<parent>.md``。
    """
    candidates = [f"{root_name}/{rel_path}", rel_path]
    if os.path.basename(rel_path) == "index.md":
        parent = os.path.dirname(rel_path)
        if parent:
            candidates.append(f"{root_name}/{parent}.md")
            candidates.append(f"{parent}.md")
    return candidates


def _earliest_git_date(repo_root: Path | None, candidates: list[str]) -> str | None:
    """各候选路径在全分支历史上的最早提交时间（原样移植 git_date 循环）。

    对每个候选跑 ``git log --all --reverse --format=%ai -- <path>``，
    取第一行（``--reverse`` 下即最早提交），再按原实现的字符串比较取
    各候选的最小值。异常（git 不可用等）逐候选吞掉——与 git_date 的
    ``except Exception: continue`` 一致，全部落空返回 None。
    """
    earliest = None
    if repo_root is None:
        return None
    for path in candidates:
        try:
            r = subprocess.run(
                ["git", "log", "--all", "--reverse", "--format=%ai", "--", path],
                capture_output=True,
                text=True,
                cwd=repo_root,
            )
        except Exception:
            continue
        if r.returncode == 0 and r.stdout.strip():
            d = r.stdout.strip().split("\n")[0].strip()
            if earliest is None or d < earliest:
                earliest = d
    return earliest


def _wall_clock(git_date: str) -> str:
    """去掉时区偏移的墙钟字符串（git_date L617 原样）。

    Hexo 的日期路径生成会双重套用偏移（UTC 容器里跨零点日期漂移一天），
    输出无偏移墙钟字符串并在 ``_config.yml`` 清掉 ``timezone:`` 才能让
    渲染出的 Y/M/D 与作者写稿时的墙钟一致。
    """
    return git_date.split(" +")[0].split(" -")[0]


# ---------------------------------------------------------------------------
# 扫描入口
# ---------------------------------------------------------------------------


def _diagnostic_file(abs_path: Path, content_root: Path, repo_root: Path | None) -> str:
    """诊断的 ``file`` 字段：仓库相对 POSIX 路径（Diagnostic 的约定）。

    不在 git 仓库里时退回 ``<内容根目录名>/<rel>``——对测试夹具
    （tmp_path/docs/...）与生产（docs/...）产出同样的形态。
    """
    rel = abs_path.relative_to(content_root).as_posix()
    if repo_root is not None:
        try:
            return abs_path.relative_to(repo_root).as_posix()
        except ValueError:
            pass
    return f"{content_root.name}/{rel}"


def _resolve_date(
    rel_path: str,
    root_name: str,
    date_overrides: dict[str, str],
    repo_root: Path | None,
) -> tuple[str, DateSource]:
    """详设 §2.3-1 的三级优先级：override 短路 > git 最早提交 > 兜底。

    覆盖值原样使用（``data/date-overrides.json`` 的值本来就是
    ``YYYY-MM-DD HH:MM:SS`` 墙钟形态），命中即短路、不查 git——
    与 ``git_date`` L585-587 一致。
    """
    override = date_overrides.get(rel_path)
    if override:
        return override, "override"
    candidates = _date_candidates(rel_path, root_name)
    earliest = _earliest_git_date(repo_root, candidates)
    if not earliest:
        return FALLBACK_DATE, "fallback"
    return _wall_clock(earliest), "git"


def _build_record(
    abs_path: Path,
    rel_path: str,
    root_name: str,
    date_overrides: dict[str, str],
    repo_root: Path | None,
    diag_file: str,
) -> tuple[DocumentRecord, list[Diagnostic]]:
    """单篇文档 → (DocumentRecord, 该文档的诊断)。

    独立于其他文档（日期查 git 历史、fm 解析、标题回退都只看自己），
    因此可以并行计算；诊断随记录返回，由 ``scan_content`` 按遍历顺序
    装配，保证与单线程逐篇产出完全同序。
    """
    diagnostics: list[Diagnostic] = []
    name = os.path.basename(rel_path)
    ext = os.path.splitext(name)[1].lower()

    date, date_source = _resolve_date(rel_path, root_name, date_overrides, repo_root)

    try:
        content = abs_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        # 读取失败也不静默跳过：占位记录 + DISC-001（码表里最接近的
        # 既注册码；message 写明真实原因，不是 front matter 块问题）。
        # 路径可推的固有事实（kind/flat_slug/标题回退）照常产出。
        diagnostics.append(Diagnostic(
            code=DISC_FM_PARSE_ERROR_CODE,
            severity="error",
            file=diag_file,
            message=f"文档读取失败，front matter 与正文均不可知: {exc}",
            fix_hint="检查文件编码（UTF-8）与权限后重跑",
        ))
        kind: Kind = "index" if name in INDEX_BASENAMES else "post"
        title = fallback_title(rel_path)
        diagnostics.append(Diagnostic(
            code=DISC_TITLE_FALLBACK_CODE,
            severity="warning",
            file=diag_file,
            message=f"标题回退到文件名: {title!r}",
            fix_hint="修复文件读取后补上 front matter title",
        ))
        return DocumentRecord(
            rel_path=rel_path,
            kind=kind,
            title=title,
            date=date,
            date_source=date_source,
            body="",
            flat_slug=flat_slug_for(rel_path, kind),
        ), diagnostics

    is_html = ext in (".html", ".htm")
    # process_html 从不解析 front matter（L1725-1750 只认 <title> 标签），
    # html 文档不做 fm 解析——若未来 html 也带 fm，这条规则要重估。
    fm_text, body = ("", content) if is_html else split_fm(content)

    if fm_text is None and not is_html and looks_like_unterminated_fm(content):
        # ``---`` 开头却闭不上块：DISC-001 + 占位记录（不静默跳过）。
        # 占位记录 = sync-hexo 对这种文件的实际产出（split_fm 返回
        # (None, 全文)，全文当正文继续跑，fm 相关字段全空），只是把
        # 静默变成显式诊断。注意与「本来就没有 front matter」区分：
        # 那是正常形态，不报。
        diagnostics.append(Diagnostic(
            code=DISC_FM_PARSE_ERROR_CODE,
            severity="error",
            file=diag_file,
            message="front matter 解析失败（--- 块未闭合，全文被当作正文）",
            fix_hint="补上闭合的 --- 行，或去掉开头的 ---",
        ))
        body = content

    # ---- kind（见 model.py docstring 的判定规则与依据） ----
    kind: Kind
    if name in INDEX_BASENAMES:
        kind = "index"
    elif (
        not is_html
        and fm_text is not None
        and _fm_scalar(fm_text, "layout") is not None
    ):
        kind = "page"
    else:
        kind = "post"

    # ---- 标题：fm title > 正文首个 heading > 文件名回退 ----
    title_fallback = False
    title: str
    if is_html:
        got = html_title(content)
        if got is None:
            title = fallback_title(rel_path)
            title_fallback = True
        else:
            title = got
    else:
        fm_title = _fm_scalar_value(fm_text, "title") if fm_text is not None else None
        if fm_title:
            title = fm_title
        else:
            # split_fm 给出 fm 时 extract_title 搜的是剥离后的正文；
            # 无 fm（含 DISC-001 占位）时搜全文——process L1641-1644 原样。
            src = body if fm_text is not None else content
            heading = extract_title(src)
            if heading is not None:
                title = heading
            else:
                title = fallback_title(rel_path)
                title_fallback = True

    if title_fallback:
        diagnostics.append(Diagnostic(
            code=DISC_TITLE_FALLBACK_CODE,
            severity="warning",
            file=diag_file,
            message=f"标题回退到文件名: {title!r}",
            fix_hint="在 front matter 写 title（html 用 <title> 标签），"
                     "或正文提供首个 # 标题",
        ))

    if date_source == "fallback":
        diagnostics.append(Diagnostic(
            code=DISC_FALLBACK_DATE_CODE,
            severity="warning",
            file=diag_file,
            message=f"日期落到 {FALLBACK_DATE} 兜底（疑似未提交即构建）",
            fix_hint="先 git commit 该文档，或在 date-overrides 表登记该路径",
        ))

    description = (
        _fm_scalar_value(fm_text, "description") if fm_text is not None else None
    )

    return DocumentRecord(
        rel_path=rel_path,
        kind=kind,
        title=title,
        date=date,
        date_source=date_source,
        body=body,
        flat_slug=flat_slug_for(rel_path, kind),
        description=description,
        fm_raw=_fm_raw_scalars(fm_text) if fm_text is not None else {},
    ), diagnostics


def scan_content(
    content_root: str | Path,
    date_overrides: dict[str, str] | None = None,
) -> tuple[list[DocumentRecord], list[Diagnostic]]:
    """扫描内容根，产出（文档记录, 诊断）。

    排除规则、fm 解析、日期三级优先级、标题回退与 flat_slug 的语义见
    模块 docstring（全部对照 sync-hexo / build-knowledge 现状移植）。
    记录按 ``rel_path`` 稳定排序（详设 §4.4 序列化规则）；诊断按文档
    遍历顺序产出（CLI 汇总时由 ``sort_diagnostics`` 统一排序）。

    每篇文档的事实互不依赖，逐篇在线程池里并行计算（日期要查 git
    历史，全量语料上是上千次 ``git log`` 子进程，单线程要分钟级）；
    结果按遍历顺序装配，产出与单线程完全同序。
    """
    root = Path(content_root).resolve()
    overrides = dict(date_overrides or {})
    repo_root = _repo_root_of(root)
    root_name = root.name or "docs"

    files: list[tuple[Path, str, str]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        # 隐藏目录整棵不进（sync-hexo L2173 的守卫）：.pytest_cache 等
        # 构建产物里也可能有 .md，漏掉这条会把缓存目录当文章发布。
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        # §4.3 内部工程目录整棵不进；与隐藏目录守卫并列，不是替换。
        prune_excluded_dirs(dirnames)
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            if os.path.splitext(name)[1].lower() not in DOCUMENT_EXTENSIONS:
                continue
            abs_path = Path(dirpath) / name
            rel_path = abs_path.relative_to(root).as_posix()
            files.append((abs_path, rel_path,
                          _diagnostic_file(abs_path, root, repo_root)))

    built = _scan_files(files, root_name, overrides, repo_root)

    records: list[DocumentRecord] = []
    diagnostics: list[Diagnostic] = []
    for record, diags in built:
        records.append(record)
        diagnostics.extend(diags)

    records.sort(key=lambda r: r.rel_path)
    return records, diagnostics


def _scan_files(
    files: list[tuple[Path, str, str]],
    root_name: str,
    overrides: dict[str, str],
    repo_root: Path | None,
) -> list[tuple[DocumentRecord, list[Diagnostic]]]:
    """逐篇并行构建记录；``futures`` 按提交顺序收集，装配顺序确定。"""
    if not files:
        return []
    with ThreadPoolExecutor(max_workers=min(8, len(files))) as pool:
        futures = [
            pool.submit(_build_record, abs_path, rel_path, root_name,
                        overrides, repo_root, diag_file)
            for abs_path, rel_path, diag_file in files
        ]
        return [future.result() for future in futures]
