from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from aviapars.adapters.base import Mode, PlaceRef, ResultStatus, SearchQuery
from aviapars.adapters.s7_direct import S7DirectAdapter

FIXTURE = Path(__file__).parent.parent / "fixtures" / "s7_direct" / "search_result_raw.json"


def _origin() -> PlaceRef:
    return PlaceRef(place_id=1, iata="SVX", yandex_code=None, rzd_code=None, city_id=None)


def _dest() -> PlaceRef:
    return PlaceRef(place_id=2, iata="LED", yandex_code=None, rzd_code=None, city_id=None)


def _query() -> SearchQuery:
    return SearchQuery(origin=_origin(), dest=_dest(), dates=(date(2026, 8, 19),), pax=1, mode=Mode.PLANE)


def test_parse_offers_from_real_response() -> None:
    adapter = S7DirectAdapter()
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))

    offers = adapter._parse_offers(payload, _query(), date(2026, 8, 19))

    assert len(offers) == 3
    offer = offers[0]
    assert offer.currency == "RUB"
    assert offer.price_minor == 2679900  # cheapest available fare family (BASICECONOMY), 26799 RUB
    assert len(offer.legs) == 2  # this flight option is a one-stop connection
    leg = offer.legs[0]
    assert leg.carrier == "S7 Airlines"
    assert leg.number == "1196"
    assert leg.time_precision == "exact"
    assert leg.tz == "Europe/Moscow"
    assert offer.duration_minutes == 790
    # regression: depart_utc/arrive_utc used to be the naive local datetime verbatim (crashed
    # freshness_gate's aware-datetime comparison, or silently 3h wrong for Moscow flights).
    assert leg.depart_utc.tzinfo is not None
    assert leg.depart_utc == leg.depart_local.replace(tzinfo=ZoneInfo(leg.tz)).astimezone(timezone.utc)
    assert leg.arrive_utc is not None and leg.arrive_utc.tzinfo is not None


def test_parse_offers_picks_cheapest_by_price_not_iteration_order() -> None:
    # dict insertion order deliberately puts the *pricier* solution first, so this only
    # passes if the parser actually compares prices instead of taking solutions[0].
    payload = {
        "optionSets": [
            {
                "flightOptions": [
                    {
                        "id": "fo-1",
                        "route": {
                            "duration": {"amountInMinutes": 120},
                            "segments": [
                                {
                                    "departureDate": "2026-08-19T10:00:00",
                                    "departureTimeZone": "Europe/Moscow",
                                    "arrivalDate": "2026-08-19T12:00:00",
                                    "operatingAirline": {"name": "S7 Airlines", "flightNumber": "100"},
                                }
                            ],
                        },
                        "solutions": {
                            "PLUSECONOMY": {
                                "fareFamily": "PLUSECONOMY",
                                "available": True,
                                "pricing": {"total": {"salePrice": {"amount": 40000, "currency": "RUB"}}},
                            },
                            "BASICECONOMY": {
                                "fareFamily": "BASICECONOMY",
                                "available": True,
                                "pricing": {"total": {"salePrice": {"amount": 9000, "currency": "RUB"}}},
                            },
                            "SOLDOUT_CHEAPEST": {
                                "fareFamily": "SOLDOUT_CHEAPEST",
                                "available": False,
                                "pricing": {"total": {"salePrice": {"amount": 1, "currency": "RUB"}}},
                            },
                        },
                    }
                ]
            }
        ]
    }
    adapter = S7DirectAdapter()
    offers = adapter._parse_offers(payload, _query(), date(2026, 8, 19))
    assert len(offers) == 1
    assert offers[0].price_minor == 900000  # BASICECONOMY (9000 RUB) — cheapest *available* fare


async def test_non_plane_mode_returns_empty() -> None:
    adapter = S7DirectAdapter()
    q = SearchQuery(origin=_origin(), dest=_dest(), dates=(), pax=1, mode=Mode.TRAIN)
    result = await adapter.search(q)
    assert result.status == ResultStatus.EMPTY


async def test_missing_dates_returns_empty() -> None:
    adapter = S7DirectAdapter()
    q = SearchQuery(origin=_origin(), dest=_dest(), dates=(), pax=1, mode=Mode.PLANE)
    result = await adapter.search(q)
    assert result.status == ResultStatus.EMPTY


