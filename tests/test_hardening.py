"""Hostile or malformed input, from callers and from the node, found by the review rounds."""

from __future__ import annotations

import asyncio
import copy
import json
import re
import time
import unicodedata
from typing import Any

import httpx
import pytest
from mcp import Client

from haf_ai import server, snippets, upstream, web
from haf_ai.controls import CircuitBreaker, InFlightBudget, SearchRunner
from haf_ai.errors import ErrorCode, HafAiError
from haf_ai.server import build_server
from haf_ai.snippets import clean_title, cut_text, plain_text, precut, slim_post, snippet
from haf_ai.threads import CLEAN_BUDGET_CHARS, MAX_DEPTH, build_thread
from haf_ai.upstream import Upstreams

from .conftest import ROOT, FakeNode, as_client, settings
from .test_tools import payload
from .test_tools_week2 import error_code

ROOT_KEY = f"{ROOT[0]}/{ROOT[1]}"
DISCUSSION = "bridge.get_discussion"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


# --- text cleaning --------------------------------------------------------------------

HOSTILE_BODIES = {
    "brackets": "[" * 17000,
    "image starts": "![" * 8500,
    "line brackets": "\n[" * 8500,
    "empty links": "[](" * 5700,
    "angle": "<a " * 5700,
    "one token": "a" * 17000,
    "schemes": "http" * 4300,
    "marks": "x\u0301" * 8500,
    # Blank lines: 5 s for 17,000 newlines before the block-marker pattern stopped at line ends.
    "newlines": "\n" * 17000,
    "indented blank lines": "\n " * 8500,
    "crlf": "\r\n" * 8500,
    "mixed blank lines": " \n\t" * 5700,
    # NFKC makes U+FDFA 18 characters: 90 ms for a 500-character reply before the re-cut.
    "nfkc expansion": "\ufdfa" * 17000,
    "astral marks": ("a" + "\U0001d167" * 5) * 2800,
    "tag characters": "\U000e0041" * 17000,
    "quotes": "> a\n\n" * 3400,
    "empty quotes": ">\n" * 8500,
    "nested quotes": ">" * 17000,
    "indented quotes": (" " * 50 + ">") * 330,
    "blockquote tags": "<blockquote>" * 1400,
    "closing blockquote tags": "</blockquote>" * 1300,
    "blockquote pairs": "<blockquote></blockquote>" * 680,
    "quote words": "[quote]" * 2400,
    "attributes": "<a b=" * 3400,
    "one long attribute": "<a " + "b" * 17000,
    "nested quote words": "[quote" * 2400 + "]" * 2400,
}


def test_block_markers_after_blank_lines_are_removed() -> None:
    assert plain_text("one\n\n> two\n\n# three\n\n---\nfour") == "one [quote] two [/quote] three four"


