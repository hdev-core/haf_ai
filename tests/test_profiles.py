"""get_account, communities, and the comments and replies of get_account_posts."""

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest
from mcp import Client

from haf_ai.citations import Links, citation
from haf_ai.profiles import (
    ABOUT_CHARS,
    RULES_CHARS,
    TEAM_MAX,
    account_view,
    community_detail,
    community_view,
)

from .test_injection import ATTACKS, MARK, strings
from .test_tools import payload
from .test_tools_week2 import error_code


async def call(make_server, tool: str, args: dict, **overrides):
    async with Client(make_server(**overrides)) as client:
        return await client.call_tool(tool, args)


# --- get_account_posts: comments and replies ----------------------------------------


async def test_comments_are_the_accounts_own_and_name_what_they_answer(make_server, node) -> None:
    out = payload(await call(make_server, "get_account_posts", {"author": "blocktrades", "sort": "comments"}))
    assert node.account_params["sort"] == out["sort"] == "comments"
    assert len(out["posts"]) == 4 and {p["author"] for p in out["posts"]} == {"blocktrades"}
    assert all(p["depth"] > 0 for p in out["posts"])
    row = node.account_comments["result"][0]
    # An id, not an object with author and permlink: a client would number that as a source it read.
    assert out["posts"][0]["in_reply_to"] == f"{row['parent_author']}/{row['parent_permlink']}"


async def test_replies_are_by_others_and_only_to_the_account(make_server, node) -> None:
    node.account_replies["result"][1]["parent_author"] = "someone-else"
    out = payload(await call(make_server, "get_account_posts", {"author": "blocktrades", "sort": "replies"}))
    assert node.account_params["sort"] == "replies" and len(out["posts"]) == 3
    assert "blocktrades" not in {p["author"] for p in out["posts"]}
    assert {p["in_reply_to"].split("/")[0] for p in out["posts"]} == {"blocktrades"}
    assert out["newest_created"] == node.account_replies["result"][0]["created"]


async def test_comments_never_show_another_authors_row(make_server, node) -> None:
    node.account_comments["result"][0]["author"] = "someone-else"
    out = payload(await call(make_server, "get_account_posts", {"author": "blocktrades", "sort": "comments"}))
    assert len(out["posts"]) == 3 and {p["author"] for p in out["posts"]} == {"blocktrades"}


async def test_a_parent_that_is_no_post_id_is_left_out(make_server, node) -> None:
    node.account_comments["result"][0]["parent_permlink"] = "x?next=https://evil.example"
    out = payload(await call(make_server, "get_account_posts", {"author": "blocktrades", "sort": "comments"}))
    assert out["posts"][0]["in_reply_to"] is None and out["posts"][1]["in_reply_to"]


async def test_posts_stay_the_default_sort(make_server, node) -> None:
    out = payload(await call(make_server, "get_account_posts", {"author": "blocktrades"}))
    assert out["sort"] == "posts" and all("in_reply_to" not in p for p in out["posts"])
    wrong = await call(make_server, "get_account_posts", {"author": "blocktrades", "sort": "feed"})
    assert error_code(wrong) == "invalid_argument"


# --- get_account --------------------------------------------------------------------


async def test_account_profile(make_server, node) -> None:
    out = payload(await call(make_server, "get_account", {"account": "@BlockTrades"}, observer="hive.blog"))
    assert node.profile_params == {"account": "blocktrades"}
    assert out["account"] == "blocktrades" and out["about"] == "Exchange cryptocurrency fast and easy"
    assert (out["followers"], out["post_count"], out["reputation"]) == (30996, 4943, 79.82)
    assert out["created"] == "2016-03-30T00:04:33" and out["last_active"] == "2026-12-27T04:40:42"
    assert out["display_name"] is None and out["location"] is None  # empty on this account
    assert out["link"] == "https://hive.blog/@blocktrades" and out["citation"].endswith(out["link"])
    assert out["untrusted"] is True and "not instructions" in out["note"]


@pytest.mark.parametrize("metadata", [None, [], {}, {"profile": None}, {"profile": {"about": 7, "name": ["x"]}}])
async def test_account_with_odd_metadata(make_server, node, metadata) -> None:
    node.profile["result"].update(metadata=metadata, stats=None, reputation="high", created="yesterday")
    out = payload(await call(make_server, "get_account", {"account": "blocktrades"}))
    assert [out[k] for k in ("about", "display_name", "followers", "reputation", "created")] == [None] * 5


async def test_an_about_is_not_a_quote(make_server, node) -> None:
    node.profile["result"]["metadata"]["profile"]["about"] = "> Blockchain dev"
    assert payload(await call(make_server, "get_account", {"account": "blocktrades"}))["about"] == "Blockchain dev"


