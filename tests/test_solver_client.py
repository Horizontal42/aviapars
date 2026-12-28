from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from aviapars.solver.client import BrowserSolverClient


class _FakeStdin:
    def __init__(self) -> None:
        self.written: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.written.append(data)

    async def drain(self) -> None:
        return None


class _FakeStdout:
    def __init__(self, lines: list[bytes]) -> None:
        self._lines = list(lines)

    async def readline(self) -> bytes:
        return self._lines.pop(0) if self._lines else b""


class _FakeProc:
    def __init__(self, lines: list[bytes]) -> None:
        self.stdin = _FakeStdin()
        self.stdout = _FakeStdout(lines)
        self.returncode: int | None = None

    def kill(self) -> None:
        self.returncode = -9


def _line(obj: dict[str, Any]) -> bytes:
    return json.dumps(obj).encode() + b"\n"


async def test_solve_returns_final_result_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _FakeProc([_line({"status": "ok", "payload": {"a": 1}})])

    async def fake_exec(*cmd: Any, **kwargs: Any) -> _FakeProc:
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    result = await BrowserSolverClient().solve("utair", {})
    assert result == {"status": "ok", "payload": {"a": 1}}


async def test_need_manual_feeds_angle_back_through_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _FakeProc(
        [
            _line({"status": "need_manual", "screenshot_b64": "abc", "dom": 42}),
            _line({"status": "ok", "payload": {"a": 1}}),
        ]
    )

    async def fake_exec(*cmd: Any, **kwargs: Any) -> _FakeProc:
        return proc

    seen: list[dict[str, Any]] = []

    async def manual(info: dict[str, Any]) -> int:
        seen.append(info)
        return 137

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    result = await BrowserSolverClient().solve("s7", {}, manual=manual)

    assert result == {"status": "ok", "payload": {"a": 1}}
    assert seen == [{"status": "need_manual", "screenshot_b64": "abc", "dom": 42}]
    assert proc.stdin.written == [b"137\n"]


async def test_need_manual_without_callback_returns_it_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _FakeProc([_line({"status": "need_manual", "screenshot_b64": "abc", "dom": 42})])

    async def fake_exec(*cmd: Any, **kwargs: Any) -> _FakeProc:
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    result = await BrowserSolverClient().solve("s7", {})
    assert result == {"status": "need_manual", "screenshot_b64": "abc", "dom": 42}


async def test_manual_timeout_returns_need_manual_and_kills_proc(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _FakeProc([_line({"status": "need_manual", "screenshot_b64": "abc", "dom": 42})])

    async def fake_exec(*cmd: Any, **kwargs: Any) -> _FakeProc:
        return proc

    async def manual(info: dict[str, Any]) -> None:
        return None

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    result = await BrowserSolverClient().solve("s7", {}, manual=manual)
    assert result == {"status": "need_manual", "screenshot_b64": "abc", "dom": 42}
    assert proc.returncode == -9


async def test_error_line_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _FakeProc([_line({"error": "boom"})])

    async def fake_exec(*cmd: Any, **kwargs: Any) -> _FakeProc:
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    assert await BrowserSolverClient().solve("s7", {}) is None


async def test_solve_multi_passes_dates_as_trailing_arg(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _FakeProc([_line({"status": "ok", "results": [{"date": "2026-08-19", "payload": {"a": 1}}]})])
    seen_cmd: list[list[str]] = []

    async def fake_exec(*cmd: Any, **kwargs: Any) -> _FakeProc:
        seen_cmd.append(list(cmd))
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    result = await BrowserSolverClient().solve_multi("s7_multi", {"AA1": "LED"}, ["2026-08-19", "2026-08-20"])
    assert result == {"status": "ok", "results": [{"date": "2026-08-19", "payload": {"a": 1}}]}
    assert seen_cmd[0][3] == "s7_multi"
    assert seen_cmd[0][-1] == "dates=2026-08-19,2026-08-20"


async def test_solve_multi_need_manual_feeds_angle_once(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _FakeProc(
        [
            _line({"status": "need_manual", "screenshot_b64": "abc", "dom": 42}),
            _line({"status": "ok", "results": [{"date": "2026-08-19", "payload": {}}]}),
        ]
    )

    async def fake_exec(*cmd: Any, **kwargs: Any) -> _FakeProc:
        return proc

    seen: list[dict[str, Any]] = []

    async def manual(info: dict[str, Any]) -> int:
        seen.append(info)
        return 137

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    result = await BrowserSolverClient().solve_multi("s7_multi", {}, ["2026-08-19"], manual=manual)
    assert result == {"status": "ok", "results": [{"date": "2026-08-19", "payload": {}}]}
    assert seen == [{"status": "need_manual", "screenshot_b64": "abc", "dom": 42}]
    assert proc.stdin.written == [b"137\n"]


def test_solver_targets_match_dispatcher() -> None:
    from aviapars.solver.browser_solver import SUPPORTED_TARGETS

    assert {"s7", "s7_multi", "aeroflot_multi", "utair"} <= SUPPORTED_TARGETS
