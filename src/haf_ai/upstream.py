"""Calls to the node's existing APIs: hivemind (JSON-RPC), HiveSense (REST) and status endpoints.

Every failure is mapped to a typed HafAiError here, so tools never see raw HTTP errors or
unexpected shapes. Upstream bodies are read with a size cap: on a 1.28.8 node a thread's posts
carry every vote.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import time
from typing import Any

import httpx

from . import __version__
from .config import Settings
from .errors import ErrorCode, HafAiError
from .snippets import strip_invisible

_ids = itertools.count(1)

# Largest upstream body read. A popular post with its votes is about 100 KB; a big thread on a
# node without the `_v2` calls is a few MB.
MAX_RESPONSE_BYTES = 20 * 1024 * 1024
# How long an "unknown method" for the `_v2` calls is trusted before trying them again: a node
# upgraded under the same URL (1.28.8 to 1.28.11) starts serving them.
V2_RETRY_S = 600.0


class UnknownMethod(HafAiError):
    """The node's hivemind has no such method (e.g. a `_v2` call before 1.28.11)."""


def _message(err: Any) -> str:
    """An upstream error message, safe to show: capped, invisible characters removed."""
    text = err.get("message", "") if isinstance(err, dict) else err
    return strip_invisible(" ".join(str(text or "").split()))[:200]


def _assert_text(err: dict[str, Any]) -> str:
    data = err.get("data")
    extension = data.get("extension") if isinstance(data, dict) else None
    expression = extension.get("assertion_expression", "") if isinstance(extension, dict) else ""
    return f"{expression} {err.get('message', '')}"


def _is_post_not_found(err: dict[str, Any]) -> bool:
    # hivemind reports a missing post as an assert: "Post a/p does not exist". An unknown
    # observer account ("Account x does not exist") is a configuration error, not this.
    text = _assert_text(err)
    return "Post " in text and "does not exist" in text


async def _read_json(resp: httpx.Response, source: str) -> Any:
    size = 0
    chunks: list[bytes] = []
    async for chunk in resp.aiter_bytes():
        size += len(chunk)
        if size > MAX_RESPONSE_BYTES:
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, f"{source} returned more than {MAX_RESPONSE_BYTES} bytes")
        chunks.append(chunk)
    try:
        return json.loads(b"".join(chunks))
    except (ValueError, RecursionError) as exc:
        raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, f"{source} returned a non-JSON response") from exc


