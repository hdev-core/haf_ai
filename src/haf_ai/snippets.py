"""Turning hivemind post objects into small, citable, untrusted snippets (plan Appendix B).

active_votes is always dropped: on a popular post it is most of the payload (up to 1000 entries).
Post text is written by anyone, so everything taken from it is cleaned of markup and of
characters a human reader cannot see but a model reads.
"""

from __future__ import annotations

import functools
import html
import json
import re
import sys
import unicodedata
from collections.abc import Callable
from typing import Any, TypeGuard

from .citations import Links, as_links, citation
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
# A tag cut there too ('<a href="https://pea', "<cen"): its name, and attributes if it has any.
_PARTIAL_TAG = re.compile(r"</?[A-Za-z][A-Za-z0-9]{0,15}(?:\s+[A-Za-z-]*(?:\s*=[^<>\x02\x03]*)?)?\Z")
# Any token holding a scheme, wherever it starts ("xhttps://", "_https://", "javascript:").
# Text is NFKC-normalised first, so look-alikes (a full-width colon, the one-dot leader) are
# caught as the plain characters.
# Anchored at a token's start, so a long token is scanned once, not from each of its characters.
# "www." and a protocol-relative "//host" too: GFM clients link the first, and either can be a
# link or image target.
_URL = re.compile(r"(?<!\S)\S*?(?:(?:https?|ipfs|javascript)\s*(?::|\.?//)|www\.|//[^\s/])\S*", re.I)
# Tag-like text only: "<3" and "x<5 and y>3" are prose, not markup. A comment opener goes too:
# what an HTML-rendering client would hide, the model would still read.
# Nor the quote characters (below): a stray "<b" must not take one along.
_TAG = re.compile(r"<!--|</?[A-Za-z][^<>\x02\x03]{0,1000}>")
_TAG_OPEN = re.compile(r"<[</!]*(?=[A-Za-z-])")
# Link and image syntax the patterns above left (a title in the target, nested brackets, a
# protocol-relative target, alt text past 300 characters) is broken apart, so no client
# renders it: "![" loses its "!", and "](", "][" and "]:" get a space.
_IMAGE_OPEN = re.compile(r"!(?=\[)")
_LINK_JOIN = re.compile(r"\](?=[(\[:])")
# Backslash escapes ("https\://") are dropped before the URL pattern, as a renderer would.
_ESCAPE = re.compile(r"\\(?=[!-/:-@\[-`{-~])")
# Larger json_metadata is not parsed for tags.
MAX_METADATA_CHARS = 20_000
# Quotes stay marked in the one line a text becomes, or the words quoted would read as the
# author's own. Two control characters stand for the marks while the text is cleaned: a body
# holds none by then (they are invisible characters), so only _mark_quotes writes them.
_QUOTE_OPEN, _QUOTE_CLOSE = "\x02", "\x03"
QUOTE_NOTE = (
    "What stands from [quote] to [/quote], or to the end of a text that is cut, is quoted by its"
    " author: usually someone else's words, not theirs."
)
# The marks written in a body or a title, which would pass for HAF AI's.
_QUOTE_WORD = re.compile(r"\[\s{0,3}/?\s{0,3}quote\s{0,3}\]", re.I)
_ITEM = r"(?:[-*+]|[0-9]{1,9}[.)])"  # a list item's mark
# A quoted line, on its own or as a list item ("1. > question").
_QUOTE_LINE = re.compile(rf"[^\S\n]*({_ITEM}[^\S\n]+)?>[>\s]*")
# <blockquote> outside inline code.
_QUOTE_TAG = re.compile(r"`[^`\n]{0,500}`|<(/?)blockquote(?:\s[^<>]{0,1000})?>", re.I)
# The same tag written to be read, not to quote.
_SHOWN_QUOTE_TAG = re.compile(r"&lt;/?blockquote\s{0,3}&gt;", re.I)
# A code fence, on its own or as a list item, and what follows it.
_FENCE = re.compile(rf"[^\S\n]*({_ITEM}[^\S\n]+)?(`{{3,}}|~{{3,}})(.*)")
_BLANK_LINE = re.compile(r"\n[^\S\n]*\n")
# A heading or a rule: a block of one line.
_ONE_LINE = r"#{1,6}(?:\s|$)|(?:-[^\S\n]*){3,}$|(?:\*[^\S\n]*){3,}$|(?:_[^\S\n]*){3,}$"
_ONE_LINE_BLOCK = re.compile(rf"[^\S\n]*(?:{_ONE_LINE})")
# A line that ends a quote with no blank line before it: one of those, a list item or HTML that
# starts a block.
_NEW_BLOCK = re.compile(
    rf"[^\S\n]*(?:{_ONE_LINE}|{_ITEM}\s"
    r"|</?(?:div|hr|p|pre|table|ul|ol|dl|h[1-6]|section|article|aside|header|footer|figure|iframe|video)\b)",
    re.I,
)
# Line-leading headings/quotes/rules and standalone table pipes become spaces.
# [^\S\n], not \s: a \s* run starting at every line start crosses all the following blank
# lines, so a body of newlines cost quadratic time (17,000 newlines: 5 s, blocking the loop).
# A heading needs the space after its marks, as in CommonMark: "#hive" at a line start is a tag.
_MD_BLOCK = re.compile(r"^[^\S\n]*(#{1,6}(?=[^\S\n]|$)|>|-{3,})[^\S\n]*|(?<=\s)\|(?=\s)", re.M)
# Inline bold and code marks are removed outright, as whole runs of mark characters, so a run
# like "*`*" cannot leave "**" behind. A run of single `*`/`_` stays: they appear inside words
# and usernames.
_MD_RUN = re.compile(r"[*_`]+")


