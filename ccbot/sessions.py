"""Unified view over Claude Code sessions.

Two kinds are surfaced:

* ``managed``  — started (or resumed) by the bot and held by the session host;
                 fully controllable.
* ``closed``   — historical transcripts that can be resumed through the host.

A third, ``later``, is a claude-later run (`later.py`): one running, waiting
for a decision or failed is listed under /sessions until the bot adopts its
transcript; a quiet one is in neither list until its report's button opens it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import later, transcript
from .i18n import N_, _
from .state import Managed, Store
from .status_feed import TZ

log = logging.getLogger("ccbot.sessions")

HOME = str(Path.home()).rstrip("/")
PROJECTS_DIR = Path.home() / ".claude" / "projects"
CLAUDE_JSON = Path.home() / ".claude.json"

_LIVE_TTL = 5.0            # seconds; `claude agents --json` spawns a node process
_HISTORY_LIMIT = 25
# A directory is offered for a new session only if a session ran in it within
# this many days (`recent_dirs`).
_ACTIVE_DAYS = 30
_HEAD_BYTES = 32 * 1024
_TAIL_BYTES = 64 * 1024
_TAIL_MAX_BLOCK = 8 * 1024 * 1024
# Below this, and with no prompt of its own, a transcript holds nothing useful.
_EMPTY_SESSION_BYTES = 20 * 1024
# How much of a button caption the path may take.
_DIR_BUDGET = 22


# What each status means, in words. The keys come from the bridge, and are
# never shown raw.
_STATUS_LABELS = {
    "busy": N_("working"),
    "idle": N_("idle"),
    "waiting": N_("waiting for you"),
    "app": N_("in the Claude app"),
    "starting": N_("starting"),
    "done": N_("task finished, can be ended"),
    "parked": N_("not finished: waits for something"),
    "closed": N_("closed"),
}


def status_label(status: str) -> str:
    msgid = _STATUS_LABELS.get(status)
    return _(msgid) if msgid else status


def short_when(mtime: float) -> str:
    """Timestamp trimmed for a button, where every character counts."""
    if not mtime:
        return "—"
    ts = datetime.fromtimestamp(mtime, TZ)
    delta = (datetime.now(TZ).date() - ts.date()).days
    if delta == 0:
        return f"{ts:%H:%M}"
    if delta == 1:
        # TRANSLATORS: "yesterday" abbreviated to fit a button caption.
        return _("yst {time}").format(time=f"{ts:%H:%M}")
    # TRANSLATORS: strftime format — day and month, on a button.
    return ts.strftime(_("%d.%m"))


def short_dir(path: str, budget: int = _DIR_BUDGET) -> str:
    """Path trimmed for a button, but still recognisable as a path.

    The bare folder name reads like part of the session title; keeping the
    leading ~ and an ellipsis makes it obvious this is where it runs.
    """
    if not path:
        return "?"
    home = str(Path.home())
    if path == home:
        return "~"
    if path.startswith(home + "/"):
        path = "~/" + path[len(home) + 1:]
    if len(path) <= budget:
        return path
    parts = path.split("/")
    tail = parts[-1]
    # Keep the parent when it still fits — "…/backend/pay4say" says more
    # than "…/pay4say".
    if len(parts) > 1 and len("…/" + parts[-2] + "/" + tail) <= budget:
        return "…/" + parts[-2] + "/" + tail
    return "…/" + tail


_PATH_LINE = re.compile(r"^(?:\d+\.\s*)?[~/][^\s]*$")
# What `util.default_name` produces: the folder plus four hex characters.
_AUTO_NAME = re.compile(r"^.+-[0-9a-f]{4}$")


def clean_prompt(text: str) -> str:
    """The user's own words, with the wrapping the bot itself added removed.

    An attachment reaches Claude as "Take a look at these 3 images:" followed
    by the paths and only then the caption, and a forwarded batch as a heading
    followed by "who: what" lines. Taken as a caption, both say nothing about
    the session — on 2026-09-01 six of the newest twenty-four rows in pay4say
    read as a media path. The headings are matched structurally, never by
    their wording: they are translated, and a Ukrainian install would slip
    straight past an English pattern.
    """
    lines = [ln.rstrip() for ln in (text or "").splitlines()]
    i = 0
    # A heading that introduces a list of paths, and the paths themselves.
    while i < len(lines):
        ln = lines[i].strip()
        if not ln:
            i += 1
            continue
        if _PATH_LINE.match(ln):
            i += 1
            continue
        if ln.endswith(":") and any(
                _PATH_LINE.match(x.strip())
                for x in lines[i + 1:i + 4] if x.strip()):
            i += 1
            continue
        break
    rest = [ln for ln in lines[i:] if ln.strip()]
    if not rest:
        return (text or "").strip()
    # A forwarded dump: drop its heading, keep what people actually wrote.
    if rest[0].strip().endswith(":") and len(rest) > 1 and ": " in rest[1]:
        rest = rest[1:]
    # Everything that is left, not just its first line: a prompt that opens
    # with "у нас есть в АПИ" and explains itself below would otherwise be
    # captioned by the half that says nothing.
    return "\n".join(rest).strip() or (text or "").strip()


def hand_written(name: str | None, cwd: str | None) -> str:
    """The launch name (`claude -n`), unless the bot generated it itself."""
    n = (name or "").strip()
    if not n or _AUTO_NAME.match(n):
        return ""
    # A name the bot made for another directory is still no use as a label.
    return "" if n == Path(cwd or "").name else n


def dir_key(path: str) -> str:
    """Stable short id for a directory, for use in callback_data.

    A position in a list would be shorter, but it moves as soon as a session
    is opened or closed: an older card would then quietly page through a
    different project. A hash of the path stays valid across restarts.
    """
    return hashlib.sha1(path.rstrip("/").encode()).hexdigest()[:8]


_CLAUDE_WORKTREES = "/.claude/worktrees/"


def split_worktree(path: str) -> tuple[str, str]:
    """(project directory, name of the working copy) for a session's directory.

    A linked git worktree is a helper's checkout, not a project: it holds a
    session or two and is then removed. Claude Code makes its own in
    `<repo>/.claude/worktrees/<task>`, so there the path alone tells, which
    also works once the copy is gone. One made with `git worktree add`
    anywhere else is known by its `.git`, a file pointing into the main
    repository's `.git/worktrees/` (a submodule's points into
    `.git/modules/`). Any other directory, under git or not, is a project of
    its own: (path, "").
    """
    path = path.rstrip("/") or "/"
    project, found, rest = path.partition(_CLAUDE_WORKTREES)
    if found and project:
        # The repository may be a linked copy itself: one project for both.
        return split_worktree(project)[0], rest.split("/")[0]
    try:
        head = (Path(path) / ".git").read_text(errors="replace")[:4096]
    except OSError:
        return path, ""
    target = head.removeprefix("gitdir:").partition("\n")[0].strip()
    if not head.startswith("gitdir:") or not target:
        return path, ""
    # Git can write the pointer relative to the copy (`--relative-paths`).
    gitdir = os.path.normpath(os.path.join(path, target))
    project, found, _rest = gitdir.partition("/.git/worktrees/")
    if found and project:
        return project, Path(path).name
    # A copy of a bare repository has no main checkout to belong to.
    return path, Path(path).name if "/worktrees/" in gitdir else ""


def resume_dir(cwd: str) -> str:
    """Where a session is resumed: its own directory, or the project's once
    the working copy it ran in has been removed."""
    if Path(cwd).is_dir():
        return cwd
    project = split_worktree(cwd)[0]
    return project if Path(project).is_dir() else cwd


def under_roots(path: str | None, roots: tuple[str, ...]) -> bool:
    """True if *path* is one of *roots* or nested inside one of them.

    The home directory passes as well, but only as an exact match. Sessions
    do get started in `~`, and it is the one directory that cannot be put on
    the shortlist: as a root it would swallow every project below it and
    leave no shortlist at all. Without this its transcripts were invisible —
    the history offered every project directory except the one they were all
    inside.
    """
    if not path:
        return False
    if not roots:
        return True
    p = path.rstrip("/")
    if p == HOME:
        return True
    for root in roots:
        r = root.rstrip("/")
        if p == r or p.startswith(r + "/"):
            return True
    return False


@dataclass
class SessionView:
    session_id: str
    name: str
    cwd: str
    kind: str                     # managed | closed | later
    # busy | idle | waiting | app | closed; for kind later: running | done | ask | failed
    status: str = ""
    waiting_for: str = ""
    title: str | None = None
    mtime: float = 0.0
    size: int = 0
    opening: str = ""
    started_at: float = 0.0
    saved_name: str = ""  # what the user called it, kept past the session
    launched: str = ""    # `claude -n`, when a human wrote it
    last: str = ""        # the prompt it stopped on
    account: str = ""     # the Claude account it runs under (`account.fill`)
    task_id: str = ""     # a claude-later task (kind "later")
    # An idle session's task (`TaskMark`): done | waiting | "".
    task: str = ""
    task_note: str = ""
    quiet_since: float = 0.0    # when its last turn ended

    @property
    def mark(self) -> str:
        """The key of the row's icon and its legend: the status, and for an
        idle session what its agent said of the task."""
        if self.status == "idle":
            return {"done": "done", "waiting": "parked"}.get(self.task, "idle")
        return self.status

    @property
    def when(self) -> str:
        """Last activity, phrased for a glance rather than for precision."""
        if not self.mtime:
            return "—"
        ts = datetime.fromtimestamp(self.mtime, TZ)
        today = datetime.now(TZ).date()
        delta = (today - ts.date()).days
        if delta == 0:
            return _("today {time}").format(time=f"{ts:%H:%M}")
        if delta == 1:
            return _("yesterday {time}").format(time=f"{ts:%H:%M}")
        if ts.year == today.year:
            # TRANSLATORS: strftime format — a date this year, plus the time.
            return ts.strftime(_("%d.%m %H:%M"))
        # TRANSLATORS: strftime format — a date in an earlier year.
        return ts.strftime(_("%d.%m.%y"))

    @property
    def when_short(self) -> str:
        return short_when(self.mtime)

    @property
    def dir_name(self) -> str:
        # The launch directory, not the current one: it decides which CLAUDE.md
        # and permissions the session got, so it is what identifies it in a list.
        project, copy = split_worktree(self.cwd)
        # A copy's name alone does not say which repository it belongs to.
        return f"{Path(project).name} 🌿 {copy}" if copy else short_dir(self.cwd)

    @property
    def copy_name(self) -> str:
        """The working copy (git worktree) it ran in, or ""."""
        return split_worktree(self.cwd)[1]

    @property
    def short_cwd(self) -> str:
        home = str(Path.home())
        c = self.cwd
        if c.startswith(home):
            c = "~" + c[len(home):]
        return c if len(c) <= 44 else "…" + c[-43:]


@dataclass
class DirStat:
    """A project as a row in the history list, its working copies included."""
    cwd: str
    count: int
    mtime: float

    @property
    def key(self) -> str:
        return dir_key(self.cwd)

    @property
    def dir_name(self) -> str:
        return short_dir(self.cwd)

    @property
    def when_short(self) -> str:
        return short_when(self.mtime)


_claude_path: str | None = None


def claude_bin() -> str | None:
    """Absolute path to the `claude` CLI.

    systemd user units do not read the login shell profile, so nvm's bin
    directory is absent from PATH and a bare "claude" fails to launch. Resolve
    it once, explicitly.
    """
    global _claude_path
    if _claude_path:
        return _claude_path
    candidates = []
    override = os.getenv("CCBOT_CLAUDE_BIN")
    if override:
        candidates.append(Path(override))
    found = shutil.which("claude")
    if found:
        candidates.append(Path(found))
    candidates += sorted(
        (Path.home() / ".nvm" / "versions" / "node").glob("*/bin/claude"),
        reverse=True,
    )
    candidates += [
        Path.home() / ".local" / "bin" / "claude",
        Path("/usr/local/bin/claude"),
        Path("/usr/bin/claude"),
    ]
    for c in candidates:
        if c.is_file() and os.access(c, os.X_OK):
            _claude_path = str(c)
            log.info("claude CLI: %s", _claude_path)
            return _claude_path
    log.error("claude CLI not found — live session lists will be empty")
    return None


_live_cache: tuple[float, list[dict]] = (0.0, [])


async def live_agents(force: bool = False) -> list[dict]:
    """Active sessions per `claude agents --json` (TTY-independent)."""
    global _live_cache, _claude_path
    ts, cached = _live_cache
    if not force and time.time() - ts < _LIVE_TTL:
        return cached
    exe = claude_bin()
    if not exe:
        return cached
    try:
        proc = await asyncio.create_subprocess_exec(
            exe, "agents", "--json",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout=30)
        if proc.returncode != 0:
            log.warning("claude agents --json rc=%s: %s",
                        proc.returncode, err.decode()[:200])
            return cached
        data = json.loads(out.decode() or "[]")
        if not isinstance(data, list):
            data = []
    except (TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
        log.warning("claude agents --json failed: %s", exc)
        if isinstance(exc, OSError):
            # Claude Code updating itself moves the binary out from under the
            # path resolved at startup. Forget it, so the next call looks again.
            _claude_path = None
        # The timestamp is deliberately left alone, so the next call asks
        # again instead of trusting a stale answer for another five seconds.
        return cached
    _live_cache = (time.time(), data)
    return data


# The state of an SDK session as the bridge knows it ("idle", "busy",
# "waiting", "dormant", "offline"); set by the bot at start-up.
sdk_state: Callable[[Managed], str] | None = None


@dataclass
class TaskMark:
    """Where the task of a session that is not working stands (`bridge.task`)."""
    state: str = ""         # done | waiting | "" (the agent did not say)
    note: str = ""          # its own words: what was done, what it waits for
    quiet_since: float = 0.0


# Set by the bot at start-up, like `sdk_state`.
sdk_task: Callable[[Managed], TaskMark] | None = None


async def managed_views(store: Store) -> list[SessionView]:
    views = []
    for m in store.all_managed():
        state = "app" if m.in_app else sdk_state(m) if sdk_state else "idle"
        task = sdk_task(m) if sdk_task else TaskMark()
        views.append(SessionView(
            session_id=m.session_id, name=m.label, cwd=m.cwd, kind="managed",
            status=state if state in ("busy", "waiting", "app") else "idle",
            title=m.title, mtime=m.created_at, started_at=m.created_at,
            task=task.state, task_note=task.note, quiet_since=task.quiet_since))
    return views


def scheduled_views(store: Store, now: float | None = None) -> list[SessionView]:
    """claude-later runs for /sessions (`later.visible`), as rows."""
    views = []
    for t in later.visible(store, now):
        status = ("running" if t.status == "running" else "ask" if t.asks
                  else "failed" if t.failed else "done")
        views.append(SessionView(
            session_id=t.session_id, name=t.title or t.id, cwd=t.cwd,
            kind="later", status=status, title=t.title,
            mtime=t.started if status == "running" else t.finished,
            task_id=t.id))
    return views


async def started_at(session_id: str) -> float:
    """When this session's running process started (epoch), 0 if unknown."""
    for a in await live_agents():
        if a.get("sessionId") == session_id:
            return float(a.get("startedAt") or 0) / 1000
    return 0.0


