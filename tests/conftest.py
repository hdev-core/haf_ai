from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from haf_ai.config import Settings
from haf_ai.controls import CLIENT
from haf_ai.server import build_server
from haf_ai.upstream import Upstreams

FIXTURES = Path(__file__).parent / "fixtures"
NODE = "https://node.test"
ROOT = ("blocktrades", "haf-api-stack-1-28-8-release-notes-changes-since-1-28-6")
REPLY = ("bilpcoinbpc", "tmozlv")


async def as_client(name: str, awaitable: Any) -> Any:
    """Await `awaitable` as the client `name` (what the HTTP middleware sets per request), in a
    task of its own so that the setting does not leak into the caller."""

    async def inner() -> Any:
        CLIENT.set(name)
        return await awaitable

    return await asyncio.create_task(inner())


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def settings(**overrides: Any) -> Settings:
    base = dict(
        node_url=NODE,
        hivemind_url=NODE,
        hivesense_url=f"{NODE}/hivesense-api",
        frontend_url="https://hive.blog",
        haf_stats_url=f"{NODE}/haf-stats-api",
        hafbe_url=f"{NODE}/hafbe-api",
        hived_url=NODE,
        hafah_url=f"{NODE}/hafah-api",
        observer="",
        timeout_s=5.0,
        search_timeout_s=15.0,  # the default: room for the recent-window search
        search_slots=2,
        search_queue_s=0.2,
        cache_ttl_s=600.0,
        cache_max_entries=100,
        rate_limit_per_min=60,
        trusted_proxies=(),
    )
    base.update(overrides)
    return Settings(**base)


