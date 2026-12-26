from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from aviapars.adapters.base import Mode, PlaceRef, ResultStatus, SearchQuery
from aviapars.adapters.utair_direct import UtairDirectAdapter

FIXTURE = Path(__file__).parent.parent / "fixtures" / "utair_direct" / "getavailability_led_mow.json"


def _origin() -> PlaceRef:
    return PlaceRef(place_id=1, iata="LED", yandex_code=None, rzd_code=None, city_id=None)


def _dest() -> PlaceRef:
    return PlaceRef(place_id=2, iata="MOW", yandex_code=None, rzd_code=None, city_id=None)


def _query() -> SearchQuery:
    return SearchQuery(origin=_origin(), dest=_dest(), dates=(date(2026, 12, 30),), pax=1, mode=Mode.PLANE)


def test_parse_offers_from_real_response() -> None:
    adapter = UtairDirectAdapter()
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))

    offers = adapter._parse_offers(payload, _query(), date(2026, 12, 30))

    assert len(offers) == 1
    offer = offers[0]
    assert offer.currency == "RUB"
    assert offer.price_minor == 3066000  # cheapest fare "Минимум", 30660 RUB
    assert offer.duration_minutes == 635  # flight duration 38100s
    assert len(offer.legs) == 2  # LED -> TJM -> MOW connection
    first, second = offer.legs
    assert first.carrier == "ЮТэйр"
    assert first.number == "544"
    assert first.depart_local == datetime(2026, 12, 30, 21, 35)
    assert first.depart_utc == datetime(2026, 12, 30, 18, 35, tzinfo=timezone.utc)
    assert first.arrive_utc == datetime(2026, 12, 30, 21, 35, tzinfo=timezone.utc)
    assert first.tz == "+03:00"  # Saint Petersburg departs Moscow time
    assert second.number == "454"
    assert second.arrive_utc == datetime(2026, 12, 31, 5, 10, tzinfo=timezone.utc)
    assert offer.legs[-1].arrive_local == datetime(2026, 12, 31, 8, 10)


def test_parse_offers_skips_sold_out_fares() -> None:
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    fares = payload["directions"]["GetAvailabilityDirection"][0]["flights"]["GetAvailabilityFlight"][0][
        "offers"
    ]["GetAvailabilityFare"]
    fares[0]["seat_count"] = "0"  # cheapest fare sold out — next one must win
    fares[1]["seat_count"] = "0"

    adapter = UtairDirectAdapter()
    offers = adapter._parse_offers(payload, _query(), date(2026, 12, 30))
    assert offers[0].price_minor == 4346000


async def test_non_plane_mode_returns_empty() -> None:
    adapter = UtairDirectAdapter()
    q = SearchQuery(origin=_origin(), dest=_dest(), dates=(), pax=1, mode=Mode.TRAIN)
    result = await adapter.search(q)
    assert result.status == ResultStatus.EMPTY


async def test_missing_dates_returns_empty() -> None:
    adapter = UtairDirectAdapter()
    q = SearchQuery(origin=_origin(), dest=_dest(), dates=(), pax=1, mode=Mode.PLANE)
    result = await adapter.search(q)
    assert result.status == ResultStatus.EMPTY


class _FakeResp:
    def __init__(self, status_code: int, payload: Any = None) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> Any:
        return self._payload


class _FakeSession:
    def __init__(self, responses: list[_FakeResp]) -> None:
        self._responses = list(responses)
        self.urls: list[str] = []

    async def __aenter__(self) -> "_FakeSession":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def get(self, url: str, *args: Any, **kwargs: Any) -> _FakeResp:
        self.urls.append(url)
        return self._responses.pop(0)


async def test_search_uses_cached_token_and_never_spawns_solver(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = UtairDirectAdapter()
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    sessions = _FakeSession([_FakeResp(200, {"data": {"objects": []}}), _FakeResp(200, payload)])

    def fake_session(**kwargs: Any) -> _FakeSession:
        return sessions

    async def fail_if_called(target: str, params: dict[str, str], *, manual: Any = None) -> None:
        raise AssertionError("solver must not run while a cached token is valid")

    async def fake_getter() -> dict[str, Any]:
        return {"token": "cached-token", "cookies": {"qrator_jsr": "x"}}

    monkeypatch.setattr("aviapars.adapters.utair_direct.AsyncSession", fake_session)
    monkeypatch.setattr(adapter._solver, "solve", fail_if_called)
    adapter._session_getter = fake_getter

    result = await adapter.search(_query())
    assert result.status == ResultStatus.OK
    assert len(result.offers) == 1
    assert any("getavailability" in u for u in sessions.urls)
    assert any("schedule" in u for u in sessions.urls)


async def test_solver_failure_reports_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = UtairDirectAdapter()

    async def fake_solve(target: str, params: dict[str, str], *, manual: Any = None) -> None:
        return None

    monkeypatch.setattr(adapter._solver, "solve", fake_solve)
    result = await adapter.search(_query())
    assert result.status == ResultStatus.BLOCKED


async def test_401_refreshes_token_once_and_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = UtairDirectAdapter()
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    calls = {"solve": 0}
    batches = [
        [_FakeResp(200, {"data": {"objects": []}}), _FakeResp(401)],
        [_FakeResp(200, {"data": {"objects": []}}), _FakeResp(200, payload)],
    ]

    def fake_session(**kwargs: Any) -> _FakeSession:
        return _FakeSession(batches.pop(0))

    async def fake_solve(target: str, params: dict[str, str], *, manual: Any = None) -> dict[str, Any]:
        calls["solve"] += 1
        return {"status": "ok", "token": f"token-{calls['solve']}", "cookies": {}}

    monkeypatch.setattr("aviapars.adapters.utair_direct.AsyncSession", fake_session)
    monkeypatch.setattr(adapter._solver, "solve", fake_solve)

    result = await adapter.search(_query())
    assert result.status == ResultStatus.OK
    assert calls["solve"] == 2  # second solve after the 401
