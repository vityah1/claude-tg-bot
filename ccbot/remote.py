"""Remote Control: sessions the Claude app drives, run on this machine.

Two things live here, both plain processes under systemd, no Telegram code:

* A *handoff*: a managed session leaves the session host and runs as
  `claude --resume <id> --remote-control` (`--session-id` while it has no
  transcript yet) in a detached tmux (the CLI needs
  a terminal), inside a transient user unit `ccbot-rc-<sid8>`. A unit of its
  own because a child of the bot or host unit dies with that unit's cgroup;
  this one outlives both. What the CLI is doing is read from the file it
  keeps itself, `~/.claude/sessions/<pid>.json`: `status`
  (idle/busy/waiting), `sessionId` (new after a /clear in the app) and
  `bridgeSessionId` (the app's id, which makes the link).
* A *folder server*: `claude remote-control` in a project folder, so the app
  can start sessions there itself. It needs no terminal; one unit file per
  folder (`ccbot-app-<dir_key>.service`), enabled so it comes back with the
  machine.

Verified on Claude Code 2.1.345 (2026-12-18): the unit survives restarts of
both bot units, `/exit` typed into the pane ends it, `--resume` keeps the id,
a first-run announcement dialog shows as `waitingFor: "dialog open"` and Esc
closes it, and the app does not show the conversation's earlier messages.
Both kinds need the folder trusted first (`ensure_trusted`).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shlex
import time
from dataclasses import dataclass
from pathlib import Path

from .sessions import claude_bin, dir_key

log = logging.getLogger("ccbot.remote")

_SESSIONS = Path.home() / ".claude" / "sessions"
_UNITS = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"
_HANDOFF = "ccbot-rc-"
_SERVER = "ccbot-app-"
_TMUX = "/usr/bin/tmux"
# How long a handoff may take to show the app's session id.
_READY_TIMEOUT = 60.0
# How long `/exit` gets before the unit is stopped outright.
_EXIT_GRACE = 10.0
# The CLI's folder trust question (`ensure_trusted`) and its yes option.
_TRUST_ASK = "Trust this folder?"
_TRUST_YES = "Yes, I trust this folder"
# The CLI's question about a folder's `.mcp.json` servers: never answered by
# the bot (which servers may run is the owner's call), only reported.
_MCP_ASK = "MCP servers may execute code"
_MCP_ROW = re.compile(r"\[[✔ ]\]\s+(\S+)")
# How long the throwaway CLI may take to ask it and store the answer.
_TRUST_TIMEOUT = 30.0
# Characters of a TUI frame or menu: a pane line with one is not an error text.
_FRAME = "│╭╮╰╯─❯▐▛▜▝▘█"


class RcError(Exception):
    """A handoff or a server step failed; `code` says which way."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass
class Live:
    """What the CLI behind a handoff says about itself."""

    pid: int
    session_id: str
    status: str            # idle | busy | waiting
    waiting_for: str
    url: str


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    return env


async def _run(*args: str, stdin: bytes | None = None,
               timeout: float = 20.0) -> tuple[int, str]:
    """Run a command; (exit code, stdout + stderr). Never raises on a code."""
    proc = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.PIPE if stdin is not None else None,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env=_env())
    try:
        out, _err = await asyncio.wait_for(proc.communicate(stdin), timeout)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        raise RcError("timeout", " ".join(args[:3])) from None
    return proc.returncode or 0, out.decode(errors="replace").strip()


# -- handoff ----------------------------------------------------------------
def unit_for(session_id: str) -> str:
    """The unit (and tmux socket) name for a handoff of *session_id*.

    Stored with the handoff, never recomputed: the id changes with a /clear
    in the app, the unit keeps the name it started with.
    """
    return f"{_HANDOFF}{session_id[:8]}"


def url_of(bridge_id: str) -> str:
    return f"https://claude.ai/code/{bridge_id}"


