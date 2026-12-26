"""The citation resolver: resolver links in tool results, the /go redirect, click counting."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import Any

import pytest

from haf_ai import citations
from haf_ai.citations import (
    AUTOMATED,
    READER,
    ClickCounter,
    ClickStore,
    Links,
    classify,
    client_tag,
    destination,
    weekly,
)
from haf_ai.config import _resolver_url
from haf_ai.errors import HafAiError
from haf_ai.urls import parse_post_url

from .conftest import ROOT, FakeNode
from .test_web import HEADERS, make_client

RESOLVER = "https://node.example/haf-ai-api"
CHROME = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36"
READER_HEADERS = {
    "User-Agent": CHROME, "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", "Sec-Fetch-User": "?1",
}
GO = f"/go/@{ROOT[0]}/{ROOT[1]}"


def counts(data_dir: Any) -> dict[tuple[str, str], int]:
    store = ClickStore(str(data_dir))
    try:
        return {(client, kind): n for _, client, kind, n in store.rows(date(2000, 1, 1))}
    finally:
        store.close()


def tool(client: Any, name: str, arguments: dict[str, Any], agent: str = "") -> dict[str, Any]:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    headers = {**HEADERS, **({"User-Agent": agent} if agent else {})}
    resp = client.post("/mcp", json=body, headers=headers)
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    assert not result.get("isError"), result
    return result["structuredContent"]


# --- links -------------------------------------------------------------------------------------


def test_links_are_direct_unless_the_resolver_is_on() -> None:
    off = Links("https://hive.blog")
    on = Links("https://hive.blog", RESOLVER, "claude-ai")
    assert off.counted("alice", "a-post") == "https://hive.blog/@alice/a-post"
    assert on.counted("alice", "a-post") == f"{RESOLVER}/go/@alice/a-post?c=claude-ai"
    assert on.direct("alice", "a-post") == "https://hive.blog/@alice/a-post"


@pytest.mark.parametrize(
    ("agent", "tag"),
    [
        ("Claude-User", "claude-ai"),
        ("claude-code/2.1.358", "claude-code"),
        ("Cursor/1.0", "cursor"),
        ("openai-mcp/1.0.0", "chatgpt"),
        ("haf-ai-ui/0.2 (+https://github.com/hdev-core/haf_ai_ui)", "haf-ai-ui"),
        ("python-httpx/0.28", "other"),
        ("", "other"),
    ],
)
def test_client_tags_come_from_a_fixed_list(agent: str, tag: str) -> None:
    assert client_tag(agent) == tag


def test_tool_results_carry_resolver_links_but_replies_stay_direct(tmp_path) -> None:
    with make_client(FakeNode(), resolver_url=RESOLVER, data_dir=str(tmp_path)) as client:
        args = {"author": ROOT[0], "permlink": ROOT[1], "max_replies": 3}
        thread = tool(client, "get_discussion", args, "Claude-User")
        posts = tool(client, "get_posts", {"ids": [f"{ROOT[0]}/{ROOT[1]}"]}, "Cursor/1.0")
        plain = tool(client, "get_posts", {"ids": [f"{ROOT[0]}/{ROOT[1]}"]})
    expected = f"{RESOLVER}/go/@{ROOT[0]}/{ROOT[1]}?c=claude-ai"
    assert thread["post"]["link"] == expected
    assert thread["post"]["citation"] == f"— @{ROOT[0]} on Hive: {expected}"
    assert thread["replies"], "the fixture thread has replies"
    for reply in thread["replies"]:
        assert reply["link"].startswith("https://hive.blog/@") and "/go/" not in reply["citation"]
    # get_posts builds its snippets on a worker thread: the tag must still reach them.
    assert posts["posts"][0]["link"].endswith("?c=cursor")
    assert plain["posts"][0]["link"].endswith("?c=other")


def test_resolve_url_opens_its_own_resolver_links(tmp_path) -> None:
    link = f"{RESOLVER}/go/@{ROOT[0]}/{ROOT[1]}?c=claude-ai"
    with make_client(FakeNode(), resolver_url=RESOLVER, data_dir=str(tmp_path)) as client:
        out = tool(client, "resolve_url", {"url": link, "max_replies": 1})
    assert (out["post"]["author"], out["post"]["permlink"]) == ROOT


def test_parse_post_url_accepts_only_its_own_resolver() -> None:
    assert parse_post_url(f"{RESOLVER}/go/@alice/a-post?c=x", RESOLVER) == (("alice", "a-post"), None)
    assert parse_post_url("https://node.example/haf-ai-api/go/@alice/a-post/", RESOLVER)[0] == ("alice", "a-post")
    for url in (
        f"{RESOLVER}/go/@alice/a-post",  # without the resolver configured
        "https://other.example/haf-ai-api/go/@alice/a-post",
    ):
        with pytest.raises(HafAiError):
            parse_post_url(url, "" if url.startswith(RESOLVER) else RESOLVER)
    with pytest.raises(HafAiError, match="/go/@author/permlink"):
        parse_post_url(f"{RESOLVER}/go/@Al!ce/a-post", RESOLVER)
    # Its other paths are not post links either.
    with pytest.raises(HafAiError):
        parse_post_url(f"{RESOLVER}/mcp", RESOLVER)


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("", True),
        ("off", True),
        ("https://node.example/haf-ai-api/", True),
        ("http://localhost:8000", True),
        ("node.example/haf-ai-api", False),
        ("javascript:alert(1)", False),
        ("https://node.example/x?y=1", False),
        ("https://node.example/x#y", False),
    ],
)
def test_the_resolver_url_must_be_plain_http(value: str, ok: bool) -> None:
    if ok:
        assert _resolver_url(value) in ("", value.rstrip("/"))
    else:
        with pytest.raises(ValueError):
            _resolver_url(value)


# --- the redirect ------------------------------------------------------------------------------


def test_go_redirects_to_the_configured_front_end_only(tmp_path) -> None:
    overrides = dict(resolver_url=RESOLVER, data_dir=str(tmp_path), frontend_url="https://front.example")
    with make_client(FakeNode(), **overrides) as client:
        resp = client.get(f"{GO}?c=claude-ai&next=https://evil.example", follow_redirects=False)
        head = client.head(GO, follow_redirects=False)
    assert resp.status_code == 302 and head.status_code == 302
    assert resp.headers["location"] == f"https://front.example/@{ROOT[0]}/{ROOT[1]}"
    assert resp.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "path",
    [
        "/go/@Alice/a-post",  # upper case: never a name HAF AI returns
        "/go/@a/a-post",  # too short
        "/go/@alice/..",
        "/go/@alice/.hidden",
        "/go/@alice/a%20post",
        "/go/@alice/a%2Fpost",
        "/go/@alice/a%0Apost",
        "/go/@alice//evil.example",
        "/go/alice/a-post",
        "/go/@alice",
        "/go/@" + "a" * 17 + "/p",
        "/go/@alice/" + "p" * 257,
    ],
)
def test_go_refuses_what_is_not_a_post_id(tmp_path, path: str) -> None:
    with make_client(FakeNode(), resolver_url=RESOLVER, data_dir=str(tmp_path)) as client:
        resp = client.get(path, follow_redirects=False)
    assert resp.status_code == 404 and "location" not in resp.headers


def test_destination_never_takes_a_host_from_its_input() -> None:
    assert destination("https://hive.blog", "evil.com", "p") == "https://hive.blog/@evil.com/p"
    assert destination("https://hive.blog", "alice", "p\n") is None
    assert destination("https://hive.blog", "alice", "") is None


# --- counting ----------------------------------------------------------------------------------


def test_a_reader_counts_once_a_day_per_post(tmp_path) -> None:
    with make_client(FakeNode(), resolver_url=RESOLVER, data_dir=str(tmp_path)) as client:
        for _ in range(3):
            assert client.get(f"{GO}?c=claude-ai", headers=READER_HEADERS, follow_redirects=False).status_code == 302
        other_post = f"/go/@{ROOT[0]}/another-post?c=claude-ai"
        client.get(other_post, headers=READER_HEADERS, follow_redirects=False)
    assert counts(tmp_path) == {("claude-ai", READER): 2}


def test_readers_behind_the_proxy_count_apart(tmp_path) -> None:
    overrides = dict(resolver_url=RESOLVER, data_dir=str(tmp_path), trusted_proxies=("10.0.0.2",))
    with make_client(FakeNode(), peer="10.0.0.2", **overrides) as client:
        for address in ("198.51.100.1", "198.51.100.2", "198.51.100.1"):
            client.get(GO, headers={**READER_HEADERS, "X-Real-IP": address}, follow_redirects=False)
    assert counts(tmp_path) == {("other", READER): 2}


@pytest.mark.parametrize(
    "headers",
    [
        {"User-Agent": "Slackbot-LinkExpanding 1.0 (+https://api.slack.com/robots)"},
        {"User-Agent": "Claude-User"},
        {"User-Agent": "curl/8.5.0"},
        {**READER_HEADERS, "User-Agent": "Mozilla/5.0 (compatible; Discordbot/2.0)"},
        {**READER_HEADERS, "User-Agent": "Mozilla/5.0 HeadlessChrome/140.0"},
        {**READER_HEADERS, "Sec-Purpose": "prefetch;prerender"},
        {**READER_HEADERS, "Purpose": "prefetch"},
        {**READER_HEADERS, "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"},
        {"User-Agent": CHROME},  # no Sec-Fetch headers
        {**READER_HEADERS, "Sec-Fetch-Dest": "iframe"},
    ],
)
def test_programs_previews_and_prefetches_count_as_automated(tmp_path, headers: dict[str, str]) -> None:
    with make_client(FakeNode(), resolver_url=RESOLVER, data_dir=str(tmp_path)) as client:
        assert client.get(f"{GO}?c=claude-ai", headers=headers, follow_redirects=False).status_code == 302
    assert counts(tmp_path) == {("claude-ai", AUTOMATED): 1}


def test_head_unknown_tags_and_a_disabled_resolver(tmp_path) -> None:
    with make_client(FakeNode(), resolver_url=RESOLVER, data_dir=str(tmp_path)) as client:
        client.head(GO, headers=READER_HEADERS, follow_redirects=False)
        client.get(f"{GO}?c=%3Cscript%3E", headers=READER_HEADERS, follow_redirects=False)
    assert counts(tmp_path) == {("other", READER): 1}
    off_dir = tmp_path / "off"
    off_dir.mkdir()
    with make_client(FakeNode(), data_dir=str(off_dir)) as client:
        resp = client.get(GO, headers=READER_HEADERS, follow_redirects=False)
    # Off: links already handed out still redirect, and nothing is counted or written.
    assert resp.status_code == 302 and not (off_dir / citations.DB_NAME).exists()


def test_a_flood_from_one_reader_still_redirects_but_stops_counting(tmp_path) -> None:
    with make_client(FakeNode(), resolver_url=RESOLVER, data_dir=str(tmp_path)) as client:
        statuses = {
            client.get(f"/go/@{ROOT[0]}/post-{i}", headers=READER_HEADERS, follow_redirects=False).status_code
            for i in range(40)
        }
    assert statuses == {302}
    assert counts(tmp_path) == {("other", READER): 30}


def test_the_day_memory_caps_and_resets(monkeypatch) -> None:
    monkeypatch.setattr(citations, "DEDUPE_MAX", 2)
    now = [datetime(2026, 12, 21, 23, 0, tzinfo=UTC)]
    counter = ClickCounter(ClickStore(""), clock=lambda: now[0])
    assert [counter.admit("r", "a", f"p{i}", READER) is not None for i in range(3)] == [True, True, False]
    now[0] = datetime(2026, 12, 22, 0, 5, tzinfo=UTC)
    assert counter.admit("r", "a", "p0", READER) == date(2026, 12, 22)


async def test_a_failed_write_does_not_raise() -> None:
    store = ClickStore("")
    store.close()  # every write now fails
    assert await ClickCounter(store).record("r", "a", "p", "other", READER) is False


def test_counts_survive_a_restart_and_read_by_week(tmp_path, capsys, monkeypatch) -> None:
    store = ClickStore(str(tmp_path))
    for day, client, kind in [
        (date(2026, 12, 21), "claude-ai", READER),  # Monday
        (date(2026, 12, 27), "claude-ai", READER),  # Sunday, same week
        (date(2026, 12, 27), "cursor", AUTOMATED),
        (date(2026, 12, 28), "claude-ai", READER),  # next week
    ]:
        store.add(day, client, kind)
    store.close()
    reopened = ClickStore(str(tmp_path))
    weeks = weekly(reopened.rows(date(2026, 12, 1)))
    reopened.close()
    assert [(w["week"], w[READER], w[AUTOMATED]) for w in weeks] == [("2026-W52", 2, 1), ("2026-W53", 1, 0)]
    assert weeks[0]["by_client"] == {"claude-ai": {READER: 2, AUTOMATED: 0}, "cursor": {READER: 0, AUTOMATED: 1}}
    assert weeks[0]["from"] == "2026-12-21" and weeks[0]["to"] == "2026-12-27"

    monkeypatch.setenv("HAF_AI_DATA_DIR", str(tmp_path))
    citations.main(["--weeks", "520"])
    printed = json.loads(capsys.readouterr().out)
    assert [w["week"] for w in printed] == ["2026-W52", "2026-W53"]


def test_the_report_needs_a_store(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HAF_AI_DATA_DIR", str(tmp_path))
    with pytest.raises(SystemExit, match="no click store"):
        citations.main([])


def test_classify_ignores_header_case() -> None:
    lower = {k.lower(): v for k, v in READER_HEADERS.items()}
    assert classify("GET", lower) == READER
    assert classify("HEAD", lower) is None
