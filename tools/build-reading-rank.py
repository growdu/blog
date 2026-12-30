#!/usr/bin/env python3
"""阅读榜（/rank/）：文章榜、合集榜、系列榜，构建期快照直出。

**为什么要有这个工具**
--------------------
站内每一页的浏览量都由 Vercount 按 URL 记着（2026-12-12 起单源，
文章页与 /learning/ 页的阅读量显示位早已接上），但这些数只有
各自页面上看得见——「站里到底哪篇最有人读」没有一处能回答。
阅读榜把三个粒度的热度各排一条：**文章**（全站 permalink）、
**合集**（/learning/<id>/）、**系列**（/learning/<id>/<sid>/），
每榜前 30 名直接展示，其余收进 ``<details>`` 折叠。

**三个粒度的次数不是同一件事**
----------------------------
文章榜排的是**单页**的阅读量。系列与合集是**目录页**，读者先点目录
页、再点里面的文章——目录页自己那点次数只反映了「有多少人翻到过
这一页」，不反映「这一段内容有多受欢迎」。所以：

* **系列次数** = 该系列的目录页次数 + 该系列下**所有文章**的次数；
* **合集次数** = 该合集的目录页次数 + 该合集下**所有系列**的次数
  （系列那一份本身已经含了各系列的文章）。

两处都含目录页自己的次数：目录页也是一页，也是读者真的看过的
一页。口径写在页面上，读者看得到自己读的是哪一种。

**为什么是构建期快照，不是访客端现查**
--------------------------------
Vercount 的读接口（``GET /api/v2/log?url=``）**只读不计数**（POST
才计数），按 IP 限流 80 次/分钟。全站 900 多个地址挨个查一遍要
12 分钟上下——塞进每次部署的构建里，两份构建各慢一截还可能撞限；
让访客浏览器现查更不行（900 个请求打向计数服务，等于把限流转嫁
给每一个读者）。所以拆成两半：

* **刷新**（``refresh`` 子命令，每天由定时工作流跑一次）：查全量
  地址，落成 ``data/view-counts.json`` 快照提交进仓库；
* **构建**（``build`` 子命令，挂在 ``npm run sync`` 链上）：读快照 +
  语料，把 /rank/ 页直出成静态 Markdown。离线、秒级、零请求数。

快照的口径与页面链接是解耦的：快照按**主站挂载点为空**的路径记
（``/2024/01/01/.../``），页面链接落盘前再过
``site_root.rooted_path``——镜像站（/blog/ 前缀）构建出的页面
链接自带前缀，快照却始终指向同一套键。

**计数只算主站**：vercount 按 URL 记数，growdu.cn 与镜像站
（growdu.github.io/blog）是两本账。榜单读主站那本——镜像流量
折算不进来，这是有意为之：主站是正本，混记两本反而说不清。

**语料从哪来**
------------
文章与合集/系列的归属、标题、permalink 全部复用
``tools/build-learning-path.py`` 的 ``read_posts()`` / ``classify()``
/ ``docs_corpus()``——分类规则只有一份真相，这里不重写。
``refresh`` 在干净检出上跑（没有 ``source/_posts/`` 产物），所以它
走 ``docs_corpus()`` + ``data/date-overrides.json`` 那条路；
``build`` 有产物，走 ``read_posts()``。两条语料按
``corpus_mismatch()`` 交叉验证，对不上就报错——验证只在产物在的
时候做，CI 干净检出没有 ``source/_posts/``，没得对（2026-12-19/20
两晚定时刷新秒败就败在这：对着一副空产物把 700 多篇全判成
「没进产物」）。

**两条腿共用一份组装**
----------------------
条目怎么组装只有一份实现（``collect_entries()``）：构建产物那条腿
（``source/_posts/``）与源码树那条腿（``docs/``）都走它，地址也都算
在 ``collect_from_docs()`` 里。**快照的键与榜单用的地址因此必然是
同一套**——地址一旦漂了（挂载点没剥、展平规则变了、日期换了），两边
会一起变成 0，而两边都是绿的；``tests/test_reading_rank_page.py``
在 CI 的干净检出上（只有源码树那条腿）先响。

**产物**
------
    source/rank/index.md           /rank/ 页（build 子命令）
    data/view-counts.json          阅读量快照（refresh 子命令）

用法：
    python3 tools/build-reading-rank.py build     # 读快照，出页面
    python3 tools/build-reading-rank.py refresh   # 查 Vercount，落快照
    python3 tools/build-reading-rank.py check     # 只检查，不联网不落盘
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from site_root import permalink as _permalink  # noqa: E402
from site_root import rooted_path as _rooted_path  # noqa: E402
from site_root import site_root as _site_root  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
POSTS_DIR = REPO_ROOT / "source" / "_posts"
LEARNING_DIR = REPO_ROOT / "source" / "learning"
RULES_FILE = REPO_ROOT / "data" / "learning-path.json"
DATES_FILE = REPO_ROOT / "data" / "date-overrides.json"
SNAPSHOT_FILE = REPO_ROOT / "data" / "view-counts.json"
OUT_DIR = REPO_ROOT / "source" / "rank"

#: 计数正本所在的地址。vercount 按 URL 记数，镜像站是另一本账；
#: 快照永远读这一本，与当前构建挂载到哪个域名无关。
PRIMARY_BASE_URL = "https://growdu.cn"

#: Vercount 只读接口（GET 读数、POST 才计数）。
COUNT_API = "https://events.vercount.one/api/v2/log"

#: 每次请求之间的间隔（秒）。计数服务按 IP 限流 80 次/分钟滑窗，
#: 0.8s ≈ 75 次/分钟，留一点余量；抓太急会 429，反而更慢。
FETCH_INTERVAL = 0.8

#: 每榜直出的条数上限：再多就是折叠的活。
TOP_LIMIT = 30

SNAPSHOT_VERSION = 1

#: 北京时间（快照时间的展示时区；CI 的机器时区是 UTC，直接摆出来
#: 对读者没意义）。
_TZ_CN = dt.timezone(dt.timedelta(hours=8))


sys.path.insert(0, str(REPO_ROOT / "tools"))
sys.path.insert(0, str(REPO_ROOT / "src"))
from blog_builder import corpus


def load_learning_path():
    return corpus


# --- 条目收集 ------------------------------------------------------------------


def _series_rows(tracks: list[dict], post_path) -> list[dict]:
    """系列榜条目：每个合集下的每个系列一页（/learning/<cid>/<sid>/）。

    条目上还挂着 ``article_paths``：该系列下每篇文章的地址。系列榜的
    次数是聚合值（目录页 + 该系列全部文章），得知道文章归谁——
    ``post_path`` 把文章 post dict 换成快照口径的地址（挂载点已剥）。
    """
    rows = []
    for t in tracks:
        for s in t["stages"]:
            paths = []
            for p in s["posts"]:
                url = post_path(p)
                if url not in paths:
                    paths.append(url)
            rows.append({
                "title": s["title"],
                "path": "/learning/%s/%s/" % (t["id"], s["id"]),
                "context": t["title"],
                "article_paths": paths,
            })
    return rows


def _snapshot_path(url: str, root: str | None) -> str:
    """文章 permalink → **快照口径**的地址（主站挂载点为空）。

    镜像构建（root=/blog）时 permalink 自带 ``/blog`` 前缀，而快照的
    键永远是主站路径（挂载点为空）——拿镜像地址去查快照会一个都查
    不到，次数静默变成 0。页面链接另走 ``_rooted_path``（链接要带
    前缀，计数的键不带）。

    只在前缀真的在开头时剥：``/2026/09/07/blog/x/`` 里的 ``blog``
    不是挂载点。
    """
    if root and url.startswith(root + "/"):
        url = url[len(root):]
    return url


def collect_entries(lp, posts: list[dict], rules: dict,
                    root: str | None) -> dict[str, list[dict]]:
    """语料 + 规则表 → 三榜条目。

    **条目怎么组装只有这一份实现**：构建产物（``source/_posts/``）
    与源码树（``docs/``）两条腿都走它——两条腿互相作保：构建路径
    改了（地址形态、文章归属、聚合的接线），``docs/`` 那条腿在 CI
    的干净检出上先响。

    地址一律剥到主站口径（``_snapshot_path``），聚合靠这些地址把
    文章的次数挂到系列上。
    """
    tracks, unclassified = lp.classify(posts, rules)
    if unclassified:
        raise SystemExit(
            "有 %d 篇文章没归到任何合集 —— 榜单没法给它们找系列页，"
            "先给它们写规则（tools/build-learning-path.py 会报同一批）"
            % len(unclassified))

    def post_path(p: dict) -> str:
        """文章 post → 快照口径的地址（主站挂载点为空）。"""
        return _snapshot_path(p["url"], root)

    articles = []
    for p in posts:
        articles.append({
            "title": p["title"],
            "path": post_path(p),
            "date": p["date"][:10],
        })

    series = _series_rows(tracks, post_path)

    # 每个合集名下挂的系列页（合集次数要把它们的次数都算进来）。
    series_by_track: dict[str, list[str]] = {}
    for t in tracks:
        series_by_track[t["id"]] = [
            "/learning/%s/%s/" % (t["id"], s["id"]) for s in t["stages"]
        ]

    return {
        "collections": [
            {
                "title": t["title"],
                "path": "/learning/%s/" % t["id"],
                "series_paths": series_by_track[t["id"]],
            }
            for t in tracks
        ],
        "series": series,
        "articles": articles,
    }


def collect_from_products() -> dict[str, list[dict]]:
    """从构建产物收集三条榜的条目（``build`` / ``check`` 用）。

    文章走 ``read_posts()``（真实 front matter 与 permalink），合集与
    系列走 ``classify()``（规则表是唯一真相）。系列页与合集页是
    ``build-knowledge.py pages`` / ``build-learning-path.py`` 的产物，
    这里逐个核对 ``source/learning/`` 下真的有这一页——榜单链了个
    没生成的地址，比没有榜单更伤。
    """
    lp = load_learning_path()
    rules = json.loads(RULES_FILE.read_text(encoding="utf-8"))
    posts = lp.read_posts(POSTS_DIR)
    entries = collect_entries(lp, posts, rules, _site_root())

    # 合集页与系列页必须真的存在（产物核对）。
    missing = []
    for row in entries["collections"]:
        cid = row["path"].split("/")[2]
        if not (LEARNING_DIR / cid / "index.md").is_file():
            missing.append(row["path"])
    for row in entries["series"]:
        parts = row["path"].split("/")
        if not (LEARNING_DIR / parts[2] / parts[3] / "index.md").is_file():
            missing.append(row["path"])
    if missing:
        raise SystemExit(
            "%d 个合集/系列页在 source/learning/ 下不存在（先跑 "
            "build-learning-path.py 与 build-knowledge.py pages）：%s"
            % (len(missing), ", ".join(missing[:5])))

    return entries


def collect_from_docs() -> dict[str, list[dict]]:
    """从源码树（``docs/``）收集三条榜的条目 —— **不需要构建产物**。

    与 :func:`collect_from_products` 共用 :func:`collect_entries`，
    只换语料：文章的地址用 ``date-overrides.json`` 的固化日期算
    （与 ``refresh`` 侧同一个 permalink 函数）。

    **为什么要有这条腿**：构建产物 ``source/_posts/`` 在 CI 的干净
    检出上不存在，只有它能在 CI 上验「构建路径用的地址 == 快照的
    键」——地址一旦漂了（挂载点剥离、展平规则、日期来源），文章榜
    与系列聚合会**同时**变成 0，而两边都是绿的。

    **标题是文件名不是文章标题**（``docs/`` 语料不带 front matter）：
    这条腿只用来校验接线，不用来出页面。
    """
    lp = load_learning_path()
    rules = json.loads(RULES_FILE.read_text(encoding="utf-8"))
    dates = _dates_by_rel(json.loads(DATES_FILE.read_text(encoding="utf-8")))
    posts = lp.docs_corpus()
    no_date = [p["rel"] for p in posts if p["rel"] not in dates]
    if no_date:
        raise SystemExit(
            "%d 篇文章在 data/date-overrides.json 里没有日期条目，"
            "permalink 算不出来（登记方法见 tools/capture-dates.py）：%s"
            % (len(no_date), ", ".join(no_date[:5])))
    for p in posts:
        p["date"] = dates[p["rel"]]
        # root=""：主站口径，与 refresh 侧（快照的键）同形。
        p["url"] = _permalink(p["date"], p["rel"], root="")
    return collect_entries(lp, posts, rules, "")


def _dates_by_rel(dates: dict[str, str]) -> dict[str, str]:
    """date-overrides 的键带扩展名（``capture-dates`` 按 docs 文件记），
    ``docs_corpus()`` 的 rel 不带——按去扩展名的键建索引对上。

    同一个去扩展名键对到多个不同日期是歧义（同名 .md/.html 各一份），
    直接报错；对不上就留给调用方按「缺日期」处理。
    """
    by_rel: dict[str, str] = {}
    conflict = []
    for key, date in dates.items():
        rel = re.sub(r"\.(md|html|htm)$", "", key, flags=re.I)
        # 页面捆绑（<名字>/index.md）在语料里的展平名不带 index 这截
        # （docs/<包>/index.md → <父目录>/<包>），键也对到同一形态。
        rel = re.sub(r"(?:^|/)index$", "", rel)
        seen = by_rel.get(rel)
        if seen is not None and seen != date:
            conflict.append(rel)
        by_rel[rel] = date
    if conflict:
        raise SystemExit(
            "date-overrides.json 里这些路径去掉扩展名后有歧义（同名"
            ".md/.html 各一份日期不同？）：%s" % "; ".join(conflict[:5]))
    return by_rel


def collect_from_sources() -> list[str]:
    """从源码树收集快照要查的全部路径（``refresh`` 用，离线、无产物）。

    ``refresh`` 在干净检出上跑（定时工作流不构建产物），文章 permalink
    由 ``docs_corpus()`` 的展平路径 + ``date-overrides.json`` 的固化日期
    算出——这与 sync 写进 front matter 的日期是同一份（每篇文章都必须
    有日期条目，``build-journey.py --check`` 已把这条钉在 CI 里）。
    合集与系列直接取规则表：/learning/ 页面就是从它生成的。

    **地址算在 :func:`collect_from_docs` 里**（与构建路径共用一份实现），
    这里只负责「查哪些路径」——两半因此不会各算各的。
    """
    lp = load_learning_path()

    # 交叉验证只在产物在的时候做（本地跑）：CI 的干净检出没有
    # source/_posts/，corpus_mismatch 对着空产物会把 700 多篇全判成
    # 「没进产物」——每天定时刷新秒败（2026-12-19/20 两晚就败在这）。
    if POSTS_DIR.is_dir():
        mismatch = lp.corpus_mismatch()
        if mismatch:
            raise SystemExit(
                "docs/ 与 source/_posts/ 语料对不上（先跑 sync）：%s"
                % "; ".join(mismatch[:5]))

    entries = collect_from_docs()

    paths: list[str] = [r["path"] for r in entries["articles"]]
    # /learning/ 页：合集目录页 + 它名下的系列目录页（规则表生成的）。
    known = {r["path"] for r in entries["series"]}
    for row in entries["collections"]:
        paths.append(row["path"])
        for sp in row["series_paths"]:
            paths.append(sp)
            assert sp in known, (
                "系列路径 %s 不在条目里 —— 快照会查到一个不存在的页面" % sp)

    # 去重保序：同一路径查两次白花钱。
    seen = set()
    unique = []
    for path in paths:
        if path not in seen:
            seen.add(path)
            unique.append(path)
    return unique


# --- 快照刷新（联网的另一半） ---------------------------------------------------


def _fetch_page_pv(path: str, timeout: float = 15.0) -> int:
    """读一个路径的 page_pv（**只读**——GET 不计数，POST 才计数）。

    计数服务按 IP 限流 80 次/分钟：撞上 429 就退避重试（滑窗一分钟
    自愈），其余网络错误也重试——单次抖动不该弄断一整轮刷新。
    """
    url = PRIMARY_BASE_URL + path
    api = COUNT_API + "?" + urllib.parse.urlencode({"url": url})
    # 计数服务把 python/curl 一类 UA 直接拦掉（防脚本刷数），报 403；
    # 带浏览器 UA 是它自己客户端的同款做法。
    headers = {
        "User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"),
        "Accept": "application/json",
    }
    last_error = ""
    for attempt in range(4):
        if attempt:
            time.sleep(20.0 if last_error == "429" else 2.0 * attempt)
        try:
            req = urllib.request.Request(api, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            payload = data.get("data") or data
            return int(payload.get("page_pv") or 0)
        except urllib.error.HTTPError as exc:
            last_error = str(exc.code)
            if exc.code not in (429, 500, 502, 503, 504):
                raise SystemExit(
                    "查 %s 的浏览量被拒绝（HTTP %s）——接口或口径变了，"
                    "先看 tools/build-reading-rank.py 的说明" % (path, exc.code)
                ) from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last_error = "net"
            if attempt == 3:
                raise SystemExit(
                    "查 %s 的浏览量连不上（%s）——计数服务不可达，"
                    "稍后再试" % (path, exc)) from exc
    raise SystemExit("查 %s 的浏览量重试四次仍失败（最后状态 %s）"
                     % (path, last_error))


def recent_changes(previous: dict, current: dict) -> list[dict]:
    """Keep observed intervals, not inferred daily totals. A new URL needs a baseline."""
    if not previous or previous.get("base_url") != current["base_url"]:
        return []
    start, end = previous["generated_at"], current["generated_at"]
    now = dt.datetime.fromisoformat(end)
    if dt.datetime.fromisoformat(start) >= now:
        raise ValueError("阅读快照时间必须递增")
    before = previous["counts"]
    after = current["counts"]
    delta = {path: count - before[path] for path, count in after.items()
             if path in before and count > before[path]}
    resets = [path for path, count in after.items() if path in before and count < before[path]]
    intervals = [*previous.get("intervals", []),
                 {"start": start, "end": end, "increases": delta, "resets": resets}]
    cutoff = now - dt.timedelta(days=31)
    return [row for row in intervals if dt.datetime.fromisoformat(row["start"]) >= cutoff]


def refresh_snapshot(base_url: str = PRIMARY_BASE_URL) -> dict:
    """查全量地址，落 ``data/view-counts.json``（原子写）。"""
    paths = collect_from_sources()
    started = time.monotonic()
    counts: dict[str, int] = {}
    for i, path in enumerate(paths):
        counts[path] = _fetch_page_pv(path)
        if i + 1 < len(paths):
            # 抖一点，别踩出机器节拍——限流器看的是滑窗总量。
            time.sleep(FETCH_INTERVAL + random.uniform(0, 0.15))
        if (i + 1) % 100 == 0:
            # flush：一轮十几分钟，进度要实时进 CI 日志（stdout 对文件
            # 是块缓冲，攒不到 4KB 一行都不出）。
            print("  %d / %d" % (i + 1, len(paths)), flush=True)

    nonzero = sum(1 for v in counts.values() if v)
    elapsed = time.monotonic() - started
    snapshot = {
        "_comment": (
            "阅读量快照：路径（主站挂载点为空）→ Vercount page_pv。"
            "tools/build-reading-rank.py refresh 每天刷新（定时工作流 "
            "reading-rank.yml），build 读它直出 /rank/ 页。GET 只读"
            "不计数；计数源与口径见该工具文件头。"
        ),
        "version": SNAPSHOT_VERSION,
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(
            timespec="seconds"),
        "base_url": base_url,
        "counts": counts,
    }
    previous = load_snapshot() if SNAPSHOT_FILE.exists() else {}
    snapshot["intervals"] = recent_changes(previous, snapshot)
    tmp = SNAPSHOT_FILE.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    tmp.replace(SNAPSHOT_FILE)
    print("快照落盘 %s：%d 个路径（有阅读量的 %d 个），用时 %.0f 秒"
          % (SNAPSHOT_FILE, len(counts), nonzero, elapsed))
    return snapshot


# --- 渲染 --------------------------------------------------------------------


def _sort_rows(rows: list[dict]) -> list[dict]:
    """阅读量降序；并列时新文章在前、再按标题（排序要稳定可复现）。

    ISO 日期没法取负，降序靠**稳定排序的次序**做：先按标题升序打底，
    再按日期降序盖一层，最后按阅读量降序收口——Python 的 sort 稳定，
    每一层只在上一层的并列组内生效。
    """
    rows = sorted(rows, key=lambda r: (r["title"], r["path"]))
    rows.sort(key=lambda r: r.get("date") or "", reverse=True)
    rows.sort(key=lambda r: -r["views"])
    return rows


def _render_list(rows: list[dict], start: int) -> str:
    """一段榜单的 ``<ol>``：行 = 「链接 +（系列榜的合集归属）」+ 阅读量。

    行内包两层：``rank-row`` 是 flex 格子层（次数右对齐靠它，不打在
    li 上——matery 的 ``#articleContent ol li`` 是 id 级
    ``display: list-item``，类级规则压不动，压动了还会吃掉 ol 编号），
    ``rank-row__main`` 是标题自己的格子，长标题在里面换行、次数不受
    挤；float 的老做法在标题一行放不下时会叠进下一行渲染出重影
    （2026-12-20，见 tech.css 同段注释）。标题来自人写的内容，
    ``html.escape`` 过一道；路径在链接里本来就该是编码形态（文章
    slug 由 sync 编码，合集/系列是 ASCII id），不再二次编码。
    """
    items = []
    for r in rows:
        ctx = ""
        if r.get("context"):
            ctx = (' <span class="rank-row__context">%s</span>'
                   % html.escape(r["context"]))
        items.append(
            "<li><div class=\"rank-row\">"
            "<div class=\"rank-row__main\"><a href=\"%s\">%s</a>%s</div>"
            "<span class=\"rank-row__views\">%s 次</span></div></li>"
            % (_rooted_path(r["path"]), html.escape(r["title"]), ctx,
               "{:,}".format(r["views"])))
    return '<ol class="rank-list"%s>\n%s\n</ol>' % (
        ' start="%d"' % start if start != 1 else "",
        "\n".join(items))


def render_section(rows: list[dict]) -> str:
    """一个榜：前 ``TOP_LIMIT`` 名直出，其余收进 ``<details>`` 折叠。

    总数不超过上限时（比如合集只有二十来个），折叠块整块不出现。
    """
    rows = _sort_rows(rows)
    top = rows[:TOP_LIMIT]
    rest = rows[TOP_LIMIT:]
    parts = [_render_list(top, start=1)]
    if rest:
        parts.append(
            '<details class="rank-more">\n'
            "<summary>展开其余 %d 条</summary>\n%s\n</details>"
            % (len(rest), _render_list(rest, start=TOP_LIMIT + 1)))
    return "\n".join(parts)


def _format_snapshot_time(iso: str) -> str:
    """快照时间转北京时间展示（解析不了就原样摆出来，别渲染崩）。"""
    try:
        moment = dt.datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return iso
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    return moment.astimezone(_TZ_CN).strftime("%Y-%m-%d %H:%M")


#: 榜条目的键 → 页面上的标题。键是机器名，标题是给读者看的。
_SECTION_TITLES = {
    "collections": "合集阅读榜",
    "series": "系列阅读榜",
    "articles": "文章阅读榜",
}

#: 页面上的口径说明。系列与合集的次数是聚合值——不写清楚，读者会
#: 拿它跟单篇文章的次数直接比大小，比出个「合集比它最火的一篇还多
#: 几十倍」的错觉。
_COUNTING_NOTE = (
    "口径：文章榜是该文章页的阅读次数；系列榜是**系列目录页 + "
    "该系列下所有文章**的次数之和；合集榜是**合集目录页 + 该合集下"
    "所有系列**的次数之和（系列那一份已含各系列文章）。"
)

#: 页面上的榜序：**文章榜最前**——读者打开排行榜要的是「哪篇最有人读」，
#: 合集与系列是它的归属语境。与条目的组装顺序（collections → series →
#: articles）解耦：页面按这里排，组装顺序变了也不动版面。
_SECTION_ORDER = ("articles", "collections", "series")


def observed_window(articles, snapshot, days):
    """Prefer the closest whole observation to the cutoff, never prorate a delta."""
    end = dt.datetime.fromisoformat(snapshot['generated_at'])
    cutoff = end - dt.timedelta(days=days)
    cursor = end
    totals, resets = {}, set()
    for interval in reversed(snapshot.get('intervals', [])):
        start = dt.datetime.fromisoformat(interval['start'])
        if dt.datetime.fromisoformat(interval['end']) != cursor or start >= cursor:
            return None
        if abs(start - cutoff) >= abs(cursor - cutoff):
            break
        resets.update(interval['resets'])
        for path, delta in interval['increases'].items():
            if delta > 0:
                totals[path] = totals.get(path, 0) + delta
        cursor = start
        if cursor <= cutoff:
            break
    # Daily refresh can drift. Show actual timestamps; skip badly missed boundaries.
    if abs(cursor - cutoff) > dt.timedelta(hours=6):
        return None
    rows = [dict(a, views=totals[a['path']]) for a in articles
            if a['path'] in totals and a['path'] not in resets]
    return cursor.isoformat(), _sort_rows(rows)[:10]


def recent_boards(articles, snapshot):
    lines = ['[编辑精选](%s) · 下方三榜为累计阅读量。' % _rooted_path('/picks/'), '']
    for days in (7, 30):
        label = f'近 {days} 日热门文章'
        window = observed_window(articles, snapshot, days)
        if window is None:
            lines += [label + '：观测期不足或缺少连续快照，暂不排名。', '']
            continue
        start, rows = window
        lines += [f'<details class="recent-rank"><summary>{label}</summary>',
                  '<p>北京时间 %s 至 %s。按实测新增阅读次数排序，首次采样不计增量，期间计数回退的文章不参与。</p>'
                  % (_format_snapshot_time(start), _format_snapshot_time(snapshot['generated_at'])),
                  _render_list(rows, 1) if rows else '<p>暂无新增阅读。</p>', '</details>', '']
    return lines


def render_page(sections: dict[str, list[dict]], generated_at: str, snapshot=None) -> str:
    """/rank/ 页：三个榜 + 一段口径说明。

    版式沿用最近更新那套（learning 版式 + ``crumb_home``）：这是索引
    页，不是文章，不该带发布日期、上下篇那些文章套件。三榜并排成
    三栏、整页宽——``container_class`` 申报容器类（learning.ejs 的
    escape hatch），网格样式归 tech.css 的 ``.rank-boards``。

    三栏整体是一块 raw HTML：markdown 解析器不进块级 HTML 内部
    （``<div>`` 开块后到空行为止都是原文直通），榜题只能自己发
    ``<h2>``，写 ``##`` 会原样漏到页面上。块内不留空行，整块才不散。
    """
    body = [
        "---",
        'title: "阅读榜"',
        "date: 2026-12-18 00:00:00",
        "type: learning",
        "layout: learning",
        "crumb_home: true",
        "container_class: rank-page__container",
        "---",
        "",
        "# 阅读榜",
        "",
        "更新于 %s（北京时间）" % _format_snapshot_time(generated_at),
        "",
        _COUNTING_NOTE,
        "",
    ]
    if snapshot is not None:
        body.extend(recent_boards(sections['articles'], snapshot))
    # 按页面榜序渲染；顺序表没登记的键跟在后面（别静默吞掉）。
    ordered = ([n for n in _SECTION_ORDER if n in sections]
               + [n for n in sections if n not in _SECTION_ORDER])
    boards = []
    for name in ordered:
        heading = _SECTION_TITLES.get(name, name)
        boards.append(
            '<div class="rank-board">\n<h2>%s</h2>\n%s\n</div>'
            % (html.escape(heading), render_section(sections[name])))
    body += ['<div class="rank-boards">', "\n".join(boards), "</div>", ""]
    return "\n".join(body)


def attach_views(entries: dict[str, list[dict]],
                 snapshot: dict) -> dict[str, list[dict]]:
    """给条目挂上快照里的阅读量（没登记过的路径按 0 算——新文章的起点）。

    **三个粒度的次数口径不同**（2026-12-28）：

    * 文章榜 = 该文章页自己的次数；
    * 系列榜 = 该系列的**目录页**次数 + 该系列下**所有文章**的次数；
    * 合集榜 = 该合集的**目录页**次数 + 该合集下**所有系列**的次数
      （系列那一份本身已经含了各系列的文章）。

    目录页自己那点次数只说明「有多少人翻到过这一页」，不说明「这一段
    内容有多受欢迎」——所以上层粒度要把下层的次数都收进来。同一页在
    自己那一层只被数一次（文章的次数只进系列，不会又直接进合集）。
    """
    counts = snapshot.get("counts") or {}
    out = {}
    for name, rows in entries.items():
        out[name] = [{**r, "views": int(counts.get(r["path"]) or 0)}
                     for r in rows]

    # 文章榜：单页次数，不叠加。
    article_views = {r["path"]: r["views"] for r in out.get("articles", [])}
    # 系列榜：目录页 + 该系列下所有文章（子阶段的文章算在父系列里）。
    for r in out.get("series", []):
        r["views"] += sum(article_views.get(p, 0)
                          for p in r.get("article_paths") or [])
    # 合集榜：目录页 + 该合集下所有系列（系列次数已含其文章）。
    series_views = {r["path"]: r["views"] for r in out.get("series", [])}
    for r in out.get("collections", []):
        r["views"] += sum(series_views.get(p, 0)
                          for p in r.get("series_paths") or [])
    return out


# --- 接线 --------------------------------------------------------------------


def load_snapshot() -> dict:
    if not SNAPSHOT_FILE.is_file():
        raise SystemExit(
            "没有 %s —— 先跑一次 python3 tools/build-reading-rank.py refresh"
            "（定时工作流每天会刷；快照是页面的唯一数据源，没有它出不了榜）"
            % SNAPSHOT_FILE)
    snapshot = json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8"))
    if not isinstance(snapshot.get("counts"), dict):
        raise SystemExit("%s 缺 counts 字典——快照格式不对，重新 refresh 一轮"
                         % SNAPSHOT_FILE)
    return snapshot


def cmd_build() -> int:
    if not POSTS_DIR.is_dir():
        raise SystemExit(
            "没有 %s —— 先跑 python3 tools/sync-hexo.py（榜单读的是 sync "
            "之后的产物，标题和 permalink 都在那儿）" % POSTS_DIR)
    entries = collect_from_products()
    snapshot = load_snapshot()
    sections = attach_views(entries, snapshot)
    total = sum(len(v) for v in sections.values())
    print("榜单条目：%d（合集 %d / 系列 %d / 文章 %d）"
          % (total, len(sections["collections"]),
             len(sections["series"]), len(sections["articles"])))
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / "index.md"
    out.write_text(
        render_page(sections, snapshot["generated_at"], snapshot),
        encoding="utf-8")
    print("Wrote %s" % out)
    return 0


def cmd_refresh() -> int:
    refresh_snapshot()
    return 0


def cmd_check() -> int:
    """不联网、不落盘：语料、页面产物与快照三样对得上才放行。"""
    if not POSTS_DIR.is_dir():
        raise SystemExit("没有 %s —— 先跑 python3 tools/sync-hexo.py" % POSTS_DIR)
    entries = collect_from_products()          # 语料 + 产物页存在性
    snapshot = load_snapshot()                 # 快照存在且 schema 对
    paths = set(snapshot["counts"])
    covered = {r["path"] for rows in entries.values() for r in rows}
    stale = paths - covered                    # 快照里已不在站内的路径
    print("check：合集 %d / 系列 %d / 文章 %d；快照 %d 条（站外陈旧 %d）"
          % (len(entries["collections"]), len(entries["series"]),
             len(entries["articles"]), len(paths), len(stale)))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="阅读榜 /rank/：build 出页面，refresh 刷快照")
    sub = ap.add_subparsers(dest="command")
    sub.add_parser("build", help="读快照，直出 /rank/ 页（sync 链上用这个）")
    sub.add_parser("refresh", help="查 Vercount 全量阅读量，落 data/view-counts.json")
    sub.add_parser("check", help="只检查语料/产物/快照对得上，不联网不落盘")
    args = ap.parse_args(argv)
    command = args.command or "build"
    return {"build": cmd_build, "refresh": cmd_refresh,
            "check": cmd_check}[command]()


if __name__ == "__main__":
    sys.exit(main())
