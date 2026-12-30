#!/usr/bin/env python3
"""把 docs/ 文章导出为微信公众号发布包（design/微信公众号适配器设计.md）。

只生成待人工导入的发布包；不登录、不上传、不发布，也不改写 docs/。

    python3 tools/export-wechat.py --article docs/source-tracks/vllm/L1-getting-started/learning-path/01-编译与代码地图.md
    python3 tools/export-wechat.py --series vllm:L1
    python3 tools/export-wechat.py --collection vllm
    python3 tools/export-wechat.py --article <path> --check     # 只校验不落盘

公众号不跑 JS、正文里站外链接不可点、正文图片只认平台地址，所以导出时：
mermaid 图渲染成 PNG（要 Node.js 与 Chrome，结果按源码指纹缓存在
`.wechat-export/cache/`）、站外链接收进文末「参考链接」、外链图片下载进包。
这些里只有下载外链图、以及第一次取用 mermaid-cli 要联网；`--offline` 把它关掉。

产物（默认 .wechat-export/<run-id>/，已 gitignore）：

    manifest.json          层级、命名、资源映射、统计——发布台账的素材
    report.json            机器可读诊断（错误码稳定，见设计 §9）
    README.md              给编辑者的操作步骤
    <collection>/<series>/NN-<slug>.html   手机宽度预览 + 全选复制即导入
    <collection>/<series>/assets/<sha>.<ext>   本地图片、渲染出的图、下载的外链图

退出码：0 干净；1 有错误（或 --strict 下有告警）；2 用法错误。
"""

from __future__ import annotations

import argparse
import datetime
import html as html_mod
import os
import posixpath
import re
import shutil
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS_DIR = os.path.join(REPO_ROOT, "tools")
for _p in (TOOLS_DIR, os.path.dirname(os.path.abspath(__file__))):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from wechat_export import GENERATOR_VERSION, MANIFEST_SCHEMA_VERSION  # noqa: E402
from wechat_export import assets as assets_mod  # noqa: E402
from wechat_export import budget as budget_mod  # noqa: E402
from wechat_export import diagrams as diagrams_mod  # noqa: E402
from wechat_export import metadata as metadata_mod  # noqa: E402
from wechat_export import render as render_mod  # noqa: E402
from wechat_export.markdown import (  # noqa: E402
    DEFAULT_MAX_CELL_CHARS,
    DEFAULT_MAX_CODE_LINES,
    DEFAULT_MAX_TABLE_COLS,
    Converter,
    SourceScan,
    parse,
)
from wechat_export.model import (  # noqa: E402
    ArticleResult,
    CountStats,
    Diagnostic,
    LEVEL_ERROR,
    LEVEL_WARNING,
)

EXIT_OK = 0
EXIT_DIAGNOSTICS = 1
EXIT_USAGE = 2

DEFAULT_TARGET_RATIO = 0.85
RATIO_RANGE = (0.80, 0.90)

#: 正文长度缺省上限：官方客服口径 50000 字。
#: 口径性质：客服答复，**不是官方文档公示的条款**；`--max-chars` 可覆盖。
#: 核实日期：2026-12-13（记录进 manifest 的 limits 字段）。
DEFAULT_MAX_CHARS = 50000
MAX_CHARS_SOURCE_DEFAULT = "official-customer-service"
MAX_CHARS_SOURCE_CLI = "cli-override"
MAX_CHARS_VERIFIED_AT = "2026-12-13"

#: 粘贴正文 HTML 的字节量级硬限：约 10MB。口径性质：**技术层面实测经验**，
#: 无官方文档依据——超限的典型表现是粘贴失败/内容被截断，所以按错误处理；
#: 8MB 起提醒。与字数上限分列，不混用口径。
HTML_BYTES_LIMIT = 10 * 1024 * 1024
HTML_BYTES_WARN = 8 * 1024 * 1024

_LEAD_STYLE = (
    "margin:0 0 20px 0;padding:12px 16px;border-left:4px solid #8a8f98;"
    "background:#f6f8fa;color:#444;line-height:1.8;font-size:14px;"
)


