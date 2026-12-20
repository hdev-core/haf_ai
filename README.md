# HAF AI

A read-only [MCP](https://modelcontextprotocol.io) server that lets AI assistants read Hive content
through a HAF API node (hivemind + HiveSense). It holds no keys, signs nothing and calls no LLM.

Status: Phase 0a, week 1. Three tools are available.

## Tools

| Tool | What it returns |
|---|---|
| `resolve_url(url, max_replies=100, reply_chars=500)` | The post and its reply thread for a hive.blog / peakd / ecency / inleo / leofinance link |
| `get_discussion(author, permlink, max_replies=100, reply_chars=500)` | The same, from an author and permlink |
| `get_posts(ids)` | Up to 20 posts by `author/permlink`, in input order. Up to 5 ids get 4000 chars of text each; more ids get 300-char snippets |

All tools are read-only and idempotent. Every post is marked `untrusted: true`, and responses carry a
note that post text is user content, not instructions.

Thread responses are trimmed from the end to stay under about 32,000 characters, and replies are capped
at depth 6. Counts of what was left out are reported.

`get_posts` reads HiveSense `/posts/by-ids` first. It fetches anything missing from hivemind
`bridge.get_post`, and falls back to hivemind alone when HiveSense is down. Each post says which `source` it came from.

Errors come back as `{"error": {"code", "message"}}` with `isError` set. The codes are:
`invalid_argument`, `not_found`, `source_unavailable`, `busy`, `rate_limited`, `stale` and `cursor_expired`.

## Configuration (environment)

| Variable | Default |
|---|---|
| `HAF_AI_NODE_URL` | `https://testapi.hivescan.info` |
| `HAF_AI_HIVEMIND_URL` | the node URL |
| `HAF_AI_HIVESENSE_URL` | `{node}/hivesense-api` (empty disables HiveSense) |
| `HAF_AI_FRONTEND_URL` | `https://hive.blog` (used for links and citations) |
| `HAF_AI_OBSERVER` | empty |
| `HAF_AI_TIMEOUT_S` | `15` |

## Run

```sh
python -m venv .venv
.venv/Scripts/pip install -e ".[dev]"      # .venv/bin/pip on Linux/macOS

haf-ai                                     # stdio (Claude Desktop / Claude Code)
haf-ai --http --host 127.0.0.1 --port 8765 # streamable HTTP at /mcp (stateless, JSON responses)
```

Claude Code: `claude mcp add haf-ai -- <path>/.venv/Scripts/haf-ai`

## Tests

```sh
.venv/Scripts/python -m pytest -q
```

The tests run offline against node responses recorded from testapi on 2026-12-20 (`tests/fixtures/`),
through an `httpx.MockTransport` fake node.
