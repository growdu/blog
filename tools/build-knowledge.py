#!/usr/bin/env python3
"""知识元数据树（``data/knowledge/``）的引导与校验。

对应 ``review/specs/2026-12-11-growdu-learning-platform-information-architecture.md``
的 Phase 0（盘点映射）与 Phase 1（数据模型与校验）。

两个子命令：

``bootstrap``
    从现有归类（``learning-path.json`` 的规则 + ``docs/`` 语料）派生出
    ``content/`` 初版：合集 = 规则表的 ``tracks``（旧称赛道，13 个 active +
    6 个 archived），系列 = 规则表的 ``stages``（旧称阶段），文档 =
    语料里的每一篇文章（登记 ``source`` 源路径与
    ``permalink``）。**这是迁移期的引导**：Phase 1 的单一事实源约定是
    知识元数据，但初版数据不该手抄 900 行——从既有归类派生、提交、
    之后按编辑决策修订。重复跑输出逐字节稳定（幂等）。

``validate``
    校验知识树：schema 必填段、id 唯一、引用可解析（合集↔系列↔文档）、
    文档 ``source`` 文件存在、语料全覆盖（每篇已归类文章都有登记，
    每条登记都对应一篇真实文章）、permalink 唯一。编辑缺口
    （合集缺边界/先修、文档缺摘要）报**警告**不报错——那是编辑待办，
    不是结构损坏。

**Phase 1 的边界**（设计文档 §10 Phase 1）：不搬文章源文件、不改
permalink、不生成页面——页面（合集总览升级、合集主页、系列页）是
Phase 2 的事。

用法::

    python3 tools/build-knowledge.py bootstrap     # 派生初版（需先跑 sync）
    python3 tools/build-knowledge.py validate      # 校验（CI 安全，只读 docs/）

退出码：0 = 通过；1 = 校验发现结构性错误。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import urllib.parse
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
KB_DIR = REPO_ROOT / "data" / "knowledge"
CONTENT_DIR = KB_DIR / "content"
DOCS_DIR = REPO_ROOT / "docs"
POSTS_DIR = REPO_ROOT / "source" / "_posts"
RULES_FILE = REPO_ROOT / "data" / "learning-path.json"

SUPPORTED_SCHEMA = {"1.0"}
TODAY = dt.date.today().isoformat()


sys.path.insert(0, str(REPO_ROOT / "tools"))
sys.path.insert(0, str(REPO_ROOT / "src"))
from blog_builder import corpus


def _load_build_lp():
    return corpus


def flatten_walk(docs_dir: Path = DOCS_DIR) -> dict[str, str]:
    """``docs/`` 展平规则：扁平 rel（无扩展名）→ 实际文件路径（带扩展名）。

    与 ``build-learning-path.docs_corpus`` / sync 的展平规则一致
    （index.md → 父目录/包名、html 加 -html 后缀）。bootstrap 用它把
    语料里的 rel 映回 ``docs/`` 里的真实源文件；validate 用它把登记的
    ``source`` 还原成 rel 来对语料。这是有意的第三份重复——三处
    （docs_corpus、sync、这里）必须保持同一套规则，corpus_mismatch
    那条守卫盯着其中两处。
    """
    mapping: dict[str, str] = {}
    for root, dirs, files in os.walk(docs_dir):
        dirs[:] = [d for d in dirs
                   if not d.startswith(".") and d.lower() not in
                   _load_build_lp().EXCLUDED_DIR_NAMES]
        for name in sorted(files):
            if name.startswith("."):
                continue
            ext = os.path.splitext(name)[1].lower()
            if ext not in (".md", ".html", ".htm"):
                continue
            if name in ("_index.md", "_index.html", "_index.htm"):
                continue
            rel = os.path.relpath(os.path.join(root, name), docs_dir)
            fdir = os.path.dirname(rel)
            if name == "index.md":
                slug = os.path.basename(fdir)
                parent = os.path.dirname(fdir)
                flat = os.path.join(parent, slug) if parent and parent != "." else slug
            elif ext in (".html", ".htm"):
                slug = os.path.splitext(name)[0]
                if not slug.endswith("-html"):
                    slug += "-html"
                flat = os.path.join(fdir, slug) if fdir and fdir != "." else slug
            else:
                stem = os.path.splitext(name)[0]
                flat = os.path.join(fdir, stem) if fdir and fdir != "." else stem
            mapping[flat.replace(os.sep, "/")] = rel.replace(os.sep, "/")
    return mapping


def doc_slug(rel_flat: str, stage_dir: str) -> str:
    """文章的稳定 id：剥掉合集/系列目录前缀，斜杠换连字符。

    ``source-tracks/postgresql/L03-storage/pgsql_page`` 且系列目录为
    ``L03-storage`` 时得到 ``pgsql_page``。剥不掉前缀（材料稿放在
    系列目录之外）就退回全 rel 的连字符形式——id 只求稳定唯一，
    不求好看。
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


def classify_docs():
    """docs/ 语料 + 学习路径规则 → (tracks, unclassified, rules, file_map)。

    docs_corpus 给的是**展平 rel**（无扩展名）——bootstrap 之外，
    validate 也用它做「语料全覆盖」检查（不需要 source/_posts，
    CI 上能跑）。
    """
    lp = _load_build_lp()
    rules = json.loads(RULES_FILE.read_text(encoding="utf-8"))
    posts = lp.docs_corpus()
    tracks, unclassified = lp.classify(posts, rules)
    return lp, rules, posts, tracks, unclassified, flatten_walk()