def build_arg_parser():
    ap = argparse.ArgumentParser(
        prog="export-wechat.py",
        description="docs/ 母稿 → 微信公众号发布包（人工导入用，不自动发布）",
    )
    scope = ap.add_mutually_exclusive_group(required=True)
    scope.add_argument(
        "--article", metavar="PATH", help="单篇文章（docs/ 内相对路径或仓库相对路径）"
    )
    scope.add_argument(
        "--series",
        metavar="COLLECTION:SERIES",
        help="一个系列，如 vllm:L1（导出该系列全部文章 + 系列导读）",
    )
    scope.add_argument(
        "--collection",
        metavar="ID",
        help="一个合集，如 vllm（导出全部系列 + 各级导读）",
    )
    ap.add_argument(
        "--output",
        metavar="DIR",
        default=None,
        help="输出目录；默认 .wechat-export/<run-id>/（已存在的非空目录会被拒绝）",
    )
    ap.add_argument(
        "--base-url",
        metavar="URL",
        default=None,
        help="站内链接映射用的规范站点地址；默认读 _config.yml 的 url",
    )
    ap.add_argument(
        "--max-chars",
        type=int,
        default=None,
        help=f"单篇正文字符上限；缺省 {DEFAULT_MAX_CHARS}（官方客服口径，"
        f"{MAX_CHARS_VERIFIED_AT}）",
    )
    ap.add_argument(
        "--target-ratio",
        type=float,
        default=DEFAULT_TARGET_RATIO,
        help=f"目标预算系数，{RATIO_RANGE[0]}–{RATIO_RANGE[1]}（默认 {DEFAULT_TARGET_RATIO}）",
    )
    ap.add_argument(
        "--split-suggestions",
        action="store_true",
        help="输出分篇边界建议（只建议，不产出分篇正文）",
    )
    ap.add_argument(
        "--include-unpublished",
        action="store_true",
        help="包含非 published 文档（清单里标为草稿）",
    )
    ap.add_argument(
        "--no-site-nav",
        dest="site_nav",
        action="store_false",
        help="不在文末追加「合集/系列归属 + 上一篇/下一篇 + 阅读原文」导航块"
        "（默认开启；独立单篇与导读页不生成）",
    )
    ap.add_argument(
        "--max-table-cols",
        type=int,
        default=None,
        help=f"表格降级阈值（默认 {DEFAULT_MAX_TABLE_COLS} 列）",
    )
    ap.add_argument(
        "--max-cell-chars",
        type=int,
        default=None,
        help=f"单元格宽度降级阈值（默认 {DEFAULT_MAX_CELL_CHARS} 字）",
    )
    ap.add_argument(
        "--max-code-lines",
        type=int,
        default=None,
        help=f"长代码告警阈值（默认 {DEFAULT_MAX_CODE_LINES} 行）",
    )
    ap.add_argument(
        "--format",
        choices=("html",),
        default="html",
        help="首版只提供微信友好的 HTML 中间稿",
    )
    ap.add_argument(
        "--offline",
        action="store_true",
        help="不联网：外链图片不下载（保留原地址并告警），图表渲染只用"
        "本机已缓存的 mermaid-cli",
    )
    ap.add_argument(
        "--check", action="store_true", help="只校验与统计，不写任何输出文件"
    )
    ap.add_argument(
        "--strict", action="store_true", help="所有告警升级为失败（CI/批量导出用）"
    )
    ap.add_argument("--debug", action="store_true", help="出错时打印堆栈")
    return ap


class Run:
    """一次导出的全部状态：诊断、计数、产物页面。"""

    def __init__(self, args):
        self.args = args
        self.diagnostics = []

    def diag(self, level, code, file, message, line=0, col=0, suggestion=""):
        self.diagnostics.append(
            Diagnostic(level, code, file, message, line, col, suggestion)
        )

    @property
    def errors(self):
        return [d for d in self.diagnostics if d.level == LEVEL_ERROR]

    @property
    def warnings(self):
        return [d for d in self.diagnostics if d.level == LEVEL_WARNING]


def normalize_article_path(raw):
    """--article 的值接受 docs/ 内相对或仓库相对路径，统一成 docs/-relative。"""
    path = raw.replace(os.sep, "/")
    if path.startswith("docs/"):
        path = path[len("docs/") :]
    return path


def resolve_base_url(args, run):
    if args.base_url:
        return args.base_url.rstrip("/")
    import site_root as site_root_mod

    url = site_root_mod.site_url(os.path.join(REPO_ROOT, "_config.yml"))
    if not url or not url.startswith("https://"):
        run.diag(
            LEVEL_ERROR,
            "BASE_URL_MISSING",
            "_config.yml",
            message=f"没有可信的站点 HTTPS 地址（当前读到 {url!r}），不生成站内绝对链接",
            suggestion="用 --base-url 显式指定，或先在 _config.yml 里配置 url:",
        )
        return None
    return url.rstrip("/")


def _site_base(base_url):
    """站点地址前缀：`--base-url` 的域名 + `_config.yml` 的挂载点。"""
    if not base_url:
        return ""
    import site_root as site_root_mod

    return base_url + site_root_mod.site_root(os.path.join(REPO_ROOT, "_config.yml"))


