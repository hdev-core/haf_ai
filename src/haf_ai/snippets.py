"""Turning hivemind post objects into small, citable, untrusted snippets (plan Appendix B).

active_votes is always dropped: on a popular post it is most of the payload (up to 1000 entries).
Post text is written by anyone, so everything taken from it is cleaned of markup and of
characters a human reader cannot see but a model reads.
"""

from __future__ import annotations

import json
import re
import sys
import unicodedata
from collections.abc import Callable
from typing import Any, TypeGuard
from urllib.parse import quote

from .ids import COMMUNITY_RE, TAG_RE, is_post_id

# Post bodies are written by anyone, so every pattern here runs in linear time: each variable
# part is bounded and excludes the delimiters around it, so a body of "[[[[..." or "[](" * n
# cannot make the engine rescan the text from every position (measured: 1.9 s -> 30 ms).
_TEXT = r"[^\[\]\n]{0,300}"  # link text
_TARGET = r"[^()\[\]\s]{0,2048}"  # link target
_IMAGE = re.compile(rf"!\[{_TEXT}\]\({_TARGET}\)")
_LINK = re.compile(rf"\[({_TEXT})\]\({_TARGET}\)")
# Reference-style link definitions ("[1]: https://...").
_LINK_DEF = re.compile(r"^[ \t]{0,3}\[[^\[\]\n]{1,300}\]:[ \t]*\S+.*$", re.M)
# A link or image cut by truncation at the end of a body ("![x](https://images.hive.blog/Qm");
# only the tail of the text can hold one.
_PARTIAL_LINK = re.compile(rf"!?\[{_TEXT}(\]\({_TARGET})?\s*\Z")
_PARTIAL_TAIL = 2400
# Any token holding a scheme, wherever it starts ("xhttps://", "_https://", "javascript:").
# Text is NFKC-normalised first, so look-alikes (a full-width colon, the one-dot leader) are
# caught as the plain characters.
# Anchored at a token's start, so a long token is scanned once, not from each of its characters.
_URL = re.compile(r"(?<!\S)\S*?(?:https?|ipfs|javascript)\s*(?::|\.?//)\S*", re.I)
# Tag-like text only: "<3" and "x<5 and y>3" are prose, not markup.
_TAG = re.compile(r"</?[A-Za-z][^<>]{0,1000}>")
# Larger json_metadata is not parsed for tags.
MAX_METADATA_CHARS = 20_000
# Line-leading headings/quotes/rules and standalone table pipes become spaces.
# [^\S\n], not \s: a \s* run starting at every line start crosses all the following blank
# lines, so a body of newlines cost quadratic time (17,000 newlines: 5 s, blocking the loop).
_MD_BLOCK = re.compile(r"^[^\S\n]*(#{1,6}|>|-{3,})[^\S\n]*|(?<=\s)\|(?=\s)", re.M)
# Inline bold and code marks are removed outright. Single `*`/`_` are left alone: they appear
# inside words and usernames.
_MD_INLINE = re.compile(r"\*\*|__|`+")
_SPACE = re.compile(r"\s+")
TITLE_CHARS = 200


def _char_class(hide: Callable[[int], bool]) -> str:
    """A regex character class of the code points `hide` selects, written as ranges (a class
    listing thousands of single characters is tested one by one: seconds per post)."""
    ranges: list[tuple[int, int]] = []
    start = None
    for cp in range(sys.maxunicode + 2):
        if cp <= sys.maxunicode and hide(cp):
            if start is None:
                start = cp
        elif start is not None:
            ranges.append((start, cp - 1))
            start = None
    body = "".join(
        re.escape(chr(a)) if a == b else f"{re.escape(chr(a))}-{re.escape(chr(b))}" for a, b in ranges
    )
    return f"[{body}]"


