from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import aiohttp

from aviapars.adapters.base import (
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
)
from aviapars.solver.client import BrowserSolverClient

LOCATIONS_URL = "https://locations.api.s7.ru/completion/completions/locations/airports/ru/{code}"
AIR_URL = "https://ibe.s7.ru/air"
LOCATIONS_HEADERS = {
    "Origin": "https://ibe.s7.ru",
    "Referer": "https://ibe.s7.ru/",
    "X-Client-Id": "ibe",
    "Accept": "*/*",
}

SessionGetter = Callable[[], Awaitable[dict[str, Any] | None]]
SessionSetter = Callable[[dict[str, Any], datetime], Awaitable[None]]
# async (screenshot_b64, dom) -> angle degrees (0-360) or None on timeout.
ManualPrompt = Callable[[str, int], Awaitable[int | None]]


class S7DirectAdapter:
    """Confirmation-tier direct scrape of S7's own booking search (ibe.s7.ru).

    ibe.s7.ru fronts a Group-IB ("ServicePipe") antibot that signs every request with
    per-call headers (`x-gib-fgsscw-s7-ibe`, `x-gib-gsscw-s7-ibe`), so a plain curl_cffi
    replay with harvested cookies never works (docs/sources/s7.md). The only path that
    does work is driving the real search from inside the live page, where the antibot
    SDK signs the request for us — that is what the browser solver subprocess does:
    non-headless chromium under xvfb-run passes the rotated-image captcha (automatic
    angle estimate first, manual admin prompt as the reliable fallback), then the
    payload is captured from the page's own fetch.

    `manual_prompt` must be wired by __main__.setup_registry to the admin prompt
    (telegram/manual_prompt.py sends the captcha screenshot to the admin and waits for
    the angle as a reply): it receives the captcha screenshot as base64 PNG plus the
    solver's estimated angle, and returns the angle the admin picked (or None on
    timeout -> BLOCKED).

    `session_getter`/`session_setter` are kept for constructor compatibility with
    __main__.py but are no longer used — cookies no longer help now that the cheap
    replay path is gone.
    """

    id = "s7_direct"
    display_name = "S7 Airlines"
    modes = frozenset({Mode.PLANE})
    tier = Tier.CONFIRMATION
    countries: frozenset[str] | None = None  # S7 flies international routes too, no restriction (§5)
    supports_batch_dates = False
    request_timeout_s = 20
    # Not a class constant like every other adapter's: the browser solve is a constructor
    # param, and it is the single biggest term in this adapter's worst case — a flat class
    # value would silently understate the ceiling for any caller that raises solver_timeout_s.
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
        manual_prompt: ManualPrompt | None = None,
    ) -> None:
        self.rate_limit = rate_limit or RateLimitPolicy(min_interval_s=15.0)
        self.default_cache_ttl_s = cache_ttl_s
        self._manual_prompt = manual_prompt
        self._solver = BrowserSolverClient(timeout_s=solver_timeout_s)
        self._location_id_cache: dict[str, str] = {}
        # One browser session for the whole date window: the captcha is solved once and
        # reused across every date, preceded by 2 location lookups (memoised after the
        # first call). The solve term is the single biggest cost — a single challenge
        # could eat the entire budget and the outer asyncio.timeout would throw away
        # offers that were already collected.
        self.total_timeout_s = probe_dates_total_timeout_s(
            self.request_timeout_s, setup_s=2 * self.request_timeout_s + solver_timeout_s
        )

    async def search(self, q: SearchQuery) -> SearchResult:
        if q.mode != Mode.PLANE:
            return SearchResult(status=ResultStatus.EMPTY, offers=[], partial=False)
        if not q.origin.iata or not q.dest.iata or not q.dates:
            return SearchResult(status=ResultStatus.EMPTY, offers=[], partial=False, error="missing iata/date")

        async with aiohttp.ClientSession() as loc_session:
            origin_id = await self._resolve_location_id(loc_session, q.origin.iata)
            dest_id = await self._resolve_location_id(loc_session, q.dest.iata)
        if origin_id is None or dest_id is None:
            return SearchResult(status=ResultStatus.EMPTY, offers=[], partial=False, error="location not found")

        # One browser session for the whole date window: the captcha is solved once and
        # reused across every date, so a multi-date search costs one solve (and at most
        # one manual prompt) instead of one per date.
        base_params = {
            "AA1": q.dest.iata,
            "DA1": q.origin.iata,
            "CUR": q.currency,
            "TA": str(q.pax),
            "TC": "0",
            "LAN": "ru",
            "FSC1": "1",
            "FLC": "1",
            "DLI1": origin_id,
            "ALI1": dest_id,
        }
        dates = [d.isoformat() for d in q.dates]
        solved = await self._solver.solve_multi("s7_multi", base_params, dates, manual=self._manual)
        if solved is None or solved.get("status") == "need_manual":
            return build_search_result([], blocked=True)

        offers: list[Offer] = []
        blocked = False
        for entry in solved.get("results") or []:
            depart = entry.get("date")
            payload = entry.get("payload")
            if not isinstance(depart, str) or not isinstance(payload, dict):
                blocked = True
                continue
            deep_link = f"{AIR_URL}?{urlencode({**base_params, "DD1": depart})}"
            offers.extend(self._parse_offers(payload, q, date.fromisoformat(depart), deep_link))

        return build_search_result(offers, blocked=blocked, partial=blocked)

    async def _manual(self, info: dict[str, Any]) -> int | None:
        if self._manual_prompt is None:
            return None
        return await self._manual_prompt(info["screenshot_b64"], info["dom"])

    async def _resolve_location_id(self, session: aiohttp.ClientSession, iata: str) -> str | None:
        cached = self._location_id_cache.get(iata)
        if cached is not None:
            return cached
        url = LOCATIONS_URL.format(code=iata)
        try:
            async with session.get(
                url, headers=LOCATIONS_HEADERS, timeout=aiohttp.ClientTimeout(total=self.request_timeout_s)
            ) as resp:
                if resp.status != 200:
                    return None
                payload = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError):
            return None

        items = (payload.get("completion") or {}).get("items") or []
        for item in items:
            if item.get("code") == iata:
                loc_id = str(item["id"])
                self._location_id_cache[iata] = loc_id
                return loc_id
            for child in item.get("children") or []:
                if child.get("code") == iata:
                    loc_id = str(child["id"])
                    self._location_id_cache[iata] = loc_id
                    return loc_id
        return None

    def _parse_offers(
        self, payload: dict[str, Any], q: SearchQuery, depart_date: date, deep_link: str | None = None
    ) -> list[Offer]:
        offers: list[Offer] = []
        now = datetime.now(timezone.utc)
        tz_cache: dict[str, timezone | ZoneInfo] = {}

        for option_set in payload.get("optionSets") or []:
            for flight_option in option_set.get("flightOptions") or []:
                route = flight_option.get("route") or {}
                segments = route.get("segments") or []
                if not segments:
                    continue

                solutions = flight_option.get("solutions") or {}
                available_solutions = [
                    s
                    for s in solutions.values()
                    if s.get("available")
                    and isinstance(((s.get("pricing") or {}).get("total") or {}).get("salePrice"), dict)
                    and "amount" in s["pricing"]["total"]["salePrice"]
                ]
                if not available_solutions:
                    continue
                cheapest = min(
                    available_solutions,
                    key=lambda s: Decimal(str(s["pricing"]["total"]["salePrice"]["amount"])),
                )
                price = cheapest["pricing"]["total"]["salePrice"]

                legs: list[Leg] = []
                for seg in segments:
                    # departureDate/arrivalDate are naive local clock time; the response
                    # gives the real IANA zone per endpoint (verified live: not always the
                    # same zone at both ends), so each side gets localized separately before
                    # conversion — treating either as UTC directly crashed on comparison
                    # against any tz-aware datetime elsewhere in the pipeline (freshness_gate).
                    dep_tz_name = seg.get("departureTimeZone")
                    arr_tz_name = seg.get("arrivalTimeZone")
                    dep_local = datetime.fromisoformat(seg["departureDate"])

                    dep_tz: timezone | ZoneInfo = timezone.utc
                    if dep_tz_name:
                        if dep_tz_name not in tz_cache:
                            tz_cache[dep_tz_name] = ZoneInfo(dep_tz_name)
                        dep_tz = tz_cache[dep_tz_name]
                    dep_utc = dep_local.replace(tzinfo=dep_tz).astimezone(timezone.utc)

                    arr_utc = None
                    if seg.get("arrivalDate"):
                        arr_local = datetime.fromisoformat(seg["arrivalDate"])
                        arr_tz: timezone | ZoneInfo = timezone.utc
                        if arr_tz_name:
                            if arr_tz_name not in tz_cache:
                                tz_cache[arr_tz_name] = ZoneInfo(arr_tz_name)
                            arr_tz = tz_cache[arr_tz_name]
                        arr_utc = arr_local.replace(tzinfo=arr_tz).astimezone(timezone.utc)
                    airline = seg.get("operatingAirline") or {}
                    legs.append(
                        Leg(
                            mode=Mode.PLANE,
                            from_place=q.origin,
                            to_place=q.dest,
                            depart_utc=dep_utc,
                            depart_local=dep_local,
                            carrier=airline.get("name"),
                            number=airline.get("flightNumber"),
                            arrive_utc=arr_utc,
                            tz=dep_tz_name,
                            time_precision="exact",
                        )
                    )

                duration = (route.get("duration") or {}).get("amountInMinutes")
                itinerary_hash = hashlib.sha256(
                    f"{self.id}|{q.origin.iata}|{q.dest.iata}|{depart_date.isoformat()}|"
                    f"{legs[0].number}|{cheapest.get('fareFamily')}".encode()
                ).hexdigest()[:16]

                offers.append(
                    Offer(
                        legs=tuple(legs),
                        price_minor=round(Decimal(str(price["amount"])) * 100),
                        currency=price.get("currency", q.currency).upper(),
                        deep_link=deep_link,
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
            async with aiohttp.ClientSession() as session:
                loc = await self._resolve_location_id(session, "MOW")
            return HealthStatus(ok=loc is not None)
        except Exception as exc:  # health_check should never crash the caller (§5 rule 1 spirit)
            return HealthStatus(ok=False, detail=str(exc))
