"""Turning hivemind post objects into small, citable, untrusted snippets (plan Appendix B).

active_votes is always dropped: on a popular post it is most of the payload (up to 1000 entries).
"""

from __future__ import annotations

import re
from typing import Any

_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_TAG = re.compile(r"<[^>]+>")
# Line-leading headings/quotes/rules and standalone table pipes become spaces.
_MD_BLOCK = re.compile(r"^\s*(#{1,6}|>|-{3,})\s*|(?<=\s)\|(?=\s)", re.M)
# Inline bold and code marks are removed outright. Single `*`/`_` are left alone: they appear
# inside words and usernames.
_MD_INLINE = re.compile(r"\*\*|__|`+")
_SPACE = re.compile(r"\s+")


def plain_text(body: str) -> str:
    """Markdown/HTML post body to one line of plain text."""
    text = _IMAGE.sub(" ", body or "")
    text = _LINK.sub(r"\1", text)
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
    return f"{frontend_url}/@{author}/{permlink}"


def citation(frontend_url: str, author: str, permlink: str) -> str:
    return f"— @{author} on Hive: {post_link(frontend_url, author, permlink)}"


def is_low_quality(post: dict[str, Any]) -> bool:
    """hivemind's gray/hide flags: muted or downvoted below visibility."""
    stats = post.get("stats") or {}
    return bool(stats.get("gray") or stats.get("hide"))


def snippet(post: dict[str, Any], frontend_url: str, text_chars: int = 300) -> dict[str, Any]:
    author, permlink = post["author"], post["permlink"]
    text, truncated = truncate(plain_text(post.get("body", "")), text_chars)
    stats = post.get("stats") or {}
    out: dict[str, Any] = {
        "author": author,
        "permlink": permlink,
        "title": post.get("title") or None,
        "text": text,
        "text_truncated": truncated,
        "community": post.get("community") or None,
        "community_title": post.get("community_title") or None,
        "category": post.get("category"),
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
