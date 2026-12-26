from __future__ import annotations

import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from haf_ai import usage
from haf_ai.usage import CALLER, READER, Usage, UsageStore, outcome, report, week_index
from tests.conftest import ROOT, FakeNode
from tests.test_web import HEADERS, make_client

TODAY = date(2026, 12, 23)  # a Wednesday in 2026-W52


def body(name: str = "get_discussion", arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    args = arguments if arguments is not None else {"author": ROOT[0], "permlink": ROOT[1], "max_replies": 1}
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}


def usage_of(client: Any) -> Usage:
    found = client.app.usage
    assert found is not None
    return found


def calls(u: Usage) -> list[tuple[str, str, str, int]]:
    u.flush()
    return [(tool, result, client, n) for _day, tool, result, client, n in u.store.calls(date(2000, 1, 1))]


def test_outcome_reads_the_reply() -> None:
    ok = {"jsonrpc": "2.0", "id": 1, "result": {"content": [], "structuredContent": {"posts": []}}}
    bad = {"jsonrpc": "2.0", "id": 1, "result": {"isError": True, "structuredContent": {"error": {"code": "busy"}}}}
    odd = {"jsonrpc": "2.0", "id": 1, "result": {"isError": True, "structuredContent": {"error": {"code": "x" * 900}}}}
    assert outcome(200, json.dumps(ok).encode()) == "ok"
    assert outcome(200, json.dumps(bad).encode()) == "busy"
    assert outcome(200, json.dumps(odd).encode()) == "error"  # never a made-up code
    assert outcome(200, json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32602}}).encode()) == "protocol_error"
    assert outcome(200, b"not json") == "protocol_error"
    assert outcome(406, b"") == "http_406"


def test_off_by_default_and_on_with_the_setting(tmp_path: Path) -> None:
    with make_client(FakeNode()) as client:
        assert client.app.usage is None
        assert client.post("/mcp", json=body(), headers=HEADERS).status_code == 200
    with make_client(FakeNode(), metrics=True, data_dir=str(tmp_path)) as client:
        client.post("/mcp", json=body(), headers={**HEADERS, "User-Agent": "Cursor/1.0"})
        assert calls(usage_of(client)) == [("get_discussion", "ok", "cursor", 1)]
    assert (tmp_path / "usage.sqlite3").exists() and (tmp_path / "usage.key").stat().st_size == 32


def test_outcomes_tools_and_what_is_not_counted(tmp_path: Path) -> None:
    with make_client(FakeNode(), metrics=True, data_dir=str(tmp_path)) as client:
        client.post("/mcp", json=body("get_posts", {"ids": ["Not An Id"]}), headers=HEADERS)
        client.post("/mcp", json=body("made_up_tool_" + "x" * 50, {}), headers=HEADERS)
        client.post("/mcp", json=body(), headers={**HEADERS, "User-Agent": "haf-ai-probe/1"})  # ours
        client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=HEADERS)  # not a call
        rows = calls(usage_of(client))
    assert ("get_posts", "invalid_argument", "other", 1) in rows
    assert [(tool, n) for tool, _result, _client, n in rows if tool == "unknown"] == [("unknown", 1)]
    assert sum(n for *_, n in rows) == 2


def test_rate_limited_calls_are_counted_as_such(tmp_path: Path) -> None:
    with make_client(FakeNode(), metrics=True, data_dir=str(tmp_path), rate_limit_per_min=1) as client:
        for _ in range(3):
            client.post("/mcp", json=body(), headers=HEADERS)
        rows = calls(usage_of(client))
    assert ("get_discussion", "ok", "other", 1) in rows and ("get_discussion", "rate_limited", "other", 2) in rows


