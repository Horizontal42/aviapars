from __future__ import annotations

import asyncio
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite
import pytest
from aiohttp import web
from aiogram.types import Chat, Message, User

from aviapars.adapters import azimuth_direct, s7_direct, utair_direct
from aviapars.adapters.base import (
    HealthStatus,
    Mode,
    PlaceRef,
    RateLimitPolicy,
    ResultStatus,
    SearchQuery,
    SearchResult,
    Tier,
)
from aviapars.adapters.registry import AdapterRegistry
from aviapars.config import settings
from aviapars.db.repo_jobs import JobsRepo
from aviapars.db.repo_notifications import NotificationsRepo
from aviapars.domain.combiner import SearchOpts, search_itineraries
from aviapars.domain.dates import DateSelection
from aviapars.notify.dedupe import DedupeGate
from aviapars.notify.notifier import Notifier
from aviapars.scheduler.tick import _run_due_notify_jobs
from aviapars.solver.client import BrowserSolverClient
from aviapars.telegram import manual_prompt

S7_FIXTURE = Path(__file__).parent / "fixtures" / "s7_direct" / "search_result_raw.json"
UTAIR_FIXTURE = Path(__file__).parent / "fixtures" / "utair_direct" / "getavailability_led_mow.json"
AZIMUTH_FIXTURE = Path(__file__).parent / "fixtures" / "azimuth_direct" / "search_led_mow.json"


def _place(pid: int, iata: str) -> PlaceRef:
    return PlaceRef(place_id=pid, iata=iata, yandex_code=None, rzd_code=None, city_id=None)


def _msg(user_id: int, text: str) -> Message:
    return Message(
        message_id=1,
        date=datetime.now(timezone.utc),
        chat=Chat(id=user_id, type="private"),
        from_user=User(id=user_id, is_bot=False, first_name="Test"),
        text=text,
    )


