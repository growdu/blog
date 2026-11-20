"""Which drafts in the box are noise, and which ones are content.

The draft box is where this pipeline stops: the account cannot publish
through the API, so a human walks the box and presses "publish" one
draft at a time.  Everything in the box is therefore *offered* for
publication -- a stale, empty or duplicated draft is noise the human
has to look past every time.

Three kinds of noise are worth removing:

- a draft whose body is shorter than the limit the pipeline works with
  (a part written before the limit changed, a shell left behind by a
  render that failed);
- a draft that says the same thing twice (a re-run that created a
  second copy because the ledger was lost, an article that was split
  differently the second time);
- a part of an article that the newest split no longer has (the old
  split at 20000 characters left three parts behind that the 60000
  character split never had).

This module decides *which* drafts fall into those groups.  It never
talks to WeChat: the decision is made on a list of drafts that was
fetched elsewhere, so it can be tested without a network.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .split import chinese_number

__all__ = ["Draft", "PrunePlan", "plan_prune", "article_key", "DUP_RULES",
           "PART_TOTAL_PATTERN"]

# The part number the pipeline writes into the title: ``标题（一）``.
_PART_SUFFIX = re.compile(r"（([^（）]*)）$")

# The line every part opens with: ``本文共 3 部分，这是第 2 部分。``
# It is how a part says how many parts its article has -- which is the
# only way to tell a stale split from the current one.
PART_TOTAL_PATTERN = re.compile(r"本文共\s*(\d+)\s*部分")

# The part numbers the pipeline can write, and their Chinese numerals.
_CN_NUMBERS = {chinese_number(number): number for number in range(1, 100)}

# The ways two drafts can be "the same draft".
DUP_RULES = ("title", "exact", "article", "none")


@dataclass(frozen=True)
class Draft:
    """One draft as the box holds it."""

    media_id: str
    title: str
    content: str = ""
    update_time: int = 0

    @property
    def length(self) -> int:
        """The character count WeChat counts.

        The limit is on the ``content`` field, which is the rendered
        HTML -- tags and inline styles included.  ``len`` of that
        string is the same number the renderer checks before it
        drafts, so the two never drift apart.
        """
        return len(self.content)

    @property
    def part_number(self) -> int | None:
        """The part number in the title, or ``None`` for a whole article."""
        return article_key(self.title)[1]

    @property
    def base_title(self) -> str:
        """The article title without the part suffix."""
        return article_key(self.title)[0]

    @property
    def declared_total(self) -> int | None:
        """How many parts the body says its article has."""
        match = PART_TOTAL_PATTERN.search(self.content)
        return int(match.group(1)) if match else None

    @property
    def recency(self) -> tuple:
        """The sort key that says which of two drafts is the newer one.

        The box does not record a creation time that can be compared
        across drafts -- ``update_time`` is the only clock it keeps --
        so the body length and the media id break a tie.  The media id
        is arbitrary but stable, which is all a tie-breaker has to be.
        """
        return (self.update_time, self.length, self.media_id)


@dataclass
class PrunePlan:
    """What to delete, what to keep, and why."""

    drafts: list[Draft] = field(default_factory=list)
    candidates: list[tuple[Draft, str]] = field(default_factory=list)
    kept: list[Draft] = field(default_factory=list)

    @property
    def media_ids(self) -> list[str]:
        """The media ids of the drafts the plan wants gone."""
        return [draft.media_id for draft, _ in self.candidates]


def article_key(title: str) -> tuple[str, int | None]:
    """Split a draft title into the article and the part.

    The pipeline titles the parts of a split article ``标题（一）``,
    ``标题（二）``, and a whole article just ``标题``.  Two drafts that
    share this key are two versions of the same piece of writing, and
    the newer one is the one to keep.

    A title that ends in parentheses but does not end in a part number
    is not a part title -- ``标题（完）`` is a title -- so it is left
    alone.
    """
    match = _PART_SUFFIX.search(title)
    if not match:
        return title, None
    number = _CN_NUMBERS.get(match.group(1))
    if number is None:
        return title, None
    return title[:match.start()], number


def _group(drafts: list[Draft], dup_rule: str) -> dict:
    """Group the drafts by whatever the duplicate rule calls the same."""
    groups: dict = {}
    for draft in drafts:
        if dup_rule == "exact":
            key = (draft.title, draft.content)
        elif dup_rule == "title":
            key = draft.title
        elif dup_rule == "article":
            key = draft.base_title
        else:
            key = None
        groups.setdefault(key, []).append(draft)
    return groups


def _stale_parts(drafts: list[Draft]) -> set[str]:
    """The media ids of the parts a newer split no longer has.

    Every part of a split article says how many parts its article has,
    so the parts of one split form a cluster of their own.  When the
    pipeline was re-run with a bigger limit the article needed fewer
    parts, and the parts it no longer needs stayed in the box -- with
    the *old* count in their body, which is what tells them apart from
    the current ones.

    Which cluster is the current one is decided by the clock, not by
    the count: a shorter article is one part under either limit, so
    "fewer parts" alone does not mean "older".
    """
    clusters: dict = {}
    for draft in drafts:
        clusters.setdefault(draft.declared_total, []).append(draft)
    if len(clusters) < 2:
        return set()
    current = max(clusters.values(),
                  key=lambda group: max(draft.recency for draft in group))
    stale = set()
    for group in clusters.values():
        if group is current:
            continue
        stale.update(draft.media_id for draft in group)
    return stale


def _mark_duplicates(drafts: list[Draft], dup_rule: str, mark) -> None:
    """Mark every draft that is a second copy of another one."""
    if dup_rule == "article":
        # The parts of one article are *not* copies of each other: they
        # are the pieces of the piece.  Only two versions of the same
        # part are copies -- and on top of that, a split the newer run
        # no longer uses is stale even when it has no twin.
        by_part: dict = {}
        for draft in drafts:
            by_part.setdefault(draft.part_number, []).append(draft)
        for group in by_part.values():
            if len(group) < 2:
                continue
            newest = max(group, key=lambda draft: draft.recency)
            for draft in group:
                if draft.media_id != newest.media_id:
                    mark(draft, "与 {} 重复（同篇同部分），保留较新的一份".format(
                        newest.media_id))
        for media_id in _stale_parts(drafts):
            draft = next(d for d in drafts if d.media_id == media_id)
            mark(draft, "这一版拆分已经不要这一部分了")
        return

    for group in _group(drafts, dup_rule).values():
        if len(group) < 2:
            continue
        newest = max(group, key=lambda draft: draft.recency)
        for draft in group:
            if draft.media_id == newest.media_id:
                continue
            mark(draft, "与 {} 重复（同判据：{}），保留较新的一份".format(
                newest.media_id, dup_rule))


def plan_prune(drafts: list[Draft], *, max_length: int | None = None,
               min_length: int | None = None,
               dup_rule: str = "title",
               part_only: bool = False,
               keep_current_tail: bool = False) -> PrunePlan:
    """Decide which drafts go, and why.

    ``max_length`` marks every draft whose body is *shorter* than this
    as a candidate -- the "too short to be the real thing" rule.
    ``min_length`` marks every draft whose body is *at least* this long
    as a candidate -- the "over the limit" rule.  Both may be given;
    a draft that matches either one goes.

    ``part_only`` narrows the length rule to the drafts that are
    *parts* of a split article -- the ones whose title ends with
    ``（一）`` and friends.  A whole article is short because the
    article is short, which is not a defect; a *part* is short because
    the article was split at a limit that has since changed.

    ``keep_current_tail`` keeps the short parts of an article that
    still has a longer part.  A long article split at the current
    limit ends with a part that holds the remainder -- that part is
    short by nature, and deleting it cuts the article off mid-sentence.
    The short parts of an article whose parts are *all* short are the
    leftovers of the older split, and those still go.

    ``dup_rule`` says what counts as the same draft twice:

    - ``"title"``: the same title.  A re-run that lost the ledger
      drafts the same article twice, and both copies carry the same
      title.
    - ``"exact"``: the same title *and* the same body.  The safest
      reading of "the same draft twice".
    - ``"article"``: the same article, ignoring the part suffix.  On
      top of the per-part duplicates this also drops the parts that a
      newer split no longer has.
    - ``"none"``: no duplicate rule at all.

    The newest draft of every group is kept.  "Newest" is the box's
    own ``update_time``, with the body length and the media id as
    tie-breakers.
    """
    if dup_rule not in DUP_RULES:
        raise ValueError("未知的重复判据: {}（可选 {}）".format(
            dup_rule, "、".join(DUP_RULES)))

    reasons: dict[str, list[str]] = {}

    def mark(draft: Draft, reason: str) -> None:
        reasons.setdefault(draft.media_id, []).append(reason)

    # The longest part of every article.  An article that still has a
    # long part is split the *current* way; one whose parts are all
    # short was split the old way and is a leftover.
    longest_part: dict[str, int] = {}
    for draft in drafts:
        if draft.part_number is None:
            continue
        key = draft.base_title
        longest_part[key] = max(longest_part.get(key, 0), draft.length)

    def length_rule_applies(draft: Draft) -> bool:
        """Whether the length rules may touch this draft at all.

        ``part_only`` leaves the whole articles alone: a short article
        is short because the article is short, which is not a defect.
        """
        if part_only and draft.part_number is None:
            return False
        return True

    if max_length is not None:
        for draft in drafts:
            if not length_rule_applies(draft):
                continue
            if draft.length >= max_length:
                continue
            if keep_current_tail and draft.part_number is not None:
                if longest_part.get(draft.base_title, 0) > max_length:
                    # 这一篇还有更长的分片，说明它是按当前上限拆的：
                    # 这一段是结尾那段的余量，不是旧拆法留下的残骸。
                    continue
            mark(draft, "正文 {} 字符，少于 {}".format(
                draft.length, max_length))
    if min_length is not None:
        for draft in drafts:
            if not length_rule_applies(draft):
                continue
            if draft.length < min_length:
                continue
            mark(draft, "正文 {} 字符，不少于 {}".format(
                draft.length, min_length))

    if dup_rule != "none":
        _mark_duplicates(drafts, dup_rule, mark)

    candidates = []
    kept = []
    for draft in drafts:
        found = reasons.get(draft.media_id)
        if found:
            candidates.append((draft, "；".join(found)))
        else:
            kept.append(draft)
    return PrunePlan(drafts=list(drafts), candidates=candidates, kept=kept)