def test_callers_are_pseudonymous_and_claude_ai_is_one(tmp_path: Path) -> None:
    for peer in ("203.0.113.5", "203.0.113.6", "2001:db8::1", "2001:db8::2"):  # the two IPv6 share a /64
        with make_client(FakeNode(), peer=peer, metrics=True, data_dir=str(tmp_path)) as client:
            client.post("/mcp", json=body(), headers=HEADERS)
            usage_of(client).flush()
    for peer in ("198.51.100.1", "198.51.100.2"):
        with make_client(FakeNode(), peer=peer, metrics=True, data_dir=str(tmp_path)) as client:
            client.post("/mcp", json=body(), headers={**HEADERS, "User-Agent": "Claude-User"})
            usage_of(client).flush()
    store = UsageStore(str(tmp_path), read_only=True)
    actors = store.actors()
    assert len([a for a in actors if a[2] == "other"]) == 3
    assert [a[0] for a in actors if a[2] == "claude-ai"] == [b"claude-ai"]
    raw = (tmp_path / "usage.sqlite3").read_bytes() + (tmp_path / "usage.sqlite3-wal").read_bytes()
    assert b"203.0.113" not in raw and b"2001:db8" not in raw
    week = report(store, 1, datetime.now(UTC).date())[0]
    assert week["callers"]["distinct"] == 4 and week["callers"]["by_client"]["claude-ai"]["distinct"] == 1
    assert week["calls"] == 6 and week["calls_by_client"] == {"other": 4, "claude-ai": 2}


class Clock:
    def __init__(self, day: date) -> None:
        self.day = day

    def __call__(self) -> datetime:
        return datetime(self.day.year, self.day.month, self.day.day, 12, tzinfo=UTC)


def test_weekly_distinct_and_returning(tmp_path: Path) -> None:
    clock = Clock(date(2026, 11, 25))
    u = Usage(str(tmp_path), clock=clock)
    u.call("a", "cursor", "search_posts", "ok")  # W48
    u.reader("r1", "claude-ai")
    clock.day = date(2026, 12, 9)  # W50
    u.call("b", "cursor", "search_posts", "ok")
    clock.day = TODAY  # W52
    u.call("a", "cursor", "search_posts", "ok")  # returning
    u.call("a", "cursor", "get_posts", "busy")
    u.call("c", "vscode", "search_posts", "ok")  # new
    u.reader("r1", "claude-ai")  # returning reader
    u.reader("r2", "claude-ai")
    u.reader("r2", "claude-ai")  # once a week
    u.flush()
    weeks = report(u.store, 5, TODAY)
    assert [w["week"] for w in weeks] == ["2026-W48", "2026-W49", "2026-W50", "2026-W51", "2026-W52"]
    last = weeks[-1]
    assert last["callers"] == {
        "distinct": 2,
        "returning": 1,
        "by_client": {"cursor": {"distinct": 1, "returning": 1}, "vscode": {"distinct": 1, "returning": 0}},
    }
    assert last["readers"]["distinct"] == 2 and last["readers"]["returning"] == 1
    assert last["calls_by_tool"] == {"search_posts": {"ok": 2}, "get_posts": {"busy": 1}}
    assert weeks[0]["callers"]["distinct"] == 1 and weeks[1]["callers"]["distinct"] == 0
    cursor_only = {"cursor": {"distinct": 1, "returning": 0}}
    assert weeks[2]["callers"] == {"distinct": 1, "returning": 0, "by_client": cursor_only}


def test_old_rows_go(tmp_path: Path) -> None:
    clock = Clock(date(2026, 1, 7))
    u = Usage(str(tmp_path), clock=clock)
    u.call("a", "cursor", "search_posts", "ok")
    clock.day = date(2026, 6, 3)  # 21 weeks later: the caller is gone, the call row kept (400 days)
    u.call("b", "cursor", "search_posts", "ok")
    u.flush()
    assert len(u.store.actors()) == 1
    assert len(u.store.calls(date(2000, 1, 1))) == 2
    clock.day = date(2027, 3, 1)  # past 400 days for the first call
    u.call("b", "cursor", "search_posts", "ok")
    u.flush()
    assert [r[0] for r in u.store.calls(date(2000, 1, 1))] == ["2026-06-03", "2027-03-01"]