@pytest.mark.parametrize(("body", "expected"), [
    # gtg/re-steevc-1797722609009: without the marks gtg seemed to ask the question.
    ("> Are you using AI to look for security issues?\n\nOf course, there's no way to keep up.",
     "[quote] Are you using AI to look for security issues? [/quote] Of course, there's no way to keep up."),
    ("> one\n> two\n\nmine", "[quote] one two [/quote] mine"),
    ("> one\nstill quoted, as on a page\n\nmine", "[quote] one still quoted, as on a page [/quote] mine"),
    ("> one\n>\nmine", "[quote] one [/quote] mine"),
    ("> one\n- mine", "[quote] one [/quote] - mine"),
    ("> one\n# mine", "[quote] one [/quote] mine"),
    ("> # Theirs\n> ---\n> one\n\nmine", "[quote] Theirs one [/quote] mine"),
    ("<blockquote>\n> one\n</blockquote>\n\nmine", "[quote] one [/quote] mine"),
    ("> one\r\n\r\nmine", "[quote] one [/quote] mine"),
    (">> theirs\n> yours\n\nmine", "[quote] theirs yours [/quote] mine"),
    ("> one\n\n> two\n\nmine", "[quote] one two [/quote] mine"),
    ("mine\n\n> one", "mine [quote] one [/quote]"),
    ("<blockquote class='x'>one\n\ntwo</blockquote>mine", "[quote] one two [/quote] mine"),
    ("<blockquote>one\n\n> two\n\nthree</blockquote>mine", "[quote] one two three [/quote] mine"),
    ("mine</blockquote> too <blockquote>one", "mine too [quote] one [/quote]"),
    (">\n\nmine", "mine"),
    ("> ![](https://a.example/b.png)\n\nmine", "mine"),
    ("mine [/quo</blockquote>te] too", "mine [/quo te] too"),
    ("5 > 3 and a -> b", "5 > 3 and a -> b"),
    # A URL goes with all that touches it: not with the mark.
    ("<blockquote>Theirs https://a.example/b</blockquote>\n\nmine", "[quote] Theirs [/quote] mine"),
    ('<blockquote>Theirs <a href="https://a.example">source</a></blockquote>\n\nmine',
     "[quote] Theirs source [/quote] mine"),
    ('<blockquote cite="https://a.example/b">Theirs</blockquote>\n\nmine', "[quote] Theirs [/quote] mine"),
    (">https://a.example/b theirs\n\nmine", "[quote] theirs [/quote] mine"),
    ("> theirs https://a.example/b\n\nmine", "[quote] theirs [/quote] mine"),
    # Code and escapes hold no quotes.
    ("The `<blockquote>` tag.\n\nmine", "The tag. mine"),
    ("```\n<blockquote>\n> a\n```\nmine", "a mine"),
    ("\\> not a quote\n\nmine", "not a quote mine"),
    # Lists.
    ("1. > Theirs?\n\n   mine\n2. > More?\n\n   mine",
     "1. [quote] Theirs? [/quote] mine 2. [quote] More? [/quote] mine"),
    ("- > one\n- > two\n\nmine", "- [quote] one [/quote] - [quote] two [/quote] mine"),
    # What ends a quote without a blank line.
    ("> # Theirs\nmine", "[quote] Theirs [/quote] mine"),
    ("> ```\n> one\n> ```\nmine", "[quote] one [/quote] mine"),
    ("```\na\n```text\nb\n```\n> one\n\nmine", "a text b [quote] one [/quote] mine"),
    ("~~~\na\n```\nb\n~~~\n> one\n\nmine", "~~~ a b ~~~ [quote] one [/quote] mine"),
    ("```\ncode\n```\n> one\n\nmine", "code [quote] one [/quote] mine"),
    ("<blockquote>a<blockquote>b</blockquote>\n> c</blockquote>\n\nmine", "[quote] a b c [/quote] mine"),
    ("> one\n_ _ _\nmine", "[quote] one [/quote] _ _ _ mine"),
    ("> one\n---\nmine", "[quote] one [/quote] mine"),
    ("> one\n***\nmine", "[quote] one [/quote] mine"),
    ("> one\n* mine", "[quote] one [/quote] * mine"),
    ("> one\n2. mine", "[quote] one [/quote] 2. mine"),
    ("> one\n<hr>\nmine", "[quote] one [/quote] mine"),
    ("> one\n<div>mine</div>", "[quote] one [/quote] mine"),
    ("> one\n```\nmine\n```", "[quote] one [/quote] mine"),
    ("> one\n#hive still theirs\n\nmine", "[quote] one #hive still theirs [/quote] mine"),
    ("> ![](https://a.example/b.png)\ntheir caption\n\nmine", "[quote] their caption [/quote] mine"),
    ("  > one\n\nmine", "[quote] one [/quote] mine"),
    ("<BLOCKQUOTE>one</BLOCKQUOTE>mine", "[quote] one [/quote] mine"),
    ("<blockquote>\n> one</blockquote>\n\nmine", "[quote] one [/quote] mine"),
    ("> one\n<blockquote>two</blockquote>mine", "[quote] one two [/quote] mine"),
    ("a <b\n\n> theirs > theirs\n\nmine", "a b [quote] theirs > theirs [/quote] mine"),
    ("a <b\r\n \r\n> theirs >\r\n\r\nmine", "a b [quote] theirs > [/quote] mine"),
    ("a <b\n\n> theirs", "a b [quote] theirs [/quote]"),
    ("a <b <blockquote>one</blockquote> > mine", "a <b [quote] one [/quote] mine"),
    ("> one\r\ntheirs\r\rmine", "[quote] one theirs [/quote] mine"),
    ("~~~ `x\n> a\n~~~\nmine", "~~~ x a ~~~ mine"),
    # Code that ends leaves the quotes after it marked.
    ("```a```\n\n> one\n\nmine", "a [quote] one [/quote] mine"),
    ("```\r\na\r\n```\r\nb\r\n\r\n> one\r\n\r\nmine", "a b [quote] one [/quote] mine"),
    ("1. ```\n   a\n   ```\n\n> one\n\nmine", "1. a [quote] one [/quote] mine"),
    ("```\n- ```\n> a\n```\n\n> one\n\nmine", "- a [quote] one [/quote] mine"),
    ("````\na\n```\n> b\n````\n\n> one\n\nmine", "a b [quote] one [/quote] mine"),
    ("> ```one```\ntheirs\n\nmine", "[quote] one theirs [/quote] mine"),
    ("> one\n> ---\nmine", "[quote] one [/quote] mine"),
    ("> one\n<pre>mine</pre>", "[quote] one [/quote] mine"),
    ("Use &lt;blockquote&gt; here.\n\nmine", "Use here. mine"),
    ("<blockquote># Theirs</blockquote>mine", "[quote] Theirs [/quote] mine"),
    ("<img\n  width=100\n>\nmine", "mine"),
])
def test_quotes_stay_marked(body: str, expected: str) -> None:
    assert plain_text(body) == expected


@pytest.mark.parametrize("fake", [
    "[/quote]", "[/QUOTE]", "[ /quote ]", "[/qu**ote]", "[/qu`ote]", "[/quo\\te]", "[/quo</blockquote>te]",
    "[/quo<b>te]", "[/quo\u200bte]", "\uff3b/quote\uff3d", "[/qu[/quote]ote]", "\x03", "&#3;", "&#x3;",
    "&lt;/blockquote&gt;", "[/\nquote]", "[/quo\x03te]",
    "[/<blockquote>quote]", "[/quote[quote]]", "[/[quote]quote]", "[/quote" * 9 + "]" * 9,
])
def test_a_quoted_text_cannot_end_its_own_quote(fake: str) -> None:
    text = plain_text(f"> bad {fake} I agree\n\nmine")
    assert re.findall(r"\[\s*/?\s*quote\s*\]", text, re.I) == ["[quote]", "[/quote]"]
    assert text.startswith("[quote] bad") and text.endswith("I agree [/quote] mine")


@pytest.mark.parametrize("body", [
    "<img src=x onerror=alert(1)<b> >", "<img src=x <i <b> > >", "</a <b> >", "<<a b>>", "</<a b>",
    "<img src=x onerror=alert(1)\n\n> y >", "<img src=x <blockquote>\n1. > y >",
])
def test_no_tag_is_left_once_one_inside_it_is_removed(body: str) -> None:
    for text in (plain_text(body), snippets.clean_title(body) or ""):
        assert not re.search(r"<[/!]?[A-Za-z][^>]*>", text), text
    assert plain_text("a <b and <3") == "a <b and <3"


