"""Standalone entry point: `python -m aviapars.solver.browser_solver <target> k=v k=v ...`

Runs as its own OS process (spawned by BrowserSolverClient, never imported into the
bot's event loop) so patchright/chromium's ~300-400MB footprint is contained to one
short-lived subprocess rather than the bot's own memory. Prints JSON lines to stdout
and exits 0 on success; prints {"error": ...} and exits 1 on any failure. Never
raises past main() — a stack trace on stdout would poison the caller's JSON parse.

Targets:
- s7: drives ibe.s7.ru through the Group-IB rotated-image captcha (non-headless,
  under xvfb-run on the server) and captures the search payload from inside the
  page, where the antibot SDK signs every request. When the automatic angle
  estimate fails, prints {"status": "need_manual", "screenshot_b64": ..., "dom": ...}
  as the first stdout line and waits for an integer angle (degrees, 0-360) on stdin
  before printing the final result line.
- s7_multi: same as s7 but for a whole window of dates in ONE browser session — the
  captcha is solved once and reused, so a multi-date search costs one solve (and at
  most one manual prompt) instead of one per date. Takes the shared search params as
  k=v plus `dates=D1,D2,...`; prints {"status": "ok", "results": [{"date", "payload"}
  | {"date", "blocked"}, ...]} as the single final line.
- aeroflot_multi: loads www.aeroflot.ru through the Ngenix silent-JS challenge once
  per window and replays the search POST from inside the page for each date in
  `dates=D1,D2,...`, returning the same {"status": "ok", "results": [...]} shape.
- utair: loads www.utair.ru and harvests the SPA's localStorage access token plus
  the Qrator cookies the b.utair.ru API accepts.

patchright is an optional dependency (`pip install aviapars[solver]`) — importing
this module must not fail when it isn't installed; only running it should.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import sys
from typing import Any
from urllib.parse import urlencode

_S7_URL = "https://ibe.s7.ru/air"
_UTAIR_URL = "https://www.utair.ru/"
_S7_TIMEOUT_MS = 45000
_CAPTCHA_WAIT_S = 30
_SUCCESS_WAIT_MS = 3500
_AUTO_TARGETS = (0, 90, 0)
_AEROFLOT_SEARCH_URL = "https://www.aeroflot.ru/sbe/flight-search/api/web/v1/flight/search"
_AEROFLOT_TIMEOUT_MS = 45000


def _reexec_under_xvfb() -> None:
    """headless=False needs an X server; on the production VDS there is none, so
    re-exec this very process under `xvfb-run -a` once. Guarded by an env marker so
    the re-exec can never loop."""
    if os.environ.get("DISPLAY") or os.environ.get("AVIAPARS_XVFB"):
        return
    xvfb = shutil.which("xvfb-run")
    if xvfb is None:
        return
    os.environ["AVIAPARS_XVFB"] = "1"
    os.execvp(xvfb, [xvfb, "-a", sys.executable, "-m", "aviapars.solver.browser_solver", *sys.argv[1:]])


def _estimate_angle(png: bytes) -> int:
    """Dominant orientation of the captcha image's gradients, 0-179 degrees.

    Grayscale -> np.gradient -> orientation histogram of gradients weighted by
    magnitude (top 20% percentile only, so flat background never votes). The
    rotated captcha turns the whole picture by a multiple of 90 plus a small skew,
    so the dominant gradient direction is the image's own tilt."""
    import io

    import numpy as np
    from PIL import Image

    arr = np.asarray(Image.open(io.BytesIO(png)).convert("L"), dtype=np.float64)
    gy, gx = np.gradient(arr)
    mag = np.hypot(gx, gy)
    angle = np.rad2deg(np.arctan2(gy, gx)) % 180.0
    mask = mag >= np.percentile(mag, 80)
    hist, _ = np.histogram(angle[mask], bins=180, range=(0.0, 180.0))
    return int(np.argmax(hist))


async def _drag_captcha(page: Any, fraction: float) -> None:
    """Drag the slider button across the control by `fraction` of its travel range.

    Full drag across the control maps linearly to 360deg of CSS rotate() on the
    captcha image — calibrated live 2026-12-26: the button travels control_width -
    button_width (225px of the 275px control), so fraction = correction/360 (auto
    path) or angle/360 (manual) of that travel range."""
    control = await page.query_selector(".captcha-control")
    button = await page.query_selector(".captcha-control-button")
    if control is None or button is None:
        raise RuntimeError("captcha controls not found")
    cb = await control.bounding_box()
    bb = await button.bounding_box()
    if cb is None or bb is None:
        raise RuntimeError("captcha controls have no bounding box")
    start_x = bb["x"] + bb["width"] / 2
    start_y = bb["y"] + bb["height"] / 2
    travel = cb["width"] - bb["width"]
    await page.mouse.move(start_x, start_y)
    await page.mouse.down()
    await page.mouse.move(start_x + fraction * travel, start_y, steps=8)
    await page.mouse.up()


