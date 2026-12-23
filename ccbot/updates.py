"""Which Claude Code a session runs, and which one is waiting on disk.

Claude Code updates itself in the background, but a running process keeps the
build it started with: a session picks the new one up only when its `claude`
is launched again. Nothing in the session says that a restart is due, so the
two numbers are read here and compared. The disk copy does not move on its own
while only the bot's sessions run, so the newest release is asked for too.

Where each number comes from:

* on disk — `claude --version`, cached: it is a node process, and the answer
  only moves when the background updater has been at work.
* in the session — the version the session host reports for it
  (`status_feed`), with the transcript as the fallback. Both come from the
  process itself, so they name its build and not the file on disk.
* newest release — Claude Code's own release server, for the channel
  (`autoUpdatesChannel`) the user's settings name.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import socket
import time
from pathlib import Path

import aiohttp

from . import sessions as sess
from . import status_feed, transcript

log = logging.getLogger("ccbot.updates")

# `claude --version` prints "2.1.251 (Claude Code)".
_VERSION_RE = re.compile(r"\d+(?:\.\d+)+")
# How long the disk version is trusted without asking again.
_INSTALLED_TTL = 300.0
# How long `claude --version` is given before the answer is written off.
_PROBE_TIMEOUT = 20.0

# Claude Code keeps the full release notes on disk and refreshes them when it
# updates itself, so reading them costs nothing and works offline.
CHANGELOG = Path.home() / ".claude" / "cache" / "changelog.md"
_RELEASE_RE = re.compile(r"^##\s+(\d+(?:\.\d+)+)\s*$")

# A bare version number per channel, the same file `claude update` reads.
_RELEASES = "https://downloads.claude.ai/claude-code-releases/{channel}"
_SETTINGS = Path.home() / ".claude" / "settings.json"
_RELEASE_TIMEOUT = 10.0
# How long one answer serves the /update card.
_LATEST_TTL = 600.0
# A failure is remembered too, so redrawing the card does not wait for the
# same timeout again.
_FAILED_TTL = 60.0
_failed_at = 0.0
_latest_at = 0.0
_latest = ""


class ReleaseUnknown(Exception):
    """The release server could not say which release is the newest."""


_installed_at = 0.0
_installed = ""
# The file the version was read from: an update swaps it under the same path.
_installed_from: tuple[str, float] | None = None


def _build(exe: str) -> tuple[str, float] | None:
    try:
        real = Path(exe).resolve()
        return str(real), real.stat().st_mtime
    except OSError:
        return None


def parse(version: str) -> tuple[int, ...]:
    """"2.1.251 (Claude Code)" → (2, 1, 251). Empty when there is no number."""
    m = _VERSION_RE.search(version or "")
    return tuple(int(p) for p in m.group(0).split(".")) if m else ()


async def installed(force: bool = False) -> str:
    """The version on disk — what the next `claude` start will run."""
    global _installed, _installed_at, _installed_from
    exe = sess.claude_bin()
    if not exe:
        return _installed
    build = _build(exe)
    if (not force and _installed and build == _installed_from
            and time.monotonic() - _installed_at < _INSTALLED_TTL):
        return _installed
    try:
        proc = await asyncio.create_subprocess_exec(
            exe, "--version",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out = (await asyncio.wait_for(proc.communicate(), _PROBE_TIMEOUT))[0]
    except (OSError, TimeoutError) as exc:
        log.warning("claude --version failed: %s", exc)
        return _installed
    m = _VERSION_RE.search(out.decode("utf-8", "replace"))
    if not m:
        log.warning("claude --version said %r", out[:200])
        return _installed
    if m.group(0) != _installed:
        log.info("claude on disk: %s (was %s)", m.group(0), _installed or "unknown")
    _installed, _installed_at = m.group(0), time.monotonic()
    _installed_from = build
    return _installed


def _channel() -> str:
    try:
        channel = json.loads(_SETTINGS.read_text(encoding="utf-8")).get("autoUpdatesChannel")
    except (OSError, ValueError, AttributeError):
        return "latest"
    return channel if channel in ("latest", "stable") else "latest"


async def latest_release(force: bool = False) -> str:
    """The newest release of the user's channel; `ReleaseUnknown` if unasked."""
    global _latest, _latest_at, _failed_at
    if not force:
        if _failed_at and time.monotonic() - _failed_at < _FAILED_TTL:
            raise ReleaseUnknown("asked a moment ago")
        if _latest and time.monotonic() - _latest_at < _LATEST_TTL:
            return _latest
    url = _RELEASES.format(channel=_channel())
    try:
        async with (
            aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(family=socket.AF_INET),
                timeout=aiohttp.ClientTimeout(total=_RELEASE_TIMEOUT),
                trust_env=True,
            ) as http,
            http.get(url) as resp,
        ):
            resp.raise_for_status()
            body = (await resp.text()).strip()
    except (aiohttp.ClientError, TimeoutError, OSError) as exc:
        _failed_at = time.monotonic()
        log.warning("GET %s failed: %s", url, exc)
        raise ReleaseUnknown(str(exc) or type(exc).__name__) from exc
    if not _VERSION_RE.fullmatch(body):
        _failed_at = time.monotonic()
        log.warning("GET %s answered %r", url, body[:200])
        raise ReleaseUnknown(f"unexpected answer from {url}")
    if body != _latest:
        log.info("newest claude release: %s (was %s)", body, _latest or "unknown")
    _latest, _latest_at, _failed_at = body, time.monotonic(), 0.0
    return _latest


