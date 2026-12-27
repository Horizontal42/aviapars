from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Protocol, Sequence
from zoneinfo import ZoneInfo

import aiosqlite
from aiogram.exceptions import TelegramRetryAfter

from aviapars.db.models import Route, User
from aviapars.db.repo_jobs import Job, JobsRepo
from aviapars.db.repo_notifications import NotificationsRepo
from aviapars.domain.combiner import Itinerary, itinerary_modes
from aviapars.domain.dealer import threshold_for
from aviapars.notify.dedupe import DedupeGate
from aviapars.telegram.format import format_deal_card

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _DealMeta:
    itinerary_hash: str
    dedupe_key: str
    mode: str
    depart_date: str
    tier: str


class TelegramSender(Protocol):
    """Structural subset of aiogram's Bot that Notifier actually needs — Bot's
    real send_message() has many more optional params and returns a Message,
    both compatible with this narrower Protocol at the call sites that use it."""

    async def send_message(self, chat_id: int, text: str) -> object: ...


class Notifier:
    """Formats, dedupes, respects quiet hours, sends (§2/§9). The only piece
    of the pipeline that touches Telegram for outbound deal messages.
    """

    def __init__(
        self,
        bot: TelegramSender,
        notifications_repo: NotificationsRepo,
        jobs_repo: JobsRepo,
        dedupe: DedupeGate,
        *,
        cooldown_h: int,
        daily_cap: int,
        source_names: dict[str, str] | None = None,
    ) -> None:
        self._bot = bot
        self._repo = notifications_repo
        self._jobs = jobs_repo
        self._dedupe = dedupe
        self._cooldown_h = cooldown_h
        self._daily_cap = daily_cap
        self._source_names = source_names or {}

    def _build_metadata(self, route: Route, itinerary: Itinerary, confirmed: bool, now: datetime) -> _DealMeta:
        all_legs = [leg for offer in itinerary.offers for leg in offer.legs]
        depart_date = all_legs[0].depart_local.date().isoformat()
        mode = "+".join(dict.fromkeys(leg.mode.value for leg in all_legs))
        itinerary_hash = _combined_hash(itinerary)
        # Per send, not per calendar day. Found live: the key used to end in `now.date()`,
        # so the second legitimate send of one trip in a day (cooldown is 12h, shorter than
        # a day) hit `ON CONFLICT DO NOTHING` and left no row — the cooldown never advanced
        # past the *first* send, and every following poll re-passed can_send() and enqueued
        # the same deal again. Route 1 had four identical queued digest jobs from four
        # consecutive hourly polls this way. The gate that actually dedupes is DedupeGate,
        # which reads these rows; the UNIQUE constraint's job is only to stop one send from
        # being written twice.
        dedupe_key = f"{route.id}:{itinerary_hash}:{now.isoformat(timespec='seconds')}"
        tier = "confirmation" if confirmed else "discovery"
        return _DealMeta(
            itinerary_hash=itinerary_hash,
            dedupe_key=dedupe_key,
            mode=mode,
            depart_date=depart_date,
            tier=tier,
        )

    async def _defer_deal(self, user: User, route: Route, itinerary: Itinerary, meta: _DealMeta, text: str, now: datetime) -> bool:
        # Record now, not at delivery — can_send() above reads notifications_sent, and
        # without this the dedupe gate can't see a deferred deal at all: the same price
        # would be re-enqueued on every poll cycle for the rest of the night instead of
        # being suppressed by the cooldown it's supposed to respect. Same reasoning
        # covers digest mode: without recording at enqueue time, a route polled again
        # before its digest fires could queue the same qualifying price twice.
        try:
            await self._repo.record(
                route_id=route.id,
                dedupe_key=meta.dedupe_key,
                itinerary_hash=meta.itinerary_hash,
                price_minor=itinerary.price_minor,
                mode=meta.mode,
                depart_date=meta.depart_date,
                tier_at_send=meta.tier,
                sent_at=now,
            )
        except aiosqlite.IntegrityError:
            # route_id's FK — the route was deleted between crosses_threshold() finding
            # this deal and getting here (a slow multi-adapter search leaves a wide window
            # for that race). Nothing to defer for a route that no longer exists.
            log.warning("route %s vanished before its deferred deal could be recorded", route.id)
            return False
        digest = route.notification_mode == "digest"
        await self._jobs.enqueue(
            "notify",
            route_id=route.id,
            run_after=next_digest_delivery(user, now) if digest else next_quiet_hours_end(user, now),
            payload={
                "chat_id": user.tg_user_id,
                "text": text,
                # Which kind of deferral this was, because delivery treats them differently:
                # digest deals for one chat are combined into a single message, while a deal
                # merely waiting out quiet hours belongs to an `instant` route and stays its
                # own message — "instant" has to keep meaning one deal, one notification.
                "digest": digest,
            },
        )
        log.info(
            "deferred deal for route %s: %s %s on %s (hash %s)",
            route.id, meta.mode, itinerary.price_minor, meta.depart_date, meta.itinerary_hash,
        )
        return False

    async def _send_immediate(
        self, user: User, route: Route, itinerary: Itinerary, meta: _DealMeta, text: str, now: datetime
    ) -> bool:
        await _send_with_retry(self._bot, user.tg_user_id, text)
        try:
            await self._repo.record(
                route_id=route.id,
                dedupe_key=meta.dedupe_key,
                itinerary_hash=meta.itinerary_hash,
                price_minor=itinerary.price_minor,
                mode=meta.mode,
                depart_date=meta.depart_date,
                tier_at_send=meta.tier,
                sent_at=now,
            )
        except aiosqlite.IntegrityError:
            # Same race as above, but the message is already sent by this point — recording
            # is bookkeeping for dedupe/history, not a precondition for delivery, so a route
            # deleted out from under us here is a log line, not a reason to report failure.
            log.warning("route %s vanished right after its deal was sent (dedupe row not recorded)", route.id)
        # No log line here before this fix — the only way to answer "why did I get notified
        # three times tonight" was to guess from notifications_sent, which doesn't record
        # *why* a poll considered something new (a different depart_date within a flexible
        # window is a legitimately distinct itinerary_hash, not a duplicate).
        log.info(
            "sent deal for route %s: %s %s on %s (hash %s)",
            route.id, meta.mode, itinerary.price_minor, meta.depart_date, meta.itinerary_hash,
        )
        return True

    async def send_deal(
        self, *, user: User, route: Route, itinerary: Itinerary, confirmed: bool, now: datetime | None = None
    ) -> bool:
        """Returns True if delivered now, False if suppressed or deferred (§9
        anti-noise, still applies alongside the threshold gate in
        domain/dealer.py). `itinerary` may be a direct offer (one leg) or a
        hub-composed one (two, §8) — dedupe/records key off a hash of the
        whole itinerary, not a single offer. `now` is injectable for tests;
        real callers never pass it.

        Delivery timing branches on two independent things, both landing in
        the same deferral mechanism: actual quiet hours, and
        `route.notification_mode == "digest"`. A digest route defers *every*
        qualifying deal — each is still its own message with its own
        dedupe/cooldown/cap accounting, just all delivered together at the
        next quiet_hours_end instead of one by one through the day. This is
        deliberately not "keep only the cheapest deal of the day": two
        distinct qualifying prices found the same day should read as two
        notifications, not collapse into one."""
        now = now or datetime.now(timezone.utc)
        meta = self._build_metadata(route, itinerary, confirmed, now)

        allowed = await self._dedupe.can_send(
            route_id=route.id,
            itinerary_hash=meta.itinerary_hash,
            now=now,
            cooldown_h=self._cooldown_h,
            daily_cap=self._daily_cap,
            day_start_utc=_local_day_start_utc(user, now),
        )
        if not allowed:
            return False

        text = format_deal_card(
            route.title,
            itinerary,
            # the ceiling this itinerary was actually judged against, not necessarily
            # route.max_price — see domain/dealer.threshold_for
            threshold_minor=threshold_for(route, itinerary_modes(itinerary)),
            confirmed=confirmed,
            source_names=self._source_names,
        )

        if is_quiet_hours(user, now) or route.notification_mode == "digest":
            return await self._defer_deal(user, route, itinerary, meta, text, now)

        return await self._send_immediate(user, route, itinerary, meta, text, now)

    async def deliver_pending(self, jobs: Sequence[Job]) -> list[int]:
        """Delivery half of a deferral — every due kind='notify' job at once (§9).

        Takes the whole due batch rather than one job because that is the only point
        where a digest can be assembled: each qualifying deal is staged as its own job,
        with its own dedupe/cooldown/cap accounting (which stays per-deal and unchanged),
        and "one message a day" is a statement about delivery, not about which deals
        qualify. Digest jobs are therefore grouped by chat here and sent as one message;
        quiet-hours deferrals of `instant` routes stay one message each.

        One message *per user*, not per route: a user watching three routes wants one
        roundup, and each card already names its own route in its header. Cards are
        ordered by route so a multi-route digest reads in blocks.

        Returns the ids of the jobs whose content actually went out, so the caller can
        mark exactly those done. The notifications_sent rows were already written when
        the jobs were enqueued (see send_deal) — writing them again here would violate
        dedupe_key's UNIQUE constraint.
        """
        delivered: list[int] = []
        digests: dict[int, list[Job]] = {}
        for job in jobs:
            if job.payload.get("digest"):
                try:
                    chat_id = int(job.payload["chat_id"])
                except (KeyError, TypeError, ValueError):
                    log.exception("digest job %s: invalid chat_id payload", job.id)
                    continue
                digests.setdefault(chat_id, []).append(job)
                continue
            try:
                await _send_with_retry(self._bot, job.payload["chat_id"], job.payload["text"])
            except Exception:
                log.exception("notify job %s: delivery failed", job.id)
                continue
            delivered.append(job.id)

        for chat_id, group in digests.items():
            ordered = sorted(group, key=lambda j: (j.route_id or 0, j.id))
            try:
                for text in digest_messages([str(j.payload["text"]) for j in ordered]):
                    await _send_with_retry(self._bot, chat_id, text)
            except Exception:
                log.exception("digest delivery to chat %s failed (%d deal(s))", chat_id, len(ordered))
                continue
            delivered.extend(j.id for j in ordered)
            log.info("delivered digest to chat %s: %d deal(s) in one message", chat_id, len(ordered))
        return delivered