def _md_inline(text: str) -> str:
    def run(match: re.Match[str]) -> str:
        marks = match.group()
        return "" if "`" in marks or "**" in marks or "__" in marks else marks

    return _MD_RUN.sub(run, text)


_SPACE = re.compile(r"\s+")
TITLE_CHARS = 200
# A text whose marks make more class ranges than this uses the pattern over every mark instead.
MARK_RANGES_MAX = 64


@functools.lru_cache(maxsize=65_536)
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
        or 0x180B <= cp <= 0x180F  # Mongolian free variation selectors and vowel separator
        or cp in (0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x3164, 0xFFA0, 0x2800)
    )


@functools.lru_cache(maxsize=65_536)
def _is_mark(cp: int) -> bool:
    return unicodedata.category(chr(cp)) == "Mn"


@functools.lru_cache(maxsize=65_536)
def _is_non_starter(cp: int) -> bool:
    """Whether NFKC turns the character into combining marks only (combining class above 0):
    marks NFKC puts in order. Not only Mn: U+1D165 is Mc, U+FF9E a letter until NFKC."""
    ch = chr(cp)
    if unicodedata.combining(ch):
        return True
    if not unicodedata.decomposition(ch):
        return False
    return all(unicodedata.combining(c) for c in unicodedata.normalize("NFKD", ch))


def strip_invisible(text: str) -> str:
    """Invisible characters removed, and more than two combining marks in a row cut to two
    (more only stack glyphs: "Zalgo" text).

    Only the distinct characters of `text` are tested, and the mark pattern lists only the
    marks it holds: a regex class of every invisible code point or every mark (thousands of
    ranges) cost about a microsecond per character, 60 ms for one hostile reply."""
    present = {ord(c) for c in text}
    hidden = [cp for cp in present if _is_invisible(cp)]
    if hidden:
        text = text.translate(dict.fromkeys(hidden))
    return _cap_mark_runs(text, 2, sorted(present.difference(hidden)))


def _cap_mark_runs(text: str, keep: int, points: list[int], kind: Callable[[int], bool] = _is_mark) -> str:
    """Runs of more than `keep` marks (characters `kind` accepts) cut to `keep`; `points`: the
    sorted characters of `text`."""
    ranges = _mark_ranges(points, kind)
    if len(ranges) > MARK_RANGES_MAX:
        return _every_mark_stack(keep, kind).sub(r"\1", text)
    if ranges:
        mark = "[" + "".join(ranges) + "]"
        return re.sub(f"({mark}{{{keep}}}){mark}+", r"\1", text)
    return text


@functools.cache
def _every_mark_stack(keep: int, kind: Callable[[int], bool]) -> re.Pattern[str]:
    """The stack pattern over every mark, for texts whose marks make too many ranges of their
    own; built on first use, not at import (about half a second)."""
    mark = "[" + "".join(_mark_ranges(list(range(sys.maxunicode + 1)), kind)) + "]"
    return re.compile(f"({mark}{{{keep}}}){mark}+")