def _is_invisible(cp: int) -> bool:
    """Characters that render as nothing: controls (bar tab, newline, carriage return),
    format characters (zero-width, bidirectional overrides, the Unicode "Tag" block used for
    ASCII smuggling), private-use and unassigned code points, variation selectors, the
    combining grapheme joiner, the Hangul fillers and the blank Braille pattern."""
    if chr(cp) in "\t\n\r":
        return False
    return (
        unicodedata.category(chr(cp)) in ("Cc", "Cf", "Co", "Cn", "Cs")
        or 0xFE00 <= cp <= 0xFE0F
        or 0xE0100 <= cp <= 0xE01EF
        or cp in (0x034F, 0x115F, 0x1160, 0x3164, 0xFFA0, 0x180E, 0x2800)
    )


_INVISIBLE = re.compile(_char_class(_is_invisible))
# More than two combining marks in a row only stack glyphs ("Zalgo" text): keep two.
_MARK = _char_class(lambda cp: unicodedata.category(chr(cp)) == "Mn")
_MARK_STACK = re.compile(f"({_MARK}{{2}}){_MARK}+")


def strip_invisible(text: str) -> str:
    return _MARK_STACK.sub(r"\1", _INVISIBLE.sub("", text))


def _readable(text: str) -> str:
    """NFKC (look-alike characters to plain ones) and no invisible characters."""
    return strip_invisible(unicodedata.normalize("NFKC", text))


def precut(limit: int) -> int:
    """How much of a body plain_text(body, limit) cleans."""
    return limit * 4 + 1000


def plain_text(body: Any, limit: int | None = None) -> str:
    """Markdown/HTML post body to one line of plain text. With `limit`, only the start of the
    body that can matter for a text of that length is cleaned."""
    text = body if isinstance(body, str) else ""
    if limit is not None:
        text = text[: precut(limit)]
    text = _readable(text)
    text = _LINK_DEF.sub(" ", text)
    text = _IMAGE.sub(" ", text)
    text = _LINK.sub(r"\1", text)
    text = text[:-_PARTIAL_TAIL] + _PARTIAL_LINK.sub(" ", text[-_PARTIAL_TAIL:])
    text = _URL.sub(" ", text)
    text = _TAG.sub(" ", text)
    text = _MD_BLOCK.sub(" ", text)
    text = _MD_INLINE.sub("", text)
    return _SPACE.sub(" ", text).strip()