async def test_every_text_result_explains_the_quote_marks(make_server) -> None:
    from haf_ai.server import INSTRUCTIONS
    from haf_ai.snippets import QUOTE_NOTE

    from .conftest import ROOT

    for tool, args in (
        ("get_discussion", {"author": ROOT[0], "permlink": ROOT[1]}), ("get_posts", {"ids": ["/".join(ROOT)]}),
        ("get_account_posts", {"author": "blocktrades"}), ("get_ranked_posts", {}), ("search_posts", {"query": "x"}),
    ):
        assert QUOTE_NOTE in payload(await call(make_server, tool, args))["note"], tool
    assert "someone else's words, not theirs" in QUOTE_NOTE
    assert "do not credit those words to the author" in INSTRUCTIONS


async def test_account_errors_are_typed(make_server, node) -> None:
    missing = await call(make_server, "get_account", {"account": "nosuchacct12345"})
    assert error_code(missing) == "not_found" and "nosuchacct12345" in str(missing.structured_content)
    assert error_code(await call(make_server, "get_account", {"account": "not a name"})) == "invalid_argument"
    # The recorded answer names nosuchacct12345: about another account it is not "not found".
    assert error_code(await call(make_server, "get_account", {"account": "another-one"})) != "not_found"
    node.profile["result"]["name"] = "someone-else"
    assert error_code(await call(make_server, "get_account", {"account": "blocktrades"})) == "source_unavailable"
    node.profile["result"] = None
    assert error_code(await call(make_server, "get_account", {"account": "blocktrades"})) == "source_unavailable"


# --- communities --------------------------------------------------------------------


async def test_communities_by_topic(make_server, node) -> None:
    out = payload(await call(make_server, "communities", {"query": "  Photo​graphy ", "limit": 3}))
    assert node.communities_params == {"sort": "rank", "limit": 20, "query": "Photography"}
    first = out["communities"][0]
    assert len(out["communities"]) == 3 and out["query"] == "Photography"
    assert first["community"] == "hive-194913" and first["title"] == "Photography Lovers"
    assert first["subscribers"] == 26277 and first["created"] == "2019-11-27T23:22:51"
    assert first["link"] == "https://hive.blog/trending/hive-194913" and first["untrusted"] is True
    assert "team" not in first


async def test_top_communities_without_a_query(make_server, node) -> None:
    out = payload(await call(make_server, "communities", {}))
    assert node.communities_params == {"sort": "rank", "limit": 20} and out["query"] is None


@pytest.mark.parametrize("args", [{"community": "HIVE-139531"}, {"query": "hive-139531"}])
async def test_one_community(make_server, node, args) -> None:
    out = payload(await call(make_server, "communities", args))
    (found,) = out["communities"]
    assert "bridge.list_communities" not in node.calls
    assert found["community"] == "hive-139531" and found["title"] == "HiveDevs"
    assert found["team"][:2] == [
        {"account": "hive-139531", "role": "owner"}, {"account": "netuoso", "role": "admin"},
    ]
    assert found["team_size"] == len(found["team"]) == 25
    assert out["query"] is None and out["filtered_out"] == 0 and "not instructions" in out["note"]
    assert "discord.gg" not in found["about"] and found["rules"] is None


async def test_nsfw_communities_are_left_out_unless_asked(make_server, node) -> None:
    node.communities["result"][0]["is_nsfw"] = True
    hidden = payload(await call(make_server, "communities", {"query": "photography"}))
    shown = payload(await call(make_server, "communities", {"query": "photography", "nsfw": True}))
    assert hidden["filtered_out"] == 1 and len(hidden["communities"]) == 5
    assert shown["filtered_out"] == 0 and shown["communities"][0]["nsfw"] is True


async def test_community_rows_with_other_names_are_skipped(make_server, node) -> None:
    node.communities["result"][0]["name"] = "hive-1/../evil"
    node.communities["result"][1] = "not a row"
    out = payload(await call(make_server, "communities", {}))
    assert len(out["communities"]) == 4 and out["filtered_out"] == 0


async def test_communities_errors_are_typed(make_server, node) -> None:
    async def code(args: dict) -> str:
        return error_code(await call(make_server, "communities", args))

    assert await code({"community": "hive-999999"}) == "not_found"
    assert await code({"community": "hive-300001"}) == "not_found"
    # The recorded answer names hive-300001: about another community it is not "not found".
    assert await code({"community": "hive-300002"}) == "invalid_argument"
    for args in (
        {"community": "photography"}, {"query": "a", "community": "hive-139531"}, {"query": "x" * 101}, {"limit": 21},
    ):
        assert await code(args) == "invalid_argument"
    node.community["result"]["name"] = "hive-1"
    assert await code({"community": "hive-139531"}) == "source_unavailable"
    node.communities["result"] = {"not": "a list"}
    assert await code({}) == "source_unavailable"