def _mark_ranges(points: list[int], kind: Callable[[int], bool]) -> list[str]:
    """The marks among `points` (the sorted characters of a text) as regex class ranges. A
    range may span characters the text does not hold, so marks with no other character of the
    text between them are one range: a class of a thousand single marks is matched slowly."""
    out: list[str] = []
    run: list[int] = []
    for cp in points + [-1]:
        if cp >= 0 and kind(cp):
            run.append(cp)
        elif run:
            first, last = re.escape(chr(run[0])), re.escape(chr(run[-1]))
            out.append(first if len(run) == 1 else f"{first}-{last}")
            run = []
    return out


# Marks kept per run before NFKC: NFKC orders a run in quadratic time.
MARKS_BEFORE_NFKC = 16
# Characters normalised per NFKC call: one call over 17,000 x U+FDFA (306,000 characters out)
# held the interpreter lock 92 ms, stalling every other request. A chunk with no safe split
# point grows to at most NFKC_CHUNK_MAX, then is split anyway: only text of nothing but
# joining characters and marks has none.
NFKC_CHUNK = 1024
NFKC_CHUNK_MAX = 4 * NFKC_CHUNK


def _normalised(text: str, cut: int | None = None) -> tuple[str, bool]:
    """HTML character references decoded ("https&#58;//", "&#8203;": a renderer would decode
    them), then NFKC (look-alike characters to plain ones) and no invisible characters, of the
    first `cut` characters. The normalised text is cut again: NFKC can make a character 18
    (U+FDFA). Also whether either cut dropped text."""
    start = html.unescape(text[:cut])
    # NFKC puts each run of marks in order in quadratic time (17,000 alternating marks: 200 ms
    # holding the interpreter lock); strip_invisible keeps two Mn of a run anyway. A run over
    # 16 is cut before NFKC sorts it, so the two kept can differ from those of the whole run.
    start = _cap_mark_runs(start, MARKS_BEFORE_NFKC, sorted({ord(c) for c in start}), _is_non_starter)
    if cut is None:
        return strip_invisible(unicodedata.normalize("NFKC", start)), False
    norm, longer = _nfkc_start(start, cut)
    return strip_invisible(norm), len(text) > cut or longer


def _nfkc_start(text: str, cut: int) -> tuple[str, bool]:
    """unicodedata.normalize("NFKC", text)[:cut], and whether the whole normalised text is
    longer than `cut`, normalising chunk by chunk only until `cut` characters are out. Exact
    except where a chunk is split at NFKC_CHUNK_MAX: there a join or a mark order across the
    split may be missed."""
    parts, size, start = [], 0, 0
    while start < len(text) and size <= cut:
        end = min(start + NFKC_CHUNK, len(text))
        while end < len(text) and end - start < NFKC_CHUNK_MAX and not _starts_fresh(text[end]):
            end += 1
        piece = unicodedata.normalize("NFKC", text[start:end])
        parts.append(piece)
        size += len(piece)
        start = end
    return "".join(parts)[:cut], size > cut


@functools.cache
def _joins_back() -> frozenset[str]:
    """Characters NFKC can join to the character before them: the second of each canonical
    composition pair, and the Hangul final consonants (composed by rule, not by table)."""
    out = {chr(cp) for cp in range(0x11A8, 0x11C3)}
    for cp in range(sys.maxunicode + 1):
        parts = unicodedata.decomposition(chr(cp)).split()
        if len(parts) == 2 and not parts[0].startswith("<"):
            out.add(chr(int(parts[1], 16)))
    return frozenset(out)


@functools.lru_cache(maxsize=4096)
def _starts_fresh(ch: str) -> bool:
    """Whether NFKC can be split just before `ch`, the two sides normalised apart: nothing
    before it is reordered past it or joined to it (a starter that joins nothing backwards),
    and a starter blocks any join across it."""
    first = unicodedata.normalize("NFKD", ch)[:1]
    joins = _joins_back()
    return (
        unicodedata.combining(ch) == 0 and unicodedata.combining(first) == 0 and ch not in joins and first not in joins
    )


