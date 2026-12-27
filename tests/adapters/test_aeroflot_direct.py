from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from aviapars.adapters.aeroflot_direct import AeroflotDirectAdapter, _as_utc
from aviapars.adapters.base import Mode, PlaceRef, ResultStatus, SearchQuery

FIXTURE = Path(__file__).parent.parent / "fixtures" / "aeroflot_direct" / "search_led_aer.json"


def _origin() -> PlaceRef:
    return PlaceRef(place_id=1, iata="LED", yandex_code=None, rzd_code=None, city_id=None)


def _dest() -> PlaceRef:
    return PlaceRef(place_id=2, iata="AER", yandex_code=None, rzd_code=None, city_id=None)


def _query() -> SearchQuery:
    return SearchQuery(origin=_origin(), dest=_dest(), dates=(date(2026, 9, 10),), pax=1, mode=Mode.PLANE)


def test_parse_offers_from_real_response() -> None:
    adapter = AeroflotDirectAdapter()
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    query = _query()

    offers = adapter._parse_offers(payload, query, date(2026, 9, 10))

    assert len(offers) == 2
    direct = offers[0]
    assert direct.currency == "RUB"
    assert direct.price_minor == 1350300  # cheapest fare on the direct itinerary, 13503.00 RUB
    assert len(direct.legs) == 1
    leg = direct.legs[0]
    assert leg.carrier == "Россия"  # operating airline, not the marketing brand ("Аэрофлот")
    assert leg.number == "6565"
    assert leg.time_precision == "exact"
    assert leg.tz == "+03:00"
    assert direct.deep_link == (
        "https://www.aeroflot.ru/ru-ru/sb/search?adults=1&infants=0&children=0"
        "&childrenfrgn=0&childrenaward=0&cabin=economy&routes=LED.20260910.AER"
    )

    via_moscow = offers[1]
    assert via_moscow.price_minor == 3551200  # cheapest fare, 35512.00 RUB
    assert len(via_moscow.legs) == 2
    assert via_moscow.legs[0].carrier == "Россия"
    assert via_moscow.legs[1].carrier == "Аэрофлот"
    # regression: every segment used to be stamped with the query's own origin/destination,
    # so this read as two identical LED → AER legs — and once the card started naming the
    # transfer point it announced a layover in Сочи for a connection through Москва.
    assert via_moscow.legs[0].to_place.iata == "SVO"
    assert via_moscow.legs[1].from_place.iata == "SVO"
    assert via_moscow.legs[0].to_place.name_ru == "Москва"
    # the outer endpoints keep the query's PlaceRef, whose real place_id the grouping key
    # is built from — a synthetic id there would break matching against other sources
    assert via_moscow.legs[0].from_place == query.origin
    assert via_moscow.legs[1].to_place == query.dest


def test_offers_carry_duration_and_local_arrival() -> None:
    # regression: this adapter filled arrive_utc but left duration_minutes None (every other
    # adapter in the roster sets it), so its deals rendered as «⏱ В пути: неизвестно» and
    # cross-source grouping had nothing to corroborate a discovery offer against.
    adapter = AeroflotDirectAdapter()
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))

    direct, via_moscow = adapter._parse_offers(payload, _query(), date(2026, 9, 10))

    assert direct.duration_minutes == 290  # 14:50 -> 19:40 local, both +03:00
    assert direct.legs[0].arrive_local == datetime(2026, 9, 10, 19, 40)
    # gate to gate, layover included — not the sum of the segments' own durations
    gate_to_gate = (via_moscow.legs[-1].arrive_utc - via_moscow.legs[0].depart_utc).total_seconds() // 60
    assert via_moscow.duration_minutes == gate_to_gate
    assert via_moscow.duration_minutes > sum(
        (leg.arrive_utc - leg.depart_utc).total_seconds() // 60 for leg in via_moscow.legs
    )


def test_duration_is_none_when_arrival_is_missing() -> None:
    adapter = AeroflotDirectAdapter()
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    for leg in payload["data"]["route_itineraries"][0][0]["legs"]:
        for seg in leg["segments"]:
            seg.pop("arrival_utc", None)

    offers = adapter._parse_offers(payload, _query(), date(2026, 9, 10))

    assert offers[0].duration_minutes is None  # not fabricated from a departure alone


def test_parse_offers_picks_cheapest_fare_not_iteration_order() -> None:
    # `offers` deliberately lists the pricier fare first, so this only passes if the
    # parser actually compares prices instead of taking offers[0].
    payload = {
        "data": {
            "route_itineraries": [
                [
                    {
                        "legs": [
                            {
                                "segments": [
                                    {
                                        "departure": "2026-09-10 08:00",
                                        "departure_utc": "2026-09-10 05:00",
                                        "departure_offset": 180,
                                        "arrival_utc": "2026-09-10 06:30",
                                        "operating_airline_code": "FV",
                                        "operating_airline_name": "Россия",
                                        "operating_flight_number": "100",
                                        "marketing_airline_code": "SU",
                                        "marketing_airline_name": "Аэрофлот",
                                        "marketing_flight_number": "100",
                                    }
                                ]
                            }
                        ],
                        "offers": [
                            {"price_total_amount": "40000.00", "currency_code": "RUB", "brand_code": "EC"},
                            {"price_total_amount": "9000.00", "currency_code": "RUB", "brand_code": "NB"},
                        ],
                    }
                ]
            ]
        }
    }
    adapter = AeroflotDirectAdapter()
    offers = adapter._parse_offers(payload, _query(), date(2026, 9, 10))
    assert len(offers) == 1
    assert offers[0].price_minor == 900000  # 9000 RUB, the cheaper of the two fares