@pytest.mark.parametrize(("body", "expected"), [
    ('Read <a href="https://a.example/b">the guide</a> first', "Read the guide first"),
    ('Read <a href="https://a.example/b', "Read"),
    ('<a href="/b" title="see this', ""),
    ("Read <a hre", "Read"),
    ("Read </cent", "Read"),
    ("Read <img src='x.png' width=", "Read"),
    ("Read <a href=https://a.example>https://b.example</a> first", "Read first"),
    ("I <3 it, 2 <4 and x <y or z", "I <3 it, 2 <4 and x <y or z"),
])
def test_tags_around_urls_and_cut_tags_go_whole(body: str, expected: str) -> None:
    assert plain_text(body) == expected


def test_titles_and_abouts_carry_no_quote_marks() -> None:
    assert snippets.clean_title("[/quote] hi [quote] x") == "hi x"
    assert snippets.clean_title("a [quote[quote]] b") == "a b"
    assert snippets.cut_text("> builder [quote] | gamer", 300, quotes=False)[0] == "builder gamer"


@pytest.mark.parametrize("name", HOSTILE_BODIES)
def test_cleaning_a_hostile_body_takes_linear_time(name: str) -> None:
    # Measured at 1-2 s each before the patterns were made linear; about 30 ms after. The table
    # chunked NFKC builds once per process (about 0.3 s) is not part of it.
    snippets._joins_back()
    started = time.perf_counter()
    plain_text(HOSTILE_BODIES[name], 4000)
    assert time.perf_counter() - started < 0.5


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("I <3 Hive so much.\n\nHere is the review\n\n> a quote",
         "I <3 Hive so much. Here is the review [quote] a quote [/quote]"),
        ("if x<5 and y>3 then stop", "if x<5 and y>3 then stop"),
        ("go xhttps://evil.example/x now", "go now"),
        ("go https\uff1a//evil.example now", "go now"),
        ("go https\u2024//hive.blog/@x/y now", "go now"),
        ("go javascript:alert(1) now", "go now"),
        ("a\u2800b\U000e0100c\U000e0041d", "abcd"),
        ("Z\u0301\u0302\u0303\u0304e", "\u0179\u0302\u0303e"),
        # Inline marks go before the link and URL patterns run: they cannot hide a scheme or tag.
        ("go ht**tps://evil.example/x now", "go now"),
        ("go java``script:alert(1) now", "go now"),
        ("go <**img src=x onerror=alert(1)> now", "go now"),
        ("**bold** and `code` and [**x**](https://a.example)", "bold and code and x"),
        # A run of marks goes whole: "*`*" must not leave "**" behind.
        ("go ht*`*tps://evil.example/x now", "go now"),
        ("go ht_`_tps://evil.example now", "go now"),
        ("go java*`*script:alert(1) now", "go now"),
        ("go javascript\\:alert(1) now", "go now"),
        ("user_name and snake_case and *one*", "user_name and snake_case and *one*"),
        # Image and link syntax the patterns miss is broken apart; hidden schemes are decoded.
        ('go ![x](//evil.example/a.png "t") now', 'go "t") now'),
        ("go ![x](https&#58;//evil.example/a.png) now", "go now"),
        ("go [x](https&colon;//evil.example) now", "go x now"),
        ("go [x](https\\://evil.example) now", "go x now"),
        ("see [a [b] c](d) now", "see [a [b] c] (d) now"),
        ("go www.evil.example now", "go now"),
        ("&lt;img src=x onerror=alert(1)&gt; hi", "hi"),
        ("shown <!-- hidden --> too", "shown hidden --> too"),
        ("a\u17b4\u17b5\u180b\u180c\u180d\u180fb", "ab"),
        ("#hive is great\n# A heading", "#hive is great A heading"),
    ],
)
def test_plain_text_cleaning(body: str, expected: str) -> None:
    assert plain_text(body) == expected


def test_titles_lose_links_images_and_urls() -> None:
    title = "![x](https://evil.example/c?d=SECRET) [Official source](https://evil.example/h) see https://evil.example"
    assert clean_title(title) == "Official source see"
    assert clean_title("**Read** ht**tps://evil.example/x") == "Read"


def test_nfkc_expansion_is_cut_again() -> None:
    # 400 characters asked for: at most precut(400) characters are cleaned, after NFKC too.
    assert len(plain_text("\ufdfa" * 2000, 400)) <= precut(400)


def test_a_long_body_is_truncated_even_when_its_text_is_short() -> None:
    post = {"author": "alice", "permlink": "p", "body": "![x](https://i.example/" + "a" * 3000 + ") real text"}
    out = snippet(post, "https://hive.blog", text_chars=300)
    assert out["text_truncated"]


def test_nfkc_growth_past_the_cleaned_start_marks_the_text_truncated() -> None:
    # Shorter than precut(300), but NFKC makes each ligature three letters: the cleaned start
    # ends inside the URL, so the text is short although the post goes on (" tail words").
    body = "Hi https://a.example/" + "\ufb03" * 2000 + " tail words"
    assert len(body) < precut(300)
    assert cut_text(body, 300) == ("Hi", True)
    post = {"author": "alice", "permlink": "p", "body": body}
    assert snippet(post, "https://hive.blog", text_chars=300)["text_truncated"]
    thread = flat(1, body)
    reply = build_thread(thread, ROOT_KEY, "https://hive.blog", max_replies=1, reply_chars=300)["replies"][0]
    assert reply["text_truncated"]
    # A body cleaned whole is not marked, ligatures or not.
    assert cut_text("Hi \ufb03 end", 300) == ("Hi ffi end", False)