class FakeNode:
    """Serves the recorded testapi responses; behaviour switches simulate outages."""

    def __init__(self) -> None:
        self.discussion = load("get_discussion.json")
        self.root_post = load("get_post.json")
        self.missing = load("get_post_missing.json")
        self.hivesense_rows = {
            (r["author"], r["permlink"]): r for r in load("hivesense_by_ids.json") if r
        }
        self.hivesense_down = False
        # A 200 that is not JSON (an HTML error page from a proxy in front of HiveSense).
        self.hivesense_garbage = False
        # Ids HiveSense should answer null for, to exercise the hivemind fill-in.
        self.hivesense_hide: set[tuple[str, str]] = set()
        # Answer by-ids with exactly this list (wrong rows, a short list...).
        self.by_ids_answer: list[Any] | None = None
        self.hivemind_gateway_down = False
        # Serve the vote-free `_v2` bridge calls, as 1.28.11 does (1.28.8 does not).
        self.has_v2 = False
        self.ranked = load("get_ranked_posts.json")
        self.ranked_v2 = load("get_ranked_posts_v2.json")
        self.account_posts = load("get_account_posts.json")
        self.account_missing = load("get_account_posts_missing.json")
        self.account_comments = load("get_account_comments.json")
        self.account_replies = load("get_account_replies.json")
        self.profile = load("get_profile.json")
        self.profile_missing = load("get_profile_missing.json")
        self.community = load("get_community.json")
        self.community_missing = load("get_community_missing.json")  # hive-999999: no valid name
        self.community_unregistered = load("get_community_unregistered.json")  # hive-300001
        self.communities = load("list_communities.json")
        self.similar = load("hivesense_similar.json")
        self.search = load("hivesense_search.json")
        self.head_state = load("hivemind_db_head_state.json")
        self.status = {
            "/hivesense-api/sync-status": load("hivesense_sync_status.json"),
            "/hivesense-api/version": load("hivesense_version.json"),
            "/haf-stats-api/sync-status": load("haf_stats_sync_status.json"),
            "/haf-stats-api/version": load("haf_stats_version.json"),
            "/hafbe-api/version": "6fe98b7265535657bbb114ec146868f029d744cc",
        }
        self.haf_stats_down = False
        self.hafbe_down = False
        self.hafah_down = False
        self.hived_globals = load("hived_globals.json")
        self.hived_treasury = load("hived_treasury.json")
        self.accounts_asked: list[int] = []
        self.hived_accounts = load("hived_accounts.json")
        self.expired_ops = load("report_expired_ops.json")
        # What /hafah-api/operations serves, by block; a test adds its own (test_stakes.py).
        self.stake_ops: list[dict[str, Any]] = []
        self.spans_asked: list[tuple[int, int]] = []
        self.hived_feed = load("hived_feed.json")
        self.hafbe_delay_s = 0.0
        self.reports = {
            "/hafbe-api/sync-status": load("report_hafbe_sync.json"),
            "/hafbe-api/witnesses": load("report_witnesses.json"),
            "/hafbe-api/witnesses/gtg": load("report_witness.json"),
            "/hafbe-api/proposals": load("report_proposals.json"),
            "/hafbe-api/hbd/status": load("report_hbd.json"),
            "/hafbe-api/block-search": load("report_expired_blocks.json"),
            "/haf-stats-api/network/daily-active-users": load("report_active.json"),
            "/haf-stats-api/network/vote-stats": load("report_votes.json"),
            "/haf-stats-api/network/content-volume": load("report_posts.json"),
        }
        self.return_proposal = load("report_return_proposal.json")
        self.witness_error = (400, load("report_witness_missing.json"))
        self.report_params: dict[str, dict[str, str]] = {}
        # HiveSense search: answer with this HTTP status and PostgREST error message instead.
        self.search_error: tuple[int, str] | None = None
        # Answers to searches with from-block/to-block (None: the same as any search).
        self.ranged_search: list[dict[str, Any]] | None = None
        self.ranged_search_error: tuple[int, dict[str, Any]] | None = None
        self.ranged_search_delay_s = 0.0
        # Seconds the search waits before answering (async: lets tests overlap calls).
        self.search_delay_s = 0.0
        # Per query text (q): its own delay, and queries that fail with a 500.
        self.search_delays: dict[str, float] = {}
        self.failing_queries: set[str] = set()
        self.calls: list[str] = []
        self.search_queries: list[str] = []
        self.raw_search_params: list[dict[str, str]] = []

    async def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET":
            return await self.rest(path, request)
        if path == "/hivesense-api/posts/by-ids":
            self.calls.append("hivesense.by_ids")
            if self.hivesense_down:
                return httpx.Response(503, text="down")
            if self.hivesense_garbage:
                return httpx.Response(200, text="<html>bad gateway</html>")
            if self.by_ids_answer is not None:
                return httpx.Response(200, json=self.by_ids_answer)
            body = json.loads(request.content)
            keys = [(p["author"], p["permlink"]) for p in body["posts"]]
            rows = [None if k in self.hivesense_hide else self.hivesense_rows.get(k) for k in keys]
            return httpx.Response(200, json=rows)

        body = json.loads(request.content)
        method, params = body["method"], body["params"]
        self.calls.append(method)
        if self.hivemind_gateway_down:
            return httpx.Response(
                200,
                json={"error": {"code": -32602, "message": "Unable to parse endpoint data."}, "id": body["id"]},
            )
        if method.endswith("_v2"):
            if not self.has_v2:
                return httpx.Response(
                    200,
                    json={
                        "error": {"code": -32602, "message": f"Assert Exception:unknown method: {method}"},
                        "id": body["id"],
                    },
                )
            method = method[: -len("_v2")]
        if method == "condenser_api.get_dynamic_global_properties":
            return httpx.Response(200, json=self.hived_globals)
        if method == "condenser_api.get_accounts" and params == [["hive.fund"]]:
            return httpx.Response(200, json=self.hived_treasury)
        if method == "condenser_api.get_accounts":
            self.accounts_asked.append(len(params[0]))
            return httpx.Response(200, json={"result": [a for a in self.hived_accounts if a["name"] in params[0]]})
        if method == "condenser_api.get_feed_history":
            return httpx.Response(200, json=self.hived_feed)
        if method == "hive.db_head_state":
            return httpx.Response(200, json=self.head_state)
        if method == "bridge.get_ranked_posts":
            data = self.ranked_v2 if body["method"].endswith("_v2") else self.ranked
            return httpx.Response(200, json=data)
        if method == "bridge.get_account_posts":
            self.account_params = params
            known = params["account"] == "blocktrades"
            rows = {"comments": self.account_comments, "replies": self.account_replies}
            answer = rows.get(params["sort"], self.account_posts)
            return httpx.Response(200, json=answer if known else self.account_missing)
        if method == "bridge.get_profile":
            self.profile_params = params
            known = params["account"] == "blocktrades"
            return httpx.Response(200, json=self.profile if known else self.profile_missing)
        if method == "bridge.get_community":
            answers = {"hive-139531": self.community, "hive-999999": self.community_missing}
            return httpx.Response(200, json=answers.get(params["name"], self.community_unregistered))
        if method == "bridge.list_communities":
            self.communities_params = params
            return httpx.Response(200, json=self.communities)
        key = (params["author"], params["permlink"])
        if method == "bridge.get_discussion":
            if key == ROOT:
                return httpx.Response(200, json=self.discussion)
            return httpx.Response(200, json=self.missing)
        if method == "bridge.get_post":
            if key == ROOT:
                return httpx.Response(200, json=self.root_post)
            post = self.discussion["result"].get(f"{key[0]}/{key[1]}")
            if post:
                return httpx.Response(200, json={"jsonrpc": "2.0", "result": post, "id": body["id"]})
            return httpx.Response(200, json=self.missing)
        return httpx.Response(200, json={"error": {"message": f"unknown method {method}"}, "id": body["id"]})

    async def rest(self, path: str, request: httpx.Request) -> httpx.Response:
        self.calls.append(f"GET {path}")
        if path.startswith("/hivesense-api") and self.hivesense_down:
            return httpx.Response(503, text="down")
        if path.startswith("/haf-stats-api") and self.haf_stats_down:
            return httpx.Response(503, text="down")
        if path.startswith("/hafbe-api") and self.hafbe_down:
            return httpx.Response(503, text="down")
        if path.startswith("/hafbe-api") and self.hafbe_delay_s:
            await asyncio.sleep(self.hafbe_delay_s)
        if path in self.status:
            return httpx.Response(200, json=self.status[path])
        if path in self.reports:
            asked = dict(request.url.params)
            if path == "/hafbe-api/proposals" and "proposal-ids" in asked:
                if asked["proposal-ids"] == "0":
                    return httpx.Response(200, json=self.return_proposal)
                rows = [r for r in self.reports[path]["proposals"] if str(r["proposal_id"]) == asked["proposal-ids"]]
                return httpx.Response(200, json={"total_proposals": len(rows), "total_pages": 1, "proposals": rows})
            self.report_params[path] = asked
            answer = self.reports[path]
            return httpx.Response(200, json=answer[::-1] if asked.get("direction") == "asc" and isinstance(answer, list)
                                  else answer)
        if path.startswith("/hafah-api") and self.hafah_down:
            await asyncio.sleep(0.01)  # as a real call: others get their turn
            return httpx.Response(503, text="down")
        if path == "/hafah-api/operations":
            asked = dict(request.url.params)
            first, last, size = int(asked["from-block"]), int(asked["to-block"]), int(asked["page-size"])
            assert last - first < 2000, "HAfAH refuses more"
            begin = int(asked.get("operation-begin", 0))
            if not begin:
                self.spans_asked.append((first, last))
            numbers = {"withdraw_vesting_operation": "4", "delayed_voting_operation": "70",
                       "transfer_to_vesting_completed_operation": "77"}
            types = asked["operation-types"].split(",")
            rows = [o for o in self.stake_ops if first <= o["block"] <= last and int(o["operation_id"]) >= begin
                    and numbers.get(o["op"]["type"], types[0]) in types]  # another: its number has moved
            following = rows[size]["operation_id"] if len(rows) > size else "0"
            return httpx.Response(200, json={"ops": rows[:size], "next_operation_begin": following})
        if path.startswith("/hafah-api/blocks/"):
            return httpx.Response(200, json=self.expired_ops[path.split("/")[3]])
        if path.startswith("/hafbe-api/witnesses/"):
            return httpx.Response(self.witness_error[0], json=self.witness_error[1])
        if path == "/hivesense-api/posts/search":
            self.search_queries.append(request.url.params.get("q", ""))
            self.raw_search_params.append(dict(request.url.params))
            q = request.url.params.get("q", "")
            delay = self.search_delays.get(q, self.search_delay_s)
            if delay:
                await asyncio.sleep(delay)
            if q in self.failing_queries:
                return httpx.Response(500, json={"code": "XX000", "message": "embedding server error"})
            if self.search_error:
                status, message = self.search_error
                return httpx.Response(status, json={"code": "P0001", "message": message})
            if "from-block" in request.url.params or "to-block" in request.url.params:
                if self.ranged_search_delay_s:
                    await asyncio.sleep(self.ranged_search_delay_s)
                if self.ranged_search_error:
                    status, body = self.ranged_search_error
                    return httpx.Response(status, json=body)
                if self.ranged_search is not None:
                    return httpx.Response(200, json=self.ranged_search)
            return httpx.Response(200, json=self.search)
        if path.endswith("/similar"):
            if path == f"/hivesense-api/posts/{ROOT[0]}/{ROOT[1]}/similar":
                return httpx.Response(200, json=self.similar)
            return httpx.Response(400, json={"code": "P0001", "message": "Post does not exist"})
        return httpx.Response(404, json={"message": "not found"})


@pytest.fixture
def node() -> FakeNode:
    return FakeNode()


@pytest.fixture
def make_server(node: FakeNode) -> Callable[..., Any]:
    def _make(**overrides: Any):
        s = settings(**overrides)
        client = httpx.AsyncClient(transport=httpx.MockTransport(node.handler))
        return build_server(s, Upstreams(s, client))

    return _make


@pytest.fixture
def no_recent_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """One HiveSense call per search: the recent-window search never runs."""
    from haf_ai import server

    monkeypatch.setattr(server, "RECENT_TIMEOUT_S", float("inf"))
