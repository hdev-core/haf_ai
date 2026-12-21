"""The shapes of Hive names HAF AI accepts, from callers and from upstream results alike."""

from __future__ import annotations

import re

# A Hive account name: 3-16 characters, lowercase letters, digits, dots and dashes.
ACCOUNT = r"[a-z][a-z0-9.-]{1,15}"
# Permlinks as front ends create them. The chain checks only their length, so a post whose
# permlink has another shape (spaces, '?', '#', invisible characters) is left out of results:
# its link could not be trusted.
PERMLINK = r"[a-z0-9][a-z0-9_.-]{0,255}"

# \A and \Z, not ^ and $: `$` also matches before a final newline.
ACCOUNT_RE = re.compile(rf"\A{ACCOUNT}\Z")
PERMLINK_RE = re.compile(rf"\A{PERMLINK}\Z")
COMMUNITY_RE = re.compile(r"\Ahive-[0-9]{1,10}\Z")
TAG_RE = re.compile(r"\A[a-z0-9][a-z0-9-]{0,31}\Z")


def is_post_id(author: object, permlink: object) -> bool:
    return (
        isinstance(author, str)
        and isinstance(permlink, str)
        and bool(ACCOUNT_RE.match(author))
        and bool(PERMLINK_RE.match(permlink))
    )
