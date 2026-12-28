from __future__ import annotations

import json
from typing import Any

from aviapars.solver.browser_solver import (
    _capture_aeroflot_payload,
    _wait_for_aeroflot_challenge,
)


class _FakePage:
    def __init__(
        self,
        *,
        inner_texts: list[str | Exception] | None = None,
        eval_results: list[Any] | None = None,
    ) -> None:
        self._inner_texts = list(inner_texts or [])
        self._eval_results = list(eval_results or [])
        self.waits: list[int] = []

    async def inner_text(self, selector: str, timeout: int = 5000) -> str:
        item = self._inner_texts.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def evaluate(self, js: str, args: Any) -> Any:
        item = self._eval_results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def wait_for_timeout(self, ms: int) -> None:
        self.waits.append(ms)


async def test_wait_for_challenge_skips_errors_and_empty_body() -> None:
    page = _FakePage(
        inner_texts=[
            RuntimeError("context destroyed"),
            "   ",
            "Доступ к сайту временно ограничен",
            "Aeroflot search ready",
        ]
    )
    assert await _wait_for_aeroflot_challenge(page, timeout_s=5) is True
    assert len(page.waits) == 3


async def test_wait_for_challenge_times_out_on_blank_body() -> None:
    page = _FakePage(inner_texts=["", "", ""])
    assert await _wait_for_aeroflot_challenge(page, timeout_s=3) is False


async def test_capture_payload_rejects_non_200_json() -> None:
    page = _FakePage(eval_results=[{"status": 403, "text": json.dumps({"error": "forbidden"})}])
    assert await _capture_aeroflot_payload(page, "LED", "AER", "2026-09-10", "1") is None


async def test_capture_payload_rejects_non_dict_json() -> None:
    page = _FakePage(eval_results=[{"status": 200, "text": json.dumps(["not", "a", "dict"])}])
    assert await _capture_aeroflot_payload(page, "LED", "AER", "2026-09-10", "1") is None


async def test_capture_payload_returns_none_after_final_exception() -> None:
    page = _FakePage(
        eval_results=[
            RuntimeError("nav1"),
            RuntimeError("nav2"),
            RuntimeError("nav3"),
            RuntimeError("nav4"),
        ]
    )
    assert await _capture_aeroflot_payload(page, "LED", "AER", "2026-09-10", "1") is None
    assert len(page.waits) == 3


async def test_capture_payload_returns_dict_on_200() -> None:
    expected = {"data": {"route_itineraries": []}}
    page = _FakePage(eval_results=[{"status": 200, "text": json.dumps(expected)}])
    assert await _capture_aeroflot_payload(page, "LED", "AER", "2026-09-10", "1") == expected