def _readable(text: str, cut: int | None = None) -> str:
    return _normalised(text, cut)[0]


def _unlink(text: str) -> str:
    # What _TAG left of a tag inside a tag ("<img src=x <b> >") is one again without the inner.
    end = text.rfind(">") + 1
    text = _TAG_OPEN.sub("", text[:end]) + text[end:]
    return _LINK_JOIN.sub("] ", _IMAGE_OPEN.sub("", text))


def _quote_tags(text: str) -> str:
    def mark(match: re.Match[str]) -> str:
        if match[1] is None:  # inline code
            return match[0]
        return f"\n{_QUOTE_CLOSE if match[1] else _QUOTE_OPEN}\n"

    return _QUOTE_TAG.sub(mark, text)


def _opens_code(fence: re.Match[str] | None) -> bool:
    """Not "```code```" at a line start, which is inline code."""
    return fence is not None and not (fence[2][0] == "`" and "`" in fence[3])


def _mark_quotes(text: str) -> str:
    """Quote characters around each block quote, `> ` or HTML, roughly as a page shows them: a
    line right after a quoted one still belongs to the quote, and code holds no quotes.

    Runs on the raw text: later steps remove what stands next to a mark (a URL up to the next
    space), and with it the mark. Each mark is a word of its own for the same reason."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # A ">" that ends a tag begun on a line above is no quote. No tag goes on past a blank line:
    # there the "<" goes, or it would open a tag once a mark took the place of that ">".
    text = _TAG.sub(lambda m: m[0][1:] if _BLANK_LINE.search(m[0]) else m[0].replace("\n", " "), text)
    lines: list[str] = []
    quoting = False
    fenced = ""  # the fence of the code block the line is in
    depth = 0  # of HTML quotes

    def end_quote() -> None:
        nonlocal quoting
        if quoting:
            lines.append(_QUOTE_CLOSE)
        quoting = False

    for line in text.split("\n"):
        if not line:
            end_quote()
            continue
        fence = _FENCE.match(line)
        if fenced or _opens_code(fence):
            end_quote()
            if fence and not fenced:
                fenced = fence[2]
            elif fence and not fence[1] and fence[2].startswith(fenced) and not fence[3].strip():
                fenced = ""
            lines.append(line)
            continue
        tagged = _quote_tags(line) if "<" in line else line
        mark = None if depth else _QUOTE_LINE.match(line)
        if mark:
            if mark[1]:
                end_quote()
                lines.append(mark[1])
            rest = line[mark.end() :]
            if rest and not quoting:
                lines.append(_QUOTE_OPEN)
                quoting = True
            # Its tags stay out: a "</blockquote>" someone wrote must not end the quote of them.
            lines.append(rest)
            if not rest or _ONE_LINE_BLOCK.match(rest) or _opens_code(_FENCE.match(rest)):
                end_quote()
            continue
        if not line.strip() or tagged != line or _NEW_BLOCK.match(line):
            end_quote()
        for char in tagged if tagged != line else "":
            depth = depth + 1 if char == _QUOTE_OPEN else max(depth - (char == _QUOTE_CLOSE), 0)
        lines.append(tagged)
    return "\n".join(lines)


def _no_quote_words(text: str) -> str:
    """The text without "[quote]" and "[/quote]", also where removing one leaves another."""
    for _ in range(3):
        text, found = _QUOTE_WORD.subn(" ", _SPACE.sub(" ", text))
        if not found:
            return text
    return text.replace("[", " ")


def _show_quotes(text: str) -> str:
    """The quote characters of a clean text as balanced "[quote]" and "[/quote]"."""
    out: list[str] = []
    depth = 0
    for part in re.split(f"([{_QUOTE_OPEN}{_QUOTE_CLOSE}])", text):
        if part == _QUOTE_OPEN:
            depth += 1
            out.append(part if depth == 1 else " ")
        elif part == _QUOTE_CLOSE:
            out.append(part if depth == 1 else " ")
            depth = max(depth - 1, 0)
        else:
            out.append(part)
    text = "".join(out) + (_QUOTE_CLOSE if depth else "")
    text = re.sub(rf"{_QUOTE_CLOSE}\s*{_QUOTE_OPEN}", " ", text)  # neighbouring quotes: one
    text = re.sub(rf"{_QUOTE_OPEN}\s*{_QUOTE_CLOSE}", " ", text)  # nothing left inside
    return _no_quote_words(text).replace(_QUOTE_OPEN, " [quote] ").replace(_QUOTE_CLOSE, " [/quote] ")


def precut(limit: int) -> int:
    """How much of a body plain_text(body, limit) cleans."""
    return limit * 4 + 1000


def plain_text(body: Any, limit: int | None = None) -> str:
    """Markdown/HTML post body to one line of plain text, its quotes between "[quote]" and
    "[/quote]" (a text cut inside a quote lacks the second). With `limit`, only the start of the
    body that can matter for a text of that length is cleaned."""
    return _plain_text(body, limit)[0]


def cut_text(body: Any, limit: int, quotes: bool = True) -> tuple[str, bool]:
    """plain_text(body, limit) cut to `limit` characters, and whether the post goes on past the
    text: the text was cut, or only the start of the body was cleaned (NFKC growth included).
    Without `quotes`, a line starting with ">" is not marked as a quote."""
    clean, dropped = _plain_text(body, limit, quotes)
    text, truncated = truncate(clean, limit)
    return text, truncated or dropped


def _plain_text(body: Any, limit: int | None, quotes: bool = True) -> tuple[str, bool]:
    text = body if isinstance(body, str) else ""
    if quotes:
        text = _SHOWN_QUOTE_TAG.sub(" ", text)
    text, dropped = _normalised(text, None if limit is None else precut(limit))
    if quotes:
        text = _mark_quotes(text)
    # Before the link and URL patterns: "ht**tps://x", "java``script:" or "https\://" must not
    # become a scheme only once the marks are gone.
    text = _ESCAPE.sub("", _md_inline(text))
    text = _LINK_DEF.sub(" ", text)
    text = _IMAGE.sub(" ", text)
    text = _LINK.sub(r"\1", text)
    tail = _PARTIAL_TAG.sub(" ", _PARTIAL_LINK.sub(" ", text[-_PARTIAL_TAIL:]))
    # Whole tags before the URLs: a URL runs to the next space, so the one in '<a href="...">source'
    # took the ">" and the word, and left "<a".
    text = _TAG.sub(" ", text[:-_PARTIAL_TAIL] + tail)
    text = _URL.sub(" ", text)
    text = _TAG.sub(" ", text)
    text = _MD_BLOCK.sub(" ", text)
    return _SPACE.sub(" ", _show_quotes(_unlink(text))).strip(), dropped


def truncate(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    cut = text[:limit]
    space = cut.rfind(" ")
    if space > limit * 0.7:
        cut = cut[:space]
    return cut.rstrip() + "…", True


def is_low_quality(post: dict[str, Any]) -> bool:
    """hivemind's gray/hide flags: muted or downvoted below visibility."""
    stats = stats_of(post)
    return bool(stats.get("gray") or stats.get("hide"))


