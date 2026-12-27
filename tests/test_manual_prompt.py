from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from aiogram.types import Chat, Message, User

from aviapars.config import settings
from aviapars.telegram import manual_prompt


def _msg(user_id: int, text: str) -> Message:
    return Message(
        message_id=1,
        date=datetime.now(timezone.utc),
        chat=Chat(id=user_id, type="private"),
        from_user=User(id=user_id, is_bot=False, first_name="Test"),
        text=text,
    )


async def test_admin_message_does_not_match_when_no_prompt_is_pending() -> None:
    filt = manual_prompt._AdminMessage()
    manual_prompt._pending = None
    assert await filt(_msg(settings.admin_tg_id, "Москва")) is False


async def test_admin_message_matches_only_while_prompt_is_pending() -> None:
    admin_msg = _msg(settings.admin_tg_id, "120")
    other_msg = _msg(settings.admin_tg_id + 1, "120")
    filt = manual_prompt._AdminMessage()

    loop = asyncio.get_running_loop()
    manual_prompt._pending = loop.create_future()
    try:
        assert await filt(admin_msg) is True
        assert await filt(other_msg) is False

        manual_prompt._pending.set_result(120)
        assert await filt(admin_msg) is False
    finally:
        manual_prompt._pending = None
