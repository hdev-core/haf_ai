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
