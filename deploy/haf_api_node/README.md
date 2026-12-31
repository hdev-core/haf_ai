# HAF AI as a haf_api_node module

These are the changes that add HAF AI to the HAF API node stack (`haf_api_node`), written to
match how the other apps are wired in. They are kept here until they are proposed to
haf_api_node itself.

`haf_ai.yaml` and `log_rotation/haf_ai.log_rotation.yaml` in this directory are new files. The
other changes are edits to existing haf_api_node files, listed below.

## 1. `compose.yml`: include the module

```yaml
include:
  # ...
  - haf_ai.yaml
```

## 2. HAProxy's connection limit for haf-ai

`haproxy/00-global.cfg` (the default):

```
presetenv HAF_AI_SERVER_MAXCONN 16
```

`haproxy.yaml`, in the haproxy service's `environment:` beside the other `*_SERVER_MAXCONN`
(without it a value set in `.env` never reaches HAProxy):

```yaml
      HAF_AI_SERVER_MAXCONN: "${HAF_AI_SERVER_MAXCONN:-16}"
```

`.env.example`, in the list of HAProxy caps beside `HAF_FYP_ADMIN_SERVER_MAXCONN`:

```
# HAF_AI_SERVER_MAXCONN=16
```

## 3. `haproxy/30-proxies.cfg`: frontend 7021 and its backend

The backend checks `/health` over HTTP, as `haf-fyp-admin` does. It is liveness only: an
upstream being down does not take HAF AI out of rotation.

```
frontend haf-ai-in-7021
  bind *:7021
  option http-server-close
  default_backend haf-ai

backend haf-ai
  balance first
  option httpchk
  http-check connect
  http-check send meth GET uri /health
  http-check expect status 200
  timeout queue "$API_QUEUE_TIMEOUT"
  server-template haf-ai 1 haf-ai:8000 maxconn "$HAF_AI_SERVER_MAXCONN" check
```

## 4. `varnish/default.vcl`: a backend and a pass branch

MCP requests are POSTs and must never be cached or coalesced, so the branch returns `pass`
instead of calling `recv_cachable_post`.

```vcl
backend haf_ai {
    .host = "haproxy";
    .port = "7021";
}

# in vcl_recv, beside the other API branches:
    } elseif (req.url ~ "^/haf-ai-api/") {
        set req.url = regsub(req.url, "^/haf-ai-api/(.*)$", "/\1");
        set req.backend_hint = haf_ai;
        unset req.http.X-Body-Len;
        return (pass);

# in vcl_hash:
    } else if (req.backend_hint == haf_ai) {
        hash_data("haf-ai-api");
```

## 5. `caddy/Caddyfile.tmpl`: the public route

Add the prefix to the `@rest_apis` matcher. From the haf_api_node 1.28.11 release (`ef4a126`)
its handler imports `client_address`, which sets `X-Real-IP {client_ip}` and so replaces any
value the caller sent. HAF AI reads that header for its per-client limits (trusting it only from
HAProxy, see `HAF_AI_TRUSTED_PROXIES` in `haf_ai.yaml`).

```
@rest_apis {
  path /hafah-api/* ... /haf-stats-api/* ... /haf-ai-api/*
}
```