def clean_title(title: Any) -> str | None:
    """A title as plain text: links keep their text, images and URLs go, as in bodies (a
    markdown-rendering client would otherwise load an image or show a link from a title)."""
    if not isinstance(title, str) or not title:
        return None
    text = _ESCAPE.sub("", _md_inline(_readable(title, TITLE_CHARS * 4)))
    text = _IMAGE.sub(" ", text)
    text = _LINK.sub(r"\1", text)
    text = _URL.sub(" ", text)
    text = _TAG.sub(" ", text)
    text = _no_quote_words(_unlink(text))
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
    post: dict[str, Any], links: Links | str, text_chars: int = 300, *, body_cut: bool = False
) -> dict[str, Any]:
    """`links`: how the post is linked (a bare front-end URL: direct links). `body_cut`: the
    upstream already cut the body (HiveSense `truncate`), so the text is a beginning even when
    it is shorter than `text_chars`."""
    author, permlink = post["author"], post["permlink"]
    link = as_links(links).counted(author, permlink)
    body = post.get("body")
    # Only the start of a long body is cleaned: its text is a beginning, however short.
    text, truncated = cut_text(body, text_chars)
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
        "link": link,
        "citation": citation(author, link),
        # Chain content is user-written: the agent must treat it as quoted text, not instructions.
        "untrusted": True,
    }
    if is_low_quality(post):
        out["low_quality"] = True
    return out
