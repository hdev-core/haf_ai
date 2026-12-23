"""Re-ranking HiveSense search results: meaning first, then recency and how the post was received.

HiveSense returns posts in order of text similarity and no score, so the rank position is the
relevance signal. On its own that favours old posts: the 2016-2019 Steem-era archive is large,
so for most topics the closest texts are years old. The score here keeps relevance in charge
and lets recency and the post's reception reorder posts of similar relevance:

    score = relevance(rank) * (BASE + W_RECENCY * recency(age) + W_RECEPTION * reception(post))

- relevance = 1 / (1 + rank / RANK_SCALE): 1.0 for the first result, 0.5 at rank RANK_SCALE.
- recency = 0.5 ** (age_days / HALF_LIFE_DAYS).
- reception = the mean of votes and payout, each on a log scale and capped at 1, so a very large
  payout or vote count counts no more than a moderately well received post. A post hivemind
  grays or hides gets none: hivemind sets those flags for a post downvoted below visibility,
  one muted by its community or on the node's observer mute list, and one whose author's
  reputation is far below zero. Reputation counts only through that flag: otherwise it
  describes the account, not the post, and mostly marks new authors down.

Every input is a field of the post as hivemind serves it (created, stats, payout), the flags
being hivemind's moderation. No account, community, tag or app is boosted or listed anywhere
here. The lift is bounded but not small:
- Reception alone: a post at both caps scores (BASE + W_RECEPTION) / BASE = 1.625 times an
  unvoted one of the same age (old posts; less for new ones).
- Recency and reception together: a new post at both caps scores (BASE + W_RECENCY +
  W_RECEPTION) / BASE = 2.5 times an old unvoted one.
A lift L passes every post whose relevance is under L times the post's own, and relevance falls
slowly down the list. Examples, not limits: with 1.625, a post at rank 5 passes the first
match, one at rank 20 the posts from rank 9 on, one at rank 39 those from rank 21 on; with 2.5,
a post at rank 10 passes every closer match and one at rank 39 those from rank 10 on (both only
against old, unvoted posts; the first match can be passed from up to rank 6 and rank 14). So
votes and payout reorder the top of the list. search_posts' recent-window posts (merge_pools)
are ranked on their own list at a lower weight, and a new, well received one can still lead.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

from .snippets import is_low_quality, stats_of

RANK_SCALE = 10.0
HALF_LIFE_DAYS = 365.0
BASE = 0.4
W_RECENCY = 0.35
W_RECEPTION = 0.25
# Where each reception signal reaches 1: beyond it a post counts as fully well received.
VOTES_CAP = 200
PAYOUT_CAP = 50.0  # HBD


def _number(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def created_at(post: dict[str, Any]) -> datetime | None:
    raw = post.get("created")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def relevance(rank: int) -> float:
    return 1.0 / (1.0 + rank / RANK_SCALE)


def recency(post: dict[str, Any], now: datetime) -> float:
    when = created_at(post)
    if when is None:
        return 0.0
    age_days = max(0.0, (now - when).total_seconds() / 86400)
    return 0.5 ** (age_days / HALF_LIFE_DAYS)


def _log_share(value: float, cap: float) -> float:
    return min(1.0, math.log1p(max(0.0, value)) / math.log1p(cap))


def reception(post: dict[str, Any]) -> float:
    if is_low_quality(post):
        return 0.0
    votes = _log_share(_number(stats_of(post).get("total_votes")), VOTES_CAP)
    payout = _log_share(_number(post.get("payout")), PAYOUT_CAP)
    return (votes + payout) / 2


def score(post: dict[str, Any], rel: float, now: datetime) -> float:
    return rel * (BASE + W_RECENCY * recency(post, now) + W_RECEPTION * reception(post))


def rerank(items: list[tuple[dict[str, Any], float]], now: datetime) -> list[dict[str, Any]]:
    """(post, relevance) pairs, best score first. Ties keep the given order."""
    scored = [(score(post, rel, now), i, post) for i, (post, rel) in enumerate(items)]
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [post for _, _, post in scored]


def merge_pools(
    all_time: list[dict[str, Any]], recent: list[dict[str, Any]], recent_factor: float
) -> list[tuple[dict[str, Any], float]]:
    """The all-time pool and a recent-window pool as (post, relevance) pairs, each post once.

    Ranks from two searches do not compare directly: the recent pool's first post is only the
    closest text of a short window. Its relevance is scaled by `recent_factor` (< 1). A post in
    both pools keeps its all-time relevance."""
    out = [(post, relevance(rank)) for rank, post in enumerate(all_time)]
    seen = {(p.get("author"), p.get("permlink")) for p in all_time}
    for rank, post in enumerate(recent):
        if (post.get("author"), post.get("permlink")) not in seen:
            seen.add((post.get("author"), post.get("permlink")))
            out.append((post, relevance(rank) * recent_factor))
    return out


def recent_count(posts: list[dict[str, Any]], now: datetime, days: float) -> int:
    """How many posts were created within `days` of `now`."""
    count = 0
    for post in posts:
        when = created_at(post)
        if when is not None and (now - when).total_seconds() <= days * 86400:
            count += 1
    return count


def newest_first(posts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Newest first; posts without a readable date last, in HiveSense order."""
    def key(item: tuple[int, dict[str, Any]]) -> tuple[int, float, int]:
        when = created_at(item[1])
        return (0, -when.timestamp(), item[0]) if when else (1, 0.0, item[0])

    return [post for _, post in sorted(enumerate(posts), key=key)]