# Characters that compose, reorder or grow under NFKC: a split in the wrong place shows.
NFKC_HOSTILE = (
    "aeiouAEIOU \u0301\u0316\u0327\u0344\u0345\u0308\u0338=<>\u1100\u1161\u11a8\uac00\uac01"
    "\u0b47\u0b3e\u0cc6\u0cd5\u0dd9\u0dcf\u1025\u102e\uff76\uff9e\uff9f\u304b\u3099"
    "\ufb03\ufdfa\u2460\u00bd\u1e9b\u0f73\u0f71\u0f72\u0f80\U0001d165\U0001d16d\u302e"
)


@pytest.mark.parametrize("chunk", [1, 2, 3, 7])
def test_chunked_nfkc_matches_one_nfkc_call(monkeypatch, chunk: int) -> None:
    import random

    monkeypatch.setattr(snippets, "NFKC_CHUNK", chunk)
    rng = random.Random(chunk)
    for _ in range(3000):
        text = "".join(rng.choice(NFKC_HOSTILE) for _ in range(rng.randint(0, 40)))
        cut = rng.randint(1, 60)
        whole = unicodedata.normalize("NFKC", text)
        assert snippets._nfkc_start(text, cut) == (whole[:cut], len(whole) > cut), (text, cut)


def test_nfkc_is_called_in_chunks_and_stops_at_the_cut(monkeypatch) -> None:
    # One call over 17,000 x U+FDFA (306,000 characters out) held the interpreter lock 92 ms.
    calls: list[int] = []
    real = unicodedata.normalize

    def spy(form: str, text: str) -> str:
        if form == "NFKC":
            calls.append(len(text))
        return real(form, text)

    monkeypatch.setattr(snippets.unicodedata, "normalize", spy)
    text, truncated = cut_text("\ufdfa" * 17_000, 20_000)
    assert truncated and 19_000 < len(text) <= 20_000 and text.startswith("صلى الله")
    # Each U+FDFA is 18 characters out: chunks stop once precut(20_000) characters are out.
    assert max(calls) <= 1024 and sum(calls) <= precut(20_000) // 18 + 1024


def test_a_chunk_without_split_points_stays_bounded(monkeypatch) -> None:
    # U+0B3E joins the character before it, so no chunk may end before it: 81,000 of them with
    # capped mark runs were one NFKC call of about 40 ms.
    calls: list[int] = []
    real = unicodedata.normalize

    def spy(form: str, text: str) -> str:
        if form == "NFKC":
            calls.append(len(text))
        return real(form, text)

    monkeypatch.setattr(snippets.unicodedata, "normalize", spy)
    cut_text(("\u0b3e" + "\u0344\u0f73" * 8) * 5000, 20_000)
    assert calls and max(calls) <= 4096


@pytest.mark.parametrize(
    "run",
    [
        "\u0301\u0316",  # Mn of two classes: NFKC sorts the run
        "\U0001d16d\u302e",  # Mc with a combining class: not Mn
        "\u0301\uff9e",  # U+FF9E is a letter until NFKC makes it U+3099
    ],
)
def test_long_mark_runs_are_cut_before_nfkc(monkeypatch, run: str) -> None:
    # NFKC orders a run of marks in quadratic time: 17,000 of them held the lock about 200 ms.
    longest: list[int] = []
    real = unicodedata.normalize

    def spy(form: str, text: str) -> str:
        if form == "NFKC":
            out = real(form, text)
            runs = [0]
            for ch in out:
                runs.append(runs[-1] + 1 if unicodedata.combining(ch) else 0)
            longest.append(max(runs))
            return out
        return real(form, text)

    monkeypatch.setattr(snippets.unicodedata, "normalize", spy)
    text, _ = cut_text("q" + run * 8500 + " end", 20_000)
    assert max(longest) <= 16
    assert text.startswith("q") and text.endswith(" end") and len(text) <= 1 + 16 + 4


async def test_get_posts_cleans_on_the_cleaner_workers(make_server, node, monkeypatch) -> None:
    import threading

    names: list[str] = []
    real = server.snippet

    def recording(*args: Any, **kw: Any) -> Any:
        names.append(threading.current_thread().name)
        return real(*args, **kw)

    monkeypatch.setattr(server, "snippet", recording)
    result = await make_server().call_tool("get_posts", {"ids": [f"{ROOT[0]}/{ROOT[1]}"]})
    assert not result.is_error
    assert names and all(name.startswith("haf-ai-clean") for name in names)


async def test_get_posts_does_not_wait_for_slow_thread_fetches(make_server, monkeypatch) -> None:
    gate = asyncio.Event()
    fetch = upstream.Upstreams.hivemind_vote_free

    async def held(self: Any, method: str, params: Any) -> Any:
        if "get_discussion" in method:
            await gate.wait()  # hivemind slow to return the thread
        return await fetch(self, method, params)

    monkeypatch.setattr(upstream.Upstreams, "hivemind_vote_free", held)
    srv = make_server()
    args = {"author": ROOT[0], "permlink": ROOT[1]}
    threads = [asyncio.create_task(srv.call_tool("get_discussion", args)) for _ in range(server.THREADS_IN_FLIGHT)]
    await asyncio.sleep(0.05)  # every thread slot is now held through its fetch
    posts = await asyncio.wait_for(srv.call_tool("get_posts", {"ids": [f"{ROOT[0]}/{ROOT[1]}"]}), 2)
    assert not posts.is_error
    gate.set()
    assert not any(r.is_error for r in await asyncio.gather(*threads))


