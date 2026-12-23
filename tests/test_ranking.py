"""ranking.py: the re-ranking score and the pool helpers, on synthetic posts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from haf_ai import ranking

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


def post(name: str, days_old: float | None = None, votes: Any = 0, payout: Any = 0, rep: Any = 25) -> dict[str, Any]:
    # rep is set to show it has no effect: reputation describes the account, not the post.
    out: dict[str, Any] = {
        "author": name,
        "permlink": f"{name}-p",
        "stats": {"total_votes": votes},
        "payout": payout,
        "author_reputation": rep,
    }
    if days_old is not None:
        out["created"] = (NOW - timedelta(days=days_old)).strftime("%Y-%m-%dT%H:%M:%S")
    return out


def names(posts: list[dict[str, Any]]) -> list[str]:
    return [p["author"] for p in posts]


def test_relevance_halves_at_rank_scale() -> None:
    assert ranking.relevance(0) == 1.0
    assert ranking.relevance(int(ranking.RANK_SCALE)) == 0.5
    assert ranking.relevance(1) > ranking.relevance(2)


def test_recency_halves_each_half_life_and_ignores_bad_dates() -> None:
    assert ranking.recency(post("a", 0), NOW) == 1.0
    assert abs(ranking.recency(post("a", ranking.HALF_LIFE_DAYS), NOW) - 0.5) < 1e-9
    assert ranking.recency(post("a"), NOW) == 0.0
    assert ranking.recency({"created": "not a date"}, NOW) == 0.0
    assert ranking.created_at({"created": 1700000000}) is None
    # A post dated after now (clock skew) counts as new, not as more than new.
    assert ranking.recency(post("a", -3), NOW) == 1.0
    # A zone-suffixed date reads the same as hivemind's naive UTC form.
    assert ranking.created_at({"created": "2026-01-01T00:00:00Z"}) == datetime(2026, 1, 1, tzinfo=UTC)


def test_reception_is_capped_and_survives_junk() -> None:
    assert ranking.reception(post("a")) == 0.0
    full = ranking.reception(post("a", votes=ranking.VOTES_CAP, payout=ranking.PAYOUT_CAP))
    assert abs(full - 1.0) < 1e-9
    # Votes and payout count equally.
    assert ranking.reception(post("a", payout=ranking.PAYOUT_CAP)) == 0.5
    assert ranking.reception(post("a", votes=ranking.VOTES_CAP)) == 0.5
    assert ranking.reception(post("a", rep=80)) == ranking.reception(post("a", rep=-5)) == 0.0
    # Far past every cap still counts as 1: no account or payout dominates.
    assert ranking.reception(post("a", votes=10**9, payout=10**9, rep=10**9)) == 1.0
    assert ranking.reception(post("a", votes="x", payout=None, rep=float("nan"))) == 0.0
    assert ranking.reception({"stats": "bad", "payout": "-5", "author_reputation": -40}) == 0.0
    assert ranking.reception(post("a", votes=20)) < ranking.reception(post("a", votes=100))


def test_flagged_posts_get_no_reception() -> None:
    for flag in ("gray", "hide"):
        flagged = post("a", votes=ranking.VOTES_CAP, payout=ranking.PAYOUT_CAP)
        flagged["stats"][flag] = True
        assert ranking.reception(flagged) == 0.0


def test_the_documented_lifts() -> None:
    old = ranking.BASE
    assert (ranking.BASE + ranking.W_RECEPTION) / old == 1.625
    assert (ranking.BASE + ranking.W_RECENCY + ranking.W_RECEPTION) / old == 2.5
    # 1.625 at rank 5 passes the first match; 2.5 at rank 10 passes every closer one.
    assert ranking.relevance(5) * 1.625 > ranking.relevance(0)
    assert ranking.relevance(10) * 2.5 > ranking.relevance(0)
    assert ranking.relevance(20) * 1.625 > ranking.relevance(9) and ranking.relevance(20) * 1.625 < ranking.relevance(8)


@pytest.mark.parametrize(
    ("age_days", "rank", "position"),
    [
        # Reception alone (old posts): rank 5 and 6 pass the first match, 7 does not; rank 20
        # passes from rank 9 on, rank 39 from rank 21 on.
        (3000, 5, 0), (3000, 6, 0), (3000, 7, 1), (3000, 20, 9), (3000, 39, 21),
        # Recency and reception (a new post): rank 10 and 14 pass the first match, 15 does
        # not; rank 39 passes from rank 10 on.
        (0, 10, 0), (0, 14, 0), (0, 15, 1), (0, 39, 10),
    ],
)
def test_the_documented_examples_hold_in_a_real_rerank(age_days: int, rank: int, position: int) -> None:
    items = [(post(f"old{i}", 3000), ranking.relevance(i)) for i in range(40)]
    lifted = post("lifted", age_days, votes=ranking.VOTES_CAP, payout=ranking.PAYOUT_CAP)
    items[rank] = (lifted, ranking.relevance(rank))
    assert names(ranking.rerank(items, NOW)).index("lifted") == position


def test_rerank_keeps_relevance_in_charge() -> None:
    # The closest match is old and unvoted; the tenth is new and very well received.
    items = [(post("old", 3000), ranking.relevance(0))]
    items += [(post(f"mid{i}", 3000), ranking.relevance(i)) for i in range(1, 9)]
    items.append((post("new", 1, votes=500, payout=500, rep=80), ranking.relevance(30)))
    ranked = names(ranking.rerank(items, NOW))
    assert ranked[0] == "old"
    # A far match does not jump the top, but it passes old posts of similar relevance.
    assert ranked.index("new") < ranked.index("mid8")


def test_rerank_lets_recency_reorder_close_matches() -> None:
    items = [(post("old", 2000), ranking.relevance(0)), (post("new", 10), ranking.relevance(1))]
    assert names(ranking.rerank(items, NOW)) == ["new", "old"]


def test_rerank_ties_keep_the_given_order() -> None:
    items = [(post(n, 100), 0.5) for n in ("a", "b", "c")]
    assert names(ranking.rerank(items, NOW)) == ["a", "b", "c"]


def test_merge_pools_dedupes_and_scales_the_recent_pool() -> None:
    all_time = [post("a", 2000), post("b", 2000)]
    recent = [post("b", 2000), post("c", 5)]
    merged = ranking.merge_pools(all_time, recent, 0.8)
    assert names([p for p, _ in merged]) == ["a", "b", "c"]
    rels = {p["author"]: r for p, r in merged}
    # b keeps its all-time relevance; c is rank 1 of the recent pool, scaled.
    assert rels["b"] == ranking.relevance(1)
    assert rels["c"] == ranking.relevance(1) * 0.8
    # A post twice in the recent pool is listed once, at its better rank.
    twice = ranking.merge_pools([], [post("c", 5), post("c", 5)], 0.8)
    assert len(twice) == 1 and twice[0][1] == 0.8


def test_recent_count_counts_the_window_only() -> None:
    posts = [post("a", 10), post("b", 364), post("c", 366), post("d"), {"created": "junk"}]
    assert ranking.recent_count(posts, NOW, 365) == 2
    assert ranking.recent_count([post("edge", 365)], NOW, 365) == 1


def test_newest_first_puts_undated_last_in_given_order() -> None:
    posts = [post("u1"), post("old", 900), post("new", 1), post("u2"), post("mid", 50)]
    assert names(ranking.newest_first(posts)) == ["new", "mid", "old", "u1", "u2"]
