from __future__ import annotations

import asyncio
import base64
import logging

from aiogram import Bot, Router
from aiogram.filters import BaseFilter
from aiogram.types import BufferedInputFile, Message

from aviapars.config import settings

log = logging.getLogger(__name__)

router = Router(name="manual_prompt")

# The admin gets a timeout to answer the captcha prompt; after it the search reports
# BLOCKED instead of hanging forever. The solver subprocess waits for the angle outside
# its own solve timeout (see solver/client.py), so this is the only deadline here.
_PROMPT_TIMEOUT_S = 180

_pending: asyncio.Future[int] | None = None


class _AdminMessage(BaseFilter):
    """Only the admin's messages may answer a pending prompt — everyone else's (and
    the admin's own messages when no prompt is active) must fall through to the wizard
    routers untouched."""

    async def __call__(self, message: Message) -> bool:
        return (
            _pending is not None
            and not _pending.done()
            and message.from_user is not None
            and message.from_user.id == settings.admin_tg_id
            and not (message.text or "").startswith("/")
        )


async def ask_captcha_angle(bot: Bot, screenshot_b64: str, dom: int) -> int | None:
    """Sends the captcha screenshot to the admin and waits for the rotation angle as a
    reply. Returns None on timeout — the caller then reports BLOCKED."""
    global _pending
    if _pending is not None and not _pending.done():
        _pending.cancel()
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[int] = loop.create_future()
    _pending = fut
    try:
        photo = BufferedInputFile(base64.b64decode(screenshot_b64), filename="captcha.png")
        await bot.send_photo(
            settings.admin_tg_id,
            photo,
            caption=(
                f"S7-капча: автооценка угла ({dom}°) не сработала. "
                "Пришли угол поворота картинки (0–360), чтобы выровнять её."
            ),
        )
        return await asyncio.wait_for(fut, timeout=_PROMPT_TIMEOUT_S)
    except (TimeoutError, asyncio.CancelledError):
        return None
    finally:
        if _pending is fut:
            _pending = None


@router.message(_AdminMessage())
async def on_admin_reply(message: Message) -> None:
    assert _pending is not None and not _pending.done()  # guaranteed by _AdminMessage
    text = (message.text or "").strip()
    try:
        angle = int(text) % 360
    except ValueError:
        await message.answer("Нужно целое число градусов (0–360).")
        return
    _pending.set_result(angle)
    await message.answer(f"Угол {angle}° применён, солвер продолжает.")