def cached_installed() -> str:
    """The last known disk version, without going out to ask for it."""
    return _installed


def running(session_id: str) -> str:
    """The version the session's own process is running, as far as can be seen.

    The host's report is preferred over the transcript, which only grows when
    something is said. Neither is proof against a session that has not said a
    thing since it started.
    """
    usage = status_feed.read(session_id)
    if usage and usage.version:
        return usage.version
    return transcript.last_version(session_id)


def outdated(session_version: str, disk_version: str) -> bool:
    """Whether a restart would actually change anything.

    Unknown on either side means "do not claim anything": a missing report is
    not evidence of an old build, and an upgrade badge nobody can act on is
    worse than no badge at all.
    """
    a, b = parse(session_version), parse(disk_version)
    return bool(a and b and a < b)


def stale(session_id: str, disk_version: str) -> str:
    """The session's version if it is behind *disk_version*, else ""."""
    mine = running(session_id)
    return mine if outdated(mine, disk_version) else ""


async def update_cli(timeout: float = 300.0) -> tuple[bool, str]:
    """Run `claude update` and hand back what it said.

    The updater talks to the network and may download a release, so the
    timeout is generous; the caller is expected to have said it is working.
    """
    exe = sess.claude_bin()
    if not exe:
        return False, "claude CLI not found"
    try:
        proc = await asyncio.create_subprocess_exec(
            exe, "update",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        out = (await asyncio.wait_for(proc.communicate(), timeout))[0]
    except TimeoutError:
        log.warning("claude update timed out after %.0f s", timeout)
        return False, f"timed out after {timeout:.0f} s"
    except OSError as exc:
        log.warning("claude update failed: %s", exc)
        return False, str(exc)
    text = out.decode("utf-8", "replace").strip()
    log.info("claude update rc=%s: %s", proc.returncode, text[:300])
    return proc.returncode == 0, text


def available() -> bool:
    """Whether the local copy of the release notes is there to be read."""
    return CHANGELOG.is_file()


def changelog(since: str = "", until: str = "", limit: int = 0,
              max_releases: int = 0) -> tuple[str, int, int]:
    """Release notes above *since* and up to *until*, newest first.

    Returns the text, how many releases it holds, and how many were left out —
    the file runs to hundreds of releases, and a chat message does not.

    The file is ordered newest-first, so the scan stops at the first heading
    that is not newer than *since* rather than reading 600 KB to the end.
    """
    lo, hi = parse(since), parse(until)
    kept: list[str] = []
    releases = skipped = 0
    used = 0
    taking = False
    try:
        with CHANGELOG.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                head = _RELEASE_RE.match(line.rstrip())
                if head:
                    ver = parse(head.group(1))
                    if hi and ver > hi:
                        taking = False          # newer than what is on disk
                        continue
                    if lo and ver <= lo:
                        break                   # everything below is older
                    if (max_releases and releases >= max_releases) or \
                            (limit and used >= limit):
                        skipped += 1
                        taking = False
                        continue
                    releases += 1
                    taking = True
                if taking:
                    kept.append(line)
                    used += len(line)
    except OSError as exc:
        log.warning("changelog unreadable: %s", exc)
        return "", 0, 0
    return "".join(kept).strip(), releases, skipped
