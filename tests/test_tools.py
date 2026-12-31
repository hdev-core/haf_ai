from __future__ import annotations

import json
from typing import Any

import pytest
from mcp import Client

from .conftest import REPLY, ROOT


def payload(result: Any) -> dict[str, Any]:
    data = result.structured_content
    if isinstance(data, dict) and set(data) == {"result"}:
        data = data["result"]
    return data


async def test_lists_the_read_only_tools(make_server) -> None:
    async with Client(make_server()) as client:
        tools = (await client.list_tools()).tools
    assert sorted(t.name for t in tools) == [
        "communities", "expired_votes", "get_account", "get_account_posts", "get_discussion", "get_posts",
        "get_ranked_posts", "network_stats", "node_status", "proposals", "resolve_url", "search_posts",
        "similar_posts", "stake_moves", "witnesses",
    ]
    assert all(t.annotations and t.annotations.read_only_hint for t in tools)


async def test_resolve_url_returns_bounded_ordered_thread(make_server, node) -> None:
    url = f"https://peakd.com/hive-139531/@{ROOT[0]}/{ROOT[1]}"
    async with Client(make_server()) as client:
        result = await client.call_tool("resolve_url", {"url": url})
    assert not result.is_error
    out = payload(result)
    assert out["post"]["author"] == ROOT[0] and out["resolved_from"] == url
    assert out["replies_total"] == len(node.discussion["result"]) - 1
    assert out["replies_returned"] + out["replies_omitted"] == out["replies_total"]
    # Each reply follows its parent, its parent really lists it as a reply, and its level is
    # one below the parent's.
    root_key = f"{ROOT[0]}/{ROOT[1]}"
    discussion = node.discussion["result"]
    levels = {root_key: 0}
    for reply in out["replies"]:
        key = f"{reply['author']}/{reply['permlink']}"
        assert reply["untrusted"] is True  # user-written, like the post itself
        assert reply["parent"] in levels
        assert key in discussion[reply["parent"]]["replies"]
        assert reply["level"] == levels[reply["parent"]] + 1 <= 6
        assert len(reply["text"]) <= 501
        levels[key] = reply["level"]
    assert max(levels.values()) >= 2  # the recorded thread has nested replies
    assert len(json.dumps(out, ensure_ascii=False)) <= 32_000


def _nested_reply(discussion: dict[str, Any], root: str) -> str:
    """A reply in the thread under `root` that has replies of its own."""
    seen, todo = set(), list(discussion[root]["replies"])
    while todo:
        key = todo.pop(0)
        if key in seen:
            continue
        seen.add(key)
        if discussion[key]["replies"]:
            return key
        todo += discussion[key]["replies"]
    raise AssertionError("no nested reply")


async def test_a_reply_link_opens_the_reply_inside_its_thread(make_server, node) -> None:
    root = f"{ROOT[0]}/{ROOT[1]}"
    reply = _nested_reply(node.discussion["result"], root)
    url = f"https://hive.blog/hive/@{root}#@{reply}"
    async with Client(make_server()) as client:
        out = payload(await client.call_tool("resolve_url", {"url": url}))
    assert f"{out['post']['author']}/{out['post']['permlink']}" == reply
    assert out["thread_post"]["author"] == ROOT[0] and out["thread_post"]["link"].endswith(ROOT[1])
    assert out["replies"] and all(r["parent"] != root for r in out["replies"])
    assert "reply_not_in_thread" not in out


@pytest.mark.parametrize("fragment", ["#@mallory/fake-statement", f"#@{ROOT[0]}/other-post"])
async def test_a_reply_link_outside_the_thread_opens_the_linked_post(make_server, node, fragment) -> None:
    url = f"https://hive.blog/hive/@{ROOT[0]}/{ROOT[1]}{fragment}"
    async with Client(make_server()) as client:
        out = payload(await client.call_tool("resolve_url", {"url": url}))
    assert (out["post"]["author"], out["post"]["permlink"]) == ROOT
    assert out["reply_not_in_thread"] == "@" + fragment[2:] and "thread_post" not in out
    assert node.calls.count("bridge.get_discussion") == 1


async def test_get_discussion_not_found_is_typed_error(make_server) -> None:
    async with Client(make_server()) as client:
        result = await client.call_tool("get_discussion", {"author": "blocktrades", "permlink": "no-such-post"})
    assert result.is_error
    assert result.structured_content["error"]["code"] == "not_found"


async def test_invalid_arguments_are_typed_errors(make_server) -> None:
    async with Client(make_server()) as client:
        bad_url = await client.call_tool("resolve_url", {"url": "https://example.com/@a/b"})
        bad_id = await client.call_tool("get_posts", {"ids": ["no-slash"]})
        bad_limit = await client.call_tool(
            "get_discussion", {"author": ROOT[0], "permlink": ROOT[1], "max_replies": 999}
        )
        bad_account = await client.call_tool("get_discussion", {"author": "x", "permlink": ROOT[1]})
        bad_account_id = await client.call_tool("get_posts", {"ids": ["bad name!/post"]})
        # The Kelvin sign lowercases to "k": a look-alike is not a name.
        look_alike = await client.call_tool("get_discussion", {"author": "\u212aelvin", "permlink": ROOT[1]})
    for r in (bad_url, bad_id, bad_limit, bad_account, bad_account_id, look_alike):
        assert r.is_error and r.structured_content["error"]["code"] == "invalid_argument"