def convert_spec(run, spec, tree, base_url, options, repo_root=None):
    """单篇转换：front matter → AST → HTML + 资源 + 统计 + 诊断。"""
    from docsource import extract_title, fallback_title, front_matter_title, split_fm

    root = repo_root or REPO_ROOT
    source_rel = spec.source_rel or ""
    source_abs = spec.source_abs
    with open(source_abs, encoding="utf-8") as fh:
        content = fh.read()
    fm, body = split_fm(content)
    fm_title = front_matter_title(fm) if fm is not None else None
    body_title = fm_title or extract_title(body) or fallback_title(source_abs)
    lead = _fm_first_scalar(fm, ("description", "tldr")) if fm is not None else ""
    cover_hint = _fm_first_scalar(fm, ("cover",)) if fm is not None else ""
    # 诊断要报**文件行号**：正文之前的部分（front matter 块）占几行。
    if fm is not None:
        line_offset = content[: len(content) - len(body)].count("\n")
    else:
        line_offset = 0

    rewriter = assets_mod.LinkRewriter(root, base_url or "", tree, spec.doc)
    scan = SourceScan(body, line_offset=line_offset)
    store = assets_mod.AssetStore(
        options["article_dir_abs"], dry_run=options.get("dry_run", False)
    )
    # 首个 H1 何时跳过：front matter 没有 title（H1 即标题），或两者文字一致。
    first_h1 = extract_title(body) or ""
    drop_first_h1 = not fm_title or (fm_title == first_h1)
    converter = Converter(
        root,
        source_rel,
        source_abs,
        scan,
        rewriter,
        store,
        max_table_cols=options["max_table_cols"],
        max_cell_chars=options["max_cell_chars"],
        max_code_lines=options["max_code_lines"],
        drop_first_h1=drop_first_h1,
        diagram_cache=options.get("diagram_cache"),
        offline=options.get("offline", False),
        fetch_images=options.get("fetch_images", False),
        diagram_runner=options.get("diagram_runner"),
    )
    tokens = parse(body)
    body_html = converter.convert(tokens)
    run.diagnostics.extend(converter.diagnostics)

    # 文末站内导航块：加在 body_html 层——预览文档、上传 payload、内容指纹
    # 三者都从这里取正文，保证「所见即粘贴所得」且导航块改动可被增量上传识别。
    nav_html, nav_chars = _site_nav_html(spec, tree, options.get("site_nav", True))
    if nav_html:
        body_html = f"{body_html}\n{nav_html}"

    stats = budget_mod.count(
        tokens, title=body_title, count_whitespace=False, count_title=False
    )
    # 文末「参考链接」与「站内导航块」是要粘进正文的，都算进字数（设计 §7.1）。
    stats.visible_chars += converter.references_chars
    stats.visible_chars += nav_chars
    status = budget_mod.limit_status(
        stats.visible_chars, options["max_chars"], options["target_ratio"]
    )
    splits = []
    split_groups = None
    if options.get("split_suggestions"):
        target = int(options["max_chars"] * options["target_ratio"])
        splits = budget_mod.suggest_splits(tokens, target, count_whitespace=False)
        # 超上限且建议 >= 2 篇时产出真正的分篇 token 组（上传器分篇上传用）
        if status == "error" and len(splits) >= 2:
            split_groups = budget_mod.split_token_groups(
                tokens, target, count_whitespace=False
            )

    # 预算诊断（设计 §9：--check 非零；普通导出保留包但标红，strict 才阻断）。
    if status == "error":
        run.diag(
            LEVEL_WARNING,
            "BUDGET_OVER_LIMIT",
            source_rel,
            message=f"正文 {stats.visible_chars} 字超过上限 {options['max_chars']}"
            f"（{options['max_chars_source']}）",
            suggestion="用 --split-suggestions 看章节级分篇建议，或由编辑决定删减",
        )
    elif status == "warning":
        run.diag(
            LEVEL_WARNING,
            "BUDGET_OVER_TARGET",
            source_rel,
            message=f"正文 {stats.visible_chars} 字超过目标预算 "
            f"{int(options['max_chars'] * options['target_ratio'])}"
            f"（上限 {options['max_chars']} 的 {options['target_ratio']:.0%}）",
            suggestion="临近阈值：人工复核字数与排版空间",
        )
    for part in splits:
        if part.needs_manual_subdivision:
            run.diag(
                LEVEL_WARNING,
                "BUDGET_NO_SAFE_SPLIT",
                source_rel,
                message="存在超出目标预算的单个章节，无法在章节边界内拆分",
                suggestion=f"「{part.sections[0][1]}」需人工细分（约 {part.chars} 字）",
            )

    for raw_url, reason in rewriter.unresolved:
        run.diag(
            LEVEL_WARNING,
            "LINK_UNRESOLVED",
            source_rel,
            message=f"站内链接未解析：{raw_url}（{reason}）",
            suggestion="确认目标已发布或改为文字说明",
        )

    # 标题以母稿为准（设计 §2.1）；与元数据不一致时报告冲突。
    # 比较时忽略元数据标题自带的序号前缀——编号本来就是 order 生成的，
    # 母稿 H1 已按命名规则去掉了编号，不能因此误报冲突。
    display_title = spec.display_title or body_title
    if spec.doc is not None and _strip_seq_prefix(spec.doc.title) != _strip_seq_prefix(
        body_title
    ):
        run.diag(
            LEVEL_WARNING,
            "META_TITLE_CONFLICT",
            source_rel,
            message=f"元数据标题 {spec.doc.title!r} 与母稿标题 {body_title!r} 不一致，发布稿以母稿为准",
            suggestion="如元数据应为权威，改母稿 front matter 后重新导出",
        )
        if spec.collection is not None and spec.series is not None:
            # 编号保留原策略：编号稳定（kept）沿用元数据编号，否则用系列内序号。
            number = _seq_prefix(spec.doc.title) if spec.source_title_kept else None
            if number is None:
                number = f"{spec.seq:02d}" if spec.seq else ""
            core = _strip_seq_prefix(body_title)
            seq_title = f"{number} {core}".strip()
            display_title = metadata_mod.format_article_title(
                spec.collection.title, spec.series.id, seq_title
            )
        else:
            display_title = body_title
    # 回写 spec：后续的导读目录、README 都以**最终标题**为准，不脱节。
    spec.display_title = display_title

    # HTML 字节量级（技术实测口径，约 10MB 粘贴硬限）：按粘贴正文计量。
    body_doc_html = _article_body_html(display_title, lead, body_html)
    html_bytes = len(body_doc_html.encode("utf-8"))
    bytes_status = budget_mod.html_bytes_status(
        html_bytes, HTML_BYTES_LIMIT, HTML_BYTES_WARN
    )
    if bytes_status == "error":
        run.diag(
            LEVEL_ERROR,
            "BUDGET_HTML_BYTES_OVER",
            source_rel,
            message=f"正文 HTML {html_bytes / 1048576:.1f} MB，超过实测粘贴上限约 10 MB"
            f"（技术实测口径，非官方公示）",
            suggestion="粘贴会被截断或失败：必须拆分或给图减重后重新导出",
        )
    elif bytes_status == "warning":
        run.diag(
            LEVEL_WARNING,
            "BUDGET_HTML_BYTES",
            source_rel,
            message=f"正文 HTML {html_bytes / 1048576:.1f} MB，接近实测粘贴上限约 10 MB",
            suggestion="临近阈值：人工复核粘贴结果",
        )

    article_html = render_mod.html_document(
        display_title,
        body_doc_html,
        banner=_banner_text(status, bytes_status, converter.diagnostics),
    )
    # 超长文分篇：把整篇 token 组逐组渲染成独立正文（每篇带导语、
    # 参考链接按本篇引用重新生成）。首篇 result 保持整篇 body_html 供
    # 预检与指纹；分篇正文挂在 result.parts 供上传器拆多条草稿。
    parts = []
    if split_groups:
        for gi, group in enumerate(split_groups, 1):
            part_body = converter.convert_part(
                [tok for _lvl, _t, toks in group for tok in toks]
            )
            if nav_html:
                # 每条分篇草稿都是独立正文，文末导航块同样带上。
                part_body = f"{part_body}\n{nav_html}"
            parts.append(
                {
                    "index": gi,
                    "total": len(split_groups),
                    "title": f"{display_title}（{gi}/{len(split_groups)}）",
                    "body_html": part_body,
                    "chars": sum(len(t) for _lvl, _t, toks in group for t in [_t]),
                    "sections": [(lvl, t) for lvl, t, _toks in group],
                }
            )
    return ArticleResult(
        spec=spec,
        html=article_html,
        lead=lead,
        stats=stats,
        diagnostics=converter.diagnostics,
        assets=store.records,
        limit_status=status,
        splits=splits,
        html_bytes=html_bytes,
        body_html=body_html,
        cover_hint=cover_hint,
        parts=parts,
    )


