#!/usr/bin/env python3
"""校验媒介资产登记表与知识体系的接线。

**为什么要有这个检查器。** 视频是媒介资产，它必须能追溯回知识体系里的
合集 / 系列 / 文档（多渠道扩展设计 §10.1）。追溯关系登记在
`video/media/assets.json`，落地 URL 由它生成——所以登记错了、漏了、
跟 `video/publish/` 里的元数据对不上，这里就要红。

检查四件事：

1. **登记表本身**——`source_refs` 指向的合集 / 系列 / 文档真实存在，
   层级对得上，文章有 permalink、源文件在。
2. **登记完整性**——每个有发布元数据的期次都在登记表里（漏登记的期次
   出包时没有来源链接）。
3. **落地链接一致**——`video/publish/<期号>.json` 里写的 `url` 必须等于
   按登记表生成的那一条。手写的地址与生成的对不上，说明有一边过期了。
4. **成片路径约定**——变体路径落在 `video/out/` 下，且与期号对得上。

用法：

    python3 video/tools/check-media-assets.py
    python3 video/tools/check-media-assets.py --json

有 error 级问题时退出码非零。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
VIDEO_DIR = REPO_ROOT / "video"
if str(VIDEO_DIR) not in sys.path:
    sys.path.insert(0, str(VIDEO_DIR))

from pyv import lineage  # noqa: E402

PUBLISH_DIR = REPO_ROOT / "video" / "publish"
DOCS_DIR = REPO_ROOT / "docs"
ERROR = "error"
WARNING = "warning"

#: front matter 里声明期号的字段（契约七：母稿靠它进期号线）。
_EPISODE_FIELD = re.compile(r"^episode:\s*(\S+)\s*$", re.MULTILINE)


def find_drafts(docs_root: Path | None = None) -> dict[str, Path]:
    """期号 slug → 母稿路径。

    母稿是**唯一真相**：哪些文章是一期，由 front matter 的 `episode` 字段
    决定，没有第二张表。这里按契约七的口径扫一遍。
    """
    root = Path(docs_root) if docs_root else DOCS_DIR
    drafts: dict[str, Path] = {}
    if not root.is_dir():
        return drafts
    for path in sorted(root.rglob("*.md")):
        if path.name == "_index.md":
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        match = _EPISODE_FIELD.search(text)
        if match:
            drafts[match.group(1)] = path
    return drafts


def _episode_ids() -> list[str]:
    """有发布元数据的期次。"""
    if not PUBLISH_DIR.is_dir():
        return []
    return sorted(path.stem for path in PUBLISH_DIR.glob("*.json"))


def check(registry: dict[str, lineage.Asset],
          tree: lineage.KnowledgeTree) -> list[lineage.Finding]:
    """全量检查。"""
    findings: list[lineage.Finding] = []
    drafts = find_drafts()

    # 1. 登记表本身
    findings.extend(lineage.check_registry(registry, tree, REPO_ROOT))

    # 2. 登记完整性
    for episode in _episode_ids():
        if episode not in registry:
            findings.append(lineage.Finding(
                "lineage.unregistered", ERROR,
                f"这一期有发布元数据，但没在 `video/media/assets.json` 里登记"
                f"——出包时拿不到合集 / 系列 / 文章的来源链接", episode))

    # 3. 落地链接一致 + 4. 成片路径约定
    for episode in _episode_ids():
        asset = registry.get(episode)
        if asset is None:
            continue
        meta_path = PUBLISH_DIR / f"{episode}.json"
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        declared = str(meta.get("url", "") or "")
        generated = lineage.resolve(asset, tree).landing_url()
        if declared and generated and declared.rstrip("/") != generated.rstrip("/"):
            findings.append(lineage.Finding(
                "lineage.link-drift", ERROR,
                f"`{meta_path.name}` 的 url 是 {declared}，"
                f"按登记表生成的是 {generated}——两边对不上", episode))

        # 5. 第一条 document 引用必须是期号母稿（落地页就是它）
        draft = drafts.get(episode)
        if draft is not None:
            # 知识树里存的是**仓库相对路径**（`docs/source-tracks/...`），
            # 这里把绝对路径换回相对形态再查。
            try:
                relative = draft.resolve().relative_to(REPO_ROOT).as_posix()
            except ValueError:
                relative = draft.as_posix()
            document = tree.document_by_source(relative)
            refs = asset.refs_of("document")
            if document is None:
                findings.append(lineage.Finding(
                    "lineage.draft-unregistered", ERROR,
                    f"母稿 {relative} 没登记进知识树——落地页算不出来", episode))
            elif not refs or refs[0].id != document.id:
                actual = refs[0].id if refs else "（无）"
                findings.append(lineage.Finding(
                    "lineage.primary-document", ERROR,
                    f"第一条 document 引用是 {actual}，"
                    f"但期号母稿是 {document.id}（{relative}）"
                    f"——落地页指错文章了", episode))
        else:
            findings.append(lineage.Finding(
                "lineage.draft-missing", ERROR,
                f"找不到声明 `episode: {episode}` 的母稿", episode))

        expected = {
            "master-horizontal": f"video/out/{episode}.mp4",
            "vertical-no-brand": f"video/out/{episode}__vertical.mp4",
        }
        for output in asset.media_outputs:
            want = expected.get(output.variant)
            if want and output.path != want:
                findings.append(lineage.Finding(
                    "lineage.output-path", ERROR,
                    f"变体 {output.variant} 的路径是 {output.path}，"
                    f"按流水线约定应是 {want}", episode))

    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验媒介资产登记表")
    parser.add_argument("--registry", default=None,
                        help="登记表路径（默认 video/media/assets.json）")
    parser.add_argument("--json", action="store_true",
                        help="以 JSON 输出结果")
    args = parser.parse_args(argv)

    try:
        registry = lineage.load_registry(args.registry)
        tree = lineage.KnowledgeTree()
    except lineage.LineageError as error:
        print(f"错误：{error}", file=sys.stderr)
        return 1

    findings = check(registry, tree)
    errors = [f for f in findings if f.level == ERROR]
    warnings = [f for f in findings if f.level != ERROR]

    if args.json:
        print(json.dumps({
            "assets": len(registry),
            "errors": [f.__dict__ for f in errors],
            "warnings": [f.__dict__ for f in warnings],
        }, ensure_ascii=False, indent=2))
        return 1 if errors else 0

    print(f"媒介资产 {len(registry)} 条")
    for finding in errors:
        print(f"错误：{finding}")
    for finding in warnings:
        print(f"告警：{finding}")
    if not errors:
        print("接线一致：来源引用、落地链接、成片路径都对得上")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
