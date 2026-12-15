#!/usr/bin/env python3
"""「最近更新」：新增文章自动收录 + 实质修订人工策展，生成 /updates/。

**为什么要有这个工具**
--------------------
留存优化方案（``design/网站用户留存优化方案.md`` §5.4 / §6 阶段A）：
读者回访需要一个「最近有什么新东西」的入口。这个站**没有可靠的修订
日期**—— Hexo 的 ``updated`` 是构建时间（``source/_posts`` 每次 sync
重写），git mtime 实测一半文章对不上（搬迁、标题规范化那些批次会造出
成百上千篇同日「更新」）。所以按方案 §5.4 的口径拆成两半：

* **新增文章**：自动收录。日期来自 sync 固化的 front matter
  （date-overrides / git 日期），可靠；
* **实质修订**：人工策展，台账在 ``data/updates.json``。给既有文章补
  新章节、重大重写才记一条；格式调整、链接修正不记 ——
  「把无意义变更展示给读者」比不展示更伤回访信任。

**语料从哪来**
------------
读 ``source/_posts/``（sync 之后的产物），归类复用
``tools/build-learning-path.py`` 的 ``read_posts()`` / ``classify()``
—— 合集标签的唯一真相是规则表，不在这里重写。

**产物**
------
    source/updates/index.md        /updates/ 页（按月分组的更新列表）
    source/_data/updates.json      首页「最近更新」条的数据（最近 8 条）

用法：
    python3 tools/build-updates.py            # 生成
    python3 tools/build-updates.py --check    # 只检查，不写文件
"""

from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import urllib.parse  # noqa: E402

from site_root import rooted_path as _rooted_path  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
POSTS_DIR = REPO_ROOT / "source" / "_posts"
RULES_FILE = REPO_ROOT / "data" / "learning-path.json"
LEDGER_FILE = REPO_ROOT / "data" / "updates.json"
OUT_DIR = REPO_ROOT / "source" / "updates"
DATA_OUT = REPO_ROOT / "source" / "_data" / "updates.json"

#: /updates/ 页最多列多少条：再多就是归档的活（/archives/ 按时间轴翻），
#: 这页回答的是「最近」。
PAGE_LIMIT = 50
#: 首页更新条取多少条：一屏预算里的紧凑条，3 行展示、8 条封顶。
HOME_LIMIT = 8

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def load_module(path: Path, name: str):
    """按路径加载一个脚本当模块（``tools/`` 不是包）。"""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_learning_path():
    """加载 ``tools/build-learning-path.py``。

    语料与归类的唯一真相在那儿：``read_posts()`` 与 ``classify()``。
    """
    return load_module(REPO_ROOT / "tools" / "build-learning-path.py",
                       "build_learning_path")


# --- 收集 --------------------------------------------------------------------


def collect():
    """收齐两半数据：自动的新增文章 + 人工台账里的实质修订。

    返回 ``{"items": [...], "ledger": [...]}``。``items`` 按日期降序，
    每条 ``{date, kind, tag, title, url, note}``（``note`` 只有修订有）。
    """
    lp = load_learning_path()
    rules = json.loads(RULES_FILE.read_text(encoding="utf-8"))
    posts = lp.read_posts(POSTS_DIR)
    tracks, unclassified = lp.classify(posts, rules)
    if unclassified:
        raise SystemExit(
            "有 %d 篇文章没归到任何合集 —— 更新条没法打合集标签，"
            "先给它们写规则（tools/build-learning-path.py 会报同一批）"
            % len(unclassified))

    items = []
    known_urls = set()
    for t in tracks:
        for s in t["stages"]:
            for p in s["posts"]:
                known_urls.add(p["url"])
                if not p.get("date"):
                    continue
                items.append({
                    "date": p["date"][:10],
                    "kind": "new",
                    "tag": t["title"],
                    "title": p["title"],
                    "url": p["url"],
                    "note": "",
                })
    # 台账允许链的页面白名单：全站文章 + /learning/ 的合集页、系列页、
    # 总览。修订的对象既可能是文章，也可能是合集/系列页本身。
    known_urls.update(
        _rooted_path("/learning/%s/" % t["id"]) for t in tracks)
    known_urls.update(
        _rooted_path("/learning/%s/%s/" % (t["id"], s["id"]))
        for t in tracks for s in t["stages"])
    known_urls.add(_rooted_path("/learning/"))

    # 实质修订：人工台账。对不上真实文章的条目直接失败 —— 更新页上的
    # 死链比没有更新页更伤（``check-internal-links`` 产物侧也会兜底，
    # 但那要等 build，这里在 sync 阶段就拦住）。
    ledger = []
    if LEDGER_FILE.is_file():
        raw = json.loads(LEDGER_FILE.read_text(encoding="utf-8"))
        for i, entry in enumerate(raw.get("updates") or []):
            url = (entry.get("url") or "").strip()
            date = (entry.get("date") or "").strip()
            title = (entry.get("title") or "").strip()
            if not DATE_RE.match(date):
                raise SystemExit(
                    "data/updates.json 第 %d 条的日期不是 YYYY-MM-DD：%r"
                    % (i + 1, date))
            if not title:
                raise SystemExit(
                    "data/updates.json 第 %d 条缺 title" % (i + 1))
            if not url.startswith("/"):
                raise SystemExit(
                    "data/updates.json 第 %d 条的 url 必须是站内根路径：%r"
                    % (i + 1, url))
            # 台账里的 url 允许写中文原文（未编码形态），与 permalink 的
            # 编码形态都能对上。
            if (url not in known_urls
                    and urllib.parse.unquote(url) not in known_urls):
                raise SystemExit(
                    "data/updates.json 第 %d 条的 url 指不到站内文章或页面："
                    "%s" % (i + 1, url))
            ledger.append({
                "date": date,
                "kind": "revision",
                "tag": (entry.get("tag") or "").strip(),
                "title": title,
                "url": url,
                "note": (entry.get("note") or "").strip(),
            })

    items.extend(ledger)
    items.sort(key=lambda x: (x["date"], x["kind"]), reverse=True)
    return {"items": items, "ledger": ledger}


