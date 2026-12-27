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

    import numpy as np  # type: ignore[import-not-found]
    from PIL import Image  # type: ignore[import-not-found]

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
                if not solved:
                    img = None
                    try:
                        img = await page.query_selector(".captcha-img")
                    except Exception:
                        pass
                    if img is None:
                        return {"error": "captcha vanished before the manual fallback"}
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
                        return {"error": f"manual angle not an integer: {line!r}"}
                    await _drag_captcha(page, angle / 360)
                    await page.wait_for_timeout(_SUCCESS_WAIT_MS)
                    if not await _s7_success(page):
                        return {"error": "manual drag did not solve the captcha"}

            captured = await _capture_s7_payload(page)
            if captured is None:
                return {"error": "search page loaded but payload could not be captured"}
            captured["status"] = "ok"
            return captured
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
