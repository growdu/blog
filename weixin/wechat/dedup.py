"""草稿箱里，哪一份草稿是同一篇文章的哪一部分。

**为什么需要它**：账本是第一道防线（``wechat/state.py``），但账本不入库，
换台机器、清一次工作目录就没了；而草稿箱是读者看得见的地方，多一份就是
多一份。所以还得有一道**不依赖本地文件**的防线：问草稿箱本身。

**一篇文章的身份是「哪一篇 + 第几部分」**，两个键认领它：

- 「阅读原文」链接——文章在站点上的地址，语料里零重复；
- 标题——文章搬了家，链接就变了（站点那边留了重定向页，所以旧链接照样能
  打开，但它已经不是这篇文章现在的地址了），而标题不会变。

链接先查，标题后查。标题认领只在**这个标题在语料里只对应一篇文章**时成立：
两篇文章同名的时候认不出是哪一篇，认错了就是拿别人的草稿改。

**孤儿**：草稿箱里有一份草稿，它的链接指向一个文章页，而语料里已经没有这一
篇了——文章改名了，或者删了。这样的草稿是同一篇文章的旧版本，留着就是两份。
合集导览那类草稿不算孤儿：它的链接指向分类归档页，它本来就不是一篇文章，
没有「对应的文章」可言。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .split import base_title, part_number
from .titles import effective_title

__all__ = ["Article", "ArticleIndex", "DraftIndex", "AMBIGUOUS", "BY_TITLE",
           "BY_URL", "UNKNOWN"]

#: 一篇草稿是被「阅读原文」链接认出来的。
BY_URL = "url"
#: 一篇草稿是被标题认出来的（链接已经过期）。
BY_TITLE = "title"
#: 标题对得上好几篇文章——认不出是哪一篇，但也**不是**孤儿。
AMBIGUOUS = "ambiguous"
#: 链接和标题都对不上语料里的任何一篇文章。
UNKNOWN = "unknown"

# 文章在站点上的地址：``/<年>/<月>/<日>/<slug>/``。
_ARTICLE_URL = re.compile(r"^https?://[^/]+/\d{4}/\d{2}/\d{2}/\S+$")


@dataclass(frozen=True)
class Article:
    """语料里的一篇文章，带着认它的两样东西。"""

    slug: str
    url: str
    title: str


def looks_like_an_article(url: str) -> bool:
    """这个链接是不是指向一个文章页。

    语料里每一篇文章都发在 ``/<年>/<月>/<日>/<slug>/``。指向别处的链接——
    站点根目录、分类归档页——不是文章，所以它不会是任何一篇文章的孤儿。
    """
    return bool(_ARTICLE_URL.match(url or ""))


class ArticleIndex:
    """语料里的每一篇文章，按链接和按标题各认一次。"""

    def __init__(self, articles):
        self._by_url = {}
        self._by_title = {}
        for article in articles:
            self._by_url[article.url] = article.slug
            self._by_title.setdefault(article.title, set()).add(article.slug)

    @classmethod
    def from_posts(cls, posts, source_url: str):
        """拿语料建索引。

        标题用的是**草稿里那个**标题（裁短过的）——草稿箱里的标题就是它，
        拿原文标题去比，比不上。
        """
        base = source_url.rstrip("/")
        return cls([
            Article(slug=post.slug,
                    url=base + post.permalink,
                    title=effective_title(post.title))
            for post in posts])

    def resolve(self, url: str, title: str) -> tuple:
        """这一篇草稿是语料里的哪一篇。

        返回 ``(slug, reason)``。认不出时 ``slug`` 是 ``None``，``reason``
        说明为什么：``ambiguous`` 是「同名，认不出」，``unknown`` 是「语料里
        没有这一篇了」。
        """
        slug = self._by_url.get(url)
        if slug is not None:
            return slug, BY_URL
        candidates = self._by_title.get(base_title(title), set())
        if len(candidates) == 1:
            return next(iter(candidates)), BY_TITLE
        if candidates:
            return None, AMBIGUOUS
        return None, UNKNOWN


class DraftIndex:
    """草稿箱：哪一份草稿是同一篇文章的哪一部分。"""

    def __init__(self, drafts=(), articles=None):
        self.drafts = list(drafts)
        self.articles = articles
        self._by_key = {}
        self._media = {}
        self._orphans = []
        for draft in self.drafts:
            self._add(draft)

    def _add(self, draft) -> None:
        media_id = draft.get("media_id") or ""
        title = draft.get("title") or ""
        url = draft.get("source_url") or ""
        self._media[media_id] = draft
        if self.articles is None:
            return
        slug, reason = self.articles.resolve(url, title)
        if slug is None:
            if reason == UNKNOWN and looks_like_an_article(url):
                self._orphans.append(draft)
            return
        self._by_key.setdefault((slug, part_number(title)), []).append(media_id)

    def claim(self, slug: str, part) -> str | None:
        """这篇的第几部分，草稿箱里已经有的那一份。

        两份草稿认同一篇文章的同一部分时，留新的那一份——和清理规则
        （``wechat/prune.py``）说的是同一件事。
        """
        media_ids = self._by_key.get((slug, part))
        if not media_ids:
            return None
        if len(media_ids) == 1:
            return media_ids[0]
        return max(media_ids, key=lambda media_id: (
            self._media[media_id].get("update_time", 0), media_id))

    def register(self, slug: str, part, media_id: str, title: str = "",
                 url: str = "") -> None:
        """刚建出来的那一份，登记进来。

        不登记的话，同一次运行里后面的分片认不出前面建的那一份。
        """
        self._by_key.setdefault((slug, part), []).append(media_id)
        self._media[media_id] = {"media_id": media_id, "title": title,
                                 "source_url": url, "update_time": 0}

    def has(self, media_id: str) -> bool:
        """这份草稿还在箱里吗。"""
        return media_id in self._media

    def duplicates(self) -> list:
        """认到同一篇文章的同一部分的两份以上草稿。"""
        return [(key, tuple(media_ids))
                for key, media_ids in sorted(
                    self._by_key.items(),
                    key=lambda item: (item[0][0],
                                      -1 if item[0][1] is None else item[0][1]))
                if len(media_ids) > 1]

    def orphans(self) -> list:
        """文章已经不在语料里的那些草稿。"""
        return list(self._orphans)
