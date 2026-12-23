"""Parsing post links from Hive front ends into (author, permlink).

Covered: hive.blog, peakd.com, ecency.com, inleo.io (and leofinance.io), with or without a
category or community segment before /@author/permlink, plus ecency's and inleo's own path forms.
A link to a reply in a thread (the post's link with #@author/permlink, as hive.blog and peakd
write it) opens that reply.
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

_AT_FORM = re.compile(rf"/@(?P<author>{_ACCOUNT})/(?P<permlink>{_PERMLINK})/?$")
# inleo threads: /threads/view/<author>/<permlink>
_INLEO_THREAD = re.compile(rf"/threads/view/(?P<author>{_ACCOUNT})/(?P<permlink>{_PERMLINK})/?$")
_REPLY_FRAGMENT = re.compile(rf"@(?P<author>{_ACCOUNT})/(?P<permlink>{_PERMLINK})/?")


def parse_post_url(url: str) -> tuple[str, str]:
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
    path = unquote(parsed.path).lower()
    for pattern in (_AT_FORM, _INLEO_THREAD):
        m = pattern.search(path)
        if m:
            reply = _REPLY_FRAGMENT.fullmatch(unquote(parsed.fragment).lower())
            return (reply["author"], reply["permlink"]) if reply else (m["author"], m["permlink"])
    raise HafAiError(ErrorCode.INVALID_ARGUMENT, "no /@author/permlink found in url")
