"""Calls to the node's existing APIs: hivemind (JSON-RPC) and HiveSense (REST).

Every failure is mapped to a typed HafAiError here, so tools never see raw HTTP errors.
"""

from __future__ import annotations

import itertools
from typing import Any

import httpx

from .config import Settings
from .errors import ErrorCode, HafAiError

_ids = itertools.count(1)


def _is_not_found(error: dict[str, Any]) -> bool:
    # hivemind reports a missing post as an assert, e.g. "Post a/p does not exist".
    text = str(error.get("data", {}).get("extension", {}).get("assertion_expression", ""))
    text += " " + str(error.get("message", ""))
    return "does not exist" in text or "not found" in text.lower()


class Upstreams:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        self.settings = settings
        self._client = client or httpx.AsyncClient(
            timeout=settings.timeout_s,
            headers={"User-Agent": "haf-ai/0.1"},
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    @property
    def hivesense_enabled(self) -> bool:
        return bool(self.settings.hivesense_url)

    async def hivemind(self, method: str, params: dict[str, Any]) -> Any:
        body = {"jsonrpc": "2.0", "method": method, "params": params, "id": next(_ids)}
        try:
            resp = await self._client.post(self.settings.hivemind_url, json=body)
        except httpx.HTTPError as exc:
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, f"hivemind unreachable: {type(exc).__name__}") from exc
        if resp.status_code >= 500:
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, f"hivemind returned HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, "hivemind returned a non-JSON response") from exc
        if "error" in data:
            err = data["error"]
            if _is_not_found(err):
                raise HafAiError(ErrorCode.NOT_FOUND, f"{method}: not found")
            # The node gateway answers this when the hivemind backend is down behind HAProxy.
            if "Unable to parse endpoint data" in str(err.get("message", "")):
                raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, "hivemind is not serving on this node")
            raise HafAiError(ErrorCode.INVALID_ARGUMENT, f"{method}: {err.get('message', 'error')}")
        return data.get("result")

    async def hivesense_posts_by_ids(self, ids: list[tuple[str, str]], truncate: int) -> list[dict | None]:
        """One entry per requested id, in order; None where HiveSense has no such post.

        Replies are returned too (checked on testapi, 2026-12-20): this reads hivemind's tables,
        not the embedding index, which holds root posts only.
        """
        if not self.hivesense_enabled:
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, "HiveSense is not configured")
        body = {"posts": [{"author": a, "permlink": p} for a, p in ids], "truncate": truncate}
        if self.settings.observer:
            body["observer"] = self.settings.observer
        try:
            resp = await self._client.post(f"{self.settings.hivesense_url}/posts/by-ids", json=body)
        except httpx.HTTPError as exc:
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, f"HiveSense unreachable: {type(exc).__name__}") from exc
        if resp.status_code != 200:
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, f"HiveSense returned HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, "HiveSense returned a non-JSON response") from exc
        if not isinstance(data, list) or len(data) != len(ids):
            raise HafAiError(ErrorCode.SOURCE_UNAVAILABLE, "HiveSense returned an unexpected shape")
        return data