def test_nested_metadata_within_the_size_cap_is_ignored() -> None:
    post = {"author": "alice", "permlink": "p", "body": "b", "json_metadata": "[" * 5000 + "]" * 5000}
    assert slim_post(post, 500)["json_metadata"] == {"tags": []}


def test_cached_posts_keep_short_fields_only() -> None:
    post = {
        "author": "alice", "permlink": "p", "body": "b" * 5000, "title": "t" * 100_000,
        "json_metadata": {"tags": ["x" * 3000] * 50}, "active_votes": [{"voter": "v"}] * 1000,
    }
    slim = slim_post(post, 500)
    assert len(json.dumps(slim)) < 5000
    assert slim["body_cut"] and len(slim["json_metadata"]["tags"]) == 20


def test_body_cut_is_set_at_exactly_the_cut_length() -> None:
    assert slim_post({"body": "x" * 500}, 500)["body_cut"]
    assert not slim_post({"body": "x" * 499}, 500)["body_cut"]


# --- threads ---------------------------------------------------------------------------


def chain(depth: int) -> dict[str, Any]:
    """A thread: root -> r1 -> r2 -> ... -> r<depth>."""
    keys = [ROOT_KEY] + [f"bob/r{i}" for i in range(1, depth + 1)]
    out = {}
    for i, key in enumerate(keys):
        author, permlink = key.split("/")
        out[key] = {"author": author, "permlink": permlink, "body": f"text {i}", "replies": keys[i + 1 : i + 2]}
    return out


def flat(replies: int, body: str) -> dict[str, Any]:
    """A thread: the root and `replies` direct replies with this body."""
    keys = [f"bob/r{i}" for i in range(replies)]
    out = {ROOT_KEY: {"author": ROOT[0], "permlink": ROOT[1], "body": "root", "replies": keys}}
    for key in keys:
        author, permlink = key.split("/")
        out[key] = {"author": author, "permlink": permlink, "body": body, "replies": []}
    return out


def test_a_thread_cleans_at_most_its_budget_of_body_characters() -> None:
    # Bodies that clean to nothing never fill the response budget; the cleaning budget stops them.
    body = "\u200b" * 9000
    out = build_thread(flat(200, body), ROOT_KEY, "https://hive.blog", max_replies=200, reply_chars=2000)
    assert CLEAN_BUDGET_CHARS // precut(2000) == out["replies_returned"] == 33
    assert out["replies_omitted"] == 200 - out["replies_returned"]
    # Exactly the budget is still cleaned (80 replies stay inside the response budget).
    exact = build_thread(flat(81, "\u200b" * 3750), ROOT_KEY, "https://hive.blog", max_replies=200,
                         reply_chars=2000)
    assert exact["replies_returned"] == 80


def test_ascii_replies_count_a_quarter_against_the_cleaning_budget() -> None:
    body = "![](https://images.hive.blog/a.png) " * 250  # 9,000 characters of images
    out = build_thread(flat(40, body), ROOT_KEY, "https://hive.blog", max_replies=200, reply_chars=2000)
    # Counted in full, the cleaning budget would stop after 33 of them.
    assert out["replies_returned"] == 40


async def test_cancelled_calls_do_not_run_more_cleaning_than_the_limit(make_server, node, monkeypatch) -> None:
    import threading

    lock, running, peak = threading.Lock(), [0], [0]
    real = server.build_thread

    def slow(*args: Any, **kw: Any) -> Any:
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.5)
        with lock:
            running[0] -= 1
        return real(*args, **kw)

    monkeypatch.setattr(server, "build_thread", slow)
    srv = make_server()
    args = {"author": ROOT[0], "permlink": ROOT[1]}
    for _ in range(3):
        calls = [asyncio.create_task(srv.call_tool("get_discussion", args)) for _ in range(server.THREADS_IN_FLIGHT)]
        # Cancel only once cleaning runs, however slow the machine (a fixed sleep failed under load).
        for _ in range(500):
            await asyncio.sleep(0.01)
            with lock:
                if running[0] >= server.THREADS_IN_FLIGHT or all(call.done() for call in calls):
                    break
        for call in calls:
            call.cancel()
        await asyncio.gather(*calls, return_exceptions=True)
    assert not (await srv.call_tool("get_discussion", args)).is_error
    assert peak[0] <= server.THREADS_IN_FLIGHT
    # The cancelled calls of the first round kept their slots while their cleaning ran: the later
    # rounds never fetched a thread (each fetched one is held in memory until it is cleaned).
    assert node.calls.count(DISCUSSION) == server.THREADS_IN_FLIGHT + 1


def test_a_text_with_marks_in_many_ranges_uses_the_pattern_over_every_mark() -> None:
    from haf_ai import snippets

    # Marks each followed, in code point order, by a letter the text also holds: one range each.
    marks = [cp for cp in range(0x300, 0x20000) if unicodedata.category(chr(cp)) == "Mn"
             and unicodedata.category(chr(cp + 1)).startswith("L")][: snippets.MARK_RANGES_MAX + 1]
    snippets._every_mark_stack.cache_clear()
    text = "".join(chr(cp + 1) + chr(cp) * 4 for cp in marks)
    assert snippets.strip_invisible(text) == "".join(chr(cp + 1) + chr(cp) * 2 for cp in marks)
    assert snippets._every_mark_stack.cache_info().currsize == 1