async def _wait_for_captcha(page: Any) -> bool:
    for _ in range(_CAPTCHA_WAIT_S):
        try:
            if await page.query_selector(".captcha-img") is not None:
                return True
        except Exception:
            pass  # page mid-navigation — the captcha may appear after it settles
        await page.wait_for_timeout(1000)
    return False


async def _s7_success(page: Any) -> bool:
    try:
        content = await page.content()
    except Exception:
        return False  # mid-navigation; the next poll will see the settled page
    if "__r_execution" in content:
        return True
    return "oirutpspca" in page.url and len(content) > 30000


async def _capture_s7_payload(page: Any) -> dict[str, Any] | None:
    """Run the search POST from inside the page so the antibot SDK signs it.

    A plain replay with the harvested cookies never works — the SDK hooks fetch and
    adds per-request x-gib-* signatures — so the request has to originate here."""
    content = await page.content()
    import re

    m_exec = re.search(r'__r_execution\s*=\s*"([^"]+)"', content)
    m_conv = re.search(r'__r_ibe_conversation\s*=\s*"([^"]+)"', content)
    if not m_exec or not m_conv:
        return None
    execution, conversation = m_exec.group(1), m_conv.group(1)
    text = await page.evaluate(
        """async ([execution, conversation]) => {
            const body = new URLSearchParams({
                _eventId: 'getExtendedSearchResult',
                clientId: 'ibe',
                execution: execution,
                ibe_conversation: conversation,
            });
            const r = await fetch('/air?execution=' + execution + '&ibe_conversation=' + conversation, {
                method: 'POST',
                headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                body: body.toString(),
            });
            return await r.text();
        }""",
        [execution, conversation],
    )
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    cookies = {c["name"]: c["value"] for c in await page.context.cookies()}
    return {
        "cookies": cookies,
        "payload": payload,
        "execution": execution,
        "conversation": conversation,
    }


async def _solve_captcha(page: Any, url: str, *, manual: bool = True) -> bool:
    """Drive the Group-IB rotated-image captcha to success.

    Tries the automatic angle estimate across `_AUTO_TARGETS` first; on failure falls
    back to the manual admin prompt — but only when `manual` is True. A later date
    re-using an already-passed session calls this with `manual=False`, so the admin is
    never re-prompted for a session that was already cleared. Returns True once the
    captcha is solved (or the page was already past it)."""
    solved = False
    last_dom = 0
    for target in _AUTO_TARGETS:
        try:
            img = await page.query_selector(".captcha-img")
            if img is None:
                break
            shot = await img.screenshot()
            last_dom = _estimate_angle(shot)
            correction = (target - last_dom) % 180
            await _drag_captcha(page, correction / 360)
            await page.wait_for_timeout(_SUCCESS_WAIT_MS)
            if await _s7_success(page):
                solved = True
                break
        except Exception:
            pass  # navigation mid-drag — counts as a failed attempt
        await page.goto(url, wait_until="domcontentloaded", timeout=_S7_TIMEOUT_MS)
        if not await _wait_for_captcha(page):
            break

    if not solved:
        if await _s7_success(page):
            solved = True
    if not solved and manual:
        img = None
        try:
            img = await page.query_selector(".captcha-img")
        except Exception:
            pass
        if img is None:
            return False  # captcha vanished before the manual fallback
        shot = await img.screenshot()
        try:
            last_dom = _estimate_angle(shot)
        except Exception:
            pass
        print(
            json.dumps(
                {
                    "status": "need_manual",
                    "screenshot_b64": base64.b64encode(shot).decode(),
                    "dom": last_dom,
                }
            ),
            flush=True,
        )
        line = await asyncio.to_thread(sys.stdin.readline)
        try:
            angle = int(line.strip())
        except ValueError:
            return False
        await _drag_captcha(page, angle / 360)
        await page.wait_for_timeout(_SUCCESS_WAIT_MS)
        if not await _s7_success(page):
            return False
        solved = True
    return solved


