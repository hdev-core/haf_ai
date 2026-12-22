from __future__ import annotations

import json

from haf_ai.threads import build_thread

from .conftest import ROOT, load


def _thread(**kwargs):
    discussion = load("get_discussion.json")["result"]
    return build_thread(discussion, f"{ROOT[0]}/{ROOT[1]}", "https://hive.blog", **kwargs)


def test_budget_trims_replies_from_the_end() -> None:
    full = _thread(max_replies=200, reply_chars=2000, budget_chars=10**9)
    small = _thread(max_replies=200, reply_chars=2000, budget_chars=8_000)
    assert len(json.dumps(full, ensure_ascii=False)) > 8_000  # the budget really binds
    assert len(json.dumps(small, ensure_ascii=False)) <= 8_000
    assert 0 < small["replies_returned"] < full["replies_returned"]
    # Trimming keeps a prefix, so no reply loses its parent.
    assert small["replies"] == full["replies"][: small["replies_returned"]]
    assert small["replies_omitted"] == small["replies_total"] - small["replies_returned"]


def test_max_replies_zero_returns_post_only() -> None:
    out = _thread(max_replies=0, reply_chars=500)
    assert out["replies"] == [] and out["replies_omitted"] == out["replies_total"]


def _flagged(discussion: dict) -> set[str]:
    stats = {k: v.get("stats") or {} for k, v in discussion.items()}
    return {k for k, s in stats.items() if s.get("gray") or s.get("hide")}


def test_default_keeps_low_quality_replies_flagged() -> None:
    out = _thread(max_replies=200, reply_chars=500, budget_chars=10**9)
    flagged = [r for r in out["replies"] if r.get("low_quality")]
    assert flagged  # the recorded thread has spam
    assert "low_quality_omitted" not in out
    assert not any(r.get("parent_omitted") for r in out["replies"])


def test_exclude_low_quality_drops_only_flagged_replies_and_counts_them() -> None:
    discussion = load("get_discussion.json")["result"]
    flagged = _flagged(discussion)
    full = _thread(max_replies=200, reply_chars=500, budget_chars=10**9)
    out = _thread(max_replies=200, reply_chars=500, budget_chars=10**9, exclude_low_quality=True)
    keys = [f"{r['author']}/{r['permlink']}" for r in out["replies"]]
    assert not any(r.get("low_quality") for r in out["replies"])
    assert not set(keys) & flagged
    # Every normal reply is still there, in the same order.
    assert keys == [f"{r['author']}/{r['permlink']}" for r in full["replies"] if not r.get("low_quality")]
    assert out["low_quality_omitted"] == len(flagged) == 14
    assert out["replies_returned"] + out["replies_omitted"] == out["replies_total"]
    assert out["post"] == full["post"]  # the root is never filtered


def test_max_replies_counts_after_filtering() -> None:
    full = _thread(max_replies=200, reply_chars=500, budget_chars=10**9, exclude_low_quality=True)
    assert full["replies_returned"] > 3
    out = _thread(max_replies=3, reply_chars=500, budget_chars=10**9, exclude_low_quality=True)
    assert out["replies_returned"] == 3
    assert out["replies"] == full["replies"][:3]


def _synthetic() -> dict:
    def post(author: str, permlink: str, replies: list[str], gray: bool = False) -> dict:
        return {
            "author": author, "permlink": permlink, "body": f"text by {author}", "created": "2026-01-01T00:00:00",
            "payout": 0, "stats": {"gray": gray, "hide": False, "total_votes": 1}, "replies": replies,
        }

    return {
        "root/p": post("root", "p", ["spam/a", "good/b"]),
        "spam/a": post("spam", "a", ["good/c"], gray=True),  # spam with a normal reply under it
        "good/c": post("good", "c", ["good/d"]),
        "good/d": post("good", "d", []),
        "good/b": post("good", "b", ["spam/e"]),  # normal reply with spam under it
        "spam/e": post("spam", "e", ["spam/f"], gray=True),
        "spam/f": post("spam", "f", ["good/g"], gray=True),  # spam under spam, then a normal reply
        "good/g": post("good", "g", []),
    }