async def test_mock_api_azimuth_full_cookie_and_rpc_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real loopback aiohttp mock enforcing homepage cookie -> init RPC -> Bearer token."""
    state = {"return_error_dict": False, "seen_cookie": False, "seen_auth": False}

    async def homepage(_req: web.Request) -> web.Response:
        resp = web.Response(text="<html>ok</html>", content_type="text/html")
        resp.set_cookie("az_sid", "cookie-ok")
        return resp

    async def rpc(req: web.Request) -> web.Response:
        body = await req.json()
        method = body[0][0]
        if method == "init":
            if req.cookies.get("az_sid") != "cookie-ok":
                return web.Response(status=403, text="missing homepage cookie")
            state["seen_cookie"] = True
            return web.json_response(
                [{"method": "init", "result": {"ok": True}}],
                headers={"Authorization": "Bearer az-token-123"},
            )
        if method == "get-availability":
            if req.headers.get("Authorization") != "Bearer az-token-123":
                return web.Response(status=401, text="bad token")
            state["seen_auth"] = True
            if state["return_error_dict"]:
                return web.json_response({"error": "upstream busy"})
            fixture = json.loads(AZIMUTH_FIXTURE.read_text(encoding="utf-8"))
            return web.json_response(fixture)
        return web.Response(status=400)

    app = web.Application()
    app.router.add_get("/new/", homepage)
    app.router.add_post("/rpc/tsh", rpc)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    try:
        monkeypatch.setattr(azimuth_direct, "HOMEPAGE_URL", f"http://127.0.0.1:{port}/new/")
        monkeypatch.setattr(azimuth_direct, "RPC_URL", f"http://127.0.0.1:{port}/rpc/tsh")
        adapter = azimuth_direct.AzimuthDirectAdapter()

        # Edge case: upstream returns dict error instead of list — must not crash
        state["return_error_dict"] = True
        q = SearchQuery(origin=_place(1, "LED"), dest=_place(2, "MOW"), dates=(date(2026, 8, 25),), pax=1, mode=Mode.PLANE)
        res_err = await adapter.search(q)
        assert state["seen_cookie"] and state["seen_auth"]
        assert res_err.status in (ResultStatus.EMPTY, ResultStatus.UPSTREAM_ERROR)
    finally:
        await runner.cleanup()


async def test_mock_api_utair_not_double_encoded_and_401_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real loopback aiohttp mock verifying Utair sends raw JSON (not double-encoded),
    handles decimal prices and list/string departure_time, and refreshes token on 401."""
    calls = {"schedule": 0, "avail": 0, "solve": 0, "raw_json_ok": False, "health_cookie_ok": False}

    async def schedule(req: web.Request) -> web.Response:
        calls["schedule"] += 1
        if req.cookies.get("qrator") == "good":
            calls["health_cookie_ok"] = True
        if req.headers.get("Authorization") == "Bearer expired":
            return web.Response(status=401)
        return web.json_response({"data": {"objects": []}})

    async def avail(req: web.Request) -> web.Response:
        calls["avail"] += 1
        raw = req.query.get("json", "")
        parsed = json.loads(raw)  # fails if double-encoded (%22 -> %2522)
        assert parsed["departure_point"] == "LED"
        assert parsed["arrival_point"] == "MOW"
        calls["raw_json_ok"] = True
        if req.headers.get("Authorization") == "Bearer expired":
            return web.Response(status=401)
        fixture = json.loads(UTAIR_FIXTURE.read_text(encoding="utf-8"))
        # Mutate first fare to decimal string and first departure_time to plain string
        flight = fixture["directions"]["GetAvailabilityDirection"][0]["flights"]["GetAvailabilityFlight"][0]
        flight["offers"]["GetAvailabilityFare"][0]["price"] = "30660.50"
        flight["segments"]["AirSegment"][0]["departure_time"] = "21:35"
        return web.json_response(fixture)

    app = web.Application()
    app.router.add_get("/schedule/api/v1/schedule", schedule)
    app.router.add_get("/api/v1/flights/getavailability/", avail)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    try:
        monkeypatch.setattr(utair_direct, "SCHEDULE_URL", f"http://127.0.0.1:{port}/schedule/api/v1/schedule")
        monkeypatch.setattr(
            utair_direct, "AVAILABILITY_URL", f"http://127.0.0.1:{port}/api/v1/flights/getavailability/"
        )

        cached = {"token": "expired", "cookies": {"qrator": "good"}}

        async def getter() -> dict[str, Any]:
            return dict(cached)

        async def fake_solve(target: str, params: dict[str, str], *, manual: Any = None) -> dict[str, Any]:
            calls["solve"] += 1
            cached["token"] = "fresh-token"
            return {"status": "ok", "token": "fresh-token", "cookies": {"qrator": "good"}}

        adapter = utair_direct.UtairDirectAdapter(session_getter=getter)
        monkeypatch.setattr(adapter._solver, "solve", fake_solve)

        q = SearchQuery(origin=_place(1, "LED"), dest=_place(2, "MOW"), dates=(date(2026, 12, 30),), pax=1, mode=Mode.PLANE)
        res = await adapter.search(q)
        assert res.status == ResultStatus.OK
        assert res.offers[0].price_minor == 3066050
        assert calls["raw_json_ok"] is True
        assert calls["solve"] == 1

        # health_check sends cookies and refreshes on 401
        cached["token"] = "expired"
        hc = await adapter.health_check()
        assert hc.ok is True
        assert calls["health_cookie_ok"] is True
        assert calls["solve"] == 2
    finally:
        await runner.cleanup()