**Check this on the node before enabling the module.** On an older `Caddyfile.tmpl` only haf_fyp's
handler sets the header. Then a caller's own `X-Real-IP` reaches HAF AI, so anyone can claim any
address (several clients from one machine, or a victim's address); without one, every user is
one shared client. On such a node, give HAF AI its own handler, a copy of `@haf_fyp_apis` with
its `header_up X-Real-IP {client_ip}` line, rather than adding it to `@rest_apis`.

```
grep -n -A12 'handle @rest_apis' caddy/Caddyfile.tmpl | grep -E 'client_address|X-Real-IP'
```

## 6. `log_rotation/`: the module's log settings

`log_rotation/haf_ai.log_rotation.yaml` (in this directory: plain `driver: local`, as
`sync_log_rotation.py --fix` writes it), listed in `log_rotation/compose.log_rotation.yml` in
sorted order, just before `haf_base` (haf_api_node's CI runs `sync_log_rotation.py --check`):

```yaml
include:
  # ...
  - log_rotation/haf_ai.log_rotation.yaml
  - log_rotation/haf_base.log_rotation.yaml
```

No `exposed/` file, as for haf_fyp's write API: HAF AI is reached only through Caddy, which
sets the `X-Real-IP` its rate limit reads.

## 7. `.env.example`: the profile and the haf_ai block

In the profile list at the top:

```
# - haf-ai: HAF AI, a read-only MCP server for AI assistants. Not part of `apps` until its
#   image is mirrored; set the HAF_AI_* block below.
```

The block:

```
## haf_ai. Not mirrored to registry.hive.blog yet: set the image and pin a version, a release
## tag or a commit's short SHA (never a moving tag such as develop), e.g.
##   HAF_AI_IMAGE=ghcr.io/hdev-core/haf_ai
##   HAF_AI_VERSION=0a1b2c3d
# HAF_AI_IMAGE=${HIVE_API_NODE_REGISTRY}/haf_ai
# HAF_AI_VERSION=${HIVE_API_NODE_VERSION}
# HAF_AI_OBSERVER=            # account whose mute lists filter results
# HAF_AI_FRONTEND_URL=https://hive.blog
# HAF_AI_RESOLVER_URL=        # https://<site>/haf-ai-api: count citation clicks (README: the citation resolver;
                              # needs Caddy to set X-Real-IP and an image that has the resolver)
# HAF_AI_METRICS=off          # on: usage metrics on the haf_ai_data volume (README: usage metrics)
# HAF_AI_HAF_STATS_URL=http://haproxy:7016   # with the haf-stats profile on
# HAF_AI_HAFBE_URL=http://haproxy:7005       # witnesses, proposals and HBD reports (off: without them)
# HAF_AI_HIVED_URL=http://haproxy:7008       # hived, for the HP value of VESTS and HBD's debt ratio
# HAF_AI_HAFAH_URL=http://haproxy:7003       # HAfAH, for expired_votes and stake_moves (off: without them)
# HAF_AI_RATE_LIMIT_PER_MIN=60
# HAF_AI_SEARCH_RATE_LIMIT_PER_MIN=10
# HAF_AI_BREAKER_CLIENTS=3   # distinct clients with bad searches before search pauses for all
# HAF_AI_ALLOWED_HOSTS=       # a node with several sites: each name, and each name:* (or *)
# HAF_AI_ALLOWED_ORIGINS=     # ... and each https://<name> (Swagger UI's "Try it out")
# HAF_AI_HEALTHCHECK_PORT=    # 7021 once haproxy-healthchecks carries checks/haf_ai.sh
```

With `HAF_AI_RESOLVER_URL` set (the citation resolver, see the main README), HAF AI keeps its
link-signing key and daily click counts on the module's `haf_ai_data` volume, at `/data`. Read
the counts with `docker compose exec haf-ai haf-ai-clicks`. Keep the volume across upgrades (it
is named after `PROJECT_NAME`, so carry `.env` over): a new volume means a new key, and every
link handed out before stops counting. The node's Caddy access log, if on, records each `/go`
request with the reader's address; leave `/haf-ai-api/go/*` out of it to keep that promise.

## 8. `healthchecks/`: the agent check behind the `/status-api` row

`/status-api` and Swagger UI list every container labelled `io.hive.swagger.url`.
`haf_ai.yaml` sets that label to `/haf-ai-api/`, where HAF AI serves its OpenAPI document (the
MCP endpoint, `/health`, `/version`, the citation route `/go` and one example per tool), so it gets a Swagger page and a
status row with no other change. Swagger UI's "Try it out" sends `Origin`, so the node's site
must be in `HAF_AI_ALLOWED_ORIGINS` (the module's default is `https://${PUBLIC_HOSTNAME}`).

The row's health comes from an agent on `haproxy-healthchecks`, at the port in the
`io.hive.healthcheck.port` label: 7021 (HAProxy's haf-ai port, as haf_stats and haf_fyp use
7016 and 7017). Copy `healthchecks/haf_ai.sh` from this directory to
`healthchecks/checks/haf_ai.sh` (mode 755), then:

`healthchecks/Dockerfile`, beside the other checks:

```dockerfile
COPY checks/haf_ai.sh /checks/haf_ai.sh
```

`healthchecks/docker_entrypoint.sh`, after the 7017 line:

```sh
listen 7021 /checks/haf_ai.sh
```

(On an older file without the `listen` helper: `nc -lk -p 7021 -e /checks/haf_ai.sh &`.)

`healthchecks/healthcheck_healthcheck.sh`: add `7021` to the port list and raise the count
from 12 to 13, so a listener that fails to bind marks the container unhealthy.

`haproxy-healthchecks` is pulled from the registry (`haproxy.yaml` has no `build:`), so these
edits reach a node only with an image built from them: upstream's, once this lands there, or one
built on the node and set as that service's image. Until then leave `HAF_AI_HEALTHCHECK_PORT`
empty: the row reads `unknown` (no port, nothing asked). With the image in place set
`HAF_AI_HEALTHCHECK_PORT=7021`; a port no agent answers on reads `unhealthy`.

The script asks `http://haf-ai:8000/health` (`HAF_AI_HEALTH_URL` overrides it) and replies `up`,
or `down #...` with exit 10, as the other checks do. 7021 needs neither HAProxy's loopback agent
relay (`haproxy/30-proxies.cfg`, 27001-27017) nor the `exposed/` range (agent ports published
on the host as 27001-27017): both are for agents HAProxy itself polls, and the haf-ai backend
uses a plain HTTP check.

After a change to the Caddy, Varnish or HAProxy configuration, which `up -d` does not notice:
`docker compose restart caddy varnish haproxy`.

## Upgrading

Replace `haf_ai.yaml` together with the image. A setting that a new version needs reaches the
container only through this file: with an older one, `.env` cannot set it. Bumping only
`HAF_AI_VERSION` to a version with the reports leaves `HAF_AI_HAFBE_URL` and `HAF_AI_HIVED_URL`
unset, so they fall back to paths under `HAF_AI_NODE_URL` (HAProxy's hivemind port, which serves
neither), and `witnesses`, `proposals` and the `hbd` report fail. `node_status` then shows
`haf_block_explorer` as not available. The same goes for `HAF_AI_HAFAH_URL`, `expired_votes`
and `stake_moves`.

## Not added yet

- A line in `scripts/stack_status.sh`.
- The version page (`version-display`) links a commit as `<image.source>/-/commit/<revision>`,
  a GitLab URL shape: with the image's source on GitHub that link does not resolve until the
  app moves to GitLab.
- Prometheus metrics.