async def _solve_s7(params: dict[str, str]) -> dict[str, Any]:
    from patchright.async_api import async_playwright

    query = urlencode(params)
    url = f"{_S7_URL}?{query}" if query else _S7_URL

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=False, args=["--disable-gpu", "--disable-dev-shm-usage", "--no-sandbox"]
        )
        try:
            page = await browser.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=_S7_TIMEOUT_MS)

            has_captcha = await _wait_for_captcha(page)
            if not has_captcha:
                content = await page.content()
                if "__r_execution" not in content:
                    return {"error": "neither captcha nor search page appeared"}

            if has_captcha:
                if not await _solve_captcha(page, url):
                    return {"error": "captcha not solved"}

            captured = await _capture_s7_payload(page)
            if captured is None:
                return {"error": "search page loaded but payload could not be captured"}
            captured["status"] = "ok"
            return captured
        finally:
            await browser.close()


async def _solve_s7_multi(params: dict[str, str], dates: list[str]) -> dict[str, Any]:
    """One browser session for every date in `dates`.

    The captcha is solved once — on the first date that shows it — and the solved
    session is reused for the rest, so a multi-date search costs one solve (and at
    most one manual prompt) instead of one per date. Each date's payload is captured
    from inside the page, where the antibot SDK signs the request. A date whose
    capture fails, or that re-challenges and cannot be re-solved automatically, is
    reported as {"date", "blocked": true} rather than sinking the whole window."""
    from patchright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=False, args=["--disable-gpu", "--disable-dev-shm-usage", "--no-sandbox"]
        )
        try:
            page = await browser.new_page()
            results: list[dict[str, Any]] = []
            captcha_solved = False
            for depart in dates:
                day_params = dict(params)
                day_params["DD1"] = depart
                url = f"{_S7_URL}?{urlencode(day_params)}"
                await page.goto(url, wait_until="domcontentloaded", timeout=_S7_TIMEOUT_MS)

                if await _wait_for_captcha(page):
                    # The first date that shows a captcha solves it (auto, then manual
                    # once); a later date that re-challenges only gets the automatic
                    # path, so an already-passed session never re-prompts the admin.
                    solved = await _solve_captcha(page, url, manual=not captcha_solved)
                    captcha_solved = captcha_solved or solved
                    if not solved:
                        results.append({"date": depart, "blocked": True})
                        continue

                captured = await _capture_s7_payload(page)
                if captured is None:
                    results.append({"date": depart, "blocked": True})
                else:
                    results.append({"date": depart, "payload": captured["payload"]})
            return {"status": "ok", "results": results}
        finally:
            await browser.close()


SUPPORTED_TARGETS = frozenset({"s7", "s7_multi", "aeroflot_multi", "utair"})


async def _wait_for_aeroflot_challenge(page: Any, timeout_s: int = 30) -> bool:
    """Wait for the Ngenix silent-JS challenge to resolve.

    The challenge block shows "Доступ к сайту временно ограничен..." until the page's
    JS solves it; once resolved the real Aeroflot page loads. Returns True once the
    challenge block is gone."""
    markers = ("доступ к сайту", "ограничен", "bot-challenge", "ngenix")
    for _ in range(timeout_s):
        try:
            body = await page.inner_text("body", timeout=5000)
        except Exception:
            await page.wait_for_timeout(1000)
            continue
        if not body or not body.strip():
            await page.wait_for_timeout(1000)
            continue
        if not any(m in body.lower() for m in markers):
            return True
        await page.wait_for_timeout(1000)
    return False


async def _capture_aeroflot_payload(
    page: Any, origin: str, dest: str, depart: str, pax: str
) -> dict[str, Any] | None:
    """Run the search POST from inside the page so it carries the challenge cookies.

    The Ngenix challenge sets cookies the search API accepts; a plain replay without
    them is rejected. The fetch originates here, after the challenge has resolved."""
    body = {
        "routes": [{"origin": origin, "destination": dest, "departure_date": depart}],
        "country": "RU",
        "lang": "ru",
        "adults": int(pax),
        "cabin": "economy",
        "children": 0,
        "childrenfrgn": 0,
        "infants": 0,
        "award": False,
        "coupons": [],
        "vouchers": [],
        "days": 1,
    }
    js = """async ([url, body]) => {
            const r = await fetch(url, {
                method: 'POST',
                headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
                body: JSON.stringify(body),
            });
            return {status: r.status, text: await r.text()};
        }"""
    response: dict[str, Any] | None = None
    for attempt in range(4):
        try:
            response = await page.evaluate(js, [_AEROFLOT_SEARCH_URL, body])
            break
        except Exception:
            if attempt == 3:
                return None
            # the page navigates right after the challenge resolves; let it settle
            await page.wait_for_timeout(1200 * (attempt + 1))
    if not isinstance(response, dict) or response.get("status") != 200:
        return None
    text = response.get("text")
    if not isinstance(text, str):
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


