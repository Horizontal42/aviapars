from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

# Default asyncio StreamReader limit is 64 KiB, which truncates S7 captcha PNGs and
# search JSON payloads (raising ValueError in readline()).
_SUBPROCESS_STDOUT_LIMIT = 16 * 1024 * 1024

# manual: receives the solver's need_manual info ({"screenshot_b64", "dom"}) and
# returns the angle in degrees (0-360) the admin picked, or None to give up.
ManualCallback = Callable[[dict[str, Any]], Awaitable[int | None]]


class BrowserSolverClient:
    """Spawns browser_solver.py as an isolated subprocess — never in-process — so a
    stuck/runaway browser can't block the bot's own event loop. Never raises: any
    failure (patchright not installed, timeout, challenge unsolved, bad JSON) returns
    None, except the s7 captcha's need_manual handoff, which is returned as-is so the
    caller can run its manual prompt and feed the angle back through `manual`."""

    def __init__(self, *, timeout_s: float = 90) -> None:
        self._timeout_s = timeout_s

    async def solve(
        self, target: str, params: dict[str, str], *, manual: ManualCallback | None = None
    ) -> dict[str, Any] | None:
        cmd = [sys.executable, "-m", "aviapars.solver.browser_solver", target]
        cmd += [f"{k}={v}" for k, v in params.items()]
        return await self._run(cmd, manual)

    async def solve_multi(
        self,
        target: str,
        params: dict[str, str],
        dates: list[str],
        *,
        manual: ManualCallback | None = None,
    ) -> dict[str, Any] | None:
        """One browser session for every date in `dates`: the antibot challenge is
        solved once and the solved session is reused across the whole window, so a
        multi-date search costs one solve — and at most one manual prompt — instead of
        one per date. The solver returns {"status": "ok", "results": [{"date", "payload"}
        | {"date", "blocked"}, ...]}, one entry per date in order."""
        cmd = [sys.executable, "-m", "aviapars.solver.browser_solver", target]
        cmd += [f"{k}={v}" for k, v in params.items()]
        cmd += ["dates=" + ",".join(dates)]
        return await self._run(cmd, manual)

    async def _run(self, cmd: list[str], manual: ManualCallback | None) -> dict[str, Any] | None:
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=_SUBPROCESS_STDOUT_LIMIT,
                start_new_session=True,
            )
        except OSError:
            return None

        try:
            stdout, stdin = proc.stdout, proc.stdin
            assert stdout is not None and stdin is not None  # PIPE was requested above
            line = await asyncio.wait_for(stdout.readline(), timeout=self._timeout_s)
            if not line:
                return None
            result: dict[str, Any] = json.loads(line)

            if result.get("status") == "need_manual":
                if manual is None:
                    return result
                angle = await manual(result)
                if angle is None:
                    return result
                stdin.write(f"{int(angle)}\n".encode())
                await stdin.drain()
                line = await asyncio.wait_for(stdout.readline(), timeout=self._timeout_s)
                if not line:
                    return None
                result = json.loads(line)

            if "error" in result:
                logger.warning("browser solver failed (%s): %s", cmd[3] if len(cmd) > 3 else cmd, result["error"])
                return None
            return result
        except (TimeoutError, OSError, ValueError) as exc:
            logger.warning("browser solver subprocess error (%s): %s", cmd[3] if len(cmd) > 3 else cmd, exc)
            return None
        finally:
            if proc.returncode is None:
                pid = getattr(proc, "pid", None)
                if isinstance(pid, int):
                    try:
                        os.killpg(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                wait = getattr(proc, "wait", None)
                if callable(wait):
                    try:
                        await asyncio.wait_for(wait(), timeout=5)
                    except (ProcessLookupError, TimeoutError):
                        pass