async def test_non_plane_mode_returns_empty() -> None:
    adapter = AeroflotDirectAdapter()
    q = SearchQuery(origin=_origin(), dest=_dest(), dates=(), pax=1, mode=Mode.TRAIN)
    result = await adapter.search(q)
    assert result.status == ResultStatus.EMPTY


async def test_missing_dates_returns_empty() -> None:
    adapter = AeroflotDirectAdapter()
    q = SearchQuery(origin=_origin(), dest=_dest(), dates=(), pax=1, mode=Mode.PLANE)
    result = await adapter.search(q)
    assert result.status == ResultStatus.EMPTY


async def test_search_uses_solver_and_parses_offers(monkeypatch: Any) -> None:
    # The browser solver is the only delivery path now: search() must hand the whole
    # date window to one solve_multi call and parse each date's payload back into offers.
    adapter = AeroflotDirectAdapter()
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    seen: dict[str, Any] = {}

    async def fake_solve_multi(target: str, params: dict[str, str], dates: list[str], *, manual: Any = None) -> Any:
        seen["target"] = target
        seen["params"] = params
        seen["dates"] = dates
        return {"status": "ok", "results": [{"date": "2026-09-10", "payload": payload}]}

    monkeypatch.setattr(adapter._solver, "solve_multi", fake_solve_multi)
    result = await adapter.search(_query())

    assert seen["target"] == "aeroflot_multi"
    assert seen["params"] == {"origin": "LED", "dest": "AER", "pax": "1"}
    assert seen["dates"] == ["2026-09-10"]
    assert result.status == ResultStatus.OK
    assert len(result.offers) == 2


async def test_search_passes_every_date_in_the_window(monkeypatch: Any) -> None:
    # regression: search() used to read only q.dates[0] and silently drop the rest of
    # whatever window the combiner handed it — the solver must receive the whole window.
    adapter = AeroflotDirectAdapter()
    seen: dict[str, Any] = {}

    async def fake_solve_multi(target: str, params: dict[str, str], dates: list[str], *, manual: Any = None) -> Any:
        seen["dates"] = dates
        return {
            "status": "ok",
            "results": [{"date": d, "payload": {"data": {"route_itineraries": []}}} for d in dates],
        }

    monkeypatch.setattr(adapter._solver, "solve_multi", fake_solve_multi)
    dates = (date(2026, 9, 10), date(2026, 9, 11), date(2026, 9, 12))
    q = SearchQuery(origin=_origin(), dest=_dest(), dates=dates, pax=1, mode=Mode.PLANE)
    result = await adapter.search(q)

    assert seen["dates"] == ["2026-09-10", "2026-09-11", "2026-09-12"]
    assert result.status == ResultStatus.EMPTY  # each date legitimately empty, not a failure


async def test_search_blocked_when_solver_fails(monkeypatch: Any) -> None:
    # The Ngenix challenge never resolving (or the solver subprocess dying) is a block,
    # not a silent empty — the admin should see Aeroflot as blocked, not as "no flights".
    adapter = AeroflotDirectAdapter()

    async def fake_solve_multi(target: str, params: dict[str, str], dates: list[str], *, manual: Any = None) -> Any:
        return None

    monkeypatch.setattr(adapter._solver, "solve_multi", fake_solve_multi)
    result = await adapter.search(_query())
    assert result.status == ResultStatus.BLOCKED


async def test_search_blocked_when_a_single_date_is_blocked(monkeypatch: Any) -> None:
    # One date whose capture failed must not sink the window, but it must be reported
    # as blocked so the caller knows the result is incomplete.
    adapter = AeroflotDirectAdapter()

    async def fake_solve_multi(target: str, params: dict[str, str], dates: list[str], *, manual: Any = None) -> Any:
        return {"status": "ok", "results": [{"date": "2026-09-10", "blocked": True}]}

    monkeypatch.setattr(adapter._solver, "solve_multi", fake_solve_multi)
    result = await adapter.search(_query())
    assert result.status == ResultStatus.BLOCKED


def test_as_utc_treats_naive_as_already_utc() -> None:
    naive = datetime(2026, 9, 10, 12, 0)
    assert _as_utc(naive) == datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)


def test_as_utc_converts_aware_instead_of_overwriting_offset() -> None:
    # regression: `.replace(tzinfo=utc)` on an aware datetime silently discards its real
    # offset instead of converting — this proves `_as_utc` converts, not overwrites.
    from zoneinfo import ZoneInfo

    aware = datetime(2026, 9, 10, 15, 0, tzinfo=ZoneInfo("Europe/Moscow"))  # UTC+3
    assert _as_utc(aware) == datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)