# --- 渲染 --------------------------------------------------------------------


def render_page(items: list[dict]) -> str:
    """/updates/ 页：按月分组的更新列表。

    每条至少有 标题、所属合集、日期（方案 §5.4 的下限）；修订条再多给
    一行说明。链接一律过 ``site_root.rooted_path``（镜像站前缀）。
    """
    lp = load_learning_path()

    lines = [
        "---",
        'title: "最近更新"',
        "date: 2026-01-01 00:00:00",
        "type: learning",
        "layout: learning",
        "crumb_home: true",
        "---",
        "",
        "# 最近更新",
        "",
        "新增文章与实质性修订都收在这里。**新增**是刚发布的文章；",
        "**修订**是对既有内容的实质更新（补章节、重大重写），人工登记 ——",
        "格式调整、链接修正不算，不占读者的注意力。",
        "想按时间轴翻全部文章，去[归档](%s)。" % _rooted_path("/archives/"),
        "",
    ]
    shown = items[:PAGE_LIMIT]
    month = ""
    for it in shown:
        ym = it["date"][:7]
        if ym != month:
            month = ym
            lines += ["## %s" % month, ""]
        url = _rooted_path(it["url"])
        kind = "新增" if it["kind"] == "new" else "修订"
        tag = " · %s" % it["tag"] if it["tag"] else ""
        lines.append("- %s %s [%s](%s)%s" % (
            it["date"][5:], kind, lp._md_escape(it["title"]), url, tag))
        if it.get("note"):
            lines.append("  - %s" % it["note"])
    lines.append("")
    return "\n".join(lines)


def build_home_data(items: list[dict]) -> dict:
    """首页「最近更新」条的数据：最近 8 条，字段裁到渲染需要的几个。"""
    out = []
    for it in items[:HOME_LIMIT]:
        out.append({
            "date": it["date"],
            "kind": it["kind"],
            "tag": it["tag"],
            "title": it["title"],
            "url": _rooted_path(it["url"]),
            "note": it.get("note") or "",
        })
    return {
        "_comment": (
            "首页「最近更新」条的数据。tools/build-updates.py 编译："
            "新增文章自动收录，实质修订来自 data/updates.json 人工台账。"
            "重跑 npm run sync 即刷新。"
        ),
        "generated_at": dt.date.today().isoformat(),
        "items": out,
    }


# --- 接线 --------------------------------------------------------------------


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="生成 /updates/ 与首页更新条数据")
    ap.add_argument("--check", action="store_true",
                    help="只检查（不写文件）：台账/语料有问题就以非零码退出")
    args = ap.parse_args(argv)

    if not POSTS_DIR.is_dir():
        raise SystemExit(
            "没有 %s —— 先跑 python3 tools/sync-hexo.py（更新条读的是 sync "
            "之后的产物，日期和 permalink 都在那儿）" % POSTS_DIR)

    result = collect()
    items = result["items"]
    revisions = sum(1 for x in items if x["kind"] == "revision")
    print("更新条目：%d 条（新增 %d / 修订 %d）"
          % (len(items), len(items) - revisions, revisions))

    if args.check:
        print("（--check：没有写文件）")
        return 0

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "index.md").write_text(render_page(items), encoding="utf-8")
    DATA_OUT.parent.mkdir(parents=True, exist_ok=True)
    DATA_OUT.write_text(
        json.dumps(build_home_data(items), ensure_ascii=False, indent=2)
        + "\n",
        encoding="utf-8")
    print("Wrote %s" % (OUT_DIR / "index.md"))
    print("Wrote %s" % DATA_OUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