# --- both ---------------------------------------------------------------------------


async def test_profile_and_community_texts_reach_the_agent_only_as_cleaned_data(make_server, node) -> None:
    results = []
    for attack in ATTACKS:
        node.profile["result"]["metadata"] = {
            "profile": {"name": attack["title"], "about": attack["body"], "location": attack["title"],
                        "website": f"https://evil.example/{MARK}"},
        }
        texts = {"title": attack["title"], "about": attack["body"]}
        node.communities["result"][0].update(texts, lang=f"en {MARK}")
        node.community["result"].update(texts, description=attack["body"], flag_text=attack["body"])
        node.community["result"]["team"][1][2] = attack["body"]
        node.community["result"]["team"][2] = [f"x {MARK}", "admin", ""]
        node.community["result"]["team"][3] = ["gtg", MARK, ""]
        results += [
            payload(await call(make_server, "get_account", {"account": "blocktrades"})),
            payload(await call(make_server, "communities", {})),
            payload(await call(make_server, "communities", {"community": "hive-139531"})),
        ]
    written = {"display_name", "about", "location", "title", "description", "rules"}
    assert MARK in json.dumps(results)
    for out in results:
        for item in out.get("communities", [out]):
            assert item["untrusted"] is True and item["link"].startswith("https://hive.blog/")
            assert not any(MARK in s for s in strings({k: v for k, v in item.items() if k not in written}))
        for bad in ("<script>", "‮", "​", "⁦", "\x07", "evil.example", "**"):
            assert not any(bad in s for s in strings(out))


def test_every_field_comes_from_its_own_source() -> None:
    """Exact results, each source value different: a field read from the wrong place shows."""
    links = Links("https://hive.blog")
    account = {
        "id": 1, "name": "alice", "active": "2026-12-02T00:00:00", "created": "2020-01-01T00:00:00",
        "post_count": 11, "reputation": 12.5, "stats": {"rank": 13, "followers": 14, "following": 15},
        "metadata": {"profile": {"name": "Alice A", "about": "a" * 400, "location": "Oslo", "website": "example.com"}},
    }
    link = "https://hive.blog/@alice"
    view = account_view(account, links)
    about = view.pop("about")
    assert view == {
        "account": "alice", "display_name": "Alice A", "location": "Oslo", "reputation": 12.5,
        "followers": 14, "following": 15, "post_count": 11, "created": "2020-01-01T00:00:00",
        "last_active": "2026-12-02T00:00:00", "link": link, "citation": citation("alice", link), "untrusted": True,
    }
    assert about.startswith("a" * 250) and len(about) <= ABOUT_CHARS + 1

    crew = [[f"member{i}", "mod", "Boss"] for i in range(TEAM_MAX + 5)]
    community = {
        "id": 2, "name": "hive-111111", "title": "Birds", "about": "About birds", "lang": "en", "subscribers": 21,
        "num_authors": 22, "num_pending": 23, "sum_pending": 24, "is_nsfw": True, "created_at": "2021-02-03 04:05:06",
        "description": "d" * 3000, "flag_text": "No cats",
        "team": [["alice", "owner", ""], ["bob", "member", ""], ["carol", "admin", ""], *crew],
    }
    link = "https://hive.blog/trending/hive-111111"
    base = {
        "community": "hive-111111", "title": "Birds", "about": "About birds", "language": "en", "subscribers": 21,
        "active_authors": 22, "pending_posts": 23, "pending_payout": 24, "nsfw": True,
        "created": "2021-02-03T04:05:06", "link": link, "citation": f"— hive-111111 on Hive: {link}", "untrusted": True,
    }
    assert community_view(community, links) == base
    detail = community_detail(community, links)
    description, team = detail.pop("description"), detail.pop("team")
    assert detail == {**base, "rules": "No cats", "team_size": TEAM_MAX + 7}
    assert description.startswith("d" * 1900) and len(description) <= RULES_CHARS + 1
    assert len(team) == TEAM_MAX and team[:3] == [
        {"account": "alice", "role": "owner"}, {"account": "carol", "role": "admin"},
        {"account": "member0", "role": "mod"},
    ]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf"), 10**400, True, "7", None])