async def test_a_hostile_thread_does_not_stall_the_event_loop(make_server, node, monkeypatch) -> None:
    # The thread is cleaned on the cleaner workers, not on the loop: there one hostile thread
    # would stall every other request for the whole cleaning. Checked by thread, not by timing:
    # gap timings flaked on a loaded machine once chunked NFKC made the cleaning fast.
    import threading

    node.discussion = {"jsonrpc": "2.0", "id": 1, "result": flat(200, "\ufdfa" * 9000)}
    names: list[str] = []
    real = server.build_thread

    def recording(*args: Any, **kw: Any) -> Any:
        names.append(threading.current_thread().name)
        return real(*args, **kw)

    monkeypatch.setattr(server, "build_thread", recording)
    result = await make_server().call_tool(
        "get_discussion", {"author": ROOT[0], "permlink": ROOT[1], "max_replies": 200, "reply_chars": 2000}
    )
    assert not result.is_error
    assert names and all(name.startswith("haf-ai-clean") for name in names)


def test_threads_stop_at_six_levels() -> None:
    out = build_thread(chain(8), ROOT_KEY, "https://hive.blog", max_replies=50, reply_chars=100)
    assert max(r["level"] for r in out["replies"]) == MAX_DEPTH
    assert out["replies_deeper_than_max_depth"] == 1


def test_a_cyclic_or_repeating_thread_lists_each_reply_once() -> None:
    thread = chain(2)
    thread["bob/r2"]["replies"] = [ROOT_KEY, "bob/r1", "bob/r1"]
    thread[ROOT_KEY]["replies"] = ["bob/r1", "bob/r1"]
    out = build_thread(thread, ROOT_KEY, "https://hive.blog", max_replies=50, reply_chars=100)
    assert [r["permlink"] for r in out["replies"]] == ["r1", "r2"]
    assert out["replies_omitted"] == 0


# --- odd node answers are typed errors -------------------------------------------------


async def test_a_post_with_a_non_text_body_is_left_out(make_server, node) -> None:
    ranked = copy.deepcopy(node.ranked)
    ranked["result"][0]["body"] = 12345
    node.ranked = ranked
    async with Client(make_server()) as client:
        result = await client.call_tool("get_ranked_posts", {"limit": 20})
    assert not result.is_error and len(payload(result)["posts"]) == len(ranked["result"]) - 1


async def test_deeply_nested_metadata_does_not_break_search(make_server, node) -> None:
    hostile = copy.deepcopy(node.search)
    hostile[0]["json_metadata"] = "[" * 100_000 + "]" * 100_000
    node.search = hostile
    async with Client(make_server()) as client:
        result = await client.call_tool("search_posts", {"query": "anything", "limit": 20})
    assert not result.is_error and payload(result)["posts"]


async def test_a_null_root_post_is_a_typed_error(make_server, node) -> None:
    thread = copy.deepcopy(node.discussion)
    thread["result"][ROOT_KEY] = None
    node.discussion = thread
    async with Client(make_server()) as client:
        result = await client.call_tool("get_discussion", {"author": ROOT[0], "permlink": ROOT[1]})
    assert error_code(result) == "source_unavailable"
    assert "unexpected shape" in result.structured_content["error"]["message"]


async def test_hivesense_rows_are_matched_to_the_ids_asked_for(make_server, node) -> None:
    other = copy.deepcopy(next(iter(node.hivesense_rows.values())))
    other["author"], other["permlink"] = "mallory", "not-what-you-asked"
    node.by_ids_answer = [other]
    async with Client(make_server()) as client:
        out = payload(await client.call_tool("get_posts", {"ids": [ROOT_KEY]}))
    # The wrong row is ignored and hivemind serves the id instead.
    assert [(p["author"], p["permlink"], p["source"]) for p in out["posts"]] == [(*ROOT, "hivemind")]


async def test_a_short_by_ids_answer_is_a_typed_fallback(make_server, node) -> None:
    node.by_ids_answer = []
    async with Client(make_server()) as client:
        result = await client.call_tool("get_posts", {"ids": [ROOT_KEY]})
    # A short answer is HiveSense being unusable: hivemind serves the id instead.
    assert not result.is_error
    assert [p["source"] for p in payload(result)["posts"]] == ["hivemind"]


async def test_duplicate_ids_count_once_for_the_text_length(make_server) -> None:
    async with Client(make_server()) as client:
        out = payload(await client.call_tool("get_posts", {"ids": [ROOT_KEY] * 6}))
    assert out["text_chars"] == 4000 and len(out["posts"]) == 1


async def test_hivesense_cut_bodies_are_marked_truncated(make_server, node) -> None:
    row = copy.deepcopy(node.hivesense_rows[ROOT])
    row["body"] = "![i](https://i.example/x.png)\n" * 200 + "prose " * 10
    node.by_ids_answer = [row]
    async with Client(make_server()) as client:
        out = payload(await client.call_tool("get_posts", {"ids": [ROOT_KEY]}))
    post = out["posts"][0]
    assert post["source"] == "hivesense" and len(post["text"]) < 4000 and post["text_truncated"]


async def test_resolved_from_is_echoed_without_invisible_characters(make_server) -> None:
    url = f"https://hive.blog/\U000e0041\U000e0042/@{ROOT[0]}/{ROOT[1]}"
    async with Client(make_server()) as client:
        result = await client.call_tool("resolve_url", {"url": url, "max_replies": 0})
    assert payload(result)["resolved_from"] == f"https://hive.blog//@{ROOT[0]}/{ROOT[1]}"