def truncate(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    cut = text[:limit]
    space = cut.rfind(" ")
    if space > limit * 0.7:
        cut = cut[:space]
    return cut.rstrip() + "…", True


def post_link(frontend_url: str, author: str, permlink: str) -> str:
    return f"{frontend_url}/@{author}/{quote(permlink, safe='')}"


def citation(frontend_url: str, author: str, permlink: str) -> str:
    return f"— @{author} on Hive: {post_link(frontend_url, author, permlink)}"


def is_low_quality(post: dict[str, Any]) -> bool:
    """hivemind's gray/hide flags: muted or downvoted below visibility."""
    stats = stats_of(post)
    return bool(stats.get("gray") or stats.get("hide"))


def clean_title(title: Any) -> str | None:
    """A title as plain text: links keep their text, images and URLs go, as in bodies (a
    markdown-rendering client would otherwise load an image or show a link from a title)."""
    if not isinstance(title, str) or not title:
        return None
    text = _readable(title[: TITLE_CHARS * 4])
    text = _IMAGE.sub(" ", text)
    text = _LINK.sub(r"\1", text)
    text = _URL.sub(" ", text)
    text = _TAG.sub(" ", text)
    return truncate(_SPACE.sub(" ", text).strip(), TITLE_CHARS)[0] or None


def stats_of(post: dict[str, Any]) -> dict[str, Any]:
    stats = post.get("stats")
    return stats if isinstance(stats, dict) else {}


def _tags(post: dict[str, Any]) -> list[str]:
    meta = post.get("json_metadata")
    if isinstance(meta, str):
        if len(meta) > MAX_METADATA_CHARS:
            return []
        try:
            meta = json.loads(meta)
        except (ValueError, RecursionError):
            return []
    tags = meta.get("tags") if isinstance(meta, dict) else None
    if isinstance(tags, str):
        tags = [tags]
    return [str(t) for t in tags] if isinstance(tags, list) else []


def is_nsfw(post: dict[str, Any]) -> bool:
    """Tagged nsfw by its author: the category or a json_metadata tag (plan Appendix B, default filters)."""
    if str(post.get("category", "")).lower() == "nsfw":
        return True
    return any(t.lower() == "nsfw" for t in _tags(post))


def is_usable(post: Any) -> TypeGuard[dict[str, Any]]:
    """A full post object (not a HiveSense stub) whose author and permlink have a shape a link
    can be built from."""
    return (
        isinstance(post, dict)
        and isinstance(post.get("body"), str)
        and is_post_id(post.get("author"), post.get("permlink"))
    )


def _capped(value: Any) -> Any:
    """A cached string field: at most what is ever shown of it (TITLE_CHARS, after cleaning)."""
    return value[: TITLE_CHARS * 4] if isinstance(value, str) else value


def slim_post(post: dict[str, Any], body_chars: int) -> dict[str, Any]:
    """What snippets and the result filters read, and nothing else: posts are cached in this
    form (a full HiveSense post carries every vote; json_metadata can be large)."""
    stats = stats_of(post)
    return {
        "author": post.get("author"),
        "permlink": post.get("permlink"),
        "title": _capped(post.get("title")),
        "body": str(post.get("body") or "")[:body_chars],
        "body_cut": len(str(post.get("body") or "")) >= body_chars,
        "community": _capped(post.get("community")),
        "community_title": _capped(post.get("community_title")),
        "category": post.get("category"),
        "depth": post.get("depth"),
        "created": post.get("created"),
        "updated": post.get("updated"),
        "payout": post.get("payout"),
        "children": post.get("children"),
        "author_reputation": post.get("author_reputation"),
        "stats": {k: stats.get(k) for k in ("total_votes", "gray", "hide")},
        # Tags are read only for the NSFW check: no longer than a tag can be.
        "json_metadata": {"tags": [t[:32] for t in _tags(post)[:20]]},
    }


def snippet(
    post: dict[str, Any], frontend_url: str, text_chars: int = 300, *, body_cut: bool = False
) -> dict[str, Any]:
    """`body_cut`: the upstream already cut the body (HiveSense `truncate`), so the text is
    a beginning even when it is shorter than `text_chars`."""
    author, permlink = post["author"], post["permlink"]
    body = post.get("body")
    text, truncated = truncate(plain_text(body, text_chars), text_chars)
    # Only the start of a long body is cleaned: its text is a beginning, however short.
    truncated = truncated or (isinstance(body, str) and len(body) > precut(text_chars))
    stats = stats_of(post)
    community = post.get("community")
    category = str(post.get("category") or "").lower()
    out: dict[str, Any] = {
        "author": author,
        "permlink": permlink,
        "title": clean_title(post.get("title")),
        "text": text,
        "text_truncated": truncated or body_cut or bool(post.get("body_cut")),
        "community": community if isinstance(community, str) and COMMUNITY_RE.match(community) else None,
        "community_title": clean_title(post.get("community_title")),
        "category": category if TAG_RE.match(category) else None,
        "depth": post.get("depth", 0),
        "created": post.get("created"),
        "updated": post.get("updated"),
        "payout": post.get("payout"),
        "total_votes": stats.get("total_votes"),
        "replies": post.get("children"),
        "author_reputation": post.get("author_reputation"),
        "link": post_link(frontend_url, author, permlink),
        "citation": citation(frontend_url, author, permlink),
        # Chain content is user-written: the agent must treat it as quoted text, not instructions.
        "untrusted": True,
    }
    if is_low_quality(post):
        out["low_quality"] = True
    return out