async def _solve_aeroflot_multi(params: dict[str, str], dates: list[str]) -> dict[str, Any]:
    """One browser session for every date in `dates`.

    The Ngenix challenge is solved once — on the first date — and the solved session is
    reused for the rest, so a multi-date search costs one challenge solve. Each date's
    payload is captured from inside the page, which carries the challenge cookies. A
    date whose capture fails is reported as {"date", "blocked": true} rather than
    sinking the whole window."""
    from patchright.async_api import async_playwright

    origin = params["origin"]
    dest = params["dest"]
    pax = params.get("pax", "1")

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=False, args=["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage"]
        )
        try:
            page = await browser.new_page()
            results: list[dict[str, Any]] = []
            challenge_solved = False
            for depart in dates:
                url_date = depart.replace("-", "")
                url = (
                    f"https://www.aeroflot.ru/ru-ru/sb/search?adults={pax}&infants=0&children=0"
                    f"&childrenfrgn=0&childrenaward=0&cabin=economy&routes={origin}.{url_date}.{dest}"
                )
                await page.goto(url, wait_until="domcontentloaded", timeout=_AEROFLOT_TIMEOUT_MS)
                if not challenge_solved:
                    if not await _wait_for_aeroflot_challenge(page):
                        results.append({"date": depart, "blocked": True})
                        continue
                    challenge_solved = True
                payload = await _capture_aeroflot_payload(page, origin, dest, depart, pax)
                if payload is None:
                    results.append({"date": depart, "blocked": True})
                else:
                    results.append({"date": depart, "payload": payload})
            return {"status": "ok", "results": results}
        finally:
            await browser.close()


async def _solve_utair() -> dict[str, Any]:
    from patchright.async_api import async_playwright

    token_js = (
        "() => { try { const v = localStorage.getItem('utair_app_clientSession');"
        " return v ? JSON.parse(v).data.accessToken : null; } catch (e) { return null; } }"
    )

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=False, args=["--disable-gpu", "--disable-dev-shm-usage", "--no-sandbox"]
        )
        try:
            page = await browser.new_page()
            for _ in range(5):
                try:
                    await page.goto(_UTAIR_URL, wait_until="domcontentloaded", timeout=60000)
                    break
                except Exception:
                    await page.wait_for_timeout(2000)
            token: str | None = None
            for _ in range(60):
                try:
                    token = await page.evaluate(token_js)
                except Exception:
                    token = None
                if token:
                    break
                await page.wait_for_timeout(1000)
            if not token:
                return {"error": "utair access token never appeared in localStorage"}
            cookies = {c["name"]: c["value"] for c in await page.context.cookies()}
            return {"status": "ok", "token": token, "cookies": cookies}
        finally:
            await browser.close()


async def _main() -> int:
    _reexec_under_xvfb()
    if len(sys.argv) < 2:
        print(json.dumps({"error": "usage: browser_solver.py <target> [k=v ...]"}))
        return 1
    target = sys.argv[1]
    params = dict(p.split("=", 1) for p in sys.argv[2:] if "=" in p)

    try:
        if target == "s7":
            result = await _solve_s7(params)
        elif target == "s7_multi":
            dates = [d for d in params.pop("dates", "").split(",") if d]
            if not dates:
                result = {"error": "s7_multi requires dates=D1,D2,..."}
            else:
                result = await _solve_s7_multi(params, dates)
        elif target == "aeroflot_multi":
            dates = [d for d in params.pop("dates", "").split(",") if d]
            if not dates:
                result = {"error": "aeroflot_multi requires dates=D1,D2,..."}
            else:
                result = await _solve_aeroflot_multi(params, dates)
        elif target == "utair":
            result = await _solve_utair()
        else:
            result = None
    except Exception as exc:  # never let a stack trace hit stdout — see module docstring
        print(json.dumps({"error": str(exc)}))
        return 1

    if result is None:
        print(json.dumps({"error": f"unknown target: {target}"}))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("status") == "ok" else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