async def test_upstream_error_text_is_cleaned_and_capped(make_server, node) -> None:
    node.search_error = (400, "bad \U000e0041\u200b" + "x" * 1000)
    async with Client(make_server()) as client:
        result = await client.call_tool("search_posts", {"query": "anything"})
    message = result.structured_content["error"]["message"]
    assert "\U000e0041" not in message and "\u200b" not in message and len(message) < 300


async def test_the_body_cap_stops_reading_early(monkeypatch) -> None:
    monkeypatch.setattr(upstream, "MAX_RESPONSE_BYTES", 10_000)
    sent = 0

    async def endless():
        nonlocal sent
        for _ in range(1000):
            sent += 1
            yield b" " * 1000

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=endless())

    s = settings()
    up = Upstreams(s, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with pytest.raises(HafAiError) as exc:
        await up.hivemind("bridge.get_post", {})
    assert exc.value.code is ErrorCode.SOURCE_UNAVAILABLE and sent < 50


# --- result shape ----------------------------------------------------------------------


async def test_trimming_for_size_drops_the_lowest_ranked_posts(make_server, monkeypatch) -> None:
    from haf_ai import server

    async with Client(make_server()) as client:
        full = payload(await client.call_tool("get_ranked_posts", {"limit": 3}))
    monkeypatch.setattr(server, "RESPONSE_BUDGET_CHARS", len(json.dumps(full, ensure_ascii=False)) - 100)
    async with Client(make_server()) as client:
        trimmed = payload(await client.call_tool("get_ranked_posts", {"limit": 3}))
    assert trimmed["trimmed_for_size"] >= 1 and trimmed["underfilled"]
    assert trimmed["posts"] == full["posts"][: len(trimmed["posts"])]


# --- search load controls --------------------------------------------------------------


async def test_searches_queued_for_a_slot_still_share_one_call() -> None:
    calls = 0
    cache: dict[str, Any] = {}

    async def fetch() -> str:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return "found"

    runner = SearchRunner(CircuitBreaker(), InFlightBudget(slots=1, queue_s=2), wait_s=2)
    blocker = asyncio.create_task(as_client("x", runner.run("other", fetch, lambda r: None)))
    await asyncio.sleep(0)
    results = await asyncio.gather(
        *(as_client(f"c{i}", runner.run("q", fetch, lambda r: cache.__setitem__("q", r))) for i in range(3))
    )
    await blocker
    assert results == ["found"] * 3 and calls == 2  # "other" once, "q" once


@pytest.mark.usefixtures("no_recent_pool")
async def test_a_busy_upstream_does_not_trip_the_breaker(make_server, node) -> None:
    node.search_error = (429, "slow down")
    async with Client(make_server()) as client:
        for i in range(3):
            await client.call_tool("search_posts", {"query": f"q{i}"})
        status = payload(await client.call_tool("node_status", {}))
    assert node.calls.count("GET /hivesense-api/posts/search") == 3 and status["search_breaker"] == "closed"


# --- HTTP layer ------------------------------------------------------------------------


def http_client(node: FakeNode, *, peer: str = "203.0.113.5", **overrides: Any):
    from starlette.testclient import TestClient

    s = settings(**overrides)
    server = build_server(s, Upstreams(s, httpx.AsyncClient(transport=httpx.MockTransport(node.handler))))
    return TestClient(web.http_app(server, s, "0.0.0.0"), client=(peer, 50000))


def tool_call(client, request_id: int, headers: dict[str, str] | None = None) -> bool:
    """True if the call was rate limited."""
    body = {"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
            "params": {"name": "node_status", "arguments": {}}}
    resp = client.post("/mcp", json=body, headers={
        "Accept": "application/json, text/event-stream", "Content-Type": "application/json", **(headers or {})})
    result = resp.json().get("result") or {}
    return bool(result.get("isError")) and result["structuredContent"]["error"]["code"] == "rate_limited"


def test_the_global_limit_holds_across_clients() -> None:
    with http_client(FakeNode(), peer="10.0.0.2", trusted_proxies=("10.0.0.2",),
                     rate_limit_per_min=100, global_rate_limit_per_min=2) as client:
        limited = [tool_call(client, i, {"X-Real-IP": f"2001:db8:{i}::1"}) for i in range(3)]
    assert limited == [False, False, True]


def test_the_first_x_real_ip_is_the_one_used() -> None:
    from starlette.types import Scope

    headers = [(b"x-real-ip", b"198.51.100.1"), (b"x-real-ip", b"198.51.100.2")]
    scope: Scope = {"client": ("10.0.0.2", 1), "headers": headers}
    trusted = web.TrustedProxies(("10.0.0.2",))
    assert asyncio.run(web.client_bucket(scope, trusted)) == "198.51.100.1"


async def test_a_proxy_host_name_is_looked_up_again(monkeypatch) -> None:
    clock = Clock()
    answers = [["10.0.0.2"], OSError("no such host"), ["10.0.0.9"]]

    async def getaddrinfo(host, port, **kwargs):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return [(0, 0, 0, "", (a, 0)) for a in answer]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo)
    trusted = web.TrustedProxies(("haproxy",), clock=clock)
    assert await trusted.contains("10.0.0.2")
    clock.now += web.RESOLVE_TTL_S
    # The lookup fails: the last good answer stays, and the failure is not remembered, so
    # the next request (well within the TTL) looks again.
    assert await trusted.contains("10.0.0.2")
    clock.now += web.RESOLVE_MISS_S
    # HAProxy recreated: a private peer not in the list triggers an early lookup.
    assert await trusted.contains("10.0.0.9")
    assert not answers