async def spawn(cwd: str, session_id: str, label: str, unit: str,
                fresh: bool = False) -> None:
    """Start `claude --resume … --remote-control` in its own unit.

    *fresh*: the session has no transcript yet (launched, never written to),
    so `--resume` would fail with "No conversation found"; `--session-id`
    starts it under the same id instead.

    The pane stays after the CLI exits (`remain-on-exit`) until
    `wait_ready` sees it up: a CLI that quits at once leaves its last words
    there instead of taking them with it.
    """
    exe = claude_bin()
    if not exe:
        raise RcError("no_claude")
    if not Path(_TMUX).exists():
        raise RcError("no_tmux")
    await ensure_trusted(cwd)
    # Left behind by an earlier run that failed: systemd refuses the name.
    await _run("systemctl", "--user", "reset-failed", f"{unit}.service")
    cmd = "exec " + " ".join(shlex.quote(x) for x in (
        exe, "--session-id" if fresh else "--resume", session_id,
        "--remote-control", label))
    code, out = await _run(
        "systemd-run", "--user", f"--unit={unit}", "--collect",
        "-p", "Type=forking", "-p", "KillMode=control-group",
        "-p", f"TimeoutStopSec={int(_EXIT_GRACE)}",
        "-p", f"WorkingDirectory={cwd}",
        "-E", f"PATH={os.environ.get('PATH', '/usr/bin:/bin')}",
        _TMUX, "-L", unit, "-f", "/dev/null", "new-session", "-d", "-s", "rc",
        "-x", "200", "-y", "50", cmd, ";", "set-option", "-t", "rc", "remain-on-exit", "on")
    if code != 0:
        raise RcError("spawn_failed", out[-300:])
    log.info("rc spawned unit=%s sid=%s cwd=%s", unit, session_id[:8], cwd)


async def alive(unit: str) -> bool | None:
    """True while the unit runs, False once it is gone; None: could not tell.

    A failed check is never a death: the loop that asks acts on False only.
    """
    try:
        code, out = await _run("systemctl", "--user", "is-active", f"{unit}.service",
                               timeout=10)
    except (RcError, OSError):
        return None
    state = out.splitlines()[-1] if out else ""
    if state in ("active", "activating", "reloading", "deactivating"):
        return True
    if state in ("inactive", "failed"):
        return False
    log.warning("rc is-active %s: code=%s out=%r", unit, code, out[:200])
    return None


async def _pane_pid(unit: str) -> int | None:
    try:
        code, out = await _run(_TMUX, "-L", unit, "display", "-p", "-t", "rc",
                               "#{pane_pid}", timeout=5)
    except (RcError, OSError):
        return None
    return int(out) if code == 0 and out.isdigit() else None


async def live(unit: str) -> Live | None:
    """The CLI's own account of itself, None if it has not written one."""
    pid = await _pane_pid(unit)
    if pid is None:
        return None
    try:
        d = json.loads((_SESSIONS / f"{pid}.json").read_text())
    except (OSError, ValueError):
        return None
    bridge = str(d.get("bridgeSessionId") or "")
    return Live(pid=pid, session_id=str(d.get("sessionId") or ""),
                status=str(d.get("status") or ""),
                waiting_for=str(d.get("waitingFor") or ""),
                url=url_of(bridge) if bridge else "")


def _words(text: str, lines: int = 3) -> str:
    """The last words of a pane: its text lines, without frames and menus.

    A dialog is box drawing, not words: a screen of nothing else gives "".
    """
    kept = [x.strip() for x in text.splitlines()
            if x.strip() and not x.strip().startswith("Pane is dead")
            and not any(c in x for c in _FRAME)]
    return " ".join(kept[-lines:])[-300:]


async def _screen(unit: str) -> str | None:
    """The pane's visible text; None once the pane (or its tmux) is gone."""
    try:
        code, text = await _run(_TMUX, "-L", unit, "capture-pane", "-p", "-t", "rc",
                                timeout=5)
    except (RcError, OSError):
        return None
    return text if code == 0 else None


async def _last_words(unit: str) -> str | None:
    """What a CLI that already exited left in its pane; None while it runs."""
    try:
        _code, dead = await _run(_TMUX, "-L", unit, "display", "-p", "-t", "rc",
                                 "#{pane_dead}", timeout=5)
        if dead != "1":
            return None
        # With the history: the "Pane is dead" line lands on the visible
        # screen and can cover the CLI's last line there.
        _code, text = await _run(_TMUX, "-L", unit, "capture-pane", "-p", "-t", "rc",
                                 "-S", "-", timeout=5)
    except (RcError, OSError):
        return None
    return _words(text)


async def _keys(unit: str, *keys: str) -> None:
    await _run(_TMUX, "-L", unit, "send-keys", "-t", "rc", *keys, timeout=5)