@dataclass
class Scan:
    """What one transcript says about itself."""
    session_id: str | None = None
    cwd: str | None = None
    title: str | None = None        # the AI-generated one, when there is one
    opening: str | None = None      # first prompt, cleaned
    launched: str | None = None     # `claude -n`, only when a human wrote it
    last: str | None = None         # the prompt the session stopped on


# Long enough for the detail card to say something; a button trims further.
_CAPTION_LIMIT = 200


def _caption(text: str | None) -> str | None:
    if not text:
        return None
    cleaned = " ".join(clean_prompt(text).split())
    return cleaned[:_CAPTION_LIMIT] or None


def _json_field(line: str, key: str) -> str | None:
    try:
        value = json.loads(line).get(key)
    except ValueError:
        return None
    return value if isinstance(value, str) else None


def _may_be_prompt(line: str) -> bool:
    """Cheap test before parsing a line as a user's prompt.

    A tool result is a user record too, and one can be megabytes long: parsing
    it only to learn that nobody typed it is what made a full scan slow.
    """
    return ('"tool_result"' not in line
            and ('"type":"user"' in line or '"type": "user"' in line))


def _prompt_of(line: str) -> str | None:
    """The prompt a transcript line records, from either place it is kept.

    Most sessions write what was typed as a `user` record. Others — mostly the
    ones driven through the bot — never do: Claude Code keeps the text only in
    `last-prompt` records (cut short, which is plenty for a caption).
    """
    if '"lastPrompt"' in line:
        return transcript.typed_text(_json_field(line, "lastPrompt"))
    if _may_be_prompt(line):
        return transcript.prompt_text(line)
    return None