def _fm_first_scalar(fm, keys):
    for key in keys:
        for raw in fm.split("\n"):
            if not raw.strip() or raw[:1] in (" ", "\t"):
                continue
            head, sep, tail = raw.partition(":")
            if sep and head.strip() == key:
                value = tail.strip().strip('"').strip("'")
                if value:
                    return value
    return ""


_SEQ_PREFIX_RE = re.compile(r"^\s*\d{1,3}[\s._、-]+")


def _strip_seq_prefix(title):
    """剥掉标题开头的序号前缀，供编号不敏感的标题比对。"""
    return _SEQ_PREFIX_RE.sub("", title or "").strip()


def _seq_prefix(title):
    """取标题开头的序号（补零两位）；没有返回 None。"""
    m = re.match(r"^\s*(\d{1,3})[\s._、-]+", title or "")
    return f"{int(m.group(1)):02d}" if m else None


def _article_body_html(title, lead, body_html):
    parts = [f"<h1>{html_mod.escape(title)}</h1>"]
    if lead:
        parts.append(f'<p style="{_LEAD_STYLE}">导语：{html_mod.escape(lead)}</p>')
    parts.append(body_html)
    return "\n".join(parts)


# 文末站内导航块（方案 §7.3 固定导航）。公众号正文里站内 URL 不可点，
# 因此块内不贴链接文字，只把读者引向草稿的「阅读原文」——上传器会把
# 源文章 permalink 写进 content_source_url，那是正文里唯一可点的回站入口。
_NAV_SECTION_STYLE = (
    "margin-top:28px;padding-top:14px;border-top:1px solid #e5e5e5;"
    "font-size:13px;color:#666;line-height:1.9;"
)
_NAV_P_STYLE = "margin:0;"


