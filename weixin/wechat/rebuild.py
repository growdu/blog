"""Rebuild the ledger from the drafts that are actually in the box.

The ledger (``out/state.json``) is the only thing that stops the
pipeline from creating the same draft twice.  It is never committed, so
it is lost whenever the machine, the checkout or the output directory
is lost -- and a pipeline that runs afterwards creates a second copy of
every article.  That is not hypothetical: the corpus once grew by 357
duplicate drafts for exactly this reason.

Rebuilding it is possible because a draft says which article it belongs
to: it is titled 「标题」 for an article that fits in one piece and
「标题（一）」, 「标题（二）」 for one that was split.  The title comes
from the article's own title, so the two can be matched.

The match is only accepted when it is unambiguous:

* a title that two articles share is matched to neither;
* a draft whose title matches no article is reported, not guessed;
* an article whose parts are not contiguous from （一） is not matched;
* a draft title that appears twice in the box is not matched.

Everything that is left out is reported, so the report says exactly
what the rebuilt ledger does and does not know.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .titles import effective_title

__all__ = [
    "ArticleMatch",
    "DraftRow",
    "RebuildPlan",
    "part_number",
    "plan_rebuild",
]

_CN_DIGITS = "一二三四五六七八九"
_PART_SUFFIX = re.compile(r"^(?P<base>.+)（(?P<number>[一二三四五六七八九十]+)）$")

# The pipeline version a rebuilt entry claims.  The drafts in the box
# were made by *some* earlier version of the pipeline and there is no
# way to tell which one, so the entry says exactly that: "older than
# the current one".  The next run therefore brings the drafts up to
# date instead of reusing them as they are.
UNKNOWN_PIPELINE = 0


def part_number(text: str) -> int:
    """「三」-> 3, 「十二」-> 12."""
    if "十" not in text:
        return _CN_DIGITS.index(text) + 1
    head, tail = text.split("十", 1)
    tens = (_CN_DIGITS.index(head) + 1) if head else 1
    ones = (_CN_DIGITS.index(tail) + 1) if tail else 0
    return tens * 10 + ones


@dataclass(frozen=True)
class DraftRow:
    """One draft in the box."""

    media_id: str
    title: str


@dataclass(frozen=True)
class ArticleMatch:
    """One article, matched to the drafts that carry it."""

    slug: str
    title: str
    parts: int
    media_ids: tuple


@dataclass(frozen=True)
class RebuildPlan:
    """What a rebuild would write -- and what it would leave alone."""

    articles: tuple = ()
    unmatched_drafts: tuple = ()
    skipped: tuple = ()

    @property
    def matched_drafts(self) -> int:
        """How many drafts the plan accounts for."""
        return sum(article.parts for article in self.articles)


def plan_rebuild(posts, drafts) -> RebuildPlan:
    """Match the drafts in the box with the articles of the corpus.

    ``posts`` is an iterable of ``(slug, title)`` and ``drafts`` an
    iterable of :class:`DraftRow`.  Nothing is written and nothing is
    asked of the network: this is the plan, and the caller decides
    whether to carry it out.
    """
    by_base = {}
    for slug, title in posts:
        base = effective_title(title)
        by_base.setdefault(base, []).append((slug, title))

    by_title = {}
    for draft in drafts:
        by_title.setdefault(draft.title, []).append(draft)

    articles = []
    skipped = []
    claimed = set()

    for base, entries in sorted(by_base.items()):
        if len(entries) > 1:
            skipped.append((entries[0][0], "标题对上了不止一篇文章"))
            continue
        slug, title = entries[0]

        parts = {}
        numbered = {}
        for draft_title, rows in by_title.items():
            matched = _PART_SUFFIX.match(draft_title)
            if not matched or matched.group("base") != base:
                continue
            numbered[part_number(matched.group("number"))] = rows

        plain = by_title.get(base, [])
        if plain and numbered:
            skipped.append((slug, "草稿箱里既有整篇又有分片"))
            continue

        if plain:
            if len(plain) > 1:
                skipped.append((slug, "同一标题有多份草稿"))
                continue
            parts[1] = plain[0]
        else:
            if not numbered:
                continue
            for number, rows in numbered.items():
                if len(rows) > 1:
                    skipped.append((slug, "同一分片有多份草稿"))
                    parts = {}
                    break
                parts[number] = rows[0]
            if not parts:
                continue

        numbers = sorted(parts)
        if numbers != list(range(1, len(numbers) + 1)):
            skipped.append((slug, "分片不连续: {}".format(numbers)))
            continue

        articles.append(ArticleMatch(
            slug=slug,
            title=title,
            parts=len(numbers),
            media_ids=tuple(parts[number].media_id for number in numbers),
        ))
        claimed.update(parts[number].media_id for number in numbers)

    unmatched = tuple(draft for draft in drafts if draft.media_id not in claimed)
    return RebuildPlan(
        articles=tuple(articles),
        unmatched_drafts=unmatched,
        skipped=tuple(skipped),
    )