def test_the_week_mask_shifts() -> None:
    store = UsageStore("")
    w = week_index(TODAY)
    store.seen(b"x", CALLER, "other", w - 3)
    store.seen(b"x", CALLER, "other", w)
    store.seen(b"x", CALLER, "other", w - 1)  # late write for an earlier week
    assert store.actors() == [(b"x", CALLER, "other", w, 0b1011)]
    store.seen(b"x", CALLER, "other", w + 40)  # everything older falls off
    assert store.actors() == [(b"x", CALLER, "other", w + 40, 1)]


def test_weekly_actor_memory_is_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    monkeypatch.setattr(usage, "WEEK_ACTORS_MAX", 3)
    u = Usage("", clock=Clock(TODAY))
    for i in range(6):
        u.call(f"10.0.0.{i}", "cursor", "search_posts", "ok")
    u.flush()
    assert len(u.store.actors()) == 3
    assert len(calls(u)) == 1 and calls(u)[0][3] == 6  # calls are still counted
    assert "new ones are not recorded" in caplog.text


def test_reader_clicks_feed_the_readers(tmp_path: Path) -> None:
    from tests.test_citations import READER_HEADERS, signed

    on = {"metrics": True, "data_dir": str(tmp_path), "resolver_url": "https://node.example/haf-ai-api"}
    with make_client(FakeNode(), **on) as client:
        client.get(signed(tmp_path, client="claude-ai"), headers=READER_HEADERS, follow_redirects=False)
        # An automated click on another post (so the day's dedupe cannot hide it) is no reader.
        other = signed(tmp_path, permlink="another-post", client="cursor")
        client.get(other, headers={"User-Agent": "curl/8"}, follow_redirects=False)
        # Nor is a reader click from an ignored User-Agent (our own probes).
        probe = signed(tmp_path, permlink="third-post", client="vscode")
        client.get(
            probe, headers={**READER_HEADERS, "User-Agent": "Mozilla/5.0 haf-ai-probe/1"}, follow_redirects=False
        )
        u = usage_of(client)
        u.flush()
        actors = u.store.actors()
    assert [(a[1], a[2]) for a in actors] == [(READER, "claude-ai")]


def test_a_failed_write_is_logged(caplog) -> None:
    u = Usage("", clock=Clock(TODAY))
    u.store.close()
    u.call("a", "cursor", "search_posts", "ok")
    u.flush()
    assert "could not store a usage record" in caplog.text


def test_an_unusable_directory_falls_back_to_memory(tmp_path: Path, caplog) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    u = Usage(str(blocker), clock=Clock(TODAY))
    u.call("a", "cursor", "search_posts", "ok")
    assert calls(u) == [("search_posts", "ok", "cursor", 1)]
    assert "counting in memory only" in caplog.text


def test_the_report_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setenv("HAF_AI_DATA_DIR", str(tmp_path))
    with pytest.raises(SystemExit, match="no usage store"):
        usage.main([])
    u = Usage(str(tmp_path))
    u.call("a", "cursor", "search_posts", "ok")
    u.flush()
    usage.main(["--weeks", "2"])
    weeks = json.loads(capsys.readouterr().out)
    assert len(weeks) == 2 and weeks[-1]["calls"] == 1
    with pytest.raises(sqlite3.OperationalError):  # the report cannot write
        UsageStore(str(tmp_path), read_only=True)._db.execute("DELETE FROM calls")


def test_the_tool_list_matches_the_server() -> None:
    import asyncio

    from haf_ai.server import build_server
    from tests.test_web import settings

    tools = asyncio.run(build_server(settings()).list_tools())
    assert {t.name for t in tools} == usage.TOOLS


def test_an_actor_is_written_once_a_week(monkeypatch: pytest.MonkeyPatch) -> None:
    u = Usage("", clock=Clock(TODAY))
    writes: list[tuple[Any, ...]] = []
    monkeypatch.setattr(u.store, "seen", lambda *a: writes.append(a))
    for _ in range(5):
        u.call("a", "cursor", "search_posts", "ok")
        u.reader("a", "cursor")
    u.flush()
    assert len(writes) == 2  # one caller row, one reader row


# --- review round 1 ---------------------------------------------------------------------------