# -- folder trust -------------------------------------------------------------
def _trusted(cwd: str) -> bool:
    """Whether the CLI recorded the folder's trust question as answered yes."""
    try:
        d = json.loads((Path.home() / ".claude.json").read_text())
    except (OSError, ValueError):
        return False
    projects = d.get("projects") or {}
    for path in dict.fromkeys((cwd, os.path.realpath(cwd))):
        entry = projects.get(path)
        if isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is True:
            return True
    return False


# One throwaway CLI per folder at a time: two would share its tmux socket.
_trust_locks: dict[str, asyncio.Lock] = {}


async def ensure_trusted(cwd: str) -> None:
    """Have the CLI trust *cwd*, answering its question once; RcError("untrusted").

    A CLI started by hand (a handoff, a folder server) asks "Trust this
    folder?" in a folder nobody trusted yet, before it writes its session
    file, and waits; the SDK sessions the host runs never ask. Unanswered,
    the handoff read nothing for a minute and said "the app did not connect
    in time" (2026-12-20, my-assets); a folder server, with no terminal for
    the question, prints nothing at all. The bot already runs Claude in this
    folder with the same rights, so a throwaway interactive CLI answers yes —
    the CLI stores the answer itself — and quits. The parent folder's trust
    does not count (Claude Code 2.1.353: /home/vik/dev trusted, my-assets
    still asked).
    """
    if await asyncio.to_thread(_trusted, cwd):
        return
    lock = _trust_locks.setdefault(cwd, asyncio.Lock())
    async with lock:
        if await asyncio.to_thread(_trusted, cwd):
            return
        await _answer_trust(cwd)


async def _answer_trust(cwd: str) -> None:
    exe = claude_bin()
    if not exe:
        raise RcError("no_claude")
    if not Path(_TMUX).exists():
        raise RcError("no_tmux")
    sock = f"ccbot-trust-{dir_key(cwd)}"
    await _run(_TMUX, "-L", sock, "kill-server", timeout=5)  # an earlier run's leftover
    # remain-on-exit: a CLI that quits at once leaves its words (as in spawn).
    code, out = await _run(_TMUX, "-L", sock, "-f", "/dev/null", "new-session", "-d",
                           "-s", "rc", "-c", cwd, "-x", "200", "-y", "50",
                           "exec " + shlex.quote(exe), ";",
                           "set-option", "-t", "rc", "remain-on-exit", "on")
    if code != 0:
        raise RcError("spawn_failed", out[-300:])
    seen, answered, last, key = "", False, None, "Down"
    deadline = time.monotonic() + _TRUST_TIMEOUT
    try:
        while time.monotonic() < deadline:
            await asyncio.sleep(1.0)
            if await asyncio.to_thread(_trusted, cwd):
                log.info("rc trusted %s", cwd)
                return
            words = await _last_words(sock)
            if words is not None:
                raise RcError("untrusted", words or _words(seen))
            screen = await _screen(sock)
            if screen is None:
                raise RcError("untrusted", _words(seen))
            seen = screen
            if _TRUST_ASK not in screen:
                if answered:
                    # Answered and gone, stored under a path not checked
                    # here: the next screen (MCP servers?) is not ours.
                    log.info("rc trusted %s (the question is gone)", cwd)
                    return
                pid = await _pane_pid(sock)
                if pid is not None and (_SESSIONS / f"{pid}.json").exists():
                    log.info("rc %s: the CLI did not ask about trust", cwd)
                    return
                continue
            # One key a tick, then look again: the pointer is read from the
            # screen, never assumed to start on a given line; a key that did
            # not move it turns the direction.
            pointed = next((x for x in screen.splitlines() if "❯" in x), "")
            if _TRUST_YES in pointed:
                answered = True
                await _keys(sock, "Enter")
                continue
            if pointed == last:
                key = "Up" if key == "Down" else "Down"
            last = pointed
            await _keys(sock, key)
        raise RcError("untrusted", _words(seen))
    finally:
        with contextlib.suppress(RcError, OSError):
            await _run(_TMUX, "-L", sock, "kill-server", timeout=5)


