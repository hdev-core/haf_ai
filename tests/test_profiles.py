"""get_account, communities, and the comments and replies of get_account_posts."""

from __future__ import annotations

import json
import threading

import pytest
from mcp import Client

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
    row, parent = node.account_comments["result"][0], out["posts"][0]["in_reply_to"]
    assert parent == {
        "author": row["parent_author"],
        "permlink": row["parent_permlink"],
        "link": f"https://hive.blog/@{row['parent_author']}/{row['parent_permlink']}",
    }


async def test_replies_are_by_others_and_only_to_the_account(make_server, node) -> None:
    node.account_replies["result"][1]["parent_author"] = "someone-else"
    out = payload(await call(make_server, "get_account_posts", {"author": "blocktrades", "sort": "replies"}))
    assert node.account_params["sort"] == "replies" and len(out["posts"]) == 3
    assert "blocktrades" not in {p["author"] for p in out["posts"]}
    assert {p["in_reply_to"]["author"] for p in out["posts"]} == {"blocktrades"}
    assert out["newest_created"] == node.account_replies["result"][0]["created"]


async def test_comments_never_show_another_authors_row(make_server, node) -> None:
    node.account_comments["result"][0]["author"] = "someone-else"
    out = payload(await call(make_server, "get_account_posts", {"author": "blocktrades", "sort": "comments"}))
    assert len(out["posts"]) == 3 and {p["author"] for p in out["posts"]} == {"blocktrades"}


async def test_a_parent_that_cannot_make_a_trusted_link_is_left_out(make_server, node) -> None:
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
    assert len(out["communities"]) == 4


async def test_communities_errors_are_typed(make_server, node) -> None:
    async def code(args: dict) -> str:
        return error_code(await call(make_server, "communities", args))

    assert await code({"community": "hive-999999"}) == "not_found"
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