async def test_get_posts_mixes_hivesense_hivemind_and_missing(make_server, node) -> None:
    ids = [f"{ROOT[0]}/{ROOT[1]}", f"@{REPLY[0]}/{REPLY[1]}", "blocktrades/no-such-post-zz"]
    async with Client(make_server()) as client:
        result = await client.call_tool("get_posts", {"ids": ids})
    assert not result.is_error
    out = payload(result)
    by_author = {p["author"]: p for p in out["posts"]}
    # HiveSense's by-ids returns replies too (recorded on testapi), so both come from it.
    assert by_author[ROOT[0]]["source"] == "hivesense"
    assert by_author[REPLY[0]]["source"] == "hivesense"
    assert by_author[REPLY[0]]["depth"] == 2
    # The missing id was tried on hivemind as well before being reported.
    assert node.calls.count("bridge.get_post") == 1
    assert out["not_found"] == ["blocktrades/no-such-post-zz"]
    assert out["text_chars"] == 4000
    assert len(by_author[ROOT[0]]["text"]) <= 4001
    # Input order is kept.
    assert [p["author"] for p in out["posts"]] == [ROOT[0], REPLY[0]]


async def test_get_posts_fills_hivesense_gaps_from_hivemind(make_server, node) -> None:
    node.hivesense_hide.add(REPLY)
    async with Client(make_server()) as client:
        result = await client.call_tool("get_posts", {"ids": [f"{ROOT[0]}/{ROOT[1]}", f"{REPLY[0]}/{REPLY[1]}"]})
    out = payload(result)
    assert [p["source"] for p in out["posts"]] == ["hivesense", "hivemind"]


async def test_get_posts_degrades_to_hivemind_when_hivesense_down(make_server, node) -> None:
    node.hivesense_down = True
    async with Client(make_server()) as client:
        result = await client.call_tool("get_posts", {"ids": [f"{ROOT[0]}/{ROOT[1]}"]})
    out = payload(result)
    assert not result.is_error and out["posts"][0]["source"] == "hivemind"


async def test_get_posts_degrades_to_hivemind_when_hivesense_answers_non_json(make_server, node) -> None:
    node.hivesense_garbage = True
    async with Client(make_server()) as client:
        result = await client.call_tool("get_posts", {"ids": [f"{ROOT[0]}/{ROOT[1]}"]})
    out = payload(result)
    assert not result.is_error and out["posts"][0]["source"] == "hivemind"


async def test_get_posts_many_ids_are_snippets(make_server) -> None:
    ids = [f"{ROOT[0]}/{ROOT[1]}"] + [f"user{i}/p{i}" for i in range(7)]
    async with Client(make_server()) as client:
        result = await client.call_tool("get_posts", {"ids": ids})
    out = payload(result)
    assert out["text_chars"] == 300 and len(out["posts"][0]["text"]) <= 301
    assert len(out["not_found"]) == 7


async def test_hivemind_down_behind_gateway_is_source_unavailable(make_server, node) -> None:
    # The failure mode seen on hiveapi on 2026-12-20: HAProxy marks hivemind down.
    node.hivemind_gateway_down = True
    async with Client(make_server()) as client:
        result = await client.call_tool("get_discussion", {"author": ROOT[0], "permlink": ROOT[1]})
    assert result.is_error and result.structured_content["error"]["code"] == "source_unavailable"


async def test_exclude_low_quality_reaches_both_thread_tools(make_server) -> None:
    url = f"https://peakd.com/@{ROOT[0]}/{ROOT[1]}"
    async with Client(make_server()) as client:
        plain = payload(await client.call_tool("resolve_url", {"url": url}))
        filtered = payload(await client.call_tool("resolve_url", {"url": url, "exclude_low_quality": True}))
        by_id = payload(await client.call_tool(
            "get_discussion", {"author": ROOT[0], "permlink": ROOT[1], "exclude_low_quality": True, "max_replies": 2}
        ))
    assert any(r.get("low_quality") for r in plain["replies"]) and "low_quality_omitted" not in plain
    assert not any(r.get("low_quality") for r in filtered["replies"])
    assert filtered["low_quality_omitted"] > 0
    assert by_id["replies_returned"] == 2 and by_id["low_quality_omitted"] == filtered["low_quality_omitted"]
    assert by_id["replies"] == filtered["replies"][:2]
    async with Client(make_server()) as client:
        by_id_plain = payload(await client.call_tool("get_discussion", {"author": ROOT[0], "permlink": ROOT[1]}))
    assert by_id_plain["replies"] == plain["replies"] and "low_quality_omitted" not in by_id_plain


async def test_thread_tool_schemas_offer_exclude_low_quality_off_by_default(make_server) -> None:
    async with Client(make_server()) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    for name in ("resolve_url", "get_discussion"):
        prop = tools[name].input_schema["properties"]["exclude_low_quality"]
        assert prop["type"] == "boolean" and prop["default"] is False
        assert "low_quality_omitted" in tools[name].description