def test_the_settings_turn_metrics_on_only_with_on(monkeypatch: pytest.MonkeyPatch) -> None:
    from haf_ai.config import Settings

    monkeypatch.delenv("HAF_AI_METRICS", raising=False)
    monkeypatch.delenv("HAF_AI_METRICS_IGNORE_UA", raising=False)
    assert Settings.from_env().metrics is False
    assert Settings.from_env().metrics_ignore_ua == ("haf-ai-probe",)
    for value, on in (("on", True), ("ON", True), ("off", False), ("true", False), ("", False)):
        monkeypatch.setenv("HAF_AI_METRICS", value)
        assert Settings.from_env().metrics is on, value
    monkeypatch.setenv("HAF_AI_METRICS_IGNORE_UA", " probe-a , ,probe-b ")
    assert Settings.from_env().metrics_ignore_ua == ("probe-a", "probe-b")


def test_refused_calls_count_apart_and_mark_no_caller() -> None:
    u = Usage("", clock=Clock(TODAY))
    u.call("10.0.0.1", "cursor", "search_posts", "rate_limited")
    u.call("10.0.0.2", "cursor", "made_up", "error")
    u.call("10.0.0.3", "cursor", "search_posts", "protocol_error")
    u.call("10.0.0.4", "cursor", "search_posts", "http_406")
    u.call("10.0.0.5", "cursor", "search_posts", "busy")  # a tool ran: a caller
    u.call("10.0.0.6", "cursor", "search_posts", "cancelled")  # ran until the client hung up
    u.flush()
    assert len(u.store.actors()) == 2
    week = report(u.store, 1, TODAY)[0]
    assert (week["calls"], week["refused"]) == (2, 4) and week["calls_by_client"] == {"cursor": 2}
    assert week["calls_by_tool"]["unknown"] == {"error": 1}


def test_a_flood_of_refused_ipv6_requests_adds_no_callers(tmp_path: Path) -> None:
    on = {
        "metrics": True,
        "data_dir": str(tmp_path),
        "trusted_proxies": ("203.0.113.5",),
        "rate_limit_per_min": 1,
        "global_rate_limit_per_min": 1,
    }
    with make_client(FakeNode(), **on) as client:
        for i in range(40):  # each from its own /64 of one /48
            client.post("/mcp", json=body(), headers={**HEADERS, "X-Real-IP": f"2001:db8:0:{i:x}::1"})
        u = usage_of(client)
        u.flush()
        week = report(u.store, 1, datetime.now(UTC).date())[0]
    assert week["callers"]["distinct"] == 1 and (week["calls"], week["refused"]) == (1, 39)


def test_ipv6_callers_count_per_48() -> None:
    u = Usage("", clock=Clock(TODAY))
    for address in ("2001:db8:0:1::/64", "2001:db8:0:2::/64", "2001:db8:1:1::/64"):
        u.call(address, "cursor", "search_posts", "ok")
    u.flush()
    assert len(u.store.actors()) == 2


def test_returning_looks_at_every_client_of_an_actor() -> None:
    store = UsageStore("")
    w = week_index(TODAY)
    store.seen(b"a", CALLER, "claude-code", w - 1)
    store.seen(b"a", CALLER, "cursor", w)
    store.seen(b"b", CALLER, "cursor", w)
    store.seen(b"b", CALLER, "vscode", w)  # one caller on two clients this week
    week = report(store, 1, TODAY)[0]
    assert week["callers"]["distinct"] == 2 and week["callers"]["returning"] == 1
    assert week["callers"]["by_client"] == {
        "cursor": {"distinct": 2, "returning": 0},
        "vscode": {"distinct": 1, "returning": 0},
    }


def test_returning_means_seen_in_one_of_the_12_weeks_before() -> None:
    store = UsageStore("")
    w = week_index(TODAY)
    store.seen(b"in", CALLER, "cursor", w - 12)
    store.seen(b"in", CALLER, "cursor", w)
    store.seen(b"out", CALLER, "cursor", w - 13)
    store.seen(b"out", CALLER, "cursor", w)
    assert report(store, 1, TODAY)[0]["callers"]["returning"] == 1


