"""PostgreSQL 赛道搬迁时的**资产定位**规则（附件该跟谁走）。

搬迁只动文章，文章里的相对链接和图片引用却都指着旧位置。
链接好办——有旧→新映射就能重算。附件没有映射：一张图不叫
``image-1.png``，它叫「被某一篇文章引用的那张图」，搬家时得
跟着那篇文章走。

规则按优先级：

1. **被谁引用就跟谁**：解析旧文章的正文，把引用到的资源定位出来。
   这是最准的一条——图跟着引用它的文章走，相对位置照旧。
2. **HTML 文章跟 md 同伴**：``foo-html.html`` 是 ``foo.md`` 的
   HTML 版，两篇必须在一起。
3. **同目录（或最近上级目录）的文章**：没人引用的图退回这条，
   跟该目录里那篇文章走。

两个脚本共用这一份规则：``migrate-postgresql-track.py`` 拿它决定
附件往哪儿搬，``rewire-postgresql-refs.py`` 拿它核对搬得对不对。
一处改了另一处跟着改，不会各自漂移。
"""
from __future__ import annotations

import os
import re

# 被清理掉的 17 篇里，有 15 篇在「主题上最接近的保留文章」有个去处：
# 正文里指向它们的链接要改指过去，旧 URL 也要跳过去。
# 键和值都是**旧结构**里的路径。
# 剩下两篇（讲 MySQL 的 macos安装mysql、讲 TDengine 的 taos基本使用）
# 在本赛道里没有对应物，不给它们安排去处——给不相干的文章挂个
# PostgreSQL 的去处是骗人。
DELETED_REPLACEMENTS = {
    # §4.1 空壳
    "L1-getting-started/pg_complie_and_run.md":
        "L1-getting-started/learning-path/01-build-and-codebase.md",
    "L1-getting-started/postgresql启动流程.md":
        "L1-getting-started/learning-path/02-process-architecture.md",
    "L1-getting-started/postgresql源码编译.md":
        "L1-getting-started/learning-path/01-build-and-codebase.md",
    "L1-getting-started/使用meson编译pg.md":
        "L1-getting-started/learning-path/01-build-and-codebase.md",
    "L2-storage-engine/mm/pg_page.md":
        "L2-storage-engine/file/pgsql_page.md",
    "L2-storage-engine/pg源码对象管理.md":
        "L2-storage-engine/postgresql-memory-management/index.md",
    "L5-wal-and-recovery/Checkpoint.md":
        "L5-wal-and-recovery/checkpoint机制浅析.md",
    "L6-replication-ha/pg_logic_decode.md":
        "L7-logical-replication/postgresql-logical-replication-end-to-end/index.md",
    "L6-replication-ha/pg_slot.md":
        "L6-replication-ha/postgresql-create-replication-slot-deep-dive/index.md",
    "L6-replication-ha/repmgr实现原理.md":
        "L6-replication-ha/pgsql_repmgr/index.md",
    "L7-logical-replication/ai_coding/逻辑复制支持ddl ai配置流程.md":
        "L7-logical-replication/ai_coding/ddl_design_improve.md",
    "L7-logical-replication/sqlserver/逻辑复制同步ddl适配bbf面临的挑战.md":
        "L7-logical-replication/sqlserver/支持逻辑复制同步ddl适配sqlserver方案.md",
    "L8-extensions-perf/pgsql扩展.md":
        "L8-extensions-perf/postgresql-injection-points/index.md",
    # §4.3 重复（保留的那篇就是去处）
    "L7-logical-replication/pa_decode/概要设计说明书.md":
        "L7-logical-replication/pa_decode/概要设计说明书-v2.md",
    "L5-wal-and-recovery/PostgreSQL 时间线解析.md":
        "L6-replication-ha/详解完整恢复及基于时间点的恢复.md",
}

# 正文里的资源引用：inline 图片/链接 + 引用式定义 + html 的 src
INLINE_LINK_RE = re.compile(r"(!?\[[^\]\n]*\])\(\s*([^)\s]+)((?:\s+\"[^\"]*\")?)\s*\)")
REF_DEF_RE = re.compile(r"^(\[[^\]\n]+\]:\s*)(\S+)(\s*)$", re.M)
HTML_SRC_RE = re.compile(r"(<img\b[^>]*?\bsrc=[\"'])([^\"']+)([\"'])", re.I)

_EXTERNAL = ("http://", "https://", "mailto:", "//", "data:")