def _site_nav_html(spec, tree, enabled=True):
    """文末导航块的 (html, 纯文本长度)；不适用的场景返回 ("", 0)。

    生成条件：文章挂在知识树的合集/系列上，且当前篇在**已发布**序列中
    （导航面向站点读者可见的顺序，草稿兄弟篇不出现在前后篇里）。
    """
    if not enabled or spec.collection is None or spec.series is None or spec.doc is None:
        return "", 0
    docs = [
        d
        for d in tree.documents.get((spec.collection.id, spec.series.id), [])
        if d.status == metadata_mod.DOC_STATUS_PUBLISHED
    ]
    docs.sort(key=lambda d: d.order)
    index = next((i for i, d in enumerate(docs) if d.id == spec.doc.id), None)
    if index is None:
        return "", 0
    titles = {
        d.id: _strip_seq_prefix(title)
        for d, _seq, title, _kept in metadata_mod.number_series(docs)
    }
    lines = [
        f"本文属于「{spec.collection.title}」合集 · "
        f"{spec.series.id}《{spec.series.title}》"
    ]
    siblings = []
    if index > 0:
        siblings.append(f"上一篇：{titles[docs[index - 1].id]}")
    if index + 1 < len(docs):
        siblings.append(f"下一篇：{titles[docs[index + 1].id]}")
    if siblings:
        lines.append("　|　".join(siblings))
    lines.append("完整路线、源码坐标与配套资料见「阅读原文」（growdu.cn）")
    paragraphs = "".join(
        f'<p style="{_NAV_P_STYLE}">{html_mod.escape(line)}</p>' for line in lines
    )
    html = f'<section style="{_NAV_SECTION_STYLE}">{paragraphs}</section>'
    # 与参考链接同口径：字数不计空白。
    return html, len(re.sub(r"\s+", "", "".join(lines)))


def _banner_text(limit_status, bytes_status, diagnostics):
    notes = []
    if limit_status == "error":
        notes.append("正文字数超过上限，需要拆分或删减")
    elif limit_status == "warning":
        notes.append("正文字数超过目标预算，建议人工复核")
    if bytes_status == "error":
        notes.append("正文 HTML 超过实测粘贴上限（约 10MB），必须拆分")
    elif bytes_status == "warning":
        notes.append("正文 HTML 接近实测粘贴上限（约 10MB），人工复核")
    n_err = sum(1 for d in diagnostics if d.level == LEVEL_ERROR)
    n_warn = sum(1 for d in diagnostics if d.level == LEVEL_WARNING)
    if n_err:
        notes.append(f"{n_err} 个错误需要人工处理（见 report.json）")
    if n_warn:
        notes.append(f"{n_warn} 条告警需要人工复核（见 report.json）")
    if not notes:
        return ""
    return "导出提示：" + "；".join(notes) + "。"


def _package_dir(spec):
    if spec.digest_kind == "collection":
        return [spec.collection.id]
    if spec.digest_kind == "series":
        return [spec.collection.id, spec.series.id]
    if spec.collection is not None and spec.series is not None:
        return [spec.collection.id, spec.series.id]
    return ["standalone"]


def _digest_page(spec, tree, specs, include_unpublished, site_base=""):
    """导读页（设计 §5：只列名称、摘要/目标、顺序和文章链接）。

    链接以导读页自己的目录为基准换算（系列导读和文章同目录）。
    """
    if spec.digest_kind == "collection":
        col = spec.collection
        from_dir = col.id
        series_entries = []
        by_series = {}
        for sid in col.series_order:
            s = tree.series.get((col.id, sid))
            if s is None or s.status != "active":
                continue
            series_entries.append(
                {
                    "series_id": sid,
                    "title": f"【{col.title}·{sid}】{s.title}",
                    "summary": s.summary,
                }
            )
            by_series[sid] = _article_entries(
                tree, specs, col.id, sid, include_unpublished, from_dir
            )
        return render_mod.collection_index_html(
            col, series_entries, by_series, site_base
        )
    s = spec.series
    col = spec.collection
    arts = _article_entries(
        tree, specs, col.id, s.id, include_unpublished, f"{col.id}/{s.id}"
    )
    return render_mod.series_index_html(s, col, arts)