def test_a_call_dated_after_today_is_skipped() -> None:
    store = UsageStore("")
    store.add_call(TODAY + timedelta(days=8), "search_posts", "ok", "cursor")
    store.add_call(TODAY, "search_posts", "ok", "cursor")
    assert report(store, 1, TODAY)[0]["calls"] == 1


def test_replies_are_the_same_with_metrics_on(tmp_path: Path) -> None:
    replies = []
    for on in (False, True):
        with make_client(FakeNode(), metrics=on, data_dir=str(tmp_path)) as client:
            resp = client.post("/mcp", json=body(), headers=HEADERS)
            replies.append((resp.status_code, resp.content, {k: v for k, v in resp.headers.items() if k != "date"}))
    assert replies[0] == replies[1]


def test_a_failure_in_counting_never_touches_the_reply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    from haf_ai import web

    def broken(status: int, body: bytes) -> str:
        raise AttributeError("bad reply shape")

    monkeypatch.setattr(web, "outcome", broken)
    with make_client(FakeNode(), metrics=True, data_dir=str(tmp_path)) as client:
        resp = client.post("/mcp", json=body(), headers=HEADERS)
    assert resp.status_code == 200 and resp.json()["result"]["structuredContent"]
    assert "usage counting failed" in caplog.text


def test_a_call_without_a_complete_reply_counts_as_cancelled() -> None:
    import asyncio

    from haf_ai.web import RateLimiter, RateLimitMiddleware

    async def silent_app(scope, receive, send) -> None:  # cancelled on disconnect: nothing sent
        await receive()

    u = Usage("", clock=Clock(TODAY))
    app = RateLimitMiddleware(silent_app, RateLimiter(60), (), usage=u)
    request = json.dumps(body()).encode()
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": [(b"content-type", b"application/json")],
        "client": ("198.51.100.7", 1),
    }
    messages = [{"type": "http.request", "body": request, "more_body": False}, {"type": "http.disconnect"}]

    async def receive():
        return messages.pop(0)

    async def send(message) -> None:
        raise AssertionError("nothing is sent")

    asyncio.run(app(scope, receive, send))
    assert calls(u) == [("get_discussion", "cancelled", "other", 1)] and len(u.store.actors()) == 1


def test_writes_past_the_queue_bound_are_dropped(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    import threading

    monkeypatch.setattr(usage, "MAX_PENDING", 3)
    u = Usage("", clock=Clock(TODAY))
    gate = threading.Event()
    u._writer.submit(gate.wait)  # the writer is stalled
    for _ in range(10):
        u.call("10.0.0.1", "cursor", "search_posts", "ok")
    gate.set()
    u.flush()
    assert u.dropped > 0 and "dropping records" in caplog.text
    u.call("10.0.0.2", "cursor", "search_posts", "ok")  # caught up: counting again
    u.flush()
    assert calls(u)[-1][3] >= 1


def test_metrics_off_still_prunes_a_store_left_on_the_volume(tmp_path: Path) -> None:
    store = UsageStore(str(tmp_path))
    store.seen(b"old", CALLER, "cursor", week_index(date(2026, 1, 7)))
    store.add_call(date(2025, 1, 1), "search_posts", "ok", "cursor")
    store.close()
    usage.prune_kept(str(tmp_path), TODAY)
    store = UsageStore(str(tmp_path), read_only=True)
    assert store.actors() == [] and store.calls(date(2000, 1, 1)) == []


def test_the_report_cli_messages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HAF_AI_DATA_DIR", raising=False)
    with pytest.raises(SystemExit, match="HAF_AI_DATA_DIR is unset"):
        usage.main([])
    monkeypatch.setenv("HAF_AI_DATA_DIR", str(tmp_path))
    with pytest.raises(SystemExit, match="never on, or the directory is not writable"):
        usage.main([])


def test_a_server_with_metrics_off_prunes_at_startup(tmp_path: Path) -> None:
    store = UsageStore(str(tmp_path))
    store.seen(b"old", CALLER, "cursor", week_index(date(2020, 1, 8)))
    store.close()
    with make_client(FakeNode(), data_dir=str(tmp_path)):
        pass
    assert UsageStore(str(tmp_path), read_only=True).actors() == []