def cmd_bootstrap(argv=None) -> int:
    ap = argparse.ArgumentParser(description="派生知识元数据树初版")
    ap.add_argument("--out", default=str(CONTENT_DIR),
                    help="content 树写到哪（默认 data/knowledge/content）")
    args = ap.parse_args(argv)

    if not POSTS_DIR.is_dir():
        print("没有 {} —— 先跑 python3 tools/sync-hexo.py"
              "（permalink 要从 sync 产物里取）".format(POSTS_DIR))
        return 2

    lp = _load_build_lp()
    rules = json.loads(RULES_FILE.read_text(encoding="utf-8"))
    from docsource import html_description
    posts = lp.read_posts(POSTS_DIR)
    tracks, unclassified = lp.classify(posts, rules)
    if unclassified:
        print("有 {} 篇文章没归类（先跑 learning-path 的归类检查再引导）".format(
            len(unclassified)))
        return 2
    file_map = flatten_walk()

    out = Path(args.out)
    by_track = {t["id"]: t for t in tracks}
    n_series = 0
    n_docs = 0

    collections_items = []
    for idx, track in enumerate(tracks):
        cid = track["id"]
        status = "archived" if track.get("historical") else "active"
        stage_ids = [s["id"] for s in track["stages"]]
        skipped_video = 0
        audience = (track.get("audience") or "").strip()
        goal = (track.get("goal") or "").strip()
        # 规则表里拆好的「读完能做什么」（多条可验证能力）优先；没拆的
        # 合集照旧拿整段 goal 当唯一一条 —— 结构字段与规则表同源。
        outcomes = [str(o).strip() for o in (track.get("outcomes") or [])
                    if str(o).strip()]
        collections_items.append({
            "id": cid,
            "file": "collections/{}.json".format(cid),
            "order": idx * 10,
            "status": status,
        })

        # 编辑字段就地保留：重跑引导只重派生结构（id/标题/简介/系列顺序/
        # 状态），不冲掉手工策展（边界、先修、相邻合集、更新时间）。
        cpath = out / "collections" / "{}.json".format(cid)
        existing = {}
        if cpath.is_file():
            try:
                existing = json.loads(cpath.read_text(encoding="utf-8")) or {}
            except ValueError:
                existing = {}
        collection = {
            "id": cid,
            "title": track["title"],
            "subtitle": "",
            "summary": track.get("summary", ""),
            "scope": {"includes": [], "excludes": []},
            "audience": [audience] if audience else [],
            "prerequisites": [],
            "outcomes": outcomes or ([goal] if goal else []),
            "status": status,
            "series_order": stage_ids,
            "recommended_start_series": stage_ids[0] if stage_ids else None,
            "related_collections": [],
            "updated_at": TODAY,
        }
        if "migration_note" not in existing:
            collection["migration_note"] = (
                "结构由 learning-path.json 派生（tools/build-knowledge.py"
                " bootstrap）；scope/prerequisites/related_collections 为"
                "编辑字段，就地策展。")
        for key in ("subtitle", "scope", "prerequisites", "outcomes",
                    "audience", "related_collections", "updated_at",
                    "migration_note", "series_topics"):
            if key in existing and existing[key] not in (None, [], ""):
                collection[key] = existing[key]
        cdir = out / "collections"
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "{}.json".format(cid)).write_text(
            json.dumps(collection, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")

        for s_idx, stage in enumerate(track["stages"]):
            stage_id = stage["id"]
            stage_dir = stage.get("dir") or ""
            series_file = "series/{}-{}.json".format(cid, stage_id)
            docs_file = "documents/{}-{}.json".format(cid, stage_id)
            # 子阶段与主线标记：runtime 系列自带 children(含各自的
            # posts)与 spine_posts(已解析的主线文章)——子阶段写进系列文件的
            # stages，文档只登记 stage_id（不重复子阶段的事实，见设计 §4.3）。
            child_of = {}
            sub_stages = []
            for c_idx, ch in enumerate(stage.get("children") or []):
                sub_stages.append({
                    "id": ch.get("id"),
                    "order": c_idx * 10,
                    "title": ch.get("title", ""),
                    "goal": ch.get("goal", ""),
                })
                for p2 in ch.get("posts") or []:
                    child_of[p2["rel"]] = ch.get("id")
            spine_rels = {p2["rel"] for p2 in stage.get("spine_posts") or []}
            series = {
                "id": stage_id,
                "collection_id": cid,
                "title": stage["title"],
                "summary": stage.get("goal", ""),
                "learning_goal": stage.get("goal", ""),
                "order": s_idx * 10,
                "status": status,
            }
            if sub_stages:
                series["stages"] = sub_stages
            items = []
            seen_ids = set()
            for i, post in enumerate(stage.get("posts") or []):
                item_id = doc_slug(post["rel"], stage_dir)
                base, n = item_id, 2
                while item_id in seen_ids:
                    item_id = "{}-{}".format(base, n)
                    n += 1
                seen_ids.add(item_id)
                source = file_map.get(post["rel"])
                if not source:
                    # video/* 是 build-video-pages.py 生成的视频内容单元
                    # （媒介资产层，见多渠道扩展设计的系列 B），不是知识文档。
                    if post["rel"].startswith("video/"):
                        skipped_video += 1
                        continue
                    print("警告：{} 的源文件找不到（{}）".format(
                        post["rel"], cid))
                    continue
                meta_desc = ""
                try:
                    text = (DOCS_DIR / source).read_text(
                        encoding="utf-8", errors="replace")
                    m = re.match(r"^---\s*\n(.*?)\n---", text, re.S)
                    if source.lower().endswith((".html", ".htm")):
                        meta_desc = html_description(text)
                    elif m:
                        dm = re.search(
                            r"^description:\s*[\"']?(.*?)[\"']?\s*$",
                            m.group(1), re.M)
                        if dm:
                            meta_desc = dm.group(1).strip()
                except OSError:
                    pass
                item = {
                    "id": item_id,
                    "title": post["title"],
                    "source": "docs/" + source,
                    "permalink": post["url"],
                    "order": i * 10,
                    "role": "core",
                    "status": "published",
                    # 摘要抽自文章自己的 description(757/758 篇有)——
                    # 不是编出来的,是文章 front matter 的原文。
                    "summary": meta_desc,
                }
                grp = child_of.get(post["rel"])
                if grp:
                    item["stage_id"] = grp
                if post["rel"] in spine_rels:
                    item["spine"] = True
                items.append(item)
            documents = {
                "series_id": stage_id,
                "collection_id": cid,
                "items": items,
            }
            (out / "series").mkdir(parents=True, exist_ok=True)
            (out / "documents").mkdir(parents=True, exist_ok=True)
            (out / series_file).write_text(
                json.dumps(series, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8")
            (out / docs_file).write_text(
                json.dumps(documents, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8")
            n_series += 1
            n_docs += len(items)
        if skipped_video:
            print("跳过 {} 个视频内容单元（video/*，媒介资产层负责）".format(
                skipped_video))
            skipped_video = 0

    (out / "collections.json").write_text(
        json.dumps({"items": collections_items}, ensure_ascii=False, indent=2)
        + "\n",
        encoding="utf-8")
    print("Wrote {}: {} collections / {} series / {} documents".format(
        out, len(collections_items), n_series, n_docs))
    return 0


# --- validate ---------------------------------------------------------------


def _load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"__error__": str(exc)}


def cmd_validate(argv=None) -> int:
    ap = argparse.ArgumentParser(description="校验知识元数据树")
    ap.add_argument("--kb", default=str(KB_DIR),
                    help="知识树根（默认 data/knowledge）")
    ap.add_argument("--docs", default=str(DOCS_DIR),
                    help="文章语料根（默认 docs）")
    ap.add_argument("--check-coverage", action="store_true",
                    help="对照 learning-path 规则做语料全覆盖检查"
                         "（只对真实仓库树有意义）")
    args = ap.parse_args(argv)
    check_coverage = args.check_coverage

    kb = Path(args.kb)
    docs = Path(args.docs)
    errors: list[str] = []
    warnings: list[str] = []

    platform_path = kb / "platform.json"
    if not platform_path.is_file():
        print("缺少 {} —— 平台框架配置必须先就位".format(platform_path))
        return 1
    platform = _load_json(platform_path)
    if "__error__" in platform:
        errors.append("platform.json 解析失败：{}".format(platform["__error__"]))
    else:
        if platform.get("schema_version") not in SUPPORTED_SCHEMA:
            errors.append("platform.json 的 schema_version 不受支持：{!r}".format(
                platform.get("schema_version")))
        for section in ("platform", "routes", "enums", "presentation",
                        "validation"):
            if section not in platform:
                errors.append("platform.json 缺少 {} 段".format(section))

    index_path = kb / "content" / "collections.json"
    if not index_path.is_file():
        errors.append("缺少 content/collections.json —— 合集目录必须先就位")
        print("\n".join("错误：" + e for e in errors) or "校验通过")
        return 1
    index = _load_json(index_path)
    items = index.get("items") if isinstance(index, dict) else None
    if not isinstance(items, list) or not items:
        errors.append("collections.json 里没有合集条目")

    seen_collection_ids = set()
    collection_records = {}
    for item in items:
        cid = item.get("id")
        if not cid:
            errors.append("collections.json 有条目缺 id")
            continue
        if cid in seen_collection_ids:
            errors.append("合集 id 重复：{}".format(cid))
        seen_collection_ids.add(cid)
        expected_file = "collections/{}.json".format(cid)
        if item.get("file") != expected_file:
            errors.append("合集 {} 的 file 应为 {}，实为 {}".format(
                cid, expected_file, item.get("file")))
        cpath = kb / "content" / expected_file
        coll = _load_json(cpath)
        if "__error__" in coll:
            errors.append("合集 {} 解析失败：{}".format(cid, coll["__error__"]))
            continue
        if coll.get("id") != cid:
            errors.append("合集文件 {} 的 id（{}）与目录不一致".format(
                cpath.name, coll.get("id")))
        if not coll.get("summary"):
            errors.append("合集 {} 缺 summary".format(cid))
        if not coll.get("series_order"):
            errors.append("合集 {} 的 series_order 为空 —— 至少要有一个系列"
                          "（或明确的筹备状态）".format(cid))
        for key in ("scope", "audience", "prerequisites", "outcomes"):
            if not coll.get(key):
                warnings.append("合集 {} 缺 {}（编辑待补）".format(cid, key))
        if coll.get("updated_at") is None:
            warnings.append("合集 {} 缺 updated_at".format(cid))
        collection_records[cid] = coll

    seen_series_ids = set()
    seen_orders = {}
    series_stage_ids = {}
    for cid, coll in collection_records.items():
        for sid in coll.get("series_order") or []:
            key = (cid, sid)
            if key in seen_series_ids:
                errors.append("系列重复登记：{}（{}）".format(sid, cid))
            seen_series_ids.add(key)
            spath = kb / "content" / "series" / "{}-{}.json".format(cid, sid)
            series = _load_json(spath)
            if "__error__" in series:
                errors.append("系列 {}（{}）解析失败：{}".format(
                    sid, cid, series["__error__"]))
                continue
            if series.get("id") != sid:
                errors.append("系列文件 {} 的 id（{}）不一致".format(
                    spath.name, series.get("id")))
            if series.get("collection_id") != cid:
                errors.append("系列 {} 的 collection_id（{}）与所属合集（{}）"
                              "不一致".format(sid, series.get("collection_id"), cid))
            order = series.get("order")
            if not isinstance(order, int):
                errors.append("系列 {}（{}）缺整数 order".format(sid, cid))
            elif order in seen_orders.setdefault(cid, set()):
                errors.append("合集 {} 里系列 order 重复：{}".format(cid, order))
            else:
                seen_orders[cid].add(order)
            # 子阶段：id 唯一、order 唯一、标题非空
            stage_ids = set()
            stage_orders = set()
            for st in series.get("stages") or []:
                stid = st.get("id")
                if not stid:
                    errors.append("系列 {}（{}）的子阶段缺 id".format(sid, cid))
                    continue
                if stid in stage_ids:
                    errors.append("系列 {}（{}）子阶段 id 重复：{}".format(
                        sid, cid, stid))
                stage_ids.add(stid)
                if not st.get("title"):
                    errors.append("系列 {}（{}）子阶段 {} 缺标题".format(
                        sid, cid, stid))
                st_order = st.get("order")
                if st_order in stage_orders:
                    errors.append("系列 {}（{}）子阶段 order 重复：{}".format(
                        sid, cid, st_order))
                stage_orders.add(st_order)
            series_stage_ids[(cid, sid)] = stage_ids

    seen_doc_ids = set()
    seen_permas = set()
    seen_orders_d = {}
    registered_sources = set()
    dpath_glob = kb / "content" / "documents"
    for dpath in sorted(dpath_glob.glob("*.json")) if dpath_glob.is_dir() else []:
        registry = _load_json(dpath)
        if "__error__" in registry:
            errors.append("文档登记 {} 解析失败：{}".format(
                dpath.name, registry["__error__"]))
            continue
        sid = registry.get("series_id")
        cid = registry.get("collection_id")
        if (cid, sid) not in seen_series_ids:
            errors.append("文档登记 {} 指向不存在的系列（{} / {}）".format(
                dpath.name, cid, sid))
            continue
        items = registry.get("items")
        if not isinstance(items, list):
            errors.append("文档登记 {} 缺 items".format(dpath.name))
            continue
        for item in items:
            iid = item.get("id")
            key = (cid, sid, iid)
            if iid is None or key in seen_doc_ids:
                errors.append("文档 id 重复或缺失：{}（{} / {}）".format(
                    iid, cid, sid))
                continue
            seen_doc_ids.add(key)
            if item.get("order") is None:
                errors.append("文档 {} 缺 order".format(iid))
            elif item["order"] in seen_orders_d.setdefault((cid, sid), set()):
                errors.append("系列 {}/{} 里文档 order 重复：{}".format(
                    cid, sid, item["order"]))
            else:
                seen_orders_d[(cid, sid)].add(item["order"])
            source = item.get("source") or ""
            registered_sources.add(source)
            spath = docs / Path(source).relative_to("docs") if source.startswith("docs/") else None
            if spath is None or not spath.is_file():
                errors.append("文档 {} 的 source 不存在：{}".format(iid, source))
            perma = item.get("permalink")
            if not perma:
                errors.append("文档 {} 缺 permalink".format(iid))
            elif perma in seen_permas:
                errors.append("permalink 重复：{}（{}）".format(perma, iid))
            else:
                seen_permas.add(perma)
            if item.get("role") not in platform.get("enums", {}).get(
                    "document_role", []):
                errors.append("文档 {} 的 role 非法：{!r}".format(
                    iid, item.get("role")))
            stage_id = item.get("stage_id")
            if stage_id is not None:
                known = series_stage_ids.get((cid, sid))
                if known is not None and stage_id not in known:
                    errors.append("文档 {} 的 stage_id（{}）不在系列 {}/{} 的"
                                  "子阶段里".format(iid, stage_id, cid, sid))
            if not item.get("summary"):
                warnings.append("文档 {}/{} 缺 summary（编辑待补）".format(
                    cid, iid))

    # 语料全覆盖：每篇已归类的文章都要有登记；每条登记都要对应一篇真文章。
    # 只在 --check-coverage（真实仓库树）时跑 —— 任意 tmp 树套真实规则
    # 必然「未归类」，那是语义错误不是结构错误（2026-12-11 修正）。
    corpus_flat = set()
    if check_coverage:
        try:
            lp = _load_build_lp()
            rules = json.loads(RULES_FILE.read_text(encoding="utf-8"))
            posts = lp.docs_corpus(Path(args.docs))
            tracks, unclassified = lp.classify(posts, rules)
            if unclassified:
                errors.append("有 {} 篇文章没归到任何合集 —— 先补 learning-path"
                              " 规则".format(len(unclassified)))
            corpus_flat = {p["rel"] for p in posts}
        except Exception as exc:  # noqa: BLE001 校验器自身不许被语料异常打崩
            warnings.append("语料全覆盖检查跳过（{}）".format(exc))
            corpus_flat = set()
    else:
        warnings.append("未做语料全覆盖检查（--check-coverage 只对真实仓库树"
                        "有意义）")
    registered_flat = set()
    for source in registered_sources:
        rel = source[len("docs/"):] if source.startswith("docs/") else source
        flat = _flat_from_file(rel)
        registered_flat.add(flat)
    if check_coverage:
        for rel in sorted(corpus_flat - registered_flat):
            errors.append("文章漏登记：{}（已归类但没有文档登记）".format(rel))
        for rel in sorted(registered_flat - corpus_flat):
            errors.append("登记指向语料之外的文件：{}".format(rel))

    report = []
    if errors:
        report.append("结构错误 {} 条：".format(len(errors)))
        report += ["  ✗ " + e for e in errors]
    if warnings:
        report.append("编辑待办 {} 条（不拦构建）：".format(len(warnings)))
        report += ["  △ " + w for w in warnings[:40]]
        if len(warnings) > 40:
            report.append("  … 还有 {} 条".format(len(warnings) - 40))
    print("\n".join(report) if report else "知识树校验通过。")
    return 1 if errors else 0


def _flat_from_file(rel_with_ext: str) -> str:
    """把 ``docs/`` 相对文件路径还原成展平 rel（flatten_walk 的逆）。

    index.md → 父目录/包名；html 的 -html 后缀去掉；其余去扩展名。
    """
    s = rel_with_ext.replace(os.sep, "/")
    if s.endswith("/index.md"):
        return s[: -len("/index.md")]
    for ext in (".html", ".htm"):
        # flatten_walk 给 html 文章的 stem 加 -html 后缀，但**stem 已以
        # -html 结尾时不重复加**（逆运算必须带同一守卫——2026-12-11 修正：
        # 无条件追加会让 ddl同步架构-html.html 这类文件名的对照错位）。
        if s.endswith(ext):
            s = s[: -len(ext)]
            if not s.endswith("-html"):
                s += "-html"
            return s
    if s.endswith(".md"):
        return s[: -len(".md")]
    return s



# --- runtime:发面包屑索引给文章页（Phase 2） ---------------------------------




# --- pages:系列独立页（Phase 2 收尾） ----------------------------------------


#: 系列页主题组里允许的内容类型标注（``series_topics`` 的 ``tag`` 字段）。
#: 与展示优化方案 §6 的标签表一致；「源码深挖」是缺省值，不写标注就是它。
#: 2026-12-14 大模型开发合集接入同一机制，补三个内容深度标签
#: （llm-dev 方案 §5：起步/进阶/深挖标深度，实操标形式）。
_TOPIC_TAGS = ("源码深挖", "实操", "设计资料", "参考", "选型",
               "起步", "进阶", "深挖")


def _validate_topic_map(topic_cfg: dict, items: list, label: str) -> list[str]:
    """系列主题策展（``series_topics``）与登记条目对得上才算过。

    四种错都要拦：

    1. 组里登记了**不存在的条目**（文章改名 / 删掉之后策展没跟上）；
    2. 一篇进了**两个组** —— 页面上它会静默出现两次；
    3. 非主线条目**没进任何组** —— 新文章进来忘了策展，
       页面会静默少一篇；
    4. 主线条目（``spine``）混进了主题组 —— 主线在「主线章节」那一节
       单独呈现，再进组就是第二次出现。

    两种挂法（2026-12-14 大模型开发合集接入）：

    - ``topic_groups``：按**子阶段**分组（dict，键 = 子阶段 id）——
      postgresql 试点那种有子阶段的系列。没有子阶段的条目（如
      ``-html`` 美化版）不要求入组，它们落「其它材料」。
    - ``series_groups``：**系列级**分组（list，不经过子阶段）——
      llm-dev 这种没有子阶段的系列。此时系列里每一篇非主线条目
      都必须进组 —— 没有子阶段可兜底，漏一篇页面就少一篇。

    两组互斥使用；同一条策展里同时写 ``topic_groups`` 与
    ``series_groups`` 也合法（各自校验、共享去重），但渲染只走一层。
    """
    problems = []
    groups = topic_cfg.get("topic_groups") or {}
    series_groups = topic_cfg.get("series_groups") or []
    by_id = {it["id"]: it for it in items}
    stage_ids = {it.get("stage_id") for it in items if it.get("stage_id")}
    seen = {}

    def _check_group_list(group_list, where_prefix):
        for gi, group in enumerate(group_list or []):
            for di, d in enumerate(group.get("docs") or []):
                did = d.get("id")
                where = "{} 第 {} 组第 {} 条".format(where_prefix, gi + 1, di + 1)
                if did not in by_id:
                    problems.append("{}：{} 指向不存在的登记条目 {!r}".format(
                        label, where, did))
                    continue
                if by_id[did].get("spine"):
                    problems.append("{}：{} 是主线条目，只进「主线章节」节，"
                                    "不进主题组".format(label, did))
                if did in seen:
                    problems.append("{}：条目 {} 同时进了 {} 和 {}".format(
                        label, did, seen[did], where))
                seen[did] = where
                tag = d.get("tag")
                if tag is not None and tag not in _TOPIC_TAGS:
                    problems.append("{}：条目 {} 的标注 {!r} 不在允许值里（{}）".format(
                        label, did, tag, " / ".join(_TOPIC_TAGS)))

    for sid, group_list in groups.items():
        if sid not in stage_ids:
            problems.append("{}：主题组挂在 {} 上，但登记条目里没有这个子阶段".format(
                label, sid))
        _check_group_list(group_list, sid)
    _check_group_list(series_groups, "系列级")

    for it in items:
        if it.get("spine"):
            continue
        # 子阶段挂法下，没归到子阶段的条目（美化版等）不要求入组；
        # 系列级挂法没有这层兜底 —— 每一篇都得有个归宿。
        if not it.get("stage_id") and not series_groups:
            continue
        if it["id"] not in seen:
            problems.append("{}：登记条目 {}（{}）没进任何主题组 —— "
                            "新文章进系列时要同时更新 series_topics".format(
                                label, it["id"],
                                it.get("stage_id") or "系列级"))
    return problems


def cmd_pages(argv=None) -> int:
    """从知识树生成系列独立页（``source/learning/<cid>/<sid>/index.md``）。

    系列页 = 三级导航的第三级（§5.4）：面包屑、系列目标、按登记顺序的
    文档路线（role 区分主线/选读/参考）、前后系列导航、返回合集。
    不动合集页与文章 permalink；学习路径规则仍由 build-learning-path 管。
    """
    ap = argparse.ArgumentParser(description="生成系列独立页")
    ap.add_argument("--kb", default=str(KB_DIR))
    ap.add_argument("--out", default=str(REPO_ROOT / "source" / "learning"))
    args = ap.parse_args(argv)

    content = Path(args.kb) / "content"
    out_root = Path(args.out)
    from site_root import rooted_path

    def article_url(item):
        return rooted_path(item["permalink"]) if item.get("permalink") else "#"

    n_pages = 0
    # 系列页的完成状态行（留存优化方案 阶段A）：「共 N 篇 · 最新一篇
    # 发布于 X」。日期来自 ``source/_posts`` 的 front matter —— sync
    # 已经把 date-overrides / git 日期都算好写进去了，这里不重算第二遍。
    # 反查表的键与 cmd_runtime 的键同一口径：解码形态、去尾斜杠。
    # 没有 source/_posts（没跑 sync）时降级为不渲染这一行，不报错。
    date_by_url: dict[str, str] = {}
    if POSTS_DIR.is_dir():
        lp = _load_build_lp()  # 它自己会把 tools/ 挂进 sys.path
        from site_root import permalink  # noqa: E402
        for p in lp.read_posts(POSTS_DIR):
            if not p.get("date"):
                continue
            key = urllib.parse.unquote(
                permalink(p["date"], p["rel"], root="")).rstrip("/")
            date_by_url[key] = p["date"][:10]
    for cpath in sorted((content / "collections").glob("*.json")):
        coll = _load_json(cpath)
        if "__error__" in coll:
            print("警告：{} 解析失败，跳过".format(cpath.name))
            continue
        cid = coll.get("id")
        ctitle = coll.get("title", cid)
        csummary = coll.get("summary", "")
        for sid in coll.get("series_order") or []:
            spath = content / "series" / "{}-{}.json".format(cid, sid)
            series = _load_json(spath)
            if "__error__" in series:
                continue
            dpath = content / "documents" / "{}-{}.json".format(cid, sid)
            registry = _load_json(dpath)
            if "__error__" in registry:
                continue
            items = sorted(
                (it for it in registry.get("items") or []
                 if it.get("status") != "draft"),
                key=lambda it: (it.get("order") or 0))

            # 系列主题策展（展示优化方案第二阶段）：合集 JSON 的
            # ``series_topics`` 里写了这个系列的分组，就走分层版式
            # （主线章节 + 主题分组）；没写的系列照旧。
            # 两种挂法：``topic_groups`` 按子阶段分组（postgresql 试点，
            # 有子阶段的系列）；``series_groups`` 系列级分组（llm-dev
            # 接入，没有子阶段的系列）。策展与登记对不上就直接失败 ——
            # 静默缺一篇比构建失败更糟。
            topic_cfg = ((coll.get("series_topics") or {}).get(sid) or {})
            grouped = bool(topic_cfg.get("topic_groups")
                           or topic_cfg.get("series_groups"))
            if grouped:
                problems = _validate_topic_map(topic_cfg, items,
                                               "{}-{}".format(cid, sid))
                if problems:
                    for p in problems:
                        print("错误：{} 主题策展对不上：{}".format(sid, p))
                    return 1

            def _role_label(role):
                return {"optional": "选读", "reference": "参考"}.get(role, "主线")

            groups = {}
            for it in items:
                groups.setdefault(_role_label(it.get("role")), []).append(it)

            lines = [
                "---",
                'title: "{} · {} · 学习系列"'.format(ctitle, series.get("title", sid)),
                "date: 2026-01-01 00:00:00",
                "type: learning",
                "layout: learning",
                "study_view: series",
                f"course_id: {cid}/{sid}",
                "description: " + json.dumps(series.get("learning_goal") or series.get("summary") or series["title"], ensure_ascii=False),
                "---",
                "",
                "[← 返回 {} 合集]({})".format(ctitle, rooted_path("/learning/{}/".format(cid))),
                "",
                "# {} · {}".format(sid, series.get("title", sid)),
                "",
            ]
            exercise = topic_cfg.get("exercise")
            if exercise:
                lines += ["**先猜一猜**　" + exercise["question"], "",
                          exercise["task"], ""]
            if topic_cfg.get("labs"):
                for lab in topic_cfg["labs"]:
                    lines += ["**互动实验** · [{}]({})".format(
                        lab["text"], rooted_path(lab["href"])), ""]
            if exercise:
                lines += ["<details><summary>做完实验，展开核对思路</summary>",
                          "<p>" + exercise["answer"] + "</p>", "</details>", ""]
            if series.get("summary") and series["summary"] != series.get("learning_goal"):
                lines += ["> {}".format(series["summary"]), ""]
            if series.get("learning_goal"):
                lines += ["**学完这一系列，你能做到**：{}".format(
                    series["learning_goal"]), ""]
            # 完成状态行（留存优化方案 阶段A「系列页显示最近更新日期及
            # 路线完成状态信息」）：规模 + 最新一篇的发布日期。**发布口径**
            # —— 修订日期现在没有可靠来源（方案 §5.4），不编。没匹配到
            # 日期（比如没跑 sync）整行不出现，页面与之前逐字节相同。
            if date_by_url:
                dates = []
                for it in items:
                    perma = (it.get("permalink") or "").strip()
                    if not perma:
                        continue
                    d = date_by_url.get(
                        urllib.parse.unquote(perma).rstrip("/"))
                    if d:
                        dates.append(d)
                if dates:
                    lines += ["> 共 %d 篇 · 最新一篇发布于 %s。" % (
                        len(items), max(dates)), ""]
            # 统一顶部的策展行（llm-dev 展示优化方案 §5）：何时读、前置、
            # 状态。都是**可选**字段 —— 没写的系列一行都不多，页面与之前
            # 逐字节相同。``boundary`` 沿用 postgresql 试点的引用行版式；
            # 新增的三行用粗体标签行，与「学完这一系列」同一形状。
            if topic_cfg.get("boundary"):
                # 策展说明中的链接也要带镜像挂载点，外链和页内锚点保持原样。
                boundary = re.sub(r"\]\((/(?!/)[^)]*)\)",
                                  lambda m: "](" + rooted_path(m[1]) + ")", topic_cfg["boundary"])
                lines += ["> **边界**：{}".format(boundary), ""]

            def _series_link_entry(entry):
                # 前置条目：纯字符串原样；{"text", "series"} 链到本合集
                # 的那个系列页。没有合适落点的条目保持纯文本，不为链而链。
                if isinstance(entry, str):
                    return entry
                if isinstance(entry, dict) and entry.get("series"):
                    return "[{}]({})".format(
                        entry.get("text") or entry["series"],
                        rooted_path(f"/learning/{cid}/{entry['series']}/"))
                return str(entry)

            if topic_cfg.get("when_to_read"):
                lines += ["**适合何时读**：{}".format(topic_cfg["when_to_read"]), ""]
            if topic_cfg.get("prerequisites"):
                lines += ["**建议先读**：{}".format(
                    "、".join(_series_link_entry(x)
                              for x in topic_cfg["prerequisites"])), ""]
            if topic_cfg.get("status"):
                lines += ["**内容状态**：{}".format(topic_cfg["status"]), ""]

            def _emit_item(it):
                role_label = _role_label(it.get("role"))
                prefix = "" if role_label == "主线" else "（{}）".format(role_label)
                star = "★ " if it.get("spine") else ""
                summary = it.get("summary") or ""
                tail = " — {}".format(summary) if summary else ""
                return "- {}[{}{}]({}){}{}".format(
                    star, it.get("title", it.get("id")), prefix,
                    article_url(it), tail, "")

            if grouped:
                # 分层版式（展示优化方案 §5）：主线章节单独成节，其余按
                # 主题分组，内容类型标注在标题后面。两种挂法：
                # ``topic_groups``（子阶段内分组，postgresql 试点）、
                # ``series_groups``（系列级分组，llm-dev —— 没有子阶段
                # 的系列）。
                spine_items = [it for it in items if it.get("spine")]
                body_items = [it for it in items if not it.get("spine")]
                by_id = {it["id"]: it for it in body_items}
                if spine_items:
                    lines += ["## 主线章节", ""]
                    for it in spine_items:
                        summary = it.get("summary") or ""
                        tail = " — {}".format(summary) if summary else ""
                        lines.append("- [{}]({}){}".format(
                            it.get("title", it.get("id")),
                            article_url(it), tail))
                    lines.append("")
                    lines.append("完整主线的阅读顺序见[这条线的合集页]({})。".format(
                        rooted_path(f"/learning/{cid}/")))
                    lines.append("")
                lines += ["## 文档路线", ""]
                if topic_cfg.get("series_groups"):
                    # 系列级分组：没有子阶段的系列按策展的阅读顺序出组，
                    # 组的先后就是推荐阅读顺序；标注词汇见 llm-dev 方案 §5
                    # （起步/进阶/深挖标深度，实操标形式）。
                    lines += ["共 {} 篇，按推荐阅读顺序分组；（起步）（进阶）"
                              "（深挖）标内容深度，（实操）标内容形式。".format(
                                  len(items)), ""]
                    for group in topic_cfg["series_groups"]:
                        lines += ["### {}".format(group.get("title", "")), ""]
                        if group.get("hint"):
                            lines += ["{}".format(group["hint"]), ""]
                        for d in group.get("docs") or []:
                            it = by_id[d["id"]]
                            tag = d.get("tag")
                            prefix = "（{}）".format(tag) if tag else ""
                            summary = it.get("summary") or ""
                            tail = " — {}".format(summary) if summary else ""
                            lines.append("- [{}{}]({}){}".format(
                                it.get("title", it.get("id")), prefix,
                                article_url(it), tail))
                        lines.append("")
                else:
                    lines += ["共 {} 篇：主线 {} 篇在上面一节，其余按子阶段分组、"
                              "组内按主题细分；（实操）（设计资料）（参考）（选型）"
                              "标注内容类型，未标注的是源码深挖。".format(
                                  len(items), len(spine_items)), ""]
                    sub_stages = {s.get("id"): s for s in series.get("stages") or []
                                  if s.get("id")}
                    for st_order, st_id, st_title in sorted(
                            ((v.get("order") or 0, k, v.get("title") or k)
                             for k, v in sub_stages.items())):
                        lines += ['<a id="stage-{}"></a>'.format(st_id)]
                        lines += ["### {} · {}".format(st_id, st_title), ""]
                        st = sub_stages[st_id]
                        if st.get("goal"):
                            lines += ["> 学完能做什么：{}".format(st["goal"]), ""]
                        for group in (topic_cfg.get("topic_groups") or {}).get(
                                st_id) or []:
                            lines += ["#### {}".format(group.get("title", "")), ""]
                            if group.get("hint"):
                                lines += ["{}".format(group["hint"]), ""]
                            for d in group.get("docs") or []:
                                it = by_id[d["id"]]
                                tag = d.get("tag")
                                prefix = "（{}）".format(tag) if tag else ""
                                summary = it.get("summary") or ""
                                tail = " — {}".format(summary) if summary else ""
                                lines.append("- [{}{}]({}){}".format(
                                    it.get("title", it.get("id")), prefix,
                                    article_url(it), tail))
                            lines.append("")
                        lines.append("")
                    # 没有子阶段的条目（如 ``-html`` 美化版）照旧落「其它材料」。
                    extras = [it for it in body_items if not it.get("stage_id")]
                    if extras:
                        lines += ["### 其它材料", ""]
                        for it in extras:
                            lines.append(_emit_item(it))
                        lines.append("")
                if topic_cfg.get("versions_note"):
                    lines += ["## 版本与状态说明", ""]
                    vn = topic_cfg["versions_note"]
                    if isinstance(vn, str):
                        vn = [vn]
                    lines += ["- {}".format(x) for x in vn]
                    lines.append("")

            order = groups.get("主线") or []
            for label in ("选读", "参考"):
                if groups.get(label):
                    order += groups[label]
            if not grouped and order:
                lines += ["## 文档路线", ""]
                if len(order) > 1:
                    lines += ["共 {} 篇；★ = 系列主线（先读），（选读）/（参考）= 按需。".format(
                        len(order)), ""]
                # 子阶段分组：分组的事实住在系列文件的 stages 里，文档只带
                # stage_id。没有子阶段的系列不硬凑分组标题——直接平铺。
                sub_stages = {s.get("id"): s for s in series.get("stages") or []
                              if s.get("id")}
                buckets = {}
                for it in order:
                    stage_id = it.get("stage_id")
                    st = sub_stages.get(stage_id) if stage_id else None
                    if st is None:
                        # 系列有子阶段却没归到任何一个的，落「其它材料」；
                        # 系列根本没有子阶段的，不分组。
                        if not sub_stages:
                            continue
                        key = (9999, "", "其它材料")
                        slot = buckets.setdefault(
                            key, {"goal": "", "items": [], "stage_id": ""})
                    else:
                        key = (st.get("order") or 0, stage_id,
                               st.get("title") or stage_id)
                        slot = buckets.setdefault(
                            key, {"goal": st.get("goal") or "", "items": [],
                                  "stage_id": stage_id})
                    slot["items"].append(it)

                def _emit_item(it):
                    role_label = _role_label(it.get("role"))
                    prefix = "" if role_label == "主线" else "（{}）".format(role_label)
                    star = "★ " if it.get("spine") else ""
                    summary = it.get("summary") or ""
                    tail = " — {}".format(summary) if summary else ""
                    return "- {}[{}{}]({}){}{}".format(
                        star, it.get("title", it.get("id")), prefix,
                        article_url(it), tail, "")

                if buckets:
                    for gkey in sorted(buckets):
                        ginfo = buckets[gkey]
                        # 子阶段有自己的锚点（stage-<id>）：合集页的「子阶段
                        # 一览」直接链到这里，四级导航因此闭合。
                        if ginfo["stage_id"]:
                            lines += ['<a id="stage-{}"></a>'.format(
                                ginfo["stage_id"])]
                            lines += ["### {} · {}".format(
                                ginfo["stage_id"], gkey[2]), ""]
                        else:
                            lines += ["### {}".format(gkey[2]), ""]
                        if ginfo["goal"]:
                            lines += ["> 学完能做什么：{}".format(ginfo["goal"]), ""]
                        # 组内主线（★）置顶，其余按登记顺序。
                        gitems = sorted(ginfo["items"],
                                        key=lambda it: (not it.get("spine"),
                                                        it.get("order") or 0))
                        for it in gitems:
                            lines.append(_emit_item(it))
                        lines.append("")
                else:
                    for it in order:
                        lines.append(_emit_item(it))
                    lines.append("")

            # 前后系列（按合集的 series_order）
            sids = coll.get("series_order") or []
            try:
                pos = sids.index(sid)
            except ValueError:
                pos = -1
            nav = []
            if pos > 0:
                prev_sid = sids[pos - 1]
                prev_series = _load_json(
                    content / "series" / "{}-{}.json".format(cid, prev_sid))
                nav.append("[← 上一系列：{}]({})".format(
                    prev_series.get("title", prev_sid), rooted_path(f"/learning/{cid}/{prev_sid}/")))
            if pos + 1 < len(sids):
                next_sid = sids[pos + 1]
                next_series = _load_json(
                    content / "series" / "{}-{}.json".format(cid, next_sid))
                nav.append("[下一系列：{} →]({})".format(
                    next_series.get("title", next_sid), rooted_path(f"/learning/{cid}/{next_sid}/")))
            if nav:
                lines += ["---", "", " | ".join(nav), ""]
            lines += ["---", "", "[← 返回 {} 合集]({}) | [浏览全部合集]({})".format(
                ctitle, rooted_path(f"/learning/{cid}/"), rooted_path("/learning/")), ""]

            page_dir = out_root / cid / sid
            page_dir.mkdir(parents=True, exist_ok=True)
            (page_dir / "index.md").write_text(
                "\n".join(lines) + "\n", encoding="utf-8")
            n_pages += 1
    print("Wrote {} series pages".format(n_pages))
    return 0


def cmd_runtime(argv=None) -> int:
    """把知识树编译成文章页用的运行时数据（``source/_data/``）。

    现在只有一份：面包屑索引 ``knowledge-breadcrumb.json``——
    键 = 文档的 rooted permalink（与 hexo 的 ``page.url`` 加前导斜杠
    后一致），值 = 合集/系列标题与系列页地址。post.ejs 用它渲染
    「合集 > 系列 > 本文」面包屑。放进 sync 链路即可自动刷新。
    """
    ap = argparse.ArgumentParser(description="发知识树的运行时数据")
    ap.add_argument("--kb", default=str(KB_DIR))
    ap.add_argument("--out", default=str(REPO_ROOT / "source" / "_data"))
    args = ap.parse_args(argv)

    content = Path(args.kb) / "content"
    index: dict[str, dict] = {}
    duplicates: list[str] = []
    for cpath in sorted((content / "collections").glob("*.json")):
        coll = _load_json(cpath)
        if "__error__" in coll or coll.get("status") == "archived":
            continue
        cid = coll.get("id")
        series_order = coll.get("series_order") or []
        for sid in series_order:
            spath = content / "series" / "{}-{}.json".format(cid, sid)
            series = _load_json(spath)
            if "__error__" in series:
                continue
            dpath = content / "documents" / "{}-{}.json".format(cid, sid)
            registry = _load_json(dpath)
            if "__error__" in registry:
                continue
            # 前后系列（按合集的 series_order）——文章页的「上一系列 /
            # 下一系列」用；缺了就少一个方向，不编。
            try:
                spos = series_order.index(sid)
            except ValueError:
                spos = -1

            def _series_neighbor(offset, _cid=cid, _order=series_order,
                                 _pos=spos):
                j = _pos + offset
                if not (0 <= j < len(_order)):
                    return None
                nb_sid = _order[j]
                nb = _load_json(content / "series" /
                                "{}-{}.json".format(_cid, nb_sid))
                if "__error__" in nb:
                    return None
                return {
                    "title": "{} · {}".format(nb_sid, nb.get("title", nb_sid)),
                    "url": "/learning/{}/{}/".format(_cid, nb_sid),
                }

            prev_series = _series_neighbor(-1)
            next_series = _series_neighbor(1)
            items_all = registry.get("items") or []
            published = [
                it for it in items_all if it.get("status") != "draft"
            ]
            # 系列内排位（2026-12-15 留存优化方案 §5.1）：文章页的
            # 「第 N / M 章」。口径与 prev/next 一致 —— 只数
            # status=published 且登记了 permalink 的条目，draft 不占位。
            ranked = [
                (i, it) for i, it in enumerate(published)
                if it.get("status") == "published"
                and (it.get("permalink") or "").strip()
            ]
            series_total = len(ranked)
            rank_by_pos = {i: r + 1 for r, (i, _) in enumerate(ranked)}
            for pos, item in enumerate(published):
                if item.get("status") != "published":
                    continue
                perma = (item.get("permalink") or "").strip()
                if not perma:
                    continue
                # hexo 的 page.url 是**解码**形态（中文不编码）；快照里的
                # permalink 来自 _permalink()，是编码形态 —— 键必须与
                # page.url 同一形态，否则面包屑一个都匹配不上
                # （2026-12-11 首次构建实测 0 匹配）。
                perma = urllib.parse.unquote(perma)
                key = perma if perma.startswith("/") else "/" + perma
                key = key.rstrip("/") if key != "/" else key
                if key in index:
                    duplicates.append(key)
                    continue

                def _neighbor(offset):
                    j = pos + offset
                    while 0 <= j < len(published):
                        nb = published[j]
                        if nb.get("status") == "published" and nb.get("permalink"):
                            return {
                                "title": nb.get("title", ""),
                                "url": urllib.parse.unquote(nb["permalink"]),
                            }
                        j += offset
                    return None

                index[key] = {
                    "collection_title": coll.get("title", cid),
                    "collection_url": "/learning/{}/".format(cid),
                    "series_title": "{} · {}".format(sid, series.get("title", sid)),
                    "series_id": sid,
                    # 系列独立页（Phase 2 的第三级）：/learning/<合集>/<系列>/
                    "series_url": "/learning/{}/{}/".format(cid, sid),
                    # 合集页里的系列锚点 —— 没有独立页时的回退位置。
                    "series_anchor_url": "/learning/{}/#stage-{}".format(cid, sid),
                    # 系列感知上下篇：按登记顺序（draft 不占位）。
                    "prev": _neighbor(-1),
                    "next": _neighbor(1),
                    # 阅读进度：本篇是系列主线里的第几章 / 共几章。
                    "position": rank_by_pos.get(pos),
                    "total": series_total,
                    # 前后系列：文章页的「上一系列 / 下一系列」。
                    "prev_series": prev_series,
                    "next_series": next_series,
                }
    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    out = outdir / "knowledge-breadcrumb.json"
    payload = {
        "_comment": (
            "文章页面包屑索引。tools/build-knowledge.py runtime 从"
            " data/knowledge/content/ 编译；键 = rooted permalink。"
            "未发布的文档不出现在索引里。重跑 sync 即刷新。"
        ),
        "generated_at": dt.date.today().isoformat(),
        "pages": index,
    }
    out.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    print("Wrote {} ({} pages)".format(out, len(index)))
    if duplicates:
        print("警告：{} 个 permalink 撞键（保留第一个）：{}".format(
            len(duplicates), duplicates[:5]))
    return 1 if duplicates else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="知识元数据树：引导与校验")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("bootstrap", help="从 learning-path 归类派生初版")
    r = sub.add_parser("runtime", help="发文章页的面包屑索引")
    r.add_argument("--kb", default=None)
    r.add_argument("--out", default=None)
    pg = sub.add_parser("pages", help="生成系列独立页")
    pg.add_argument("--kb", default=None)
    pg.add_argument("--out", default=None)
    v = sub.add_parser("validate", help="校验知识树")
    v.add_argument("--kb", default=None)
    v.add_argument("--docs", default=None)
    v.add_argument("--check-coverage", action="store_true",
                   help="对照 learning-path 规则做语料全覆盖检查"
                        "（只对真实仓库树有意义；tmp 树上真实规则套不上）")
    args = parser.parse_args(argv)
    # 子命令本身不往下传（子解析器会再解析一次 argv）。
    rest = list(argv)[1:] if argv is not None else sys.argv[2:]
    if args.cmd == "bootstrap":
        return cmd_bootstrap(rest)
    if args.cmd == "validate":
        return cmd_validate(rest)
    if args.cmd == "runtime":
        return cmd_runtime(rest)
    if args.cmd == "pages":
        return cmd_pages(rest)
    return 2


if __name__ == "__main__":
    sys.exit(main())