async def _send_with_retry(bot: TelegramSender, chat_id: int, text: str) -> None:
    """One retry after Telegram's flood wait — a burst of deals into the same chat routinely
    trips per-chat flood control on the very next send. TelegramRetryAfter is a sibling of
    TelegramBadRequest, not a subclass, so an uncaught one here used to fall straight through
    to the scheduler tick's outer `except Exception: log.exception(...)`, silently dropping
    the deal (record() below never runs, so it just waits for the next poll cycle instead of
    delivering now — see screen.py's Screen for the same fix on the menu-render side)."""
    try:
        await bot.send_message(chat_id, text)
    except TelegramRetryAfter as exc:
        await asyncio.sleep(exc.retry_after)
        await bot.send_message(chat_id, text)


# Telegram rejects a message over 4096 characters outright, so a digest that grew past it
# would fail as a whole and lose every deal in it. Split below the limit instead, with room
# for the continuation header.
DIGEST_MESSAGE_LIMIT = 3800
_DIGEST_DIVIDER = "\n\n———\n\n"


def digest_messages(cards: Sequence[str], *, limit: int = DIGEST_MESSAGE_LIMIT) -> list[str]:
    """One message carrying every card, split only if Telegram's size limit forces it.

    Cards are kept whole and divided by a rule rather than run together — the day's finds
    are separate deals, not one merged card, and each already renders as its own block.
    """
    if not cards:
        return []
    chunks: list[list[str]] = [[]]
    length = 0
    for card in cards:
        addition = len(card) + len(_DIGEST_DIVIDER)
        if chunks[-1] and length + addition > limit:
            chunks.append([])
            length = 0
        chunks[-1].append(card)
        length += addition

    total = len(cards)
    messages: list[str] = []
    for i, chunk in enumerate(chunks):
        header = f"<b>📬 Дайджест</b> · {total} {_plural(total, 'находка', 'находки', 'находок')}"
        if i:
            header = "<b>📬 Дайджест</b> · продолжение"
        messages.append(header + "\n\n" + _DIGEST_DIVIDER.join(chunk))
    return messages


