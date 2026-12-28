"""hivemind's account and community objects as small, citable, untrusted results.

Their texts (display names, abouts, rules) are written by users, so they are cleaned as post text
is. That removes URLs, though not a bare domain such as example.com/x. A profile's website is not
returned: the only links in a result are the ones this server builds.
"""

from __future__ import annotations

import re
from typing import Any

from .citations import Links, citation
from .ids import ACCOUNT_RE, COMMUNITY_RE
from .snippets import clean_title, cut_text

ABOUT_CHARS = 300
RULES_CHARS = 2000  # a community's description and its rules, each
TEAM_MAX = 30
TEAM_ROLES = ("owner", "admin", "mod")
NUMBER_MAX = 1e15  # above any count or amount on Hive
_DATE = re.compile(r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}\Z")
_LANG = re.compile(r"\A[a-z]{2,3}\Z")


def _number(value: Any) -> int | float | None:
    """A finite number of a plausible size: JSON has no NaN or Infinity."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value if abs(value) < NUMBER_MAX else None


def _date(value: Any) -> str | None:
    """hivemind writes a community's date with a space, every other one with a T."""
    return value.replace(" ", "T") if isinstance(value, str) and _DATE.match(value) else None


def _text(value: Any, limit: int = ABOUT_CHARS) -> str | None:
    """No quote marks: an "about" is shown as plain text, where ">" is only a character."""
    return cut_text(value, limit, quotes=False)[0] or None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def account_view(row: dict[str, Any], links: Links) -> dict[str, Any]:
    """A bridge.get_profile result whose name the caller has checked."""
    name = row["name"]
    profile, stats = _dict(_dict(row.get("metadata")).get("profile")), _dict(row.get("stats"))
    link = links.account(name)
    return {
        "account": name,
        "display_name": clean_title(profile.get("name")),
        "about": _text(profile.get("about")),
        "location": clean_title(profile.get("location")),
        "reputation": _number(row.get("reputation")),
        "followers": _number(stats.get("followers")),
        "following": _number(stats.get("following")),
        "post_count": _number(row.get("post_count")),
        "created": _date(row.get("created")),
        "last_active": _date(row.get("active")),
        "link": link,
        "citation": citation(name, link),
        "untrusted": True,
    }


def is_community(row: Any) -> bool:
    return isinstance(row, dict) and isinstance(row.get("name"), str) and bool(COMMUNITY_RE.match(row["name"]))


def community_view(row: dict[str, Any], links: Links) -> dict[str, Any]:
    """A bridge.list_communities row, or a bridge.get_community result, for which is_community holds."""
    name = row["name"]
    link = links.community(name)
    lang = row.get("lang")
    return {
        "community": name,
        "title": clean_title(row.get("title")),
        "about": _text(row.get("about")),
        "language": lang if isinstance(lang, str) and _LANG.match(lang) else None,
        "subscribers": _number(row.get("subscribers")),
        "active_authors": _number(row.get("num_authors")),
        "pending_posts": _number(row.get("num_pending")),
        "pending_payout": _number(row.get("sum_pending")),
        "nsfw": bool(row.get("is_nsfw")),
        "created": _date(row.get("created_at")),
        "link": link,
        "citation": f"— {name} on Hive: {link}",
        "untrusted": True,
    }


def community_detail(row: dict[str, Any], links: Links) -> dict[str, Any]:
    """community_view with what only bridge.get_community returns."""
    team = row.get("team")
    # [account, role, title]: the titles are free text about people, and are left out.
    members = [
        {"account": m[0], "role": m[1]}
        for m in (team if isinstance(team, list) else [])
        if isinstance(m, list) and len(m) >= 2 and isinstance(m[0], str) and ACCOUNT_RE.match(m[0])
        and m[1] in TEAM_ROLES
    ]
    return {
        **community_view(row, links),
        "description": _text(row.get("description"), RULES_CHARS),
        "rules": _text(row.get("flag_text"), RULES_CHARS),
        "team": members[:TEAM_MAX],
        "team_size": len(members),
    }
