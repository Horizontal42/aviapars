from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from aiogram.types import Chat, Message, User

from aviapars.config import settings
from aviapars.telegram.handlers.admin import cmd_s7_session


class _RecordingBot:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def __call__(self, method: Any) -> Message:
        self.sent.append(getattr(method, "text", ""))
        return Message(
            message_id=1, date=datetime.now(timezone.utc), chat=Chat(id=555, type="private")
        )


async def test_s7_session_reports_solver_is_automatic() -> None:
    bot = _RecordingBot()
    message = Message(
        message_id=1,
        date=datetime.now(timezone.utc),
        chat=Chat(id=555, type="private"),
        text="/s7_session",
        from_user=User(id=settings.admin_tg_id, is_bot=False, first_name="Admin"),
    )
    message.as_(bot)  # type: ignore[arg-type]

    await cmd_s7_session(message)

    assert bot.sent and "автоматическая" in bot.sent[0]