def _plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def _combined_hash(itinerary: Itinerary) -> str:
    """Stable identity for dedupe (§9) — "have I already told them about this trip".

    A direct itinerary uses its group key (domain/grouping._group_key): flight number
    when any source knows one, route+date+stops when none does. Deliberately not the
    per-offer `itinerary_hash`, which is source-scoped by construction (every adapter
    mixes its own id into it) — that is precisely why one flight priced by Aeroflot and
    by Travelpayouts used to pass the cooldown gate twice and arrive as two messages.

    A hub itinerary has no group key and still hashes its legs' own offer hashes: it is
    identified by the pair of legs it composes, and nothing groups those across sources.
    """
    joined = itinerary.group_key or "|".join(o.itinerary_hash for o in itinerary.offers)
    return hashlib.sha256(joined.encode()).hexdigest()[:16]


def _local_day_start_utc(user: User, now_utc: datetime) -> datetime:
    """The daily notification cap (§9) is meant as "N per calendar day for
    this user", not "N per UTC day" — without this, a user east of Moscow
    sees their cap reset mid-afternoon local time (or west of it, midway
    through the previous evening), not at their own midnight."""
    local = now_utc.astimezone(ZoneInfo(user.tz))
    start_of_day = datetime.combine(local.date(), time.min, tzinfo=local.tzinfo)
    return start_of_day.astimezone(timezone.utc)