def prune_targets(spec_text: str, tree: list[str]) -> list[str]:
    """从设计文档 §四 解析要删的文章（旧结构里的完整路径）。

    §四里的路径有三种写法：完整路径、代码块里的无反引号写法
    （``L5-wal-and-recovery/Checkpoint.md  (15 B)``），以及表格里的
    缩写（``L5/PostgreSQL 时间线解析.md``）。缩写按 basename 在旧树上
    唯一匹配还原——匹配不唯一就报错，不猜。
    """
    section = spec_text.split("## 四、")[1].split("## 五、")[0]
    candidates = []
    for m in re.finditer(r"^- `([^`]+)`\s+\(\d+ B\)", section, re.M):
        candidates.append(m.group(1))
    for m in re.finditer(r"^\| `([^`]+)` \|", section, re.M):
        candidates.append(m.group(1))
    for m in re.finditer(r"^(.+?\.md)\s+\(\d+ B\)", section, re.M):
        candidates.append(m.group(1))

    by_name = {}
    for rel in tree:
        by_name.setdefault(os.path.basename(rel), []).append(rel)

    out = []
    for cand in sorted(set(candidates)):
        if cand in tree:
            out.append(cand)
            continue
        hits = by_name.get(os.path.basename(cand), [])
        if len(hits) == 1:
            out.append(hits[0])
        else:
            print("清单里的 %s 在旧树上匹配到 %d 篇，没法确定"
                  % (cand, len(hits)))
    return sorted(set(out))


def link_targets(body: str) -> list[str]:
    """正文里出现的全部链接目标（原始文本，未解析）。"""
    out = [m.group(2) for m in INLINE_LINK_RE.finditer(body)]
    out += [m.group(2) for m in REF_DEF_RE.finditer(body)]
    out += [m.group(2) for m in HTML_SRC_RE.finditer(body)]
    return out


def resolve_ref(base_dir: str, target: str) -> str | None:
    """把正文里的相对引用解析成**相对赛道根**的路径。

    外链、绝对路径、纯锚点一律返回 None——它们不参与搬迁。
    """
    raw = target.split("#")[0].split("?")[0]
    if not raw or raw.startswith(_EXTERNAL) or raw.startswith("/"):
        return None
    resolved = os.path.normpath(os.path.join(base_dir, raw))
    if resolved.startswith(".."):
        return None
    return resolved


def locate_assets(assets: list[str], articles: dict[str, str],
                  read_body) -> dict[str, str]:
    """算每个资产的新位置。

    :param assets: 资产的**旧**相对路径（相对赛道根）
    :param articles: 文章的旧→新相对路径映射
    :param read_body: 读旧文章正文的函数 ``read_body(old_rel) -> str``
    :returns: 资产的旧→新相对路径映射
    """
    # 谁引用了谁
    referrers: dict[str, list[str]] = {}
    for old_rel in sorted(articles):
        body = read_body(old_rel)
        base = os.path.dirname(old_rel)
        for target in link_targets(body):
            resolved = resolve_ref(base, target)
            if resolved:
                referrers.setdefault(resolved, []).append(old_rel)

    # 每个目录里的文章
    by_dir: dict[str, list[str]] = {}
    for old_rel in sorted(articles):
        by_dir.setdefault(os.path.dirname(old_rel), []).append(old_rel)

    def nearest_article(dirpath: str) -> str | None:
        """离 dirpath 最近的一篇文章：目录相同优先，否则逐级向上。"""
        cur = dirpath
        while cur:
            if by_dir.get(cur):
                return by_dir[cur][0]
            cur = os.path.dirname(cur)
        return None

    out: dict[str, str] = {}
    for asset in sorted(assets):
        new = None
        # 1. 跟着引用它的文章——相对位置照旧（图片在文章旁边的子目录里，
        #    就得搬到新文章旁边同样的子目录，不能只搬文件名）
        for referrer in referrers.get(asset, []):
            if referrer in articles:
                new = os.path.join(
                    os.path.dirname(articles[referrer]),
                    os.path.relpath(asset, os.path.dirname(referrer)))
                break
        # 2. HTML 文章跟着 md 同伴
        if new is None and asset.endswith(".html"):
            mate = asset[: -len(".html")] + ".md"
            if mate in articles:
                new = os.path.join(
                    os.path.dirname(articles[mate]),
                    os.path.relpath(asset, os.path.dirname(mate)))
        # 3. 跟同目录（或上级）的文章
        if new is None:
            src = nearest_article(os.path.dirname(asset))
            if src:
                suffix = os.path.relpath(os.path.dirname(asset),
                                         os.path.dirname(src))
                new = os.path.normpath(
                    os.path.join(os.path.dirname(articles[src]), suffix,
                                 os.path.basename(asset)))
        if new:
            out[asset] = new
    return out