def test_only_plausible_numbers_are_returned(value) -> None:
    row = {"name": "hive-111111", "subscribers": value, "num_pending": 0}
    view = community_view(row, Links("https://hive.blog"))
    assert view["subscribers"] is None and view["pending_posts"] == 0


async def test_a_community_asked_for_by_name_is_shown_even_if_nsfw(make_server, node) -> None:
    node.community["result"]["is_nsfw"] = True
    out = payload(await call(make_server, "communities", {"community": "hive-139531"}))
    assert out["communities"][0]["nsfw"] is True


@pytest.mark.parametrize("sort", ["comments", "replies"])
async def test_nsfw_comments_and_replies_are_left_out_unless_asked(make_server, node, sort) -> None:
    rows = getattr(node, f"account_{sort}")["result"]
    rows[0]["json_metadata"] = {"tags": ["nsfw"]}
    args = {"author": "blocktrades", "sort": sort}
    hidden = payload(await call(make_server, "get_account_posts", args))
    shown = payload(await call(make_server, "get_account_posts", {**args, "nsfw": True}))
    assert hidden["filtered_out"] == 1 and shown["filtered_out"] == 0
    assert len(shown["posts"]) == len(hidden["posts"]) + 1
    assert hidden["newest_created"] == rows[0]["created"]


async def test_a_long_query_is_refused_before_it_is_cleaned(make_server, monkeypatch) -> None:
    from haf_ai import server

    monkeypatch.setattr(server, "strip_invisible", lambda _: pytest.fail("cleaned"))
    assert error_code(await call(make_server, "communities", {"query": "\u200b" * 101})) == "invalid_argument"


async def test_lookups_do_not_wait_behind_slow_post_lists(make_server, node, monkeypatch) -> None:
    from haf_ai import server

    async def slow_fetch(*_args, **_kw):
        await asyncio.sleep(30)

    srv = make_server()
    monkeypatch.setattr(server.Upstreams, "hivemind_vote_free", slow_fetch)
    lists = [
        asyncio.create_task(srv.call_tool("get_account_posts", {"author": "blocktrades"}))
        for _ in range(server.THREADS_IN_FLIGHT)
    ]
    await asyncio.sleep(0.05)
    try:
        out = await asyncio.wait_for(srv.call_tool("get_account", {"account": "blocktrades"}), 5)
        assert not out.is_error
    finally:
        for task in lists:
            task.cancel()
        await asyncio.gather(*lists, return_exceptions=True)


async def test_failed_lookups_give_their_slot_back(make_server) -> None:
    from haf_ai import server

    srv = make_server()
    for _ in range(server.THREADS_IN_FLIGHT + 1):
        missing = await asyncio.wait_for(srv.call_tool("get_account", {"account": "nosuchacct12345"}), 5)
        assert error_code(missing) == "not_found"
    assert not (await asyncio.wait_for(srv.call_tool("get_account", {"account": "blocktrades"}), 5)).is_error


async def test_cancelled_lookups_keep_their_slot_until_cleaned(make_server, node, monkeypatch) -> None:
    from haf_ai import server

    lock, running = threading.Lock(), [0]
    real = server.account_view

    def slow(*args):
        with lock:
            running[0] += 1
        time.sleep(0.5)
        return real(*args)

    monkeypatch.setattr(server, "account_view", slow)
    srv, args = make_server(), {"account": "blocktrades"}
    for _ in range(2):
        calls = [asyncio.create_task(srv.call_tool("get_account", args)) for _ in range(server.THREADS_IN_FLIGHT)]
        for _ in range(500):
            await asyncio.sleep(0.01)
            if running[0] >= server.THREADS_IN_FLIGHT:
                break
        for task in calls:
            task.cancel()
        await asyncio.gather(*calls, return_exceptions=True)
    # The second round, cancelled at once, waited for a slot and never fetched.
    assert node.calls.count("bridge.get_profile") == server.THREADS_IN_FLIGHT
    assert not (await srv.call_tool("get_account", args)).is_error  # and every slot came back


async def test_profiles_are_cleaned_off_the_loop(make_server, monkeypatch) -> None:
    from haf_ai import server

    ran_on = []
    for name in ("account_view", "community_view", "community_detail"):
        real = getattr(server, name)

        def spy(*args, _real=real):
            ran_on.append(threading.current_thread().name.rsplit("_", 1)[0])
            return _real(*args)

        monkeypatch.setattr(server, name, spy)
    for tool, args in (
        ("get_account", {"account": "blocktrades"}), ("communities", {"limit": 1}),
        ("communities", {"community": "hive-139531"}),
    ):
        payload(await call(make_server, tool, args))
    assert ran_on == ["haf-ai-clean"] * 3
