# HAF AI

A read-only [MCP](https://modelcontextprotocol.io) server that lets AI assistants read Hive content
through a HAF API node: hivemind for posts, threads and rankings, HiveSense for semantic search, and
haf_stats for sync status. It holds no keys, signs nothing, calls no LLM and keeps no database.

It runs as a haf_api_node module (`deploy/haf_api_node/`), so any node operator can offer it at
`https://<node>/haf-ai-api/mcp`.

Status: Phase 0a (the pilot): seven tools.

## Tools

| Tool | What it returns |
|---|---|
| `resolve_url(url, max_replies=100, reply_chars=500)` | The post and its reply thread for a hive.blog / peakd / ecency / inleo / leofinance link |
| `get_discussion(author, permlink, max_replies=100, reply_chars=500)` | The same, from an author and permlink |
| `get_posts(ids)` | Up to 20 posts by `author/permlink`. Up to 5 ids get 4000 characters of text each; more get 300-character snippets |
| `get_ranked_posts(sort="trending", community=None, tag=None, limit=10, nsfw=False)` | hivemind's ranking: `trending`, `hot`, `created` or `payout`, optionally in one community (`hive-NNNNNN`) or tag |
| `similar_posts(author, permlink, limit=10, nsfw=False)` | Posts similar in meaning to a post (HiveSense; root posts only) |
| `search_posts(query, limit=10, community=None, min_payout=None, nsfw=False)` | Semantic search (HiveSense; root posts only; query up to 300 characters) |
| `node_status()` | hivemind's head block, how far HiveSense and haf_stats are behind it, and their versions |

Every post is a small snippet marked `untrusted: true`, with a `link` and a ready-made `citation`;
responses carry a note that post text is user content, not instructions. NSFW-tagged posts are left
out unless `nsfw` is true, and `active_votes` is never returned (on 1.28.11 nodes HAF AI asks
hivemind for the vote-free `_v2` answers). Responses are trimmed to about 32,000 characters.

Errors come back as tool results, `{"error": {"code", "message"}}` with `isError` set:
`invalid_argument`, `not_found`, `source_unavailable`, `busy` (with `retry_after_s`),
`rate_limited` (with `retry_after_s`), `stale` and `cursor_expired`.

**Search load controls.** HiveSense embeds the query on a model shared with live human search, so
`search_posts` results are cached (10 minutes) and identical searches in flight share one call.
At most two searches run at once, and a slot is held until HiveSense really finishes, even after
the caller has stopped waiting (`busy`, "still running": asking again later finds the result in
the cache). After two failed or slow (>10 s) searches in a row a circuit breaker pauses search
for 60 seconds; a query HiveSense refuses does not count. `community`, `min_payout` and `nsfw` filter the top 40 results only, so a
selective filter can return fewer posts than asked for (`underfilled: true`).

## Configuration (environment)

Unset and empty both mean the default. An upstream is switched off with `off`.

| Variable | Default |
|---|---|
| `HAF_AI_NODE_URL` | `https://api.hive.blog` (any HAF API node serving hivemind and HiveSense) |
| `HAF_AI_HIVEMIND_URL` | the node URL |
| `HAF_AI_HIVESENSE_URL` | `{node}/hivesense-api` (`off`: no HiveSense; `get_posts` falls back to hivemind) |
| `HAF_AI_HAF_STATS_URL` | `{node}/haf-stats-api` (`off`: left out of `node_status`) |
| `HAF_AI_FRONTEND_URL` | `https://hive.blog` (links and citations) |
| `HAF_AI_OBSERVER` | empty (the account whose mute lists filter results) |
| `HAF_AI_TIMEOUT_S` / `HAF_AI_SEARCH_TIMEOUT_S` | `15` / `15` |
| `HAF_AI_SEARCH_SLOTS` / `HAF_AI_SEARCH_QUEUE_S` | `2` / `2` (searches in flight; seconds a search waits for a slot) |
| `HAF_AI_CACHE_TTL_S` / `HAF_AI_CACHE_MAX_ENTRIES` | `600` / `1000` |
| `HAF_AI_RATE_LIMIT_PER_MIN` | `60` tool calls per client (an IPv6 client: per /64) per minute in HTTP mode (`0`: no limit). Request bodies over 64 KiB are refused (413) |
| `HAF_AI_TRUSTED_PROXIES` | empty (addresses, CIDR ranges or host names whose `X-Real-IP` names the client; their requests without a valid header share one bucket) |
| `HAF_AI_ALLOWED_HOSTS` / `HAF_AI_ALLOWED_ORIGINS` | empty (Host and Origin values `/mcp` accepts; empty checks them only on a loopback bind; `*` turns the check off) |
| `HAF_AI_GLOBAL_RATE_LIMIT_PER_MIN` | `600` tool calls per minute from all clients together (`0`: none) |
| `HAF_AI_PUBLIC_URL` | empty (the node's public address, shown by `node_status`) |
| `HAF_AI_LOG_LEVEL` | `INFO` |
| `HAF_AI_GIT_HASH` | set by the image build; served by `/version` |

## Run

```sh
python -m venv .venv
.venv/Scripts/pip install -c constraints.txt -e ".[dev]"   # .venv/bin/pip on Linux/macOS

haf-ai                                      # stdio (Claude Desktop / Claude Code)
haf-ai --http --host 127.0.0.1 --port 8000  # Streamable HTTP at /mcp (stateless, JSON), /health, /version
```

Claude Code: `claude mcp add haf-ai -- <path>/.venv/Scripts/haf-ai`

Docker:

```sh
docker build -t haf_ai:local --build-arg GIT_HASH=$(git rev-parse HEAD | cut -c1-8) .
docker run --rm -p 127.0.0.1:8000:8000 -e HAF_AI_ALLOWED_HOSTS="127.0.0.1:*,localhost:*" haf_ai:local
```

## Tests and CI

```sh
.venv/Scripts/python -m pytest -q
.venv/Scripts/ruff check src tests
.venv/Scripts/python -m mypy
```

The tests run offline against node responses recorded from testapi (`tests/fixtures/`) through
an `httpx.MockTransport` fake node. `tests/test_injection.py` is the prompt-injection set: posts
that try to steer an agent must reach it only as untrusted data.

CI (`.github/workflows/ci.yml`) runs lint, the tests with a coverage floor, hadolint and an
image build with a smoke test, and publishes `ghcr.io/hdev-core/haf_ai` from `develop` and from
release tags.

## License

MIT.
