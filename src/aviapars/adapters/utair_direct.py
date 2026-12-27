from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from curl_cffi.requests import AsyncSession

from aviapars.adapters.base import (
    CURL_FORCE_IPV4,
    HealthStatus,
    Leg,
    Mode,
    Offer,
    RateLimitPolicy,
    ResultStatus,
    SearchQuery,
    SearchResult,
    Tier,
    build_search_result,
    probe_dates_total_timeout_s,
    with_dns_retry,
)
from aviapars.solver.client import BrowserSolverClient

SCHEDULE_URL = "https://b.utair.ru/schedule/api/v1/schedule"
AVAILABILITY_URL = "https://b.utair.ru/api/v1/flights/getavailability/"
_API_HEADERS = {"Platform": "desktop"}

SessionGetter = Callable[[], Awaitable[dict[str, Any] | None]]
SessionSetter = Callable[[dict[str, Any], datetime], Awaitable[None]]


class UtairDirectAdapter:
    """Confirmation-tier direct scrape of Utair's own booking API (b.utair.ru).

    The SPA on www.utair.ru stores its access token in localStorage
    (`utair_app_clientSession` -> data.accessToken) and Qrator sets the cookies the
    API accepts; both are harvested by the browser solver (non-headless under xvfb),
    then the schedule + getavailability endpoints are replayed through curl_cffi with
    `Authorization: Bearer <token>` + `Platform: desktop` + the harvested cookies —
    verified live 2026-12-26 that this replay returns 200 with real data.

    Legs and prices both come from getavailability: its `segments.AirSegment` entries
    carry flight number, carrier, local and UTC times, and its `offers` carry the fare
    prices. The schedule endpoint is fetched alongside (it is the route's liveness
    signal) but currently returns an empty `flights` array for the routes this bot
    probes, so it is not the parsing source.

    The token is cached via injected `session_getter`/`session_setter` callables with a
    TTL and refreshed when the solver fails or the API rejects it with 401.
    """

    id = "utair_direct"
    display_name = "ЮТэйр"
    modes = frozenset({Mode.PLANE})
    tier = Tier.CONFIRMATION
    countries: frozenset[str] | None = None
    supports_batch_dates = False
    request_timeout_s = 20
    total_timeout_s: int

    def __init__(
        self,
        *,
        session_getter: SessionGetter | None = None,
        session_setter: SessionSetter | None = None,
        rate_limit: RateLimitPolicy | None = None,
        cache_ttl_s: int = 1800,
        solver_timeout_s: float = 180,
        session_ttl_s: int = 1500,
    ) -> None:
        self.rate_limit = rate_limit or RateLimitPolicy(min_interval_s=15.0)
        self.default_cache_ttl_s = cache_ttl_s
        self._session_getter = session_getter
        self._session_setter = session_setter
        self._solver = BrowserSolverClient(timeout_s=solver_timeout_s)
        self._session_ttl_s = session_ttl_s
        # One browser solve per search() (token cached across dates), plus two API
        # requests per probe date.
        self.total_timeout_s = probe_dates_total_timeout_s(
            self.request_timeout_s, setup_s=solver_timeout_s
        )

    async def search(self, q: SearchQuery) -> SearchResult:
        if q.mode != Mode.PLANE:
            return SearchResult(status=ResultStatus.EMPTY, offers=[], partial=False)
        if not q.origin.iata or not q.dest.iata or not q.dates:
            return SearchResult(status=ResultStatus.EMPTY, offers=[], partial=False, error="missing iata/date")

        session = await self._get_session()
        if session is None:
            return build_search_result([], blocked=True)

        offers: list[Offer] = []
        blocked = False
        for depart_date in q.dates:
            day_offers, ok = await self._fetch_day(q, depart_date, session)
            if not ok and session.get("stale"):
                # 401 mid-loop: the cached token died server-side — refresh once and retry.
                fresh = await self._get_session(force=True)
                if fresh is None:
                    blocked = True
                    break
                session = fresh
                day_offers, ok = await self._fetch_day(q, depart_date, session)
            if not ok:
                blocked = True
                break
            offers.extend(day_offers)

        return build_search_result(offers, blocked=blocked)

    async def _get_session(self, *, force: bool = False) -> dict[str, Any] | None:
        if not force and self._session_getter is not None:
            cached = await self._session_getter()
            if cached and cached.get("token"):
                return {"token": cached["token"], "cookies": cached.get("cookies") or {}, "stale": False}
        solved = await self._solver.solve("utair", {})
        if solved is None or solved.get("status") != "ok" or not solved.get("token"):
            return None
        session = {"token": solved["token"], "cookies": solved.get("cookies") or {}, "stale": False}
        if self._session_setter is not None:
            expires_at = datetime.now(timezone.utc) + timedelta(seconds=self._session_ttl_s)
            await self._session_setter({"token": session["token"], "cookies": session["cookies"]}, expires_at)
        return session

    async def _fetch_day(
        self, q: SearchQuery, depart_date: date, session: dict[str, Any]
    ) -> tuple[list[Offer], bool]:
        headers = {**_API_HEADERS, "Authorization": f"Bearer {session['token']}"}
        session_kwargs: dict[str, Any] = {
            "impersonate": "chrome",
            "timeout": self.request_timeout_s,
            "curl_options": CURL_FORCE_IPV4,
            "cookies": session["cookies"],
        }
        async with AsyncSession(**session_kwargs) as http:
            schedule_params = {
                "departureCityCode": q.origin.iata,
                "arrivalCityCode": q.dest.iata,
                "departureDate": depart_date.isoformat(),
                "isDirect": "true",
                "limit": "100",
                "onlyUpcoming": "true",
                "planeTypes": "airplane",
            }
            avail_params = {
                "json": json.dumps(
                    {
                        "date_range": 3,
                        "adult_count": q.pax,
                        "child_count": 0,
                        "infant_count": 0,
                        "owrt": "OW",
                        "outbound_date": depart_date.strftime("%d.%m.%Y"),
                        "departure_point": q.origin.iata,
                        "arrival_point": q.dest.iata,
                    },
                    separators=(",", ":"),
                )
            }
            try:
                # Fetched alongside as the route's liveness signal; its `flights` array
                # is currently empty for the routes this bot probes, so offers are
                # parsed from getavailability below, not from here.
                await with_dns_retry(lambda: http.get(SCHEDULE_URL, params=schedule_params, headers=headers))
                resp = await with_dns_retry(
                    lambda: http.get(AVAILABILITY_URL, params=avail_params, headers=headers)
                )
            except Exception:
                return [], False
            if resp.status_code == 401:
                session["stale"] = True
                return [], False
            if resp.status_code != 200:
                return [], False
            try:
                payload = resp.json()
            except ValueError:
                return [], False

        return self._parse_offers(payload, q, depart_date), True

    def _parse_offers(self, payload: dict[str, Any], q: SearchQuery, depart_date: date) -> list[Offer]:
        offers: list[Offer] = []
        now = datetime.now(timezone.utc)
        currency = (payload.get("currency") or q.currency).upper()

        for direction in (payload.get("directions") or {}).get("GetAvailabilityDirection") or []:
            for flight in (direction.get("flights") or {}).get("GetAvailabilityFlight") or []:
                segments = (flight.get("segments") or {}).get("AirSegment") or []
                fares = (flight.get("offers") or {}).get("GetAvailabilityFare") or []
                if not segments or not fares:
                    continue

                bookable = [f for f in fares if int(f.get("seat_count") or 0) > 0]
                cheapest = min(bookable or fares, key=lambda f: Decimal(str(f["price"])))

                legs: list[Leg] = []
                for seg in segments:
                    dep_time_raw = seg.get("departure_time")
                    dep_time = dep_time_raw[0] if isinstance(dep_time_raw, list) and dep_time_raw else dep_time_raw
                    if not isinstance(dep_time, str) or not dep_time:
                        continue
                    dep_local = datetime.strptime(f"{seg['departure_date']} {dep_time}", "%d.%m.%Y %H:%M")
                    arr_local = datetime.strptime(
                        f"{seg['arrival_date']} {seg['arrival_time']}", "%d.%m.%Y %H:%M"
                    )
                    dep_utc = datetime.strptime(seg["departure_utc"], "%d.%m.%Y %H:%M:%S").replace(
                        tzinfo=timezone.utc
                    )
                    arr_utc = datetime.strptime(seg["arrival_utc"], "%d.%m.%Y %H:%M:%S").replace(
                        tzinfo=timezone.utc
                    )
                    offset = dep_local - dep_utc.replace(tzinfo=None)
                    total_minutes = int(offset.total_seconds() // 60)
                    sign = "+" if total_minutes >= 0 else "-"
                    total_minutes = abs(total_minutes)
                    tz_name = f"{sign}{total_minutes // 60:02d}:{total_minutes % 60:02d}"
                    legs.append(
                        Leg(
                            mode=Mode.PLANE,
                            from_place=q.origin,
                            to_place=q.dest,
                            depart_utc=dep_utc,
                            depart_local=dep_local,
                            carrier=seg.get("oak_full_name") or seg.get("ak_full_name"),
                            number=seg.get("flight_number"),
                            arrive_utc=arr_utc,
                            arrive_local=arr_local,
                            tz=tz_name,
                            time_precision="exact",
                        )
                    )

                if not legs:
                    continue
                duration = int(flight.get("duration") or 0) // 60 or None
                itinerary_hash = hashlib.sha256(
                    f"{self.id}|{q.origin.iata}|{q.dest.iata}|{depart_date.isoformat()}|"
                    f"{legs[0].number}|{cheapest.get('offer_id')}".encode()
                ).hexdigest()[:16]

                offers.append(
                    Offer(
                        legs=tuple(legs),
                        price_minor=round(Decimal(str(cheapest["price"])) * 100),
                        currency=currency,
                        deep_link=None,
                        source_id=self.id,
                        tier=Tier.CONFIRMATION,
                        observed_at=now,
                        source_cached_at=now,
                        expires_at=None,
                        confidence=1.0,
                        itinerary_hash=itinerary_hash,
                        duration_minutes=duration,
                    )
                )
        return offers

    async def health_check(self) -> HealthStatus:
        try:
            session = await self._get_session()
            if session is None:
                return HealthStatus(ok=False, detail="no token")
            params = {
                "departureCityCode": "LED",
                "arrivalCityCode": "MOW",
                "departureDate": date.today().isoformat(),
                "isDirect": "true",
                "limit": "100",
                "onlyUpcoming": "true",
                "planeTypes": "airplane",
            }
            async with AsyncSession(
                impersonate="chrome",
                timeout=self.request_timeout_s,
                curl_options=CURL_FORCE_IPV4,
                cookies=session["cookies"],
            ) as http:
                resp = await http.get(
                    SCHEDULE_URL,
                    params=params,
                    headers={**_API_HEADERS, "Authorization": f"Bearer {session['token']}"},
                )
            if resp.status_code == 401:
                fresh = await self._get_session(force=True)
                if fresh is None:
                    return HealthStatus(ok=False, detail="401 (refresh failed)")
                async with AsyncSession(
                    impersonate="chrome",
                    timeout=self.request_timeout_s,
                    curl_options=CURL_FORCE_IPV4,
                    cookies=fresh["cookies"],
                ) as http:
                    resp = await http.get(
                        SCHEDULE_URL,
                        params=params,
                        headers={**_API_HEADERS, "Authorization": f"Bearer {fresh['token']}"},
                    )
            return HealthStatus(ok=resp.status_code == 200, detail=str(resp.status_code))
        except Exception as exc:  # health_check should never crash the caller (§5 rule 1 spirit)
            return HealthStatus(ok=False, detail=str(exc))
