from __future__ import annotations

import pytest

from haf_ai.errors import ErrorCode, HafAiError
from haf_ai.snippets import plain_text, snippet, truncate
from haf_ai.urls import parse_post_url

from .conftest import load


@pytest.mark.parametrize(
    "url",
    [
        "https://peakd.com/@blocktrades/some-post",
        "https://peakd.com/hive-139531/@blocktrades/some-post",
        "https://hive.blog/hive/@blocktrades/some-post",
        "hive.blog/@blocktrades/some-post",
        "https://www.ecency.com/hive-139531/@blocktrades/some-post/",
        "https://inleo.io/@blocktrades/some-post",
        "https://inleo.io/threads/view/blocktrades/some-post",
        "https://peakd.com/@BlockTrades/some-post?ref=x#comments",
    ],
)
def test_parse_post_url_forms(url: str) -> None:
    assert parse_post_url(url) == (("blocktrades", "some-post"), None)


@pytest.mark.parametrize(
    "url",
    [
        "https://peakd.com/hive-139531/@alice/the-post#@bob/re-alice-x",
        "https://hive.blog/hive/@alice/the-post#@BOB/re-alice-x",
        "https://peakd.com/@alice/the-post#%40bob/re-alice-x/",
        "https://inleo.io/threads/view/alice/the-post#@bob/re-alice-x",
    ],
)
def test_a_reply_link_names_the_reply(url: str) -> None:
    assert parse_post_url(url) == (("alice", "the-post"), ("bob", "re-alice-x"))


@pytest.mark.parametrize(
    "fragment", ["#@bob/x/y", "#@bob", "#comments", "#xx@bob/re-x", "#@bob/re-x?foo=1", "#@\u212aelvin/x"],
)
def test_other_fragments_name_no_reply(fragment: str) -> None:
    assert parse_post_url(f"https://hive.blog/@alice/the-post{fragment}") == (("alice", "the-post"), None)


def test_a_look_alike_letter_is_not_a_name() -> None:
    with pytest.raises(HafAiError):
        parse_post_url("https://hive.blog/@\u212aelvin/the-post")  # the Kelvin sign lowercases to k


@pytest.mark.parametrize(
    "url",
    ["", "https://example.com/@blocktrades/x", "https://peakd.com/trending", "https://peakd.com/@blocktrades"],
)
def test_parse_post_url_rejects(url: str) -> None:
    with pytest.raises(HafAiError) as err:
        parse_post_url(url)
    assert err.value.code is ErrorCode.INVALID_ARGUMENT


def test_plain_text_strips_markup() -> None:
    body = "# Title\n![img](https://x/y.png) See [the docs](https://d) and <b>bold</b> **text**."
    assert plain_text(body) == "Title See the docs and bold text."


def test_truncate_on_word_boundary() -> None:
    text, cut = truncate("alpha beta gamma delta", 14)
    assert cut and text == "alpha beta…"


def test_snippet_drops_votes_and_marks_untrusted() -> None:
    post = load("get_post.json")["result"]
    assert len(post["active_votes"]) == 1000  # the recorded post really is vote-heavy
    s = snippet(post, "https://hive.blog")
    assert "active_votes" not in s and "body" not in s
    assert s["untrusted"] is True
    assert len(s["text"]) <= 301
    assert s["link"] == f"https://hive.blog/@{post['author']}/{post['permlink']}"
    assert s["citation"].startswith(f"— @{post['author']} on Hive: ")