def is_quiet_hours(user: User, now_utc: datetime) -> bool:
    local = now_utc.astimezone(ZoneInfo(user.tz))
    start = _parse_hhmm(user.quiet_hours_start)
    end = _parse_hhmm(user.quiet_hours_end)
    t = local.time()
    if start <= end:
        return start <= t < end
    return t >= start or t < end  # wraps midnight, e.g. 23:00-08:00


def next_digest_delivery(user: User, now_utc: datetime) -> datetime:
    """When this user's daily roundup should land.

    `user.digest_time` unset keeps the original behaviour exactly — the digest rides the
    end of quiet hours. Set, it is the next occurrence of that local time, *unless* that
    instant falls inside the quiet window, in which case quiet hours win and the digest
    waits for their end. "Do not disturb" is the stronger of the two promises, and a
    digest is precisely the kind of message that can wait a few hours.
    """
    if not user.digest_time:
        return next_quiet_hours_end(user, now_utc)
    local = now_utc.astimezone(ZoneInfo(user.tz))
    candidate = datetime.combine(local.date(), _parse_hhmm(user.digest_time), tzinfo=local.tzinfo)
    if candidate <= local:
        candidate += timedelta(days=1)
    candidate_utc = candidate.astimezone(timezone.utc)
    if is_quiet_hours(user, candidate_utc):
        return next_quiet_hours_end(user, candidate_utc)
    return candidate_utc


def next_quiet_hours_end(user: User, now_utc: datetime) -> datetime:
    local = now_utc.astimezone(ZoneInfo(user.tz))
    end = _parse_hhmm(user.quiet_hours_end)
    candidate = datetime.combine(local.date(), end, tzinfo=local.tzinfo)
    if candidate <= local:
        candidate += timedelta(days=1)
    return candidate.astimezone(timezone.utc)


def _parse_hhmm(value: str) -> time:
    hh, mm = value.split(":")
    return time(hour=int(hh), minute=int(mm))
