"""Settings, read from HAF_AI_* environment variables (the node's .env naming)."""

from __future__ import annotations

import os
from dataclasses import dataclass


def _env(name: str, default: str) -> str:
    return os.environ.get(f"HAF_AI_{name}", default).strip()


@dataclass(frozen=True)
class Settings:
    # Base URL of the HAF API node; the upstream URLs below default to paths under it.
    node_url: str
    # hivemind is reached as JSON-RPC at the node root (the gateway routes bridge.* to it).
    hivemind_url: str
    # HiveSense REST root; empty disables HiveSense (degraded mode).
    hivesense_url: str
    # Front end used for citation links until the citation resolver exists (plan §3).
    frontend_url: str
    # Account whose mute lists filter results; empty means no observer.
    observer: str
    timeout_s: float

    @classmethod
    def from_env(cls) -> Settings:
        node = _env("NODE_URL", "https://testapi.hivescan.info").rstrip("/")
        return cls(
            node_url=node,
            hivemind_url=_env("HIVEMIND_URL", node).rstrip("/"),
            hivesense_url=_env("HIVESENSE_URL", f"{node}/hivesense-api").rstrip("/"),
            frontend_url=_env("FRONTEND_URL", "https://hive.blog").rstrip("/"),
            observer=_env("OBSERVER", ""),
            timeout_s=float(_env("TIMEOUT_S", "15")),
        )