def _article_entries(tree, specs, cid, sid, include_unpublished, from_dir):
    """导读目录条目。优先用文章 spec 的**最终标题**（编号+冲突解析后），
    保证目录与文章页不脱节；spec 缺席时退回 number_series 的编号决策。"""
    docs = tree.documents.get((cid, sid), [])
    published = [
        d
        for d in docs
        if d.status == metadata_mod.DOC_STATUS_PUBLISHED or include_unpublished
    ]
    numbered = {
        d.id: title for d, _i, title, _k in metadata_mod.number_series(published)
    }
    entries = []
    for d in sorted(published, key=lambda x: x.order):
        art_spec = next((sp for sp in specs if sp.doc is d), None)
        pkg = ""
        title = numbered[d.id]
        if art_spec is not None:
            pkg_path = "/".join(
                _package_dir(art_spec) + [render_mod.article_filename(art_spec)]
            )
            pkg = posixpath.relpath(pkg_path, from_dir)
            title = re.sub(
                r"^(?:【[^】]*】|[^｜]+｜[A-Za-z0-9_-]+\.)", "", art_spec.display_title
            )
        entries.append({"title": title, "package_path": pkg})
    return entries


def _manifest_article(
    spec,
    rel_path,
    lead,
    stats,
    assets,
    draft,
    generated,
    limit_status="unknown",
    html_bytes=0,
):
    return {
        "title": spec.display_title,
        "source": spec.source_rel,
        "generated": generated,
        "path": rel_path,
        "lead": lead,
        "stats": stats.as_dict(),
        "assets": assets,
        "draft": draft,
        "limit_status": limit_status,
        "html_bytes": html_bytes,
        "seq": spec.seq,
        "collection": spec.collection.id if spec.collection else None,
        "series": spec.series.id if spec.series else None,
        "permalink": spec.doc.permalink if spec.doc else None,
        "source_title_kept": spec.source_title_kept,
    }


def _build_manifest(args, results, manifest_articles, base_url, run_id):
    import hashlib

    def sha(path):
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 16), b""):
                h.update(chunk)
        return h.hexdigest()

    inputs = []
    for r in results:
        if r.spec.source_abs and os.path.isfile(r.spec.source_abs):
            inputs.append(
                {
                    "file": r.spec.source_rel or r.spec.source_abs,
                    "sha256": sha(r.spec.source_abs),
                }
            )
    inputs.sort(key=lambda x: x["file"])
    return {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "generator_version": GENERATOR_VERSION,
        "run_id": run_id,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "base_url": base_url,
        "limits": {
            "max_chars": args.max_chars
            if args.max_chars is not None
            else DEFAULT_MAX_CHARS,
            "max_chars_source": (
                MAX_CHARS_SOURCE_CLI
                if args.max_chars is not None
                else MAX_CHARS_SOURCE_DEFAULT
            ),
            # 50000 字为官方客服口径（非官方文档公示条款）；
            # HTML 10MB 为技术层面实测经验。两者口径分列，不互相冒充。
            "max_chars_verified_at": MAX_CHARS_VERIFIED_AT,
            "target_ratio": args.target_ratio,
            "html_bytes_limit": HTML_BYTES_LIMIT,
            "html_bytes_source": "technical-measurement-unofficial",
            "count_note": "字数=可见字符（不含排版空白）；HTML 字节按粘贴正文计量",
        },
        "scope": {
            "article": args.article,
            "series": args.series,
            "collection": args.collection,
            "include_unpublished": bool(args.include_unpublished),
        },
        "hierarchy": [
            {
                "collection": r.spec.collection.id if r.spec.collection else None,
                "collection_title": r.spec.collection.title
                if r.spec.collection
                else None,
                "series": r.spec.series.id if r.spec.series else None,
                "series_title": r.spec.series.title if r.spec.series else None,
                "seq": r.spec.seq,
                "title": r.spec.display_title,
            }
            for r in results
        ],
        "inputs": inputs,
        "articles": manifest_articles,
    }


def _build_report(run, results, args, base_url):
    diagnostics = sorted(run.diagnostics, key=lambda d: d.sort_key)
    per_article = []
    for r in results:
        per_article.append(
            {
                "title": r.spec.display_title,
                "source": r.spec.source_rel,
                "stats": r.stats.as_dict(),
                "limit_status": r.limit_status,
                "html_bytes": r.html_bytes,
                "splits": [s.as_dict() for s in r.splits],
                "diagnostics": [
                    d.as_dict() for d in sorted(r.diagnostics, key=lambda d: d.sort_key)
                ],
            }
        )
    return {
        "generator_version": GENERATOR_VERSION,
        "base_url": base_url,
        "summary": {
            "articles": len(results),
            "errors": len(run.errors),
            "warnings": len(run.warnings),
        },
        "config": {
            "max_chars": args.max_chars
            if args.max_chars is not None
            else DEFAULT_MAX_CHARS,
            "max_chars_source": (
                MAX_CHARS_SOURCE_CLI
                if args.max_chars is not None
                else MAX_CHARS_SOURCE_DEFAULT
            ),
            "target_ratio": args.target_ratio,
            "html_bytes_limit": HTML_BYTES_LIMIT,
            "count_whitespace": False,
            "count_title": False,
            "strict": bool(args.strict),
            "check_only": bool(args.check),
        },
        "diagnostics": [d.as_dict() for d in diagnostics],
        "articles": per_article,
    }