async def wait_ready(unit: str, timeout: float = _READY_TIMEOUT) -> Live:
    """Wait for the app link and an idle prompt; RcError died/mcp_ask/not_ready.

    A dialog the CLI opens on its own (a first-run announcement) holds the
    prompt; Esc closes it. The trust question comes before the session file
    and is answered beforehand (`ensure_trusted`). The question which of the
    folder's `.mcp.json` servers to enable comes before it too and is never
    answered here: RcError("mcp_ask", the servers) at once. Anything else
    that holds the CLI is reported with the timeout, words from its screen.
    Once up, the pane goes back to closing with the CLI: the unit's end is
    how the bot learns the session left the app.
    """
    deadline = time.monotonic() + timeout
    escapes = 0
    while time.monotonic() < deadline:
        if await alive(unit) is False:
            raise RcError("died")
        words = await _last_words(unit)
        if words is not None:
            log.warning("rc %s: the CLI exited at start: %s", unit, words)
            await _run("systemctl", "--user", "stop", f"{unit}.service", timeout=30)
            raise RcError("died", words)
        info = await live(unit)
        if info is None:
            screen = await _screen(unit) or ""
            if _MCP_ASK in screen:
                names = ", ".join(_MCP_ROW.findall(screen))
                log.warning("rc %s: the CLI asks about the folder's MCP servers: %s",
                            unit, names)
                raise RcError("mcp_ask", names)
        else:
            if info.status == "waiting" and info.waiting_for == "dialog open" \
                    and escapes < 3:
                escapes += 1
                log.info("rc %s: closing a startup dialog", unit)
                await _keys(unit, "Escape")
            elif info.url and info.status == "idle":
                # Left on, a CLI that ends later keeps the unit up and the
                # session would never be seen leaving the app: only a
                # confirmed "off" counts as ready, else the next tick retries.
                try:
                    code, out = await _run(_TMUX, "-L", unit, "set-option", "-t", "rc",
                                           "remain-on-exit", "off", timeout=5)
                except (RcError, OSError) as exc:
                    code, out = 1, str(exc)
                if code == 0:
                    return info
                log.warning("rc %s: remain-on-exit not cleared: %s", unit, out[:200])
        await asyncio.sleep(1.0)
    # What held it is on its screen (a question nobody answered, an error).
    screen = await _screen(unit)
    raise RcError("not_ready", _words(screen or "", 5))


async def type_prompt(unit: str, text: str) -> None:
    """Type *text* into the session's prompt and submit it.

    Pasted as a bracketed paste: typed key by key, a line break would submit
    half of it and some characters would be read as shortcuts.
    """
    await _run(_TMUX, "-L", unit, "load-buffer", "-b", "ccbot", "-",
               stdin=text.encode(), timeout=5)
    await _run(_TMUX, "-L", unit, "paste-buffer", "-p", "-d", "-b", "ccbot",
               "-t", "rc", timeout=5)
    await asyncio.sleep(0.5)
    await _keys(unit, "Enter")


async def interrupt(unit: str) -> None:
    await _keys(unit, "Escape")


async def stop(unit: str) -> None:
    """End the handoff: `/exit` first, the unit stopped if that is not enough."""
    if await alive(unit):
        with contextlib.suppress(RcError, OSError):
            await type_prompt(unit, "/exit")
        deadline = time.monotonic() + _EXIT_GRACE
        while time.monotonic() < deadline and await alive(unit):
            await asyncio.sleep(0.5)
    if await alive(unit) is not False:
        await _run("systemctl", "--user", "stop", f"{unit}.service", timeout=30)
    await _run("systemctl", "--user", "reset-failed", f"{unit}.service")
    # Only a confirmed stop counts: the session is about to be resumed elsewhere.
    if await alive(unit) is not False:
        raise RcError("still_running")
    log.info("rc stopped unit=%s", unit)


def boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


# -- folder servers ---------------------------------------------------------
def server_unit(cwd: str) -> str:
    return f"{_SERVER}{dir_key(cwd)}"