def test_tree_keeps_normal_replies_under_spam_with_chain_parent_and_level() -> None:
    out = build_thread(_synthetic(), "root/p", "https://hive.blog", max_replies=200, reply_chars=500,
                       exclude_low_quality=True)
    got = {f"{r['author']}/{r['permlink']}": (r["parent"], r["level"], r.get("parent_omitted", False))
           for r in out["replies"]}
    assert got == {
        "good/c": ("spam/a", 2, True),
        "good/d": ("good/c", 3, False),
        "good/b": ("root/p", 1, False),
        "good/g": ("spam/f", 4, True),
    }
    assert [f"{r['author']}/{r['permlink']}" for r in out["replies"]] == ["good/c", "good/d", "good/b", "good/g"]
    assert out["low_quality_omitted"] == 3 and out["replies_omitted"] == 3 and out["replies_total"] == 7


def test_every_reply_carries_a_citation_like_posts() -> None:
    discussion = load("get_discussion.json")["result"]
    out = build_thread(discussion, f"{ROOT[0]}/{ROOT[1]}", "https://front.example", max_replies=200,
                       reply_chars=500, budget_chars=10**9)
    assert out["replies"]
    for r in out["replies"]:
        assert r["link"].startswith("https://front.example/@")
        assert r["citation"] == f"— @{r['author']} on Hive: {r['link']}"
    assert out["post"]["citation"] == f"— @{ROOT[0]} on Hive: {out['post']['link']}"


def test_flagged_root_is_kept_and_flagged() -> None:
    d = _synthetic()
    d["root/p"]["stats"]["gray"] = True
    out = build_thread(d, "root/p", "https://hive.blog", max_replies=200, reply_chars=500, exclude_low_quality=True)
    plain = build_thread(d, "root/p", "https://hive.blog", max_replies=200, reply_chars=500)
    assert out["post"] == plain["post"] and out["post"].get("low_quality") is True
    # Replies of a flagged root are not treated as having an omitted parent.
    assert not any(r.get("parent_omitted") and r["parent"] == "root/p" for r in out["replies"])
    assert out["low_quality_omitted"] == 3


def test_low_quality_count_ignores_the_max_replies_cut_and_cut_parents_are_not_omitted() -> None:
    out = build_thread(_synthetic(), "root/p", "https://hive.blog", max_replies=1, reply_chars=500,
                       exclude_low_quality=True)
    assert [f"{r['author']}/{r['permlink']}" for r in out["replies"]] == ["good/c"]
    assert out["low_quality_omitted"] == 3  # every flagged reply the walk reached
    assert out["replies_omitted"] == 6
    out2 = build_thread(_synthetic(), "root/p", "https://hive.blog", max_replies=2, reply_chars=500,
                        exclude_low_quality=True)
    # good/d's parent good/c is kept, so no parent_omitted; good/g is past the cut.
    assert [(f"{r['author']}/{r['permlink']}", r.get("parent_omitted", False)) for r in out2["replies"]] == [
        ("good/c", True), ("good/d", False)]


def test_flagged_reply_deeper_than_max_depth_counts_as_too_deep() -> None:
    d = _synthetic()
    chain = ["good/g"] + [f"deep/x{i}" for i in range(5, 8)]  # good/g is level 4
    for parent, child in zip(chain, chain[1:], strict=False):
        d[parent]["replies"] = [child]
        d[child] = {**d["good/d"], "author": "deep", "permlink": child.split("/")[1], "replies": [],
                    "stats": {"gray": child == "deep/x7", "hide": False, "total_votes": 1}}
    out = build_thread(d, "root/p", "https://hive.blog", max_replies=200, reply_chars=500, exclude_low_quality=True)
    assert out["replies_deeper_than_max_depth"] == 1  # deep/x7 at level 7
    assert out["low_quality_omitted"] == 3
