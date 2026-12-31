# HAF AI

A read-only [MCP](https://modelcontextprotocol.io) server that lets AI assistants read Hive content
through a HAF API node: hivemind for posts, threads, rankings, accounts and communities, HiveSense for semantic search, and
haf_block_explorer and haf_stats for reports (witnesses, proposals, network activity, HBD). It holds no Hive keys, signs no transactions and calls no LLM. Its only
state, when an operator turns the citation resolver on, is the resolver's link-signing key and
daily click counts (below).

It runs as a haf_api_node module (`deploy/haf_api_node/`), so any node operator can offer it at
`https://<node>/haf-ai-api/mcp`.

Status: Phase 0a (the pilot): fifteen tools.

## Tools

| Tool | What it returns |
|---|---|
| `resolve_url(url, max_replies=100, reply_chars=500, exclude_low_quality=false)` | The post and its reply thread for a hive.blog / peakd / ecency / inleo / leofinance link; a reply link (`#@author/permlink`) opens that reply and its replies, with `thread_post` back to the post, if the post's thread holds it (else the post, with `reply_not_in_thread`) |
| `get_discussion(author, permlink, max_replies=100, reply_chars=500, exclude_low_quality=false)` | The same, from an author and permlink |
| `get_posts(ids)` | Up to 20 posts by `author/permlink`. Up to 5 ids get 4000 characters of text each; more get 300-character snippets |
| `get_ranked_posts(sort="trending", community=None, tag=None, limit=10, nsfw=False)` | hivemind's ranking: `trending`, `hot`, `created` or `payout`, optionally in one community (`hive-NNNNNN`) or tag |
| `get_account_posts(author, limit=10, nsfw=False, sort="posts")` | One account's own newest posts (up to its latest 20), newest first; no replies or reblogs. `sort="comments"`: what it wrote under posts; `sort="replies"`: the answers it received; both with `in_reply_to`, the `author/permlink` answered. `newest_created` dates the newest one even when it is left out as NSFW |
| `get_account(account)` | One account's profile: display name, about, location, reputation, followers, post count, dates. Its own web links are not returned |
| `communities(query=None, community=None, limit=10, nsfw=False)` | Communities whose title or about has every word of `query` (whole words), in hivemind's rank order, or the top ones; with `community` (`hive-NNNNNN`), that one, NSFW or not, with its description, rules and team |
| `similar_posts(author, permlink, limit=10, nsfw=False, sort="relevance")` | Posts similar in meaning to a post (HiveSense; root posts only); `sort="recent"`: newest first |
| `search_posts(query, limit=10, community=None, min_payout=None, nsfw=False, sort="relevance", since=None, until=None)` | Semantic search (HiveSense; root posts only; query up to 300 characters); re-ranked, see [Search ranking](#search-ranking) |
| `witnesses(witness=None, limit=10)` | The witness ranking by votes, or one witness: votes in HP, voters, version, price feed, missed blocks, rank and votes against 7 days ago; for one witness also why its votes changed today and over 7 days, by cause |
| `proposals(status="active", proposal_id=None, creator=None, limit=10)` | Funding proposals, most voted first: HBD asked per day and paid so far, votes in HP, and whether each that has not expired is above the return proposal |
| `network_stats(report, since=None, until=None, granularity=None)` | `active_accounts`, `votes`, `posts` or `hbd` (with its debt ratio now) over time, per `day`, `week` or `month`; see [Reports](#reports) |
| `stake_moves(kind, since=None, until=None, limit=10)` | The largest `matured` power-ups, `power_up`s or `power_down`s over all accounts, with the proxy that votes with the stake and, for `matured`, the witnesses voted for; the last 30 days, today included |
| `expired_votes(since=None, until=None, proxies_only=False, limit=10)` | Accounts whose governance votes or proxy expired (a year without governance activity), largest stake first; at most 40 days |
| `node_status()` | hivemind's head block, how far HiveSense, haf_block_explorer and haf_stats are behind it, and their versions |

Thread replies come depth-first with `parent` and `level`. Replies hivemind grays or hides
(community mutes, downvotes below visibility, and the node's observer mute list if
`HAF_AI_OBSERVER` is set) carry `low_quality: true`. With `exclude_low_quality=true` they are
left out: `max_replies` counts the replies that remain, `low_quality_omitted` counts the ones left
out (`replies_omitted` includes them), and a reply whose parent was left out keeps its real
`parent` and `level` and carries `parent_omitted: true`. The default returns every reply, flagged.

Every post and reply is marked `untrusted: true`, with a `link` and a ready-made `citation`;
responses carry a note that post text is user content, not instructions. What an author quotes
(`> ` or `<blockquote>`) stays marked as `[quote] ... [/quote]`, so it is not credited to them;
those exact marks are removed from what users write. NSFW-tagged posts are left
out unless `nsfw` is true, and `active_votes` is never returned (on 1.28.11 nodes HAF AI asks
hivemind for the vote-free `_v2` answers). Responses are trimmed to about 32,000 characters.

Errors come back as tool results, `{"error": {"code", "message"}}` with `isError` set:
`invalid_argument`, `not_found`, `source_unavailable`, `busy` (with `retry_after_s`),
`rate_limited` (with `retry_after_s`), `stale` and `cursor_expired`.

### Reports

`witnesses`, `proposals`, `network_stats`, `expired_votes` and `stake_moves` return the node's own reports
([reports.py](src/haf_ai/reports.py)), made plain enough to quote: units in the field names (VESTS
become HP at today's rate), each period's first and last day, `partial: true` on a period that is not
over, and a `total` only of what can be added up (unique accounts cannot). `as_of` is the time of the
last block the report covers, and `link` opens the raw report on `HAF_AI_PUBLIC_URL` (none without
it). A range holds at most 40 periods, and an answer is kept for 5 minutes. An older
haf_block_explorer without the vote changes by cause leaves them out.

What would mislead is left out or explained in the result's `note`:

- An expired proposal has no `above_return_proposal`: the node knows only the stake its voters have
  today. `paid_so_far_hbd` says whether it was funded.
- The return proposal shows no amounts: what it is paid goes back to the fund.
- `hbd` gives `debt_now`, computed from hived's answers by the chain's own rule, which leaves out the
  treasury's HBD (haf_block_explorer's `debt_ratio_gross_pct` counts it). Without hived it is null.
- `expired_votes` tells an expired proxy from one its account removed or changed: only an expiry has an
  `expired_account_notification` for the same account in the same block. It finds the blocks with
  haf_block_explorer's block search, reads their operations from HAfAH and the stakes from hived.
- `stake_moves` answers from memory ([stakes.py](src/haf_ai/stakes.py)): HAfAH serves 2,000 blocks a call and
  cannot sort by size. In HTTP mode HAF AI reads the last 31 days when it starts, newest first, two calls at a
  time (about 450 calls; from outside the node the last 7 days took 25 to 43 s and the whole month under 3 minutes), then the new blocks every 5 minutes.
  In stdio mode it starts with the first question and ends half an hour after the last. Until the days asked for
  are read, the answer is `busy`; when HAfAH is over an hour behind, it is `stale`. Moves under 1,000,000 VESTS
  (about 600 HP) are not kept. Every start of the server reads the month again: `HAF_AI_HAFAH_URL=off` is the only
  way to avoid that, and it takes `expired_votes` away too. A power-down that was stopped or replaced is listed but
  not in `total_hp`. The proxies and witnesses are those of today, not of the day of the move.

**Search ranking.** HiveSense returns the closest texts in order, with no score, and its archive
is mostly 2016-2019 posts. `search_posts` and `similar_posts` re-rank what it returns
([ranking.py](src/haf_ai/ranking.py)): the rank position stays the main signal; recency (a
one-year half-life) and reception (votes and payout, each on a capped log scale; none for posts
hivemind grays or hides) reorder posts of similar rank: together they can lift a post up to 2.5
times, so a new, well received post at rank 10 can lead an old, unvoted closest match (the
examples are worked out in ranking.py). No account, community, tag or app is boosted. When fewer than 5 of the 40 closest
posts are from the last year, `search_posts` also asks HiveSense for the closest posts of the
last 90 days (its `from-block`/`to-block` filter) and mixes them in at half weight. The result
then carries `recent_posts_searched_days`. `sort="recent"` lists the same posts newest first.
`since`/`until` search one date range instead, at most 92 days wide, measured up to now (an exact
scan of the range, the same work as the 90-day window). `since` must be before now and before
`until`; `until` alone starts 92 days before now or `until`, whichever is earlier. HiveSense is
asked for whole UTC days, or whole hours for a range under 7 days, so nearby ranges share a cache
entry; posts outside the caller's range are dropped.

**Search load controls.** HiveSense embeds the query on a model shared with live human search, so
`search_posts` is limited in several ways, each answering `busy` or `rate_limited` with
`retry_after_s`. A client is the rate limiter's: an IPv4 address or an IPv6 /64 in HTTP mode,
the one local user in stdio mode.

- Results are cached (10 minutes). An identical search arriving while one runs, or waits for a
  slot, joins it; joining takes no slot and does not count as the joining client's search.
- At most two searches run at once, and each client runs at most one. A slot (and the client's
  turn) is held until HiveSense really finishes, even after the caller stopped waiting (`busy`,
  "still running": asking again later finds the result in the cache). HiveSense retries its
  embedding server for up to about 165 s; HAF AI gives the request 180 s at most.
- A search makes a second request at the same time (the 90-day window), in the same slot, and uses
  it when the first finds too few recent posts. It has its own 10 s timeout and starts only when
  that much of the caller's wait is left (plus a second). So two searches at once are up to four
  requests to HiveSense. Only the first request's time counts toward the 10 s slow limit
  below; a failed second request costs only the recent posts. A node that refuses the date filter
  is not asked for the window again for an hour.
- In HTTP mode, each client may call `search_posts` and `similar_posts` 10 times a minute
  together, within its 60 tool calls a minute;
  all clients together make at most 600 tool calls a minute. The last 20% of those are kept for
  light clients: those whose recent rate of tool calls, refused ones included, is at most 15 a
  minute (a count decaying over a minute; IPv6 clients per /48), whatever the per-client limit.
- A search that failed upstream or took over 10 s counts against the client that started it. A
  query HiveSense refuses (4xx) or a busy HiveSense (429) does not count. After two such searches
  in a row (within two minutes), that client alone is paused for 60 s.
- Search pauses for everyone only when three different clients (`HAF_AI_BREAKER_CLIENTS`, at
  least 2; IPv6 clients count once per /48) had a failed or slow search within two minutes with
  no good search since. Searches started before the last pause or resume count only against
  their own client. Users'
  searches are then refused, and only HAF AI's own probe can resume search:
  - The probe becomes due 60 s after the pause and runs with the next `search_posts` call
    (`node_status` shows `half_open` until then), at most one at a time, in a search slot.
  - It asks what a user search asks, for 5 posts instead of 40, with a fixed query and a random
    suffix, so neither HAF AI's cache nor an edge cache can answer it. The answer must have the
    shape user searches need.
  - A failed, slow or refused probe doubles the wait, up to 10 minutes. A 429 waits again
    without doubling; no free slot retries after 5 s.
  - The wait outlives the pause: a pause within 10 minutes of the last one waits twice as long
    as that one did.

What this still allows:
- **Clients acting together can pause search for everyone.** Three addresses with slow or failed
  searches within two minutes are enough. A dual-stack host, or IPv6 addresses from more than one
  /48, is already several clients. Each pause soon after the last waits twice as long, up to
  10 minutes, so re-pausing it as soon as it resumes gets it paused for longer and longer. The
  attacker needs searches that fail or take over 10 s; with HiveSense healthy that means loading
  it, for example through its public `/hivesense-api`, which slows human search anyway.
- **About a dozen clients can keep both slots busy** with fresh queries while HiveSense is
  healthy (each search takes a second or so). Everyone else then gets `busy`. One slow search
  holds a slot for up to 180 s.
- **The global limit can still be used up.** Ten addresses at 60 calls a minute use the 480 a
  minute busy clients may have; the reserve then serves light clients only. About ten IPv4
  addresses or IPv6 /48s, each staying light (15 calls a minute), can use the reserve too.
- **Many users behind one address are one client.** A hosted MCP platform calling from a few
  egress addresses, or a NAT, shares one search at a time and 10 searches a minute among all its
  users, and one of them can pause the rest for 60 s with two bad searches.
- **Requests from a trusted proxy without a valid `X-Real-IP` share one client.** On a node,
  Caddy must set the header for HAF AI's path (see `deploy/haf_api_node/README.md`); otherwise
  every user is that one client, or, if the header is passed on from the caller, anyone can
  claim any address.
- **With fewer than three active clients** (a quiet node, or stdio mode) search never pauses for
  everyone. A failing HiveSense then gets two bad searches from each client every minute or so.
- **One good search clears the count** of clients with bad searches, so a HiveSense failing only
  some of the time may never pause search for everyone; each client is still paused on its own.
- HAF AI's limits are per replica. Several replicas multiply them; the node's HAProxy budget
  backend remains the limit for all of them.

`community`, `min_payout` and `nsfw` filter the top 40 results only, so a selective filter can
return fewer posts than asked for (`underfilled: true`).

## Configuration (environment)

Unset and empty both mean the default. An upstream is switched off with `off`.

| Variable | Default |
|---|---|
| `HAF_AI_NODE_URL` | `https://api.hive.blog` (any HAF API node serving hivemind and HiveSense) |
| `HAF_AI_HIVEMIND_URL` | the node URL |
| `HAF_AI_HIVESENSE_URL` | `{node}/hivesense-api` (`off`: no HiveSense; `get_posts` falls back to hivemind) |
| `HAF_AI_HAF_STATS_URL` | `{node}/haf-stats-api` (`off`: left out of `node_status`, and `network_stats` has only `hbd`) |
| `HAF_AI_HAFBE_URL` | `{node}/hafbe-api` (`off`: no witnesses, proposals or HBD report) |
| `HAF_AI_HIVED_URL` | the node URL (hived's JSON-RPC, for the HP value of VESTS and HBD's debt ratio; `off`: no witnesses, proposals, expired votes, stake moves or debt ratio) |
| `HAF_AI_HAFAH_URL` | `{node}/hafah-api` (`off`: no expired votes or stake moves) |
| `HAF_AI_FRONTEND_URL` | `https://hive.blog` (links and citations) |
| `HAF_AI_OBSERVER` | empty (the account whose mute lists filter results) |
| `HAF_AI_TIMEOUT_S` / `HAF_AI_SEARCH_TIMEOUT_S` | `15` / `15` |
| `HAF_AI_SEARCH_SLOTS` / `HAF_AI_SEARCH_QUEUE_S` | `2` / `2` (searches in flight; seconds a search waits for a slot) |
| `HAF_AI_CACHE_TTL_S` / `HAF_AI_CACHE_MAX_ENTRIES` | `600` / `200` |
| `HAF_AI_RATE_LIMIT_PER_MIN` | `60` tool calls per client (an IPv6 client: per /64) per minute in HTTP mode (`0`: no limit). Request bodies over 64 KiB are refused (413). A request refused for its Host, Origin or Content-Type (421/403/400) costs no tokens |
| `HAF_AI_TRUSTED_PROXIES` | empty (addresses, CIDR ranges or host names whose `X-Real-IP` names the client; their requests without a valid header share one bucket) |
| `HAF_AI_ALLOWED_HOSTS` / `HAF_AI_ALLOWED_ORIGINS` | empty (Host and Origin values `/mcp` accepts. Host: empty or `*` does not check it. Origin: checked whenever a request carries one, so empty refuses every browser request (agents send none); only a list containing `*` turns it off. On a loopback bind each empty list is replaced by a `localhost` list) |
| `HAF_AI_GLOBAL_RATE_LIMIT_PER_MIN` | `600` tool calls per minute from all clients together (`0`: none) |
| `HAF_AI_SEARCH_RATE_LIMIT_PER_MIN` | `10` `search_posts` and `similar_posts` calls together per client per minute in HTTP mode (`0`: only the general limit) |
| `HAF_AI_BREAKER_CLIENTS` | `3` distinct clients whose searches must fail or be slow before search pauses for everyone |
| `HAF_AI_PUBLIC_URL` | empty (the node's public address, shown by `node_status`) |
| `HAF_AI_RESOLVER_URL` | empty: the citation resolver is off and links go straight to the front end. Set to the address HAF AI is reached at (e.g. `https://<node>/haf-ai-api`) to turn it on (below) |
| `HAF_AI_DATA_DIR` | empty (where the resolver keeps its signing key and click counts, and the usage metrics their store and key; empty or not writable: in memory, unreadable and lost on restart, with keys that change on restart) |
| `HAF_AI_METRICS` | `off`; `on` keeps the usage metrics (below) |
| `HAF_AI_METRICS_IGNORE_UA` | `haf-ai-probe` (comma-separated User-Agent substrings, any case, of requests the metrics leave out: your own probes) |
| `HAF_AI_LOG_LEVEL` | `INFO` |
| `HAF_AI_GIT_HASH` | set by the image build; served by `/version` |

## The citation resolver

Proposal #391 promises 500 citation click-throughs a week, so the clicks have to be seen. With
`HAF_AI_RESOLVER_URL` set, the `link` and `citation` of every post a tool returns (replies in a
thread excepted: they keep direct links, so a thread's size budget is unchanged) become
`<HAF_AI_RESOLVER_URL>/go/@author/permlink?c=<client>&s=<signature>`. That route redirects
(302) to the post on `HAF_AI_FRONTEND_URL`, the only place it ever redirects to: the author and
permlink must have the shapes HAF AI returns, or it answers 404. It counts the click only when
`s` is the signature HAF AI made for that post and client (an HMAC with a key kept in
`HAF_AI_DATA_DIR/resolver.key`), so made-up links and edited `c` values redirect but count
nothing. `resolve_url` accepts these links too.

- **Stored:** per UTC day, client and kind, a count. No address, post or user agent. `c` comes
  from a fixed list (claude-ai, claude-code, cursor, chatgpt, haf-ai-ui, vscode, other), mapped
  from the User-Agent of the tool call that returned the link. HAF AI's own access log leaves
  out `/go` requests; the node's Caddy access log, if turned on, still records them like any
  other request.
- **Reader or automated:** a browser following a link (`Sec-Fetch-Mode: navigate`,
  `Sec-Fetch-Dest: document`, a browser User-Agent not on the automated list, no prefetch)
  counts as a reader; anything else that GETs it (link previews, agents fetching the page,
  scripts) as automated. HEAD is not counted. One reader (an IPv4 address, or an IPv6 /48)
  counts once a day per post and at most 5 times a day in all (automated: 20); past that the
  link still redirects. The per-post memory is kept for the day only, in the process.
- **Reader-days:** each day also stores, per client, how many distinct readers clicked. Reader
  clicks far above reader-days mean a few addresses clicking a lot: read the two together.
- **Still counted wrongly:** headless browsers driven by programs, previewers posing as
  browsers, one person on many addresses, and anyone with a few addresses clicking real links on
  purpose (5 a day each). **Missed:** links copied as text, browsers that strip
  the `Sec-Fetch` headers.
- **Read:** `haf-ai-clicks [--weeks N]` prints the weekly totals (ISO weeks, UTC: `reader`,
  `automated`, `reader_days`, and the same per client) as JSON; in the node's stack, `docker
  compose exec haf-ai haf-ai-clicks`. There is no HTTP endpoint.
- **The volume:** the key and the counts live in `HAF_AI_DATA_DIR`. Losing it (or a directory
  HAF AI cannot write, which it logs) means a new key: every link handed out before stops
  counting, and counts kept in memory are lost on restart and cannot be read.
- **Off again:** unset `HAF_AI_RESOLVER_URL`. Links go straight to the front end, the `/go`
  links already handed out keep redirecting, uncounted, and `resolve_url` no longer takes them
  (the post's front-end link still works).
- **Behind Caddy:** the reader is taken from `X-Real-IP`, as for the rate limit (see
  `deploy/haf_api_node/README.md`). Where Caddy does not set it, every click is one reader (the
  daily caps stop counting early) or, if the caller's header is passed on, one machine can pose
  as many readers.

The resolver lengthens each post's link, which appears twice (`link` and `citation`), by the
difference between the two addresses plus about 30 characters (`/go`, `?c=<client>`,
`&s=<12 characters>`): about 55 on a node such as `https://<node>/haf-ai-api` linking to
`https://hive.blog`.

## Usage metrics

Off unless `HAF_AI_METRICS=on`. Then HAF AI keeps, in `HAF_AI_DATA_DIR/usage.sqlite3`:

- **Calls:** per UTC day, tool, outcome (`ok`, the tool's `error.code`, `protocol_error`,
  `http_<status>`, `cancelled` when the client went away first, `error` for anything else) and
  client tag (as for the resolver, from the User-Agent), a count, for 400 days. Only
  `tools/call` requests count; names other than HAF AI's tools count as `unknown`. Calls to an
  unknown tool, rate-limited ones and HTTP or protocol errors are reported apart as `refused`.
- **Callers and readers:** a caller is the address a served tool call came from (an IPv4
  address or an IPv6 /48), a reader one that followed a counted citation link as a person.
  Refused calls mark no caller. Each is stored only as an HMAC under a key on the volume (`usage.key`), per client
  tag, with the ISO weeks it was seen in, and deleted 13 weeks after it was last seen. With the
  key the 2^32 IPv4 addresses can be tried against a row, so the rows are pseudonymous, not
  anonymous.
- **Nothing else:** no query, post, account name, address or user agent.

claude.ai calls its connectors from a few Anthropic addresses for all its users, so it counts
as one caller (reported with its call volume); the readers who follow its citation links stand
in for its users. Requests from `HAF_AI_METRICS_IGNORE_UA` are left out, as calls and as readers.

Each process keeps at most 200,000 new callers and readers a week and drops usage records
when more than 10,000 writes are waiting; both are logged once.

`haf-ai-usage [--weeks N]` (at most 13; in the node's stack `docker compose exec haf-ai
haf-ai-usage`) prints, per ISO week: calls by client and by tool and outcome, and distinct and
returning (seen in one of the 12 weeks before) callers and readers, overall and per client. There
is no HTTP endpoint. The report reads every kept actor row once per week asked for, so it takes
a few seconds with hundreds of thousands of rows.

With metrics off, HAF AI still deletes rows past these ages from a `usage.sqlite3` left on the
volume, at startup.

## Run

```sh
python -m venv .venv
.venv/Scripts/pip install -c constraints.txt -e ".[dev]"   # .venv/bin/pip on Linux/macOS

haf-ai                                      # stdio (Claude Desktop / Claude Code)
haf-ai --http --host 127.0.0.1 --port 8000  # Streamable HTTP at /mcp (stateless, JSON), /health, /version, /go
```

In HTTP mode `GET /` returns an OpenAPI 3.1 document of the endpoint, built from the tool list
(one example request per tool). haf_api_node's Swagger UI and `/status-api` read it through the
module's `io.hive.swagger.url` label (`deploy/haf_api_node/`, step 8).

Claude Code: `claude mcp add haf-ai -- <path>/.venv/Scripts/haf-ai`

Docker:

```sh
docker build -t haf_ai:local --build-arg GIT_HASH=$(git rev-parse HEAD | cut -c1-8) .
docker run --rm -p 127.0.0.1:8000:8000 -e HAF_AI_ALLOWED_HOSTS="127.0.0.1:*,localhost:*" haf_ai:local
```

The container binds 0.0.0.0, so the loopback lists do not apply: the Host list above keeps
DNS rebinding out, and with no Origin list every browser request gets 403 (agents send no
Origin). A browser client, such as MCP Inspector in direct mode, needs its page's origin:
`-e HAF_AI_ALLOWED_ORIGINS=http://localhost:6274`.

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
