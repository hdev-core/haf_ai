"""Entry point: `haf-ai` (stdio) or `haf-ai --http [--host H] [--port P]` (Streamable HTTP)."""

from __future__ import annotations

import argparse
import logging
from urllib.parse import unquote

from .config import Settings
from .server import build_server
from .web import http_app


class _NoResolverClicks(logging.Filter):
    """Keeps /go requests out of uvicorn's access log: each names the post a reader opened, and
    the resolver promises to store no post (citations.py)."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        path = args[2] if isinstance(args, tuple) and len(args) > 2 else ""
        # uvicorn logs the raw path: /%67o/... reaches the same route.
        return not (isinstance(path, str) and unquote(path).startswith("/go/"))


def main() -> None:
    parser = argparse.ArgumentParser(prog="haf-ai")
    parser.add_argument("--http", action="store_true", help="serve Streamable HTTP at /mcp instead of stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    settings = Settings.from_env()
    # The other HAF apps' Python services log this way, to stdout (docker logs).
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # One line per upstream request is noise at INFO; it stays visible with HAF_AI_LOG_LEVEL=debug.
    if logging.getLogger().level > logging.DEBUG:
        logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").addFilter(_NoResolverClicks())
    server = build_server(settings, collect=args.http)
    if args.http:
        import uvicorn

        # proxy_headers=False: the client address comes only from X-Real-IP sent by the
        # configured trusted proxies (web.py), never from uvicorn trusting X-Forwarded-For.
        uvicorn.run(
            http_app(server, settings, args.host),
            host=args.host,
            port=args.port,
            log_config=None,
            proxy_headers=False,
        )
    else:
        server.run("stdio")


if __name__ == "__main__":
    main()
