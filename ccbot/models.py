"""Claude Code's model list as a process started now would get it.

A running `claude` reads the list once, at start, while the catalogue behind it
is a file refreshed in the background: a process that started a moment before
the refresh keeps the old list for its whole life (2026-12-21: a session
restarted the very second the catalogue was written offered only the previous
models). A short-lived process, sent no prompt, reads the list as it is now.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

from . import sessions as sess

log = logging.getLogger("ccbot.models")

# One probe serves the taps that follow it: the picker, then the pick.
_TTL = 60.0
_TIMEOUT = 15.0

# Per working directory: a project's settings may narrow the list.
_cache: dict[str, tuple[float, dict[str, Any]]] = {}


async def _probe(cwd: str) -> dict[str, Any]:
    # No hooks and no MCP servers: nothing of the user's should run for a
    # list, and no prompt is sent, so it costs nothing and leaves no transcript.
    options = ClaudeAgentOptions(
        cwd=cwd, cli_path=sess.claude_bin(),
        system_prompt={"type": "preset", "preset": "claude_code"},
        settings='{"disableAllHooks": true}', strict_mcp_config=True)
    info: dict[str, Any] = {}
    async with ClaudeSDKClient(options) as client:
        info = await client.get_server_info() or {}
    return info


async def fresh_info(cwd: str) -> dict[str, Any] | None:
    """`get_server_info()` of a process started now; the last one read if it
    could not start, None if none ever was."""
    hit = _cache.get(cwd)
    if hit and time.monotonic() - hit[0] < _TTL:
        return hit[1]
    try:
        info = await asyncio.wait_for(_probe(cwd), _TIMEOUT)
    except Exception:
        # The last list read beats the session's own: a button drawn from it
        # must still resolve to the release it named.
        log.warning("fresh model list failed in %s", cwd, exc_info=True)
        return hit[1] if hit else None
    _cache[cwd] = (time.monotonic(), info)
    return info