async def test_search_calls_solver_with_deeplink_params_and_parses_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = S7DirectAdapter()
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    seen: dict[str, Any] = {}

    async def fake_resolve(self: S7DirectAdapter, session: Any, iata: str) -> str:
        return f"loc-{iata}"

    async def fake_solve_multi(target: str, params: dict[str, str], dates: list[str], *, manual: Any = None) -> dict[str, Any]:
        seen["target"] = target
        seen["params"] = params
        seen["dates"] = dates
        return {"status": "ok", "results": [{"date": dates[0], "payload": payload}]}

    monkeypatch.setattr(S7DirectAdapter, "_resolve_location_id", fake_resolve)
    monkeypatch.setattr(adapter._solver, "solve_multi", fake_solve_multi)

    result = await adapter.search(_query())
    assert result.status == ResultStatus.OK
    assert len(result.offers) == 3
    assert seen["target"] == "s7_multi"
    assert seen["params"]["AA1"] == "LED"
    assert seen["params"]["DA1"] == "SVX"
    assert "DD1" not in seen["params"]  # the date moved out of params into the dates list
    assert seen["dates"] == ["2026-08-19"]
    assert seen["params"]["DLI1"] == "loc-SVX"
    assert seen["params"]["ALI1"] == "loc-LED"


async def test_solver_failure_reports_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = S7DirectAdapter()

    async def fake_resolve(self: S7DirectAdapter, session: Any, iata: str) -> str:
        return f"loc-{iata}"

    async def fake_solve_multi(target: str, params: dict[str, str], dates: list[str], *, manual: Any = None) -> None:
        return None

    monkeypatch.setattr(S7DirectAdapter, "_resolve_location_id", fake_resolve)
    monkeypatch.setattr(adapter._solver, "solve_multi", fake_solve_multi)

    result = await adapter.search(_query())
    assert result.status == ResultStatus.BLOCKED


async def test_need_manual_without_prompt_reports_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = S7DirectAdapter()

    async def fake_resolve(self: S7DirectAdapter, session: Any, iata: str) -> str:
        return f"loc-{iata}"

    async def fake_solve_multi(target: str, params: dict[str, str], dates: list[str], *, manual: Any = None) -> dict[str, Any]:
        return {"status": "need_manual", "screenshot_b64": "abc", "dom": 42}

    monkeypatch.setattr(S7DirectAdapter, "_resolve_location_id", fake_resolve)
    monkeypatch.setattr(adapter._solver, "solve_multi", fake_solve_multi)

    result = await adapter.search(_query())
    assert result.status == ResultStatus.BLOCKED


async def test_manual_prompt_receives_screenshot_and_angle(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, int]] = []

    async def prompt(screenshot_b64: str, dom: int) -> int:
        seen.append((screenshot_b64, dom))
        return 137

    adapter = S7DirectAdapter(manual_prompt=prompt)
    angle = await adapter._manual({"screenshot_b64": "abc", "dom": 42})
    assert angle == 137
    assert seen == [("abc", 42)]


async def test_manual_prompt_without_injection_returns_none() -> None:
    adapter = S7DirectAdapter()
    assert await adapter._manual({"screenshot_b64": "abc", "dom": 42}) is None


async def test_multiple_dates_share_one_solver_session(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = S7DirectAdapter()
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    calls: list[list[str]] = []

    async def fake_resolve(self: S7DirectAdapter, session: Any, iata: str) -> str:
        return f"loc-{iata}"

    async def fake_solve_multi(target: str, params: dict[str, str], dates: list[str], *, manual: Any = None) -> dict[str, Any]:
        calls.append(list(dates))
        return {"status": "ok", "results": [{"date": d, "payload": payload} for d in dates]}

    monkeypatch.setattr(S7DirectAdapter, "_resolve_location_id", fake_resolve)
    monkeypatch.setattr(adapter._solver, "solve_multi", fake_solve_multi)

    dates = (date(2026, 8, 19), date(2026, 8, 20), date(2026, 8, 21))
    q = SearchQuery(origin=_origin(), dest=_dest(), dates=dates, pax=1, mode=Mode.PLANE)
    result = await adapter.search(q)

    # one solver call for the whole window, not one per date — the captcha is solved once
    assert calls == [["2026-08-19", "2026-08-20", "2026-08-21"]]
    assert result.status == ResultStatus.OK
    assert len(result.offers) == 9  # 3 offers per date x 3 dates


async def test_partial_results_keep_good_dates_and_flag_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = S7DirectAdapter()
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))

    async def fake_resolve(self: S7DirectAdapter, session: Any, iata: str) -> str:
        return f"loc-{iata}"

    async def fake_solve_multi(target: str, params: dict[str, str], dates: list[str], *, manual: Any = None) -> dict[str, Any]:
        return {
            "status": "ok",
            "results": [
                {"date": "2026-08-19", "payload": payload},
                {"date": "2026-08-20", "blocked": True},
            ],
        }

    monkeypatch.setattr(S7DirectAdapter, "_resolve_location_id", fake_resolve)
    monkeypatch.setattr(adapter._solver, "solve_multi", fake_solve_multi)

    q = SearchQuery(origin=_origin(), dest=_dest(), dates=(date(2026, 8, 19), date(2026, 8, 20)), pax=1, mode=Mode.PLANE)
    result = await adapter.search(q)
    # the good date's offers survive; the blocked date does not sink the whole window
    assert result.status == ResultStatus.OK
    assert result.partial is True
    assert len(result.offers) == 3