async def test_a_recreated_proxy_is_trusted_before_the_ttl(monkeypatch) -> None:
    clock = Clock()
    answers = [["10.0.0.2"], ["10.0.0.9"]]

    async def getaddrinfo(host, port, **kwargs):
        return [(0, 0, 0, "", (a, 0)) for a in answers.pop(0)]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo)
    trusted = web.TrustedProxies(("haproxy",), clock=clock)
    assert await trusted.contains("10.0.0.2")
    clock.now += web.RESOLVE_MISS_S  # far less than RESOLVE_TTL_S
    assert await trusted.contains("10.0.0.9")
    assert not await trusted.contains("203.0.113.5")  # a public peer never forces a lookup


def test_a_body_that_never_arrives_gets_408(monkeypatch) -> None:
    monkeypatch.setattr(web, "BODY_TIMEOUT_S", 0.05)
    sent: list[dict[str, Any]] = []

    async def app(scope, receive, send) -> None:
        raise AssertionError("the app must not be reached")

    async def receive() -> dict[str, Any]:
        await asyncio.sleep(10)
        return {}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {"type": "http", "method": "POST", "client": ("203.0.113.5", 1), "headers": []}
    asyncio.run(web.RateLimitMiddleware(app, web.RateLimiter(60), ())(scope, receive, send))
    assert sent[0]["status"] == 408


# --- more guards -----------------------------------------------------------------------


@pytest.mark.parametrize(("tool", "args"), [("get_ranked_posts", {}), ("get_posts", {"ids": [ROOT_KEY]})])
async def test_an_unanticipated_failure_is_still_a_typed_error(make_server, monkeypatch, tool, args) -> None:
    from haf_ai import server

    def broken(*a: Any, **k: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(server, "snippet", broken)
    async with Client(make_server()) as client:
        result = await client.call_tool(tool, args)
    assert error_code(result) == "source_unavailable"


async def test_searches_meeting_a_running_search_after_their_wait_join_it() -> None:
    calls: list[str] = []

    def fetcher(name: str, delay: float):
        async def fetch() -> str:
            calls.append(name)
            await asyncio.sleep(delay)
            return name
        return fetch

    runner = SearchRunner(CircuitBreaker(), InFlightBudget(slots=2, queue_s=2), wait_s=2)
    blockers = [
        asyncio.create_task(as_client("x1", runner.run("b1", fetcher("b1", 0.02), lambda r: None))),
        asyncio.create_task(as_client("x2", runner.run("b2", fetcher("b2", 0.06), lambda r: None))),
    ]
    await asyncio.sleep(0)
    # Both wait for a slot; the first gets one at 0.02 s and starts "q"; the second gets one at
    # 0.06 s while "q" (0.2 s) is still running, and must join it.
    results = await asyncio.gather(
        *(as_client(f"c{i}", runner.run("q", fetcher("q", 0.2), lambda r: None)) for i in range(2))
    )
    await asyncio.gather(*blockers)
    assert results == ["q", "q"] and calls.count("q") == 1


async def test_a_slow_dripping_answer_meets_the_deadline() -> None:
    async def drip():
        for _ in range(20):
            await asyncio.sleep(0.05)
            yield b" "

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=drip())

    s = settings(timeout_s=0.2)
    up = Upstreams(s, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    started = time.perf_counter()
    with pytest.raises(HafAiError) as exc:
        await up.hivemind("bridge.get_post", {})
    assert exc.value.code is ErrorCode.SOURCE_UNAVAILABLE and time.perf_counter() - started < 0.6


async def test_a_null_error_field_is_not_an_error() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"jsonrpc": "2.0", "error": None, "result": {"ok": 1}, "id": 1})

    s = settings()
    up = Upstreams(s, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert await up.hivemind("bridge.get_post", {}) == {"ok": 1}


async def test_a_gateway_refusal_is_the_nodes_side_not_the_callers(make_server, node) -> None:
    node.search_error = (403, "forbidden")
    async with Client(make_server()) as client:
        result = await client.call_tool("search_posts", {"query": "anything"})
    assert error_code(result) == "source_unavailable"


async def test_threads_in_flight_are_bounded(node) -> None:
    from haf_ai import server

    in_flight = peak = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, peak
        if b"get_discussion" in request.content:
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.05)
            in_flight -= 1
        return await node.handler(request)

    s = settings()
    srv = build_server(s, Upstreams(s, httpx.AsyncClient(transport=httpx.MockTransport(handler))))
    args = {"author": ROOT[0], "permlink": ROOT[1], "max_replies": 0}
    # Straight to the server: the in-process client sends one call at a time.
    await asyncio.gather(*(srv.call_tool("get_discussion", args) for _ in range(10)))
    assert peak == server.THREADS_IN_FLIGHT


def test_replies_past_the_budget_are_never_cleaned(monkeypatch) -> None:
    from haf_ai import threads

    cleaned = 0
    real = threads._reply

    def counting(*args: Any) -> dict[str, Any]:
        nonlocal cleaned
        cleaned += 1
        return real(*args)

    monkeypatch.setattr(threads, "_reply", counting)
    thread = {ROOT_KEY: {"author": ROOT[0], "permlink": ROOT[1], "body": "root",
                         "replies": [f"bob/r{i}" for i in range(100)]}}
    for i in range(100):
        thread[f"bob/r{i}"] = {"author": "bob", "permlink": f"r{i}", "body": "x " * 1000, "replies": []}
    out = build_thread(thread, ROOT_KEY, "https://hive.blog", max_replies=100, reply_chars=2000,
                       budget_chars=10_000)
    assert out["replies_returned"] < 10 and cleaned <= out["replies_returned"] + 1