def _scan_tail(fh, size: int, title: str | None) -> tuple[str | None, str | None]:
    """The latest title and the prompt a transcript stopped on.

    Read backwards in blocks until a prompt turns up: the last 64 KB of a long
    session is often nothing but tool results, and giving up there left the
    session without a caption — and, in the history, without a row.
    """
    last = None
    end = size
    block = _TAIL_BYTES
    carry = b""
    while end > 0 and last is None:
        start = max(0, end - block)
        fh.seek(start)
        data = fh.read(end - start) + carry
        carry = b""
        if start > 0:
            nl = data.find(b"\n")
            if nl < 0:                       # one line longer than the block
                carry, end = data, start
                block = min(block * 2, _TAIL_MAX_BLOCK)
                continue
            carry, data = data[:nl], data[nl + 1:]   # the partial first line
        found_title = False
        for line in reversed(data.decode("utf-8", "replace").splitlines()):
            if not found_title and '"ai-title"' in line:
                title = _json_field(line, "aiTitle") or title
                found_title = True
            if last is None:
                # The prompt it stopped on says more about a session than the
                # one it started with — that is what "where was I" means.
                last = _prompt_of(line)
        end = start
        block = min(block * 2, _TAIL_MAX_BLOCK)
    return title, last


def _scan_file(path: Path, store: Store) -> Scan:
    """Everything a list row and a detail card need, cached per (path, mtime, size)."""
    try:
        st = path.stat()
    except OSError:
        return Scan()
    hit = store.cached_history(str(path), st.st_mtime, st.st_size)
    if hit:
        return Scan(hit["session_id"], hit["cwd"], hit["title"], hit["opening"],
                    hit["launched"], hit["last"])

    sid = path.stem
    cwd = title = opening = launched = last = None
    try:
        with path.open("rb") as fh:
            # Streamed rather than slurped: the opening prompt sits behind a
            # file-history snapshot that can run to hundreds of kilobytes.
            read = 0
            for raw in fh:
                read += len(raw)
                # Names and the title are written within the first megabyte;
                # the opening prompt is not: behind slash commands, hooks and
                # a long run of tool results it can sit twenty megabytes in.
                # Stopping at the megabyte made such sessions vanish from the
                # history (2026-11-27), so only the prompt is hunted further.
                near = read <= transcript.PROMPT_SCAN_BYTES
                if not near and opening is not None:
                    break
                line = raw.decode("utf-8", "replace")
                if near:
                    if cwd is None and '"cwd"' in line:
                        cwd = _json_field(line, "cwd")
                    if launched is None and '"custom-title"' in line:
                        launched = _json_field(line, "customTitle")
                    # Claude Code writes the title it invents early in the
                    # file, not at the end: looking only at the tail found it
                    # in a handful of transcripts and missed it in the rest.
                    if '"ai-title"' in line:
                        title = _json_field(line, "aiTitle") or title
                if opening is None and _may_be_prompt(line):
                    opening = transcript.prompt_text(line)
                if near and cwd and opening and launched and title:
                    break
            title, last = _scan_tail(fh, st.st_size, title)
    except OSError:
        pass
    # Cleaned while the line breaks are still there, then flattened: the
    # caption is one line, but the layout is what tells a path from a caption.
    opening = _caption(opening)
    last = _caption(last)
    launched = hand_written(launched, cwd) or None
    store.cache_history(str(path), st.st_mtime, st.st_size, sid, cwd, title,
                        opening, launched, last)
    return Scan(sid, cwd, title, opening, launched, last)


