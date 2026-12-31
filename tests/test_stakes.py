"""stake_moves: the largest power-ups and power-downs, collected in the background."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from mcp import Client

from haf_ai import server, stakes
from haf_ai.errors import HafAiError

from .test_reports import PUBLIC
from .test_tools import payload

NOW = datetime(2026, 12, 31, 12, 50, 0, tzinfo=UTC)
HEAD = 113_005_300
VESTS_PER_HP = 354450226434.521223 / 221945096.426 * 1e6
TIP = HEAD - stakes.TIP_BLOCKS


def when(block: int) -> str:
    return (NOW.replace(tzinfo=None) - timedelta(seconds=3 * (HEAD - block))).isoformat()


def op(block: int, kind: str, **value: Any) -> dict[str, Any]:
    return {"op": {"type": f"{kind}_operation", "value": value}, "block": block, "timestamp": when(block),
            "operation_id": str(block * 1000)}


def vests(hp: float) -> dict[str, Any]:
    return {"nai": "@@000000037", "amount": str(round(hp * VESTS_PER_HP)), "precision": 6}


def matured(block: int, voter: str, hp: float) -> dict[str, Any]:
    return op(block, "delayed_voting", voter=voter, votes=int(vests(hp)["amount"]))


def power_up(block: int, to: str, hp: float, sender: str = "") -> dict[str, Any]:
    return op(block, "transfer_to_vesting_completed", to_account=to, from_account=sender or to,
              hive_vested={"nai": "@@000000021", "amount": str(round(hp * 1000)), "precision": 3},
              vesting_shares_received=vests(hp))


def power_down(block: int, account: str, hp: float) -> dict[str, Any]:
    return op(block, "withdraw_vesting", account=account, vesting_shares=vests(hp))


@pytest.fixture(autouse=True)
def chain(monkeypatch: pytest.MonkeyPatch, node) -> None:
    monkeypatch.setattr(server, "_now", lambda: NOW)
    node.status["/hafah-api/sync-status"] = {"last_block_num": HEAD, "last_block_time": when(HEAD)}
    # name: HP, proxy, witnesses voted for
    people = {"honey-swap": (5_000_000, "aggroed", []), "aggroed": (40_000, "", ["ocd-witness", "yabapmatt"]),
              "schlees": (160_000, "", ["gtg"]), "bob": (70_000, "carol", []), "carol": (30_000, "honey-swap", [])}
    node.hived_accounts = [
        {"name": n, "vesting_shares": f"{hp * VESTS_PER_HP / 1e6:.6f} VESTS", "proxy": p, "witness_votes": w}
        for n, (hp, p, w) in people.items()
    ]
    # Something in every span, as on the chain: the times tell how far back the reading went.
    node.stake_ops = [matured(b, "bob", 1) for b in range(HEAD - 34 * 28_800, HEAD, 500)]


def add(node: Any, *rows: dict[str, Any]) -> None:
    node.stake_ops = sorted([*node.stake_ops, *rows], key=lambda o: int(o["operation_id"]))


async def ask(srv: Any, **arguments: Any) -> dict[str, Any]:
    """The answer once the days asked for are collected, or the first error but `busy`."""
    async with Client(srv) as client:
        for _ in range(500):
            out: dict[str, Any] = payload(await client.call_tool("stake_moves", arguments))
            if out.get("error", {}).get("code") != "busy":
                return out
            await asyncio.sleep(0.01)
    raise AssertionError("still busy")


async def test_the_largest_matured_power_up_and_whose_votes_it_adds_to(make_server, node) -> None:
    add(node, matured(HEAD - 13_000, "honey-swap", 200_516), matured(HEAD - 80_000, "schlees", 132_371),
        matured(HEAD - 90_000, "carol", 500), power_up(HEAD - 70_000, "carol", 900_000),
        matured(HEAD - 9 * 28_800, "carol", 118_758))
    out = await ask(make_server(public_url=PUBLIC), kind="matured", limit=1)
    assert out["largest"] == [{
        "account": "honey-swap", "at": f"{when(HEAD - 13_000)}Z", "hp": 200_516, "own_hp_now": 5_000_000,
        "votes_through_proxy_now": "aggroed", "witnesses_voted_now": ["ocd-witness", "yabapmatt"],
    }]
    assert out["partial"] is True  # the 31st is not over
    assert (out["moves"], out["total_hp"]) == (2, 332_887)  # neither the small one nor the one 9 days ago
    assert (out["report"], out["from"], out["to"]) == ("stake_moves", "2026-12-25", "2026-12-31")
    assert out["title"] == "Largest Hive power-ups that matured, 2026-12-25 to 2026-12-31"
    assert out["link"] == f"{PUBLIC}/hafah-api/blocks/{HEAD - 13_000}/operations"
    assert out["as_of"] == f"{when(TIP)}Z"
    srv = make_server()
    month = await ask(srv, kind="matured", since="2026-12-02")
    # carol votes through honey-swap, which votes through aggroed; schlees votes itself.
    assert [(r["account"], r["votes_through_proxy_now"], r["witnesses_voted_now"]) for r in month["largest"]] == [
        ("honey-swap", "aggroed", ["ocd-witness", "yabapmatt"]), ("schlees", None, ["gtg"]),
        ("carol", "aggroed", ["ocd-witness", "yabapmatt"])]
    for said in ("The HP itself is not new", "only since `at`", "less what the account powered down since",
                 "today votes for", "only the first 10 are listed", "are not counted"):
        assert said in month["note"]
    past = await ask(srv, kind="matured", until="2026-12-30")
    assert [r["account"] for r in past["largest"]] == ["schlees"] and "partial" not in past
    # `until` alone, so early that its seven days begin before what is kept.
    assert (await ask(srv, kind="matured", until="2026-12-04"))["from"] == "2026-12-02"


async def test_a_power_up_names_another_who_paid(make_server, node) -> None:
    add(node, power_up(HEAD - 500, "bob", 30_000, sender="carol"), power_up(HEAD - 400, "carol", 20_000))
    out = await ask(make_server(), kind="power_up")
    rows = out["largest"]
    assert rows[0]["counts_in_votes_from"] == f"{when(HEAD - 500 + 30 * 28_800)}Z"
    assert "if it is not powered down before" in out["note"]
    assert [(r["account"], r["hive"], r.get("powered_up_by")) for r in rows] == [
        ("bob", 30_000.0, "carol"), ("carol", 20_000.0, None)]


async def test_a_power_down_says_when_it_was_stopped(make_server, node) -> None:
    add(node, power_down(HEAD - 3000, "bob", 50_000), power_down(HEAD - 2000, "carol", 40_000),
        power_down(HEAD - 1000, "bob", 0), power_down(HEAD - 900, "bob", 0), matured(HEAD - 1500, "carol", 1000),
        power_up(HEAD - 1400, "carol", 1000))
    out = await ask(make_server(), kind="power_down")
    assert [(r["account"], r["stopped_or_changed_at"]) for r in out["largest"]] == [
        ("bob", f"{when(HEAD - 1000)}Z"), ("carol", None)]
    assert (out["moves"], out["running"], out["total_hp"]) == (2, 1, 40_000)  # the stop is no power-down
    for said in ("in 13 weekly parts, not what has left", "leave these out", "before `from` may still be running"):
        assert said in out["note"]


async def test_a_power_down_replaced_in_its_own_block(make_server, node) -> None:
    again = {**power_down(HEAD - 3000, "bob", 60_000), "operation_id": str((HEAD - 3000) * 1000 + 1)}
    add(node, power_down(HEAD - 3000, "bob", 50_000), again)
    out = await ask(make_server(), kind="power_down")
    assert [(r["hp"], r["stopped_or_changed_at"]) for r in out["largest"]] == [
        (60_000, None), (50_000, f"{when(HEAD - 3000)}Z")]
    assert out["total_hp"] == 60_000


async def test_nothing_large_in_the_range(make_server, node) -> None:
    out = await ask(make_server(public_url=PUBLIC), kind="power_down")
    assert (out["largest"], out["moves"], out["total_hp"]) == ([], 0, 0)
    assert out["link"].endswith("/hafah-api/sync-status")
    assert "condenser_api.get_accounts" not in node.calls


async def collected(srv_up: Any) -> stakes.StakeMoves:
    moves = stakes.StakeMoves(srv_up)
    await moves._collect()
    return moves


@pytest.fixture
def up(node) -> Any:
    import httpx

    from haf_ai.upstream import Upstreams

    from .conftest import settings

    return Upstreams(settings(), httpx.AsyncClient(transport=httpx.MockTransport(node.handler)))


async def test_every_block_of_the_days_is_read_once(node, up) -> None:
    moves = await collected(up)
    spans = sorted(node.spans_asked)
    assert all(a[1] + 1 == b[0] for a, b in zip(spans, spans[1:], strict=False)) and spans[-1][1] == TIP
    assert 446 <= len(spans) <= 450
    # On fixed blocks but for the ends: the next start asks for the same.
    assert all(a % 2000 == 1 for a, _ in spans)
    assert moves._since <= datetime(2026, 12, 1)
    node.spans_asked.clear()
    node.status["/hafah-api/sync-status"] = {"last_block_num": HEAD + 2500, "last_block_time": when(HEAD + 2500)}
    add(node, matured(HEAD + 2400, "carol", 9000))
    await moves._collect()
    assert node.spans_asked == [(TIP + 1, TIP + 2000), (TIP + 2001, TIP + 2500)]
    assert [m.account for m in moves._moves] == ["carol"]


async def test_moves_past_the_days_kept_are_dropped(node, up) -> None:
    add(node, matured(HEAD - 20 * 28_800, "carol", 9000), matured(HEAD - 1000, "bob", 9000))
    moves = await collected(up)
    later = HEAD + 15 * 28_800
    node.status["/hafah-api/sync-status"] = {"last_block_num": later, "last_block_time": when(later)}
    await moves._collect()
    assert [m.account for m in moves._moves] == ["bob"]
    assert moves._since == moves._as_of - timedelta(days=stakes.DAYS + 1)


async def test_a_span_of_several_pages_is_read_whole(monkeypatch: pytest.MonkeyPatch, node, up) -> None:
    monkeypatch.setattr(stakes, "PAGE_SIZE", 2)
    add(node, *(matured(HEAD - 100 - i, "carol", 1000 + i) for i in range(5)))
    assert len((await collected(up))._moves) == 5


async def test_an_outage_leaves_no_gap(node, up) -> None:
    moves = stakes.StakeMoves(up)
    handler, answered = up.report, 0

    async def failing(app: str, path: str, params: dict[str, Any]) -> Any:
        nonlocal answered
        answered += 1
        if answered == 100:
            node.hafah_down = True
        return await handler(app, path, params)

    up.report = failing
    with pytest.raises(Exception, match="503"):
        await moves._collect()
    first, node.hafah_down = moves._first, False
    # What a failed pair had answered is read again, and nothing is counted twice.
    add(node, matured(first - 100, "carol", 9000))
    await moves._collect()
    assert [m.account for m in moves._moves] == ["carol"]
    ok = sorted(set(node.spans_asked))
    assert all(a[1] + 1 == b[0] for a, b in zip(ok, ok[1:], strict=False))


async def test_an_outage_is_reported_then_recovered_from(monkeypatch: pytest.MonkeyPatch, node, up, caplog) -> None:
    monkeypatch.setattr(stakes, "RETRY_S", 0.01)
    monkeypatch.setattr(stakes, "REFRESH_S", 0.02)
    moves, since = stakes.StakeMoves(up), datetime(2026, 12, 25)
    sync = node.status.pop("/hafah-api/sync-status")
    node.hafah_down = True
    now = NOW.replace(tzinfo=None)
    with pytest.raises(HafAiError, match="still collecting"):
        moves.covering(since, now)
    await asyncio.sleep(0.08)
    with pytest.raises(HafAiError, match="503"):
        moves.covering(since, now)
    assert len(caplog.records) == 1  # not one for every try
    node.hafah_down = False
    node.status["/hafah-api/sync-status"] = sync
    for _ in range(500):  # without another question
        if moves._since and moves._since <= since and not moves._error:
            break
        await asyncio.sleep(0.01)
    assert moves._error is None
    assert moves.covering(since, now)[1] == datetime.fromisoformat(when(TIP))
    moves.stop()


async def test_a_source_that_fell_behind_is_not_answered_as_nothing(make_server, node) -> None:
    node.status["/hafah-api/sync-status"] = {"last_block_num": HEAD - 2400, "last_block_time": when(HEAD - 2400)}
    error = (await ask(make_server(), kind="matured"))["error"]
    assert error["code"] == "stale" and when(HEAD - 2410) in error["message"]


async def test_a_range_after_the_newest_block_read_is_busy(node, up) -> None:
    moves = await collected(up)
    moves.start = lambda: None
    midnight = datetime(2027, 1, 1)
    moves._as_of = midnight - timedelta(minutes=2)
    with pytest.raises(HafAiError, match="still collecting"):
        moves.covering(midnight, midnight + timedelta(minutes=1))


async def test_no_reading_back_from_a_node_that_is_behind(node, up) -> None:
    moves = stakes.StakeMoves(up)
    moves._first, moves._last = TIP - 1000, TIP
    behind = HEAD - 3000
    node.status["/hafah-api/sync-status"] = {"last_block_num": behind, "last_block_time": when(behind)}
    await moves._collect()
    assert node.spans_asked == [] and moves._first == TIP - 1000


async def test_a_collection_started_by_a_question_ends_when_idle(monkeypatch, node, up) -> None:
    monkeypatch.setattr(stakes, "REFRESH_S", 0.01)
    monkeypatch.setattr(stakes, "IDLE_S", 0.02)
    asked, kept = stakes.StakeMoves(up), stakes.StakeMoves(up)
    with pytest.raises(HafAiError, match="still collecting"):
        asked.covering(datetime(2026, 12, 25), NOW.replace(tzinfo=None))
    kept.start(keep=True)
    await asyncio.wait_for(asked._task, 20)
    await asyncio.sleep(0.05)
    assert not kept._task.done()
    kept.stop()
    asked.start()
    assert asked._as_of is None  # read again before it answers
    asked.stop()


def test_the_pace() -> None:
    assert stakes.TIP_BLOCKS >= 5 and stakes.REFRESH_S <= 600 and stakes.PARALLEL <= 2


async def test_other_operations_than_asked_for_are_an_error(make_server, node) -> None:
    add(node, op(HEAD - 100, "producer_reward", producer="bob"))
    assert (await ask(make_server(), kind="matured"))["error"]["code"] == "source_unavailable"


async def test_one_odd_operation_is_left_out_but_not_a_changed_shape(make_server, node, caplog) -> None:
    add(node, op(HEAD - 101, "delayed_voting"), matured(HEAD - 100, "schlees", 9000))
    assert (await ask(make_server(), kind="matured"))["moves"] == 1
    assert "1 operations left out" in caplog.text
    node.stake_ops = [op(o["block"], "delayed_voting") for o in node.stake_ops]
    assert (await ask(make_server(), kind="matured"))["error"]["code"] == "source_unavailable"


async def test_the_server_collects_from_the_start_only_when_told_to(make_server, node, monkeypatch) -> None:
    started: list[bool] = []
    monkeypatch.setattr(stakes.StakeMoves, "start", lambda self, keep=False: started.append(keep))
    async with Client(make_server()):
        assert started == []
    from .conftest import settings

    for hafah, count in ((None, 1), ("", 1)):
        overrides = {} if hafah is None else {"hafah_url": hafah}
        async with Client(server.build_server(settings(**overrides), collect=True)):
            assert started == [True] * count


async def test_shutting_down_ends_the_collection(node, monkeypatch) -> None:
    from .conftest import settings

    stopped: list[bool] = []
    monkeypatch.setattr(stakes.StakeMoves, "stop", lambda self: stopped.append(True))
    async with Client(server.build_server(settings())):
        assert stopped == []
    assert stopped == [True]


@pytest.mark.parametrize(("args", "collect"), [(["--http"], True), ([], False)])
def test_only_the_http_server_collects_at_once(monkeypatch, args, collect) -> None:
    from haf_ai import __main__

    class Built(Exception): ...

    def build(_settings: Any, *, collect: bool) -> None:
        raise Built(collect)

    monkeypatch.setattr(__main__, "build_server", build)
    monkeypatch.setattr("sys.argv", ["haf-ai", *args])
    with pytest.raises(Built, match=str(collect)):
        __main__.main()
