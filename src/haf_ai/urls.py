"""Parsing post links from Hive front ends into (author, permlink).

Covered: hive.blog, peakd.com, ecency.com, inleo.io (and leofinance.io), with or without a
category or community segment before /@author/permlink, plus ecency's and inleo's own path forms.
A link to a reply in a thread (the post's link with #@author/permlink, as hive.blog and ecency
write it) names that reply as well; the caller opens it only if it is in the linked post's thread.
Only ASCII letters match: lowercasing a look-alike ("\u212a", the Kelvin sign, lowercases to "k")
must not turn it into a valid name.
"""

from __future__ import annotations

import re
from urllib.parse import unquote, urlparse

from .errors import ErrorCode, HafAiError

KNOWN_HOSTS = {
    "hive.blog",
    "peakd.com",
    "ecency.com",
    "inleo.io",
    "leofinance.io",
}

# A Hive account name: 3-16 chars, lowercase letters, digits, dots and dashes.
_ACCOUNT = r"[a-z][a-z0-9.-]{1,15}"
# Permlinks are at most 256 chars of lowercase letters, digits and dashes (old ones may hold more).
_PERMLINK = r"[a-z0-9][a-z0-9_.%-]{0,255}"

_CASELESS = re.I | re.A
_AT_FORM = re.compile(rf"/@(?P<author>{_ACCOUNT})/(?P<permlink>{_PERMLINK})/?$", _CASELESS)
# inleo threads: /threads/view/<author>/<permlink>
_INLEO_THREAD = re.compile(rf"/threads/view/(?P<author>{_ACCOUNT})/(?P<permlink>{_PERMLINK})/?$", _CASELESS)
_REPLY_FRAGMENT = re.compile(rf"@(?P<author>{_ACCOUNT})/(?P<permlink>{_PERMLINK})/?", _CASELESS)

PostId = tuple[str, str]


def parse_post_url(url: str) -> tuple[PostId, PostId | None]:
    """(the post in the link's path, the reply its #@author/permlink fragment names, or None)."""
    raw = (url or "").strip()
    if not raw:
        raise HafAiError(ErrorCode.INVALID_ARGUMENT, "url is empty")
    if len(raw) > 2048:
        raise HafAiError(ErrorCode.INVALID_ARGUMENT, "url is too long")
    if "://" not in raw:
        raw = "https://" + raw
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host not in KNOWN_HOSTS:
        raise HafAiError(
            ErrorCode.INVALID_ARGUMENT,
            f"unsupported host {host!r}; supported: {', '.join(sorted(KNOWN_HOSTS))}",
        )
    path = unquote(parsed.path)
    for pattern in (_AT_FORM, _INLEO_THREAD):
        m = pattern.search(path)
        if m:
            reply = _REPLY_FRAGMENT.fullmatch(unquote(parsed.fragment))
            named = (reply["author"].lower(), reply["permlink"].lower()) if reply else None
            return (m["author"].lower(), m["permlink"].lower()), named
    raise HafAiError(ErrorCode.INVALID_ARGUMENT, "no /@author/permlink found in url")