def _unit_text(cwd: str, worktree: bool) -> str:
    exe = claude_bin() or "claude"
    args = [exe, "remote-control", "--spawn", "worktree" if worktree else "same-dir",
            "--remote-control-session-name-prefix", Path(cwd).name or "claude"]
    # systemd's own quoting: a path with spaces stays one word, % is doubled.
    exec_start = " ".join('"' + a.replace("\\", "\\\\").replace('"', '\\"')
                          .replace("%", "%%") + '"' for a in args)
    return (
        "# Written by claude-tg-bot (/app); removed from there too.\n"
        "[Unit]\n"
        f"Description=Claude Remote Control in {cwd.replace('%', '%%')}\n\n"
        "[Service]\n"
        f"WorkingDirectory={cwd.replace('%', '%%')}\n"
        f"Environment=\"PATH={os.environ.get('PATH', '/usr/bin:/bin')}\"\n"
        f"ExecStart={exec_start}\n"
        "Restart=on-failure\n"
        "RestartSec=30\n"
        "KillMode=control-group\n\n"
        "[Install]\n"
        "WantedBy=default.target\n")


async def start_server(cwd: str, worktree: bool) -> float:
    """Write the folder's unit, enable and (re)start it; when the start began."""
    await ensure_trusted(cwd)
    unit = server_unit(cwd)
    began = time.time()
    _UNITS.mkdir(parents=True, exist_ok=True)
    (_UNITS / f"{unit}.service").write_text(_unit_text(cwd, worktree))
    for args in (("daemon-reload",), ("enable", f"{unit}.service"),
                 ("restart", f"{unit}.service")):
        code, out = await _run("systemctl", "--user", *args, timeout=30)
        if code != 0:
            raise RcError("systemctl", out[-300:])
    log.info("rc server started %s in %s (worktree=%s)", unit, cwd, worktree)
    return began


async def stop_server(cwd: str) -> None:
    unit = server_unit(cwd)
    await _run("systemctl", "--user", "disable", "--now", f"{unit}.service", timeout=30)
    await _run("systemctl", "--user", "reset-failed", f"{unit}.service")


async def remove_server(cwd: str) -> None:
    await stop_server(cwd)
    with contextlib.suppress(FileNotFoundError):
        (_UNITS / f"{server_unit(cwd)}.service").unlink()
    await _run("systemctl", "--user", "daemon-reload")


async def server_state(cwd: str) -> str:
    """running | stopped | failed | starting."""
    try:
        _code, out = await _run("systemctl", "--user", "is-active",
                                f"{server_unit(cwd)}.service", timeout=10)
    except (RcError, OSError):
        return "failed"
    state = out.splitlines()[-1] if out else ""
    return {"active": "running", "activating": "starting", "failed": "failed"
            }.get(state, "stopped")


async def server_log(cwd: str, lines: int = 20, since: float = 0.0) -> list[str]:
    """The folder server's last journal lines (only those after *since*)."""
    extra = ["--since", f"@{int(since)}"] if since else []
    try:
        _code, out = await _run("journalctl", "--user", "-u", f"{server_unit(cwd)}.service",
                                "-n", str(lines), "-o", "cat", "--no-pager", *extra,
                                timeout=10)
    except (RcError, OSError):
        return []
    return out.splitlines()


async def wait_server(cwd: str, since: float, timeout: float = 30.0) -> str | None:
    """Wait for the server started at *since* to serve; None, else the reason.

    Lines from before *since* are a previous run's: a restart would read its
    "Connected" and say ready at once.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = await server_state(cwd)
        tail = await server_log(cwd, 10, since)
        if state == "running" and any("Serving " in x or "Connected" in x for x in tail):
            # The session it opens in the folder shows a few seconds later;
            # wait for it, so the card does not say "0 sessions" right away.
            for _i in range(10):
                if await server_sessions(cwd):
                    break
                await asyncio.sleep(1.0)
            return None
        if state == "failed":
            return tail[-1] if tail else "failed"
        await asyncio.sleep(1.0)
    tail = await server_log(cwd, 3, since)
    return tail[-1] if tail else "timeout"


async def server_sessions(cwd: str) -> int:
    """How many app sessions the folder's server runs right now (its children)."""
    try:
        _code, out = await _run("systemctl", "--user", "show", "-p", "MainPID", "--value",
                                f"{server_unit(cwd)}.service", timeout=10)
    except (RcError, OSError):
        return 0
    if not out.isdigit() or out == "0":
        return 0
    main = out
    n = 0
    for proc in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError, IndexError):
            if (proc / "stat").read_text().rsplit(")", 1)[1].split()[1] != main:
                continue
            # Each app session is a `claude --print --sdk-url …` child.
            if b"--sdk-url" in (proc / "cmdline").read_bytes():
                n += 1
    return n