class Upstreams:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        self.settings = settings
        self._client = client or httpx.AsyncClient(
            timeout=settings.timeout_s,
            headers={"User-Agent": f"haf-ai/{__version__}"},
        )
        # Whether this node's hivemind serves the vote-free `_v2` bridge calls; None until tried.
        self.has_v2: bool | None = None
        self._v2_checked_at = 0.0

    async def aclose(self) -> None:
        await self._client.aclose()

    @property
    def hivesense_enabled(self) -> bool:
        return bool(self.settings.hivesense_url)

    async def _request(
        self, source: str, method: str, url: str, *, timeout_s: float | None = None, **kwargs: Any
    ) -> tuple[int, Any]:
        """Status and parsed JSON body; transport errors and oversized bodies are typed.

        The timeout is a deadline for the whole request: httpx's own applies to each read, so
        a body sent a byte at a time would otherwise hold a search slot indefinitely."""
        timeout = timeout_s if timeout_s is not None else self.settings.timeout_s
        try:
            async with asyncio.timeout(timeout):
                async with self._client.stream(method, url, timeout=timeout, **kwargs) as resp:
                    if resp.status_code == 429:
                        raise HafAiError(ErrorCode.BUSY, f"{source} is rate-limiting this server", retry_after_s=10)
                    if resp.status_code >= 500:
                        raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, f"{source} returned HTTP {resp.status_code}")
                    return resp.status_code, await _read_json(resp, source)
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, f"{source} timed out") from exc
        except httpx.HTTPError as exc:
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, f"{source} unreachable: {type(exc).__name__}") from exc

    async def hivemind(self, method: str, params: dict[str, Any]) -> Any:
        body = {"jsonrpc": "2.0", "method": method, "params": params, "id": next(_ids)}
        status, data = await self._request("hivemind", "POST", self.settings.hivemind_url, json=body)
        if not isinstance(data, dict):
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, "hivemind returned an unexpected shape")
        if data.get("error") is not None:
            err = data["error"] if isinstance(data["error"], dict) else {"message": data["error"]}
            message = str(err.get("message", ""))
            if _is_post_not_found(err):
                raise HafAiError(ErrorCode.NOT_FOUND, f"{method}: not found")
            # The account asked about, by name: the same words about the observer are a
            # configuration error.
            if "account" in params and f"Account {params['account']} does not exist" in _assert_text(err):
                raise HafAiError(ErrorCode.NOT_FOUND, f"no Hive account named {params['account']!r}")
            # The same from get_profile, which names the missing account as a JSON key.
            if "account" in params and f'"{params["account"]}": "account does not exist"' in _assert_text(err):
                raise HafAiError(ErrorCode.NOT_FOUND, f"no Hive account named {params['account']!r}")
            # Callers send only well-formed names, so one hivemind calls invalid does not exist either.
            if method == "bridge.get_community" and any(
                words in _assert_text(err)
                for words in (f"Community {params['name']} does not exist", "community name is not valid")
            ):
                raise HafAiError(ErrorCode.NOT_FOUND, f"no Hive community named {params['name']!r}")
            if "unknown method" in message:
                raise UnknownMethod(ErrorCode.SOURCE_UNAVAILABLE, f"{method}: not served by this node")
            # The node gateway answers this when the hivemind backend is down behind HAProxy.
            if "Unable to parse endpoint data" in message:
                raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, "hivemind is not serving on this node")
            raise HafAiError(ErrorCode.INVALID_ARGUMENT, f"{method}: {_message(err)}")
        if status != 200:
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, f"hivemind returned HTTP {status}")
        return data.get("result")

    async def hivemind_vote_free(self, method: str, params: dict[str, Any]) -> Any:
        """`method`'s `_v2` form where the node serves it (no active_votes), else `method`.

        1.28.8 has no `_v2` calls, 1.28.11 has them (plan Appendix A). An "unknown method" is
        remembered for V2_RETRY_S, then the `_v2` call is tried again.
        """
        if self.has_v2 is False and time.monotonic() - self._v2_checked_at >= V2_RETRY_S:
            self.has_v2 = None
        if self.has_v2 is not False:
            try:
                result = await self.hivemind(f"{method}_v2", params)
                self.has_v2 = True
                return result
            except UnknownMethod:
                self.has_v2 = False
                self._v2_checked_at = time.monotonic()
        return await self.hivemind(method, params)

    async def hivesense_get(self, path: str, params: dict[str, Any], *, timeout_s: float | None = None) -> Any:
        """A GET under the HiveSense root, with its errors mapped to typed ones."""
        if not self.hivesense_enabled:
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, "HiveSense is not configured")
        status, data = await self._request(
            "HiveSense", "GET", f"{self.settings.hivesense_url}{path}", params=params, timeout_s=timeout_s
        )
        if status != 200:
            # PostgREST error object: {"code", "message", ...}. A refused range or an unknown
            # author or post lands here; a 404 without one is a node without the route.
            message = _message(data) if isinstance(data, dict) else ""
            if "does not exist" in message:
                raise HafAiError(ErrorCode.NOT_FOUND, "HiveSense: not found")
            # 400 is a refused argument (a range too wide, a bad query); anything else (404: a
            # node without the route; 401/403: a gateway in front of it) is the node's side.
            if status == 400:
                raise HafAiError(ErrorCode.INVALID_ARGUMENT, f"HiveSense refused the request: {message}")
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, f"HiveSense returned HTTP {status}")
        return data

    async def report(self, app: str, path: str, params: dict[str, Any]) -> Any:
        """A GET of a report of haf_block_explorer ("hafbe-api"), haf_stats ("haf-stats-api") or HAfAH ("hafah-api")."""
        settings = self.settings
        root = {
            "hafbe-api": settings.hafbe_url, "haf-stats-api": settings.haf_stats_url, "hafah-api": settings.hafah_url,
        }[app]
        if not root:
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, f"{app} is not configured")
        status, data = await self._request(app, "GET", f"{root}{path}", params=params)
        if status != 200:
            data = data if isinstance(data, dict) else {}
            message = _message(data)
            # P0001: the app's own refusal. PostgreSQL's (a missing function or table) is the node's side.
            if data.get("code") == "P0001" and "does not exist" in message:
                raise HafAiError(ErrorCode.NOT_FOUND, f"{app}: not found")
            if status == 400:
                raise HafAiError(ErrorCode.INVALID_ARGUMENT, f"{app} refused the request: {message}")
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, f"{app} on this node does not serve this report")
        return data

    async def hived(self, method: str, params: list[Any]) -> Any:
        """The result of one of hived's condenser_api calls."""
        if not self.settings.hived_url:
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, "hived is not configured")
        body = {"jsonrpc": "2.0", "method": f"condenser_api.{method}", "params": params, "id": next(_ids)}
        _, data = await self._request("hived", "POST", self.settings.hived_url, json=body)
        result = data.get("result") if isinstance(data, dict) else None
        if not (result and isinstance(result, (dict, list))):
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, "hived returned an unexpected shape")
        return result

    async def get_json(self, url: str) -> Any:
        """A plain GET of a status endpoint (`/sync-status`, `/version`)."""
        status, data = await self._request("status", "GET", url)
        if status != 200:
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, f"HTTP {status}")
        return data

    async def hivesense_posts_by_ids(self, ids: list[tuple[str, str]], truncate: int) -> list[dict | None]:
        """One entry per requested id, in order; None where HiveSense has no such post.

        Replies are returned too (checked on testapi, 2026-12-20): this reads hivemind's tables,
        not the embedding index, which holds root posts only.
        """
        if not self.hivesense_enabled:
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, "HiveSense is not configured")
        body: dict[str, Any] = {"posts": [{"author": a, "permlink": p} for a, p in ids], "truncate": truncate}
        if self.settings.observer:
            body["observer"] = self.settings.observer
        status, data = await self._request(
            "HiveSense", "POST", f"{self.settings.hivesense_url}/posts/by-ids", json=body
        )
        if status != 200:
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, f"HiveSense returned HTTP {status}")
        if not isinstance(data, list) or len(data) != len(ids):
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, "HiveSense returned an unexpected shape")
        return [row if isinstance(row, dict) else None for row in data]
