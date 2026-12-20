"""Entry point: `python -m haf_ai` (stdio) or `python -m haf_ai --http [--host H] [--port P]`."""

from __future__ import annotations

import argparse

from .config import Settings
from .server import build_server


def main() -> None:
    parser = argparse.ArgumentParser(prog="haf-ai")
    parser.add_argument("--http", action="store_true", help="serve Streamable HTTP instead of stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    server = build_server(Settings.from_env())
    if args.http:
        # Stateless with plain JSON responses: no sessions, no SSE (plan Appendix C).
        server.run(
            "streamable-http",
            host=args.host,
            port=args.port,
            stateless_http=True,
            json_response=True,
        )
    else:
        server.run("stdio")


if __name__ == "__main__":
    main()
