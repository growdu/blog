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

**越界**：草稿箱里有一份草稿，它认得出是哪一篇文章，而那篇文章**不在主题
白名单里**。主题闸（``wechat/topic.py``）只拦新发布的文章，闸上线之前就躺
在箱里的旧草稿它拦不住——那些草稿不会自己消失。草稿箱是读者看的目录，不是
语料的镜像，所以越界的那些该清掉。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import topic as topic_module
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
    """语料里的一篇文章，带着认它的两样东西。

    ``post`` 是原文本身。判「这篇文章在不在主题白名单里」得看它的分类和
    关键词，标题和链接都不够——所以原文得跟着一起带过来。``compare=False``
    是因为它不是身份：同一个 slug 的原文换了正文，还是同一篇文章。
    """

    slug: str
    url: str
    title: str
    post: object = field(default=None, compare=False)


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
        self._by_slug = {}
        for article in articles:
            self._by_url[article.url] = article.slug
            self._by_title.setdefault(article.title, set()).add(article.slug)
            self._by_slug[article.slug] = article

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
                    title=effective_title(post.title),
                    post=post)
            for post in posts])

    def in_topic(self, slug: str, rules) -> bool:
        """这一篇在不在主题白名单里。

        **认不出是哪一篇的，一律按「在」算**：语料里没有这一篇（``slug`` 是
        ``None``）、或者手上没有原文（手搓的文章），都说明不了它越界。
        「认不出」和「不该在」是两件事——合集导览就属于前者：它的链接指向
        分类归档页，它本来就不是一篇文章。
        """
        article = self._by_slug.get(slug)
        if article is None or article.post is None:
            return True
        return topic_module.classify(article.post, rules) is not None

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
        self._slug_of = {}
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
        self._slug_of[media_id] = slug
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

    def expired(self, cutoff: float) -> list:
        """最后修改时间早于 ``cutoff`` 的草稿。

        草稿箱只给得出「最后修改时间」，给不出「创建时间」——所以「多老」
        按**最后一次改动**算：改过一次的老草稿算新的，它的内容是新的。
        """
        return [draft for draft in self.drafts
                if (draft.get("update_time") or 0) < cutoff]

    def out_of_scope(self, rules) -> list:
        """认得出是哪篇文章、但那篇文章不在主题白名单里的草稿。

        规则是 ``None``（``--any-topic``，过滤已关闭）时不查——没有规则就
        没有越界这回事。认不出是哪一篇的**不算**越界：那是 ``in_topic`` 的
        事——认不出不等于不该在。
        """
        if rules is None or self.articles is None:
            return []
        result = []
        for draft in self.drafts:
            slug = self._slug_of.get(draft.get("media_id") or "")
            if not self.articles.in_topic(slug, rules):
                result.append(draft)
        return result