async def test_mock_api_s7_location_and_defensive_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real loopback aiohttp mock for S7 locations API + malformed pricing guard."""
    async def loc_handler(req: web.Request) -> web.Response:
        code = req.match_info["code"]
        return web.json_response({"completion": {"items": [{"code": code, "id": 12345}]}})

    app = web.Application()
    app.router.add_get("/locations/{code}", loc_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    try:
        monkeypatch.setattr(s7_direct, "LOCATIONS_URL", f"http://127.0.0.1:{port}/locations/{{code}}")
        adapter = s7_direct.S7DirectAdapter()
        payload = json.loads(S7_FIXTURE.read_text(encoding="utf-8"))
        # Inject a broken available solution missing pricing — must be ignored, not crash
        payload["optionSets"][0]["flightOptions"][0]["solutions"]["BROKEN"] = {"available": True}

        async def fake_solve_multi(target: str, params: dict[str, str], dates: list[str], *, manual: Any = None) -> dict[str, Any]:
            assert params["DLI1"] == "12345"  # converted from int via str()
            return {"status": "ok", "results": [{"date": dates[0], "payload": payload}]}

        monkeypatch.setattr(adapter._solver, "solve_multi", fake_solve_multi)
        q = SearchQuery(origin=_place(1, "SVX"), dest=_place(2, "LED"), dates=(date(2026, 8, 19),), pax=1, mode=Mode.PLANE)
        res = await adapter.search(q)
        assert res.status == ResultStatus.OK
        assert len(res.offers) == 3
    finally:
        await runner.cleanup()


async def test_solver_client_handles_stdout_larger_than_64kib(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verifies BrowserSolverClient does not truncate/fail on >64 KiB JSON lines."""
    script = "import json; print(json.dumps({'status': 'ok', 'payload': {'blob': 'x' * 150000}}), flush=True)"

    orig_exec = asyncio.create_subprocess_exec

    async def fake_exec(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        assert kwargs.get("limit", 0) > 150_000
        assert kwargs.get("start_new_session") is True
        return await orig_exec(sys.executable, "-c", script, **{k: v for k, v in kwargs.items()})

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    client = BrowserSolverClient(timeout_s=10)
    res = await client.solve("s7", {})
    assert res is not None and res["status"] == "ok" and len(res["payload"]["blob"]) == 150_000


async def test_manual_prompt_commands_and_send_failure_and_concurrency() -> None:
    """Edge cases: slash command bypassed, send_photo failure cleans _pending,
    cancelled prompt #1 does not clear active prompt #2."""
    filt = manual_prompt._AdminMessage()

    class FailingBot:
        async def send_photo(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("telegram network error")

    with pytest.raises(RuntimeError):
        await manual_prompt.ask_captcha_angle(FailingBot(), "AAAA", 10)  # type: ignore[arg-type]
    assert manual_prompt._pending is None

    class OkBot:
        async def send_photo(self, *args: Any, **kwargs: Any) -> None:
            return None

    t1 = asyncio.create_task(manual_prompt.ask_captcha_angle(OkBot(), "AAAA", 10))  # type: ignore[arg-type]
    await asyncio.sleep(0.01)
    assert await filt(_msg(settings.admin_tg_id, "/status")) is False
    assert await filt(_msg(settings.admin_tg_id, "45")) is True

    # Second concurrent prompt cancels the first; first's finally must NOT clear second's _pending
    t2 = asyncio.create_task(manual_prompt.ask_captcha_angle(OkBot(), "AAAA", 20))  # type: ignore[arg-type]
    await asyncio.sleep(0.02)
    assert t1.done() and t1.result() is None
    assert manual_prompt._pending is not None and not manual_prompt._pending.done()
    manual_prompt._pending.set_result(90)
    assert await t2 == 90
    assert manual_prompt._pending is None


class _ErrorEmptyAdapter:
    id = "err_empty"
    display_name = "ErrEmpty"
    modes = frozenset({Mode.PLANE})
    tier = Tier.CONFIRMATION
    countries: frozenset[str] | None = None
    supports_batch_dates = True
    rate_limit = RateLimitPolicy(min_interval_s=0)
    default_cache_ttl_s = 1800
    request_timeout_s = 5
    total_timeout_s = 5

    async def search(self, q: SearchQuery) -> SearchResult:
        return SearchResult(status=ResultStatus.EMPTY, offers=[], partial=False, error="location not found")

    async def health_check(self) -> HealthStatus:
        return HealthStatus(ok=True)


async def test_registry_does_not_cache_empty_result_with_error(db: aiosqlite.Connection) -> None:
    registry = AdapterRegistry(db, http_concurrency_global=2, http_concurrency_interactive=1, http_concurrency_per_source=1)
    adapter = _ErrorEmptyAdapter()
    registry.register(adapter)

    q = SearchQuery(origin=_place(1, "SVX"), dest=_place(2, "LED"), dates=(date(2026, 8, 19),), pax=1, mode=Mode.PLANE)
    res = await registry.search(adapter, q)
    assert res.status == ResultStatus.EMPTY

    async with db.execute("SELECT COUNT(*) FROM source_cache WHERE source_id = ?", (adapter.id,)) as cur:
        row = await cur.fetchone()
    assert row is not None and row[0] == 0


async def test_tick_handles_malformed_digest_and_deliver_exception(db: aiosqlite.Connection) -> None:
    jobs_repo = JobsRepo(db)
    now = datetime.now(timezone.utc)
    bad_id = await jobs_repo.enqueue(kind="notify", run_after=now - timedelta(seconds=10), payload={"digest": True, "chat_id": "bad", "text": "x"})
    good_id = await jobs_repo.enqueue(kind="notify", run_after=now - timedelta(seconds=10), payload={"chat_id": 123, "text": "hi"})

    sent: list[tuple[int, str]] = []

    class FakeBot:
        async def send_message(self, chat_id: int, text: str) -> None:
            sent.append((chat_id, text))

    notifier = Notifier(FakeBot(), NotificationsRepo(db), jobs_repo, DedupeGate(NotificationsRepo(db)), cooldown_h=12, daily_cap=3)
    await _run_due_notify_jobs(now, jobs_repo, notifier)
    assert sent == [(123, "hi")]

    async with db.execute("SELECT id, state FROM jobs WHERE id IN (?, ?)", (bad_id, good_id)) as cur:
        states = {r[0]: r[1] for r in await cur.fetchall()}
    assert states[good_id] == "done"
    assert states[bad_id] == "failed"

    # Now verify unexpected deliver_pending exception does not leave jobs stuck in 'running'
    crash_id = await jobs_repo.enqueue(kind="notify", run_after=now - timedelta(seconds=5), payload={"chat_id": 1, "text": "y"})

    class CrashingNotifier:
        async def deliver_pending(self, jobs: list[Any]) -> list[int]:
            raise RuntimeError("boom")

    await _run_due_notify_jobs(now, jobs_repo, CrashingNotifier())  # type: ignore[arg-type]
    async with db.execute("SELECT state FROM jobs WHERE id = ?", (crash_id,)) as cur:
        row = await cur.fetchone()
    assert row is not None and row[0] != "running"


async def test_combiner_survives_single_mode_exception(db: aiosqlite.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    registry = AdapterRegistry(db, http_concurrency_global=2, http_concurrency_interactive=1, http_concurrency_per_source=1)
    from aviapars.domain import combiner

    orig = combiner._search_leg

    async def flaky_search_leg(*args: Any, **kwargs: Any) -> Any:
        mode = args[5]
        if mode == Mode.TRAIN:
            raise RuntimeError("unexpected train crash")
        return await orig(*args, **kwargs)

    monkeypatch.setattr(combiner, "_search_leg", flaky_search_leg)
    from aviapars.db.repo_places import PlacesRepo

    places_repo = PlacesRepo(db)
    origin = await places_repo.get_or_none(1) if hasattr(places_repo, "get_or_none") else None
    del origin
    from aviapars.db.models import Place

    from aviapars.domain.dates import resolve_date_plan

    p1 = Place(id=1, kind="city", name_ru="A", name_en="A", iata="SVX", yandex_code=None, rzd_code=None, city_id=None, country="RU", region=None, lat=None, lon=None, popularity=0, is_hub_candidate=False)
    p2 = Place(id=2, kind="city", name_ru="B", name_en="B", iata="LED", yandex_code=None, rzd_code=None, city_id=None, country="RU", region=None, lat=None, lon=None, popularity=0, is_hub_candidate=False)
    d = (date.today() + timedelta(days=5),)
    plan, _ = resolve_date_plan(DateSelection(mode="fixed", fixed_dates=d), today=date.today(), probe_budget=1)
    res = await search_itineraries(
        registry,
        places_repo,
        origin=p1,
        dest=p2,
        dates=plan,
        pax=1,
        modes=frozenset({Mode.PLANE, Mode.TRAIN}),
        opts=SearchOpts(tiers=frozenset({Tier.CONFIRMATION, Tier.DISCOVERY}), max_hops=0),
    )
    assert res.partial is True
