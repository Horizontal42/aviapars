from __future__ import annotations

import asyncio
import json
import sys
from typing import Any, Awaitable, Callable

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

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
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
                return None
            return result
        except (TimeoutError, OSError, ValueError):
            return None
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
