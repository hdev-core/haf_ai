"""The typed error model (plan Appendix B).

Errors reach the agent as tool results with is_error set and a machine-readable code,
never as protocol errors or HTTP 5xx, so the model can read them and adjust.
"""

from __future__ import annotations

import json
from enum import StrEnum
from typing import Any

from mcp.types import CallToolResult, TextContent


class ErrorCode(StrEnum):
    BUSY = "busy"
    RATE_LIMITED = "rate_limited"
    SOURCE_UNAVAILABLE = "source_unavailable"
    STALE = "stale"
    INVALID_ARGUMENT = "invalid_argument"
    NOT_FOUND = "not_found"
    CURSOR_EXPIRED = "cursor_expired"


def ok_result(payload: dict[str, Any]) -> CallToolResult:
    """A successful tool result: the payload as structured content plus the same JSON as text."""
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
        structured_content=payload,
    )


class HafAiError(Exception):
    def __init__(self, code: ErrorCode, message: str, *, retry_after_s: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after_s = retry_after_s

    def to_payload(self) -> dict[str, Any]:
        err: dict[str, Any] = {"code": str(self.code), "message": self.message}
        if self.retry_after_s is not None:
            err["retry_after_s"] = self.retry_after_s
        return {"error": err}

    def to_result(self) -> CallToolResult:
        return CallToolResult(
            content=[TextContent(type="text", text=f"{self.code}: {self.message}")],
            structured_content=self.to_payload(),
            is_error=True,
        )