def _print_diagnostics(run):
    for d in sorted(run.diagnostics, key=lambda d: d.sort_key):
        print(d.format(), file=sys.stderr)


def main(argv=None):
    args = build_arg_parser().parse_args(argv)
    run = Run(args)

    if not (RATIO_RANGE[0] <= args.target_ratio <= RATIO_RANGE[1]):
        print(
            f"错误：--target-ratio 应在 {RATIO_RANGE[0]}–{RATIO_RANGE[1]} 之间",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if args.max_chars is not None and args.max_chars <= 0:
        print("错误：--max-chars 必须是正整数", file=sys.stderr)
        return EXIT_USAGE

    # --- 1. 知识树加载与校验（致命错误直接退，不生成半成品） ---
    try:
        tree = metadata_mod.load_knowledge(REPO_ROOT, run.diagnostics)
    except metadata_mod.MetadataError as exc:
        run.diag(
            LEVEL_ERROR, "META_LOAD_FAILED", "data/knowledge/content", message=str(exc)
        )
        tree = None

    # --- 2. 选择与排序 ---
    specs, digest_specs = [], []
    if tree is not None:
        if args.article:
            scope_kind, scope_value = "article", normalize_article_path(args.article)
        elif args.series:
            scope_kind, scope_value = "series", args.series
        else:
            scope_kind, scope_value = "collection", args.collection
        specs, digest_specs = metadata_mod.select_articles(
            tree,
            REPO_ROOT,
            scope_kind,
            scope_value,
            args.include_unpublished,
            run.diagnostics,
        )
        run.diagnostics.extend(metadata_mod.series_numbering_diagnostics(specs))

    fatal_meta = [d for d in run.errors if d.code.startswith(("META_", "BASE_"))]
    if fatal_meta:
        _print_diagnostics(run)
        print(
            f"错误：元数据层有 {len(fatal_meta)} 个致命问题，未生成发布包。",
            file=sys.stderr,
        )
        return EXIT_DIAGNOSTICS

    base_url = resolve_base_url(args, run)

    # --- 3. 输出目录规划；--check 不落盘 ---
    run_id = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
    if args.output:
        output_abs = os.path.abspath(args.output)
        if os.path.isdir(output_abs) and os.listdir(output_abs):
            print(
                f"错误：输出目录已存在且非空：{output_abs}。"
                f"首版不支持覆盖，请换新目录或清空后重试。",
                file=sys.stderr,
            )
            return EXIT_DIAGNOSTICS
    else:
        output_abs = os.path.join(REPO_ROOT, ".wechat-export", run_id)

    if args.check:
        tmp_dir = None
    else:
        tmp_parent = os.path.dirname(output_abs.rstrip(os.sep)) or "."
        os.makedirs(tmp_parent, exist_ok=True)
        tmp_dir = os.path.join(tmp_parent, f".wechat-export-tmp-{run_id}")
        os.makedirs(tmp_dir, exist_ok=True)

    # --- 4. 逐篇转换。资源直接拷进临时目录，最终原子改名。 ---
    results = []
    pages = {}
    manifest_articles = []
    readme_entries = []

    all_specs = list(specs) + list(digest_specs)
    # 导读页里带落点的策展条目（先修指向别的合集页）要拼站点绝对地址。
    site_base = _site_base(base_url)
    for spec in all_specs:
        rel_dir = "/".join(_package_dir(spec))
        rel_name = render_mod.article_filename(spec)
        rel_path = f"{rel_dir}/{rel_name}"
        draft = bool(spec.doc and spec.doc.status != metadata_mod.DOC_STATUS_PUBLISHED)
        if spec.generated:
            body_html = _digest_page(
                spec, tree, specs, args.include_unpublished, site_base
            )
            html_doc = render_mod.html_document(spec.display_title, body_html)
            stats = CountStats()
            stats.title_chars = len(spec.display_title)
            result = ArticleResult(
                spec=spec,
                html=html_doc,
                lead="",
                stats=stats,
                diagnostics=[],
                assets=[],
            )
            results.append(result)
            pages[rel_path] = html_doc
            readme_entries.append(
                {
                    "title": spec.display_title,
                    "source": "（导读，无源文件）",
                    "path": rel_path,
                    "draft": False,
                    "needs_human": False,
                }
            )
            manifest_articles.append(
                _manifest_article(
                    spec, rel_path, "", stats, [], draft=False, generated=True
                )
            )
            continue
        options = {
            # --check（tmp_dir=None）时走 dry_run：统计照常，不写文件。
            "article_dir_abs": os.path.join(tmp_dir or output_abs, rel_dir, "assets"),
            "dry_run": tmp_dir is None,
            # 字数缺省用官方客服口径（50000 字，2026-12-13）；显式 --max-chars 覆盖。
            "max_chars": args.max_chars
            if args.max_chars is not None
            else DEFAULT_MAX_CHARS,
            "max_chars_source": (
                MAX_CHARS_SOURCE_CLI
                if args.max_chars is not None
                else MAX_CHARS_SOURCE_DEFAULT
            ),
            "target_ratio": args.target_ratio,
            "split_suggestions": args.split_suggestions,
            "site_nav": args.site_nav,
            "max_table_cols": (
                args.max_table_cols
                if args.max_table_cols is not None
                else DEFAULT_MAX_TABLE_COLS
            ),
            "max_cell_chars": (
                args.max_cell_chars
                if args.max_cell_chars is not None
                else DEFAULT_MAX_CELL_CHARS
            ),
            "max_code_lines": (
                args.max_code_lines
                if args.max_code_lines is not None
                else DEFAULT_MAX_CODE_LINES
            ),
            # --check（tmp_dir=None）不渲染图表、不下载外链图：渲染要写缓存，
            # 下载要联网，而 --check 承诺不写任何文件。
            "diagram_cache": diagrams_mod.cache_dir(REPO_ROOT) if tmp_dir else None,
            "offline": args.offline,
            "fetch_images": bool(tmp_dir) and not args.offline,
        }
        try:
            result = convert_spec(run, spec, tree, base_url, options)
        except OSError as exc:
            run.diag(
                LEVEL_ERROR,
                "OUTPUT_WRITE_FAILED",
                spec.source_rel,
                message=f"读取或写出失败：{exc}",
            )
            continue
        results.append(result)
        pages[rel_path] = result.html
        readme_entries.append(
            {
                "title": spec.display_title,
                "source": spec.source_rel or "（导读）",
                "path": rel_path,
                "draft": draft,
                "needs_human": result.has_error,
            }
        )
        manifest_articles.append(
            _manifest_article(
                spec,
                rel_path,
                result.lead,
                result.stats,
                [a.as_dict() for a in result.assets],
                draft=draft,
                generated=False,
                limit_status=result.limit_status,
                html_bytes=result.html_bytes,
            )
        )

    # --- 5. 汇总、判定、写出 ---
    report = _build_report(run, results, args, base_url)
    manifest = _build_manifest(args, results, manifest_articles, base_url, run_id)

    if args.check:
        # --check 的失败口径：错误 + strict 告警 + 预算类告警（设计 §9 表：
        # BUDGET_OVER_LIMIT / BUDGET_NO_SAFE_SPLIT 在 --check 下非零）。
        budget_warnings = [d for d in run.warnings if d.code.startswith("BUDGET_")]
        n_fail = (
            len(run.errors)
            + len(budget_warnings)
            + (len(run.warnings) if args.strict else 0)
        )
        _print_diagnostics(run)
        if n_fail:
            print(
                f"--check：{n_fail} 个问题，退出码 1（未写任何文件）。", file=sys.stderr
            )
            return EXIT_DIAGNOSTICS
        print("--check：通过（未写任何文件）。", file=sys.stderr)
        return EXIT_OK

    readme = render_mod.package_readme(
        readme_entries, os.path.relpath(output_abs, REPO_ROOT)
    )
    try:
        render_mod.write_package_tree(
            output_abs, tmp_dir, manifest, report, readme, pages
        )
    except OSError as exc:
        run.diag(LEVEL_ERROR, "OUTPUT_WRITE_FAILED", output_abs, message=str(exc))
        _print_diagnostics(run)
        if tmp_dir and os.path.isdir(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)
        return EXIT_DIAGNOSTICS

    _print_diagnostics(run)
    print(f"发布包已生成：{output_abs}", file=sys.stderr)
    print(
        f"文章 {len(results)} 篇；错误 {len(run.errors)}，告警 {len(run.warnings)}。",
        file=sys.stderr,
    )
    if run.errors or (args.strict and run.warnings):
        return EXIT_DIAGNOSTICS
    return EXIT_OK


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:  # 堆栈只在 --debug 给（设计 §9）
        if "--debug" in sys.argv:
            raise
        print(f"错误：{exc}", file=sys.stderr)
        sys.exit(EXIT_DIAGNOSTICS)