def _closed_view(scan: Scan, mtime: float, size: int, saved: str) -> SessionView:
    """A closed session as a row, named by the best of what is known.

    The order is what the reader recognises soonest: the name they gave it
    themselves, then a name a human typed at `claude -n`, then the title
    Claude Code invents, and only then the first thing that was asked. The
    last is the weakest — Claude Code stopped writing `ai-title` for most
    sessions in late August 2026, so it is also the most common.
    """
    name = (saved or scan.launched or scan.title or scan.opening
            or scan.last or _("untitled"))
    return SessionView(
        session_id=scan.session_id or "", name=name, cwd=scan.cwd or "",
        kind="closed", status="closed", title=scan.title, mtime=mtime,
        size=size, opening=scan.opening or "", saved_name=saved,
        launched=scan.launched or "", last=scan.last or "",
    )


# claude-later notes a run's finish after its `claude -p` exits, a little
# after the transcript's last write.
_QUIET_SETTLE = 120
# (path, mtime, size, since) -> whether a person wrote after `since`.
_prompted_cache: dict[tuple[str, float, int, float], bool] = {}


def _prompted_after(path: Path, mtime: float, since: float) -> bool:
    """Whether someone typed a message into the transcript after *since*.

    Opening a session and leaving it appends service records (mode, cost)
    without a word from anybody: that alone does not make a quiet claude-later
    run one of the user's sessions.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return False
    key = (str(path), mtime, size, since)
    hit = _prompted_cache.get(key)
    if hit is not None:
        return hit
    found = False
    try:
        with path.open("rb") as fh:
            for raw in fh:
                line = raw.decode("utf-8", "replace")
                if not _may_be_prompt(line) or not transcript.prompt_text(line):
                    continue
                stamp = _json_field(line, "timestamp") or ""
                try:
                    at = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
                except ValueError:
                    continue
                if at > since + _QUIET_SETTLE:
                    found = True
                    break
    except OSError:
        pass
    if len(_prompted_cache) > 500:
        _prompted_cache.clear()
    _prompted_cache[key] = found
    return found


async def closed_all(store: Store, roots: tuple[str, ...] = (),
                     cwd: str | None = None,
                     query: str = "") -> list[SessionView]:
    """Every resumable transcript, newest first; with *cwd*, one project's,
    its working copies included.

    The whole list, not a page of it: the caller needs the total to page
    through it, and a directory with eighty sessions in it is the normal case.
    Rescanning is cheap because `_scan_file` caches per (path, mtime, size) —
    a full pass over two hundred transcripts costs milliseconds once warm.
    """
    live_ids = {a.get("sessionId") for a in await live_agents()}
    # A managed session is off the list even when the CLI has stopped naming
    # it: after `/clear` the live process writes under a new id, leaving the
    # old transcript to look closed. Resuming that one would take over the
    # database row of a session that is still running.
    live_ids |= {m.session_id for m in store.all_managed()}
    # Throwaway forks the bot made for a side question (/btw) are no
    # sessions of the user's: they never show up in history.
    live_ids |= store.hidden_ids()
    # A claude-later run that finished with nothing to decide is opened from
    # its report's button; listed here, a run a day would bury the rest.
    # Someone wrote in it after it finished: one of the user's sessions.
    quiet = later.quiet_sessions()
    saved_names = store.saved_names()
    want = split_worktree(cwd)[0] if cwd else None
    # Hundreds of transcripts share a few directories: look at each once.
    projects: dict[str, str] = {}
    needle = query.strip().casefold()
    files = []
    for p in PROJECTS_DIR.glob("*/*.jsonl"):
        try:
            files.append((p.stat().st_mtime, p))
        except OSError:
            continue
    files.sort(reverse=True)

    views: list[SessionView] = []
    for mtime, path in files:
        if path.stem in live_ids:
            continue
        finished = quiet.get(path.stem)
        if finished is not None and not _prompted_after(path, mtime, finished):
            continue
        scan = _scan_file(path, store)
        if not scan.session_id or not scan.cwd:
            continue
        if not under_roots(scan.cwd, roots):
            continue
        if want is not None:
            if scan.cwd not in projects:
                projects[scan.cwd] = split_worktree(scan.cwd)[0]
            if projects[scan.cwd] != want:
                continue
        # Judge by content, not size: a session that only ran /exit still
        # weighs hundreds of KB because of its file-history snapshot.
        if not (scan.title or scan.opening or scan.last):
            continue
        saved = saved_names.get(scan.session_id, "")
        if needle and not _matches(scan, saved, needle):
            continue
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        views.append(_closed_view(scan, mtime, size, saved))
    return views


def _matches(scan: Scan, saved: str, needle: str) -> bool:
    """Whether a session answers a search.

    Everything the scan already holds is searched — the names, the first
    prompt and the last one. Not the transcript itself: reading two hundred
    files of a megabyte each on every keystroke-sized query is the difference
    between a search and a wait.
    """
    haystack = " ".join(filter(None, (
        saved, scan.launched, scan.title, scan.opening, scan.last,
        scan.session_id)))
    return needle in haystack.casefold()


async def closed_views(store: Store, limit: int = _HISTORY_LIMIT,
                       roots: tuple[str, ...] = (), cwd: str | None = None,
                       offset: int = 0) -> list[SessionView]:
    """One page of `closed_all`."""
    views = await closed_all(store, roots, cwd)
    return views[offset:offset + limit] if limit else views[offset:]


async def closed_dirs(store: Store,
                      roots: tuple[str, ...] = ()) -> list[DirStat]:
    """Projects that have resumable sessions, busiest activity first.

    A repository's working copies count towards the repository: with a row
    each, 44 of 61 rows were copies holding one session (2026-12-23).

    Sorted by recency rather than by count: the project worked on an hour ago
    is the one being looked for, however few sessions it holds.
    """
    stats: dict[str, DirStat] = {}
    projects: dict[str, str] = {}
    for v in await closed_all(store, roots):
        if v.cwd not in projects:
            projects[v.cwd] = split_worktree(v.cwd)[0]
        cwd = projects[v.cwd]
        st = stats.get(cwd)
        if st is None:
            stats[cwd] = DirStat(cwd=cwd, count=1, mtime=v.mtime)
        else:
            st.count += 1
            st.mtime = max(st.mtime, v.mtime)
    return sorted(stats.values(), key=lambda s: s.mtime, reverse=True)


def find_transcript(short: str) -> Path | None:
    """The transcript whose session id starts with *short*.

    A session id is the file name, so this is a direct lookup — no scanning a
    window of recent sessions, which is what used to make a button on a later
    page resolve to nothing.
    """
    # Nothing but an id ever reaches the glob: "*" or "?" in a callback would
    # otherwise match a transcript nobody asked for.
    if not short or not all(ch.isalnum() or ch == "-" for ch in short):
        return None
    matches = []
    for path in PROJECTS_DIR.glob(f"*/{short}*.jsonl"):
        try:
            matches.append((path.stat().st_mtime, path))
        except OSError:
            continue
    if not matches:
        return None
    matches.sort(reverse=True)
    return matches[0][1]


async def closed_view(store: Store, short: str,
                      roots: tuple[str, ...] = ()) -> SessionView | None:
    """A single closed session, found by the first characters of its id."""
    path = find_transcript(short)
    if path is None:
        return None
    scan = _scan_file(path, store)
    if not scan.session_id or not scan.cwd or not under_roots(scan.cwd, roots):
        return None
    if (store.get(scan.session_id)
            or scan.session_id in {a.get("sessionId") for a in await live_agents()}):
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    return _closed_view(scan, st.st_mtime, st.st_size,
                        store.saved_name(scan.session_id) or "")


async def recent_dirs(store: Store,
                      roots: tuple[str, ...] = ()) -> list[str]:
    """Directories worth offering when starting a session.

    Ranked by how many sessions ran in each over the last `_ACTIVE_DAYS`,
    then by the latest of them: the project worked in every day is the one a
    tap should reach, however long ago its last session ended. The roots only
    bound the list — pinning them on top kept directories nobody had opened
    in months while the busiest project fell past the cap (2026-12-19:
    backend/pay4say, 164 sessions a month, missing). A directory idle for
    the whole window drops out; "✏️ Another path" still reaches it. A listed
    root none of those lies in comes after them all: a folder just added has
    no session yet and must still be there to tap (2027-01-02).
    Worktrees are never offered (`split_worktree`).
    """
    since = time.time() - _ACTIVE_DAYS * 86400
    stats: dict[str, DirStat] = {}

    def count(path: str | None, mtime: float) -> None:
        if not path or mtime < since:
            return
        path = path.rstrip("/") or "/"
        st = stats.get(path)
        if st is None:
            stats[path] = DirStat(cwd=path, count=1, mtime=mtime)
        else:
            st.count += 1
            st.mtime = max(st.mtime, mtime)

    now = time.time()
    # Running sessions are activity too; closed_all leaves them out. One
    # held by the bot is usually in `claude agents` as well: count it once.
    running: dict[str, str | None] = {
        m.session_id: m.cwd for m in store.all_managed()}
    for a in await live_agents():
        running.setdefault(a.get("sessionId") or str(id(a)), a.get("cwd"))
    for cwd in running.values():
        count(cwd, now)
    for v in await closed_all(store, roots):
        count(v.cwd, v.mtime)

    ranked = sorted(stats.values(), key=lambda s: (s.count, s.mtime),
                    reverse=True)
    picked: list[str] = []
    for st in ranked:
        if not under_roots(st.cwd, roots) or split_worktree(st.cwd)[1]:
            continue
        if Path(st.cwd).is_dir():
            picked.append(st.cwd)
    # The listed folders nothing above stands for, in the list's own order.
    picked += [r for r in roots
               if Path(r).is_dir()
               # Not `under_roots`: it lets `~` pass for every root.
               and not any(f"{p}/".startswith(f"{r.rstrip('/')}/") for p in picked)]
    return picked
