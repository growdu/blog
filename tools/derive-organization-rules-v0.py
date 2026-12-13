#!/usr/bin/env python3
"""从 docs/ 目录事实机械推导 organization-rules-v0.json（PR-4 迁移期工具）。

**一次性迁移期工具：PR-9（阶段 4-1，content-model/organization.yaml）
落地后删除本脚本与 v0 规则文件**——v0 规则是机械推导的迁移期脚手架，
不是内容模型权威（详设 §10-4.1：PR-9 从目录事实抽取路径映射并逐文档
比对解析结果）。

推导规则（机械、确定性、可重跑；同输入 → 逐字节同输出）：

1. **语料**：按 ``blog_builder.content.discover`` 的排除规则（内部工程
   目录 / 隐藏目录 / 扩展名白名单）walk 内容根（默认 ``docs/``），收集
   「直属 ≥1 个文档文件的目录」（doc-dirs）与全部文档文件。
2. **root 规则**：内容根下每个「含文档的顶层目录」一条 root 规则；
   其中 ``source-tracks/`` 声明 ``hierarchy: collection-series-document``
   （唯一的一个人工语义输入，见 ``HIERARCHY_BY_ROOT`` 常量——层级语义
   是声明不是推导，其它顶层目录的 root 规则不带 hierarchy）。
3. **主题规则**：每个 doc-dir（root 本身除外）一条 ``path_prefix`` 规则：
   ``topics = [目录名]``（详设 PR-4 简报：主题 id 取目录名），完整层级
   链显式写入 ``path_segments``。
4. **migration_fallback**：位于「层级 root 的下一层」（合集层）的主题
   规则声明 ``migration_fallback: true``——语义映射见
   ``blog_builder/content/organization.py`` 模块 docstring
   （ORG-002/003；镜像旧 ``data/learning-path.json`` 里 19 个合集全部
   显式声明 fallback_stage 的事实）。
5. **topics 表**：全部主题 id 去重排序；同名目录在不同分支共享同一
   topic id（机械推导的已知性质），冲突计数记入
   ``derived_from.duplicate_topic_ids``，完整层级链在 ``path_segments``。
6. **输出**：JSON ``indent=2`` + 尾部换行、键序固定、规则按 pattern
   排序；生成后用 ``parse_rules`` + ``validate_rules`` 回验，报 error
   级诊断即失败退出（不许带病落盘）。

用法::

    python3 tools/derive-organization-rules-v0.py            # 生成（默认路径）
    python3 tools/derive-organization-rules-v0.py --check    # 与已提交文件比对，幂等检查
    python3 tools/derive-organization-rules-v0.py --output /tmp/out.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

try:
    from blog_builder.content.discover import (
        DOCUMENT_EXTENSIONS,
        prune_excluded_dirs,
    )
    from blog_builder.content.organization import parse_rules, validate_rules
except ImportError:  # 直跑（非 venv editable 安装）时退回 src 布局
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from blog_builder.content.discover import (
        DOCUMENT_EXTENSIONS,
        prune_excluded_dirs,
    )
    from blog_builder.content.organization import parse_rules, validate_rules

DEFAULT_DOCS = REPO_ROOT / "docs"
DEFAULT_OUTPUT = REPO_ROOT / "src" / "blog_builder" / "content" / "organization-rules-v0.json"

#: root 规则的层级语义声明（§5.3）。这是本脚本**唯一**的人工语义输入：
#: 「source-tracks/ 是 collection-series-document 层级」是事实声明，
#: 推不出来的；其余顶层目录的 root 规则不带 hierarchy。
HIERARCHY_BY_ROOT = {
    "source-tracks": "collection-series-document",
}

MIGRATION_FALLBACK_NOTE = (
    "合集层规则：直属文档对应旧 classify 的 fallback_stage 吸收人群"
    "（ORG-002/003 语义映射见 blog_builder/content/organization.py）"
)


def _walk_corpus(content_root: Path) -> tuple[list[tuple[str, str]], list[str]]:
    """按 discover 的排除规则收集（目录, 文件名）与文档 rel_path。

    与 ``scan_content`` 同一套排除语义（内部工程目录整棵不进、隐藏
    目录/文件不进、扩展名白名单），但不解析 front matter、不查 git
    日期——推导只依赖路径事实，保持快速与确定。
    """
    files: list[tuple[str, str]] = []
    for dirpath, dirnames, filenames in os.walk(content_root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        prune_excluded_dirs(dirnames)
        rel_dir = Path(dirpath).relative_to(content_root).as_posix()
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            if os.path.splitext(name)[1].lower() not in DOCUMENT_EXTENSIONS:
                continue
            files.append((rel_dir, name))
    rel_paths = sorted(
        f"{d}/{f}" if d != "." else f for d, f in files
    )
    return files, rel_paths


def derive(content_root: Path) -> dict:
    """从目录事实推导规则文件 JSON（确定性：同输入同 dict）。"""
    if not content_root.is_dir():
        raise SystemExit(f"内容根不存在或不是目录: {content_root}")

    files, rel_paths = _walk_corpus(content_root)
    if not files:
        raise SystemExit(f"内容根里没有文档: {content_root}")

    # doc-dirs：直属 ≥1 个文档文件的目录（"." = 内容根本身，v0 不允许）。
    doc_dirs: set[str] = {d for d, _ in files if d != "."}
    if "." in {d for d, _ in files}:
        raise SystemExit(
            "内容根目录下直接存在文档文件——v0 推导要求所有文档都在"
            "顶层目录（领地 root）之下；请先调整目录结构"
        )

    # root 规则：含文档的顶层目录。
    top_dirs = sorted({d.split("/", 1)[0] for d in doc_dirs})
    roots = []
    for top in top_dirs:
        root_entry: dict[str, object] = {"path_prefix": f"{top}/"}
        hierarchy = HIERARCHY_BY_ROOT.get(top)
        if hierarchy:
            root_entry["hierarchy"] = hierarchy
            root_entry["note"] = (
                f"{top}/ 的语义：{hierarchy} 层级（v0 迁移期声明；"
                "层级名第一层 = 旧 track_match 对应的合集层）"
            )
        roots.append(root_entry)

    # 主题规则：每个 doc-dir 一条（root 领地本身除外——root 的直属文档
    # 由 root 规则承接，root 规则不产 topic，见 §6.2 的解释形状）。
    hierarchy_roots = {
        f"{top}/": HIERARCHY_BY_ROOT[top]
        for top in top_dirs
        if top in HIERARCHY_BY_ROOT
    }
    topic_dirs = doc_dirs - set(top_dirs)
    rules = []
    for doc_dir in sorted(topic_dirs):
        prefix = f"{doc_dir}/"
        basename = doc_dir.split("/")[-1]
        entry: dict[str, object] = {
            "path_prefix": prefix,
            "topics": [basename],
            # 层级段相对领地 root（§6.2 的解释形状：root 自身不进段，
            # root 下的目录链才是「已解析的目录层级」）。
            "path_segments": doc_dir.split("/")[1:],
        }
        # migration_fallback：层级 root 的下一层（合集层）。
        governing = next(
            (root for root in hierarchy_roots if doc_dir.startswith(root)),
            None,
        )
        if governing is not None and len(doc_dir.split("/")) == len(
            governing.strip("/").split("/")
        ) + 1:
            entry["migration_fallback"] = True
            entry["note"] = MIGRATION_FALLBACK_NOTE
        rules.append(entry)

    # topics 表：目录名去重排序；同名目录冲突计数进 derived_from。
    counts = _topic_counts(topic_dirs)
    topic_names = [basename for basename, _ in counts]
    duplicates = {
        basename: count for basename, count in counts if count > 1
    }
    digest_input = "\n".join(rel_paths) + "\n"
    derived_from = {
        "source": (
            "docs/ 目录树 @ 当前 commit（生成时工作区状态；"
            "docs/ 变化后必须重跑推导脚本保持一致）"
        ),
        "generator": "tools/derive-organization-rules-v0.py（PR-9 后删除）",
        "superseded_by": "PR-9（阶段 4-1）content-model/organization.yaml",
        "docs_tree_digest": "sha256:" + hashlib.sha256(
            digest_input.encode("utf-8")
        ).hexdigest(),
        "document_files": str(len(rel_paths)),
        "document_dirs": str(len(topic_dirs) + len(roots)),
        "duplicate_topic_ids": (
            ", ".join(f"{k}={v}" for k, v in sorted(duplicates.items()))
            or "-"
        ),
        "note": (
            "主题 id 取目录名（机械推导，不含策展语义）；同名目录在不同"
            "分支共享同一 topic id，完整层级链见各规则的 path_segments。"
            "本文件是迁移期脚手架，PR-9 换 curated 规则后删除。"
        ),
    }
    return {
        "version": 0,
        "kind": "organization-rules",
        "derived_from": derived_from,
        "roots": roots,
        "topics": sorted(set(topic_names)),
        "rules": rules,
    }


def _topic_counts(topic_dirs: set[str]) -> list[tuple[str, int]]:
    """主题 id（目录名）→ 使用它的主题规则目录数，按 id 排序。"""
    counts: dict[str, int] = {}
    for doc_dir in sorted(topic_dirs):
        basename = doc_dir.split("/")[-1]
        counts[basename] = counts.get(basename, 0) + 1
    return sorted(counts.items())


def render(data: dict) -> str:
    """确定性序列化：固定键序 + indent=2 + 尾部换行（§4.4 编码规则）。"""
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def _self_check(data: dict, rel_paths: list[str]) -> None:
    """回验：解析回去跑静态检查，error 级诊断 = 推导失败（不许带病落盘）。"""
    rules = parse_rules(data, source_path="organization-rules-v0.json(derived)")
    diagnostics = validate_rules(rules, rel_paths)
    blocking = [d for d in diagnostics if d.severity in ("error", "warning")]
    if blocking:
        for d in blocking:
            print(d.render(), file=sys.stderr)
        raise SystemExit(
            f"推导结果未通过静态检查（{len(blocking)} 条 error/warning），"
            "拒绝写出"
        )
    for d in diagnostics:
        print(f"self-check info: {d.render()}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--docs", type=Path, default=DEFAULT_DOCS,
                        help="内容根目录（默认 docs/）")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT,
                        help="规则文件输出路径（默认 v0 文件）")
    parser.add_argument("--check", action="store_true",
                        help="不写文件，与现有输出比对（幂等检查，不同则退出码 1）")
    args = parser.parse_args(argv)

    data = derive(args.docs)
    _self_check(data, _walk_corpus(args.docs)[1])
    text = render(data)

    if args.check:
        if not args.output.is_file():
            print(f"--check：输出文件不存在: {args.output}", file=sys.stderr)
            return 1
        existing = args.output.read_text(encoding="utf-8")
        if existing == text:
            print(f"--check 通过：{args.output} 与重新推导的输出逐字节一致")
            return 0
        print(
            f"--check 失败：{args.output} 与重新推导的输出不一致"
            "（docs/ 目录变化后需重跑推导并提交新文件）",
            file=sys.stderr,
        )
        return 1

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(text, encoding="utf-8")
    print(
        f"写出 {args.output}：{len(data['roots'])} 条 root 规则，"
        f"{len(data['rules'])} 条主题规则，{len(data['topics'])} 个主题 id"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
