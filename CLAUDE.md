# CLAUDE.md

Guidance for working on HAF AI.

## Project Overview

HAF AI is a read-only MCP server (https://modelcontextprotocol.io) that gives AI assistants citable
access to Hive content through the APIs a HAF API node already serves: hivemind (`bridge.*`
JSON-RPC), HiveSense (semantic search, REST), haf_block_explorer, haf_stats and HAfAH (reports). It holds no keys, signs
nothing, calls no LLM and keeps no database. It ships as a haf_api_node module (`haf_ai.yaml`), one
stateless container like drone.

The plan, with phases, tools, budgets and the safety model, is kept outside this repo
(`haf-ai-plan.md`, v4.4). Phase 0a is this code.

## Tech Stack

- Python 3.14 in the image (3.11+ supported); the official MCP SDK v2 (`mcp>=2.4,<3`: the server
  class is `mcp.server.mcpserver.MCPServer`), httpx, Starlette and uvicorn for HTTP mode.
- Tests: pytest with pytest-asyncio, offline, against recorded node responses.
- Lint: ruff 0.15.12 and mypy 2.4.0, pinned as in haf_fyp's CI.

## Directory Structure

```
src/haf_ai/
  __main__.py   entry point: stdio, or --http (Streamable HTTP at /mcp)
  server.py     the MCP server and its fifteen tools
  upstream.py   hivemind / HiveSense / status calls; every failure mapped to a typed error
  controls.py   search load controls: TTL cache, circuit breaker, in-flight budget, SearchRunner
  web.py        HTTP mode: /health, /version, body cap, per-client rate limit, Host/Origin allow-lists
  ids.py        account/permlink/community/tag shapes, for arguments and upstream results alike
  snippets.py   post objects -> small untrusted snippets (no active_votes, no invisible chars)
  profiles.py   account and community objects -> small untrusted results
  reports.py    haf_block_explorer / haf_stats reports -> plain units, partial periods marked
  stakes.py     large stake moves of the last month, collected in the background from HAfAH
  threads.py    get_discussion map -> bounded, ordered thread
  urls.py       front-end links -> (author, permlink)
  errors.py     ErrorCode and the tool-result error shape
  config.py     Settings from HAF_AI_* environment variables
tests/          pytest; fixtures/ are responses recorded from testapi
deploy/haf_api_node/  the module file and the edits to haf_api_node's routing
Dockerfile      the image (python:3.14-slim, uid 10001)
.github/workflows/ci.yml  lint, tests, hadolint, image build and publish
```

## Development Commands

```sh
python -m venv .venv
.venv/Scripts/pip install -c constraints.txt -e ".[dev]"     # .venv/bin on Linux
.venv/Scripts/python -m pytest -q
.venv/Scripts/ruff check src tests
.venv/Scripts/python -m mypy
docker build -t haf_ai:local --build-arg GIT_HASH=$(git rev-parse HEAD | cut -c1-8) .
```

On Windows, the compiled mypy wheel can be blocked by Application Control: install it from source
with `MYPY_USE_MYPYC=0 pip install --no-binary mypy mypy==2.4.0`.

## Configuration

`HAF_AI_*` environment variables (`config.py`). Unset and empty both mean the default, as in the
other HAF apps; an upstream is switched off with the value `off`. See README.md for the list.

## Coding Conventions

- **Tools are read-only.** Every tool carries the read-only annotations and returns a
  `CallToolResult` explicitly (`ok_result` or `HafAiError.to_result()`): a `CallToolResult` cannot
  be part of a `Union` return annotation in SDK 2.4.
- **Errors are tool results**, `{"error": {"code", "message"[, "retry_after_s"]}}` with `isError`,
  never protocol errors or HTTP 5xx. Map every upstream failure in `upstream.py`.
- **Chain content is untrusted.** It appears only in per-post fields of results marked
  `untrusted: true`, never in tool descriptions, the server instructions or error messages.
  `tests/test_injection.py` holds this; extend it when a new tool returns post text.
- **A report must be safe to quote as it stands:** the unit in the field name, `as_of`, `partial` on a
  period that is not over, a `total` only of additive columns. The raw APIs give none of that. Leave out a figure that
  misleads without its context (README: Reports). Ask Hive knows a report by its `report` and `title`.
- **Budgets:** results are trimmed to about 32,000 serialised characters; list tools return
  at most 20 snippets.
- **Upstream ids are checked too.** A post goes into a result only if `snippets.is_usable` holds:
  its author and permlink match `ids.py`, so every `link` is safe to show. Anchor patterns with
  `\A`/`\Z`, never `^`/`$` (`$` matches before a final newline).
- **Cleaning post text must stay linear.** Every pattern applied to a body bounds its variable
  parts and excludes the delimiters around them; `tests/test_hardening.py` times hostile bodies.
  Clean only what is shown (threads clean replies until the budget is full, no further).
- **Search goes through `SearchRunner`**: the breaker judges upstream failures only
  (`source_unavailable`), never a refused query, a 429 or a cancelled caller. Outcomes are
  charged to the client that started the search (`controls.CLIENT`, set per request by the HTTP
  middleware). One client can only pause itself: pausing everyone needs `breaker_clients`
  distinct clients (at least 2), and only the probe resumes search, never a user's query. Every
  probe outcome sets a time before the next probe: never let a probe be retried at once.
- **hivemind `_v2` calls** (no `active_votes`) exist from 1.28.11; use
  `Upstreams.hivemind_vote_free`, which falls back to the plain call on an older node.
- `return` is not allowed inside `except*`: re-raise there and catch outside.
- HiveSense `POST /posts/by-ids` takes `truncate` in the body; as a query parameter it fails.
- Line endings are LF (`.gitattributes`).

## CI/CD Notes

- GitHub Actions (`.github/workflows/ci.yml`): `python-lint`, `python-tests` (coverage floor 80%),
  `hadolint`, then `docker-build`, which smoke-tests the image and pushes
  `ghcr.io/hdev-core/haf_ai:<short sha>` plus `:develop` from `develop`, or `:<tag>` for a tag.
- Release tags are bare stack versions (`1.28.11`, not `v1.28.11`), as haf_api_node resolves them.
- No push to any remote without the maintainer's approval; no AI attribution lines in commits.
