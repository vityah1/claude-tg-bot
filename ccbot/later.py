"""Scheduled tasks of claude-later, seen from the bot.

claude-later (`~/.local/bin/claude-later`, a cron-driven runner outside this
repo) starts a due task as `claude -p --session-id <uuid>` and records the id,
the outcome kind and the finish time in its `tasks.json`. The bot never talks
to that runner: it only reads the file, lists recent runs under /sessions and,
on a tap or a deep link (`/start cl_<id>`), resumes the transcript through the
host like any closed session.

Read-only and tolerant: the file belongs to another program, may be missing or
half-written, and older tasks lack the newer keys.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .paths import later_state_dir
from .state import Store
from .transcript import find_transcript

log = logging.getLogger("ccbot.later")

# A finished run stays on the list this long; after that it is in 🕘 history.
VISIBLE_FOR = 48 * 3600
KINDS_OK = ("ok", "ask")
# claude-later kills a run after an hour; a `running` task older than this was
# left behind by a runner that died (PC off, WSL stopped) and is not shown.
STALE_RUNNING = 70 * 60
# Tasks whose run the bot has taken over once (`meta.later_opened`): from then
# on the session is the bot's like any other — after /exit it is in 🕘 history,
# not back on the ⏰ list.
_OPENED_KEY = "later_opened"
_OPENED_CAP = 200


def _ts(value: object) -> float:
    if not isinstance(value, str) or not value:
        return 0.0
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


@dataclass
class Task:
    id: str
    title: str
    cwd: str
    status: str            # pending | running | done | failed | cancelled
    at: float = 0.0
    started: float = 0.0
    finished: float = 0.0
    session_id: str = ""
    kind: str = ""         # ok | ask | limit | auth | timeout | error ('' before 18.12.2026)
    # What to say when the owner opens the run: set by the program that
    # registered it (`claude-later register --intro`), plain text.
    intro: str = ""

    @property
    def asks(self) -> bool:
        return self.kind == "ask"

    @property
    def failed(self) -> bool:
        return self.status == "failed"

    @property
    def quiet(self) -> bool:
        """Finished well with nothing left to decide: its report says it all."""
        return self.status == "done" and not self.asks

    @classmethod
    def from_json(cls, d: dict) -> Task | None:
        tid = d.get("id")
        if not isinstance(tid, str) or not tid:
            return None
        return cls(
            id=tid, title=str(d.get("title") or ""), cwd=str(d.get("cwd") or ""),
            status=str(d.get("status") or ""), at=_ts(d.get("at")),
            started=_ts(d.get("started")), finished=_ts(d.get("finished")),
            session_id=str(d.get("session_id") or ""), kind=str(d.get("kind") or ""),
            intro=str(d.get("intro") or ""),
        )


def tasks_file() -> Path:
    return later_state_dir() / "tasks.json"


def load() -> list[Task]:
    """Every task in the file; nothing when it is missing or unreadable."""
    path = tasks_file()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        log.warning("claude-later tasks unreadable %s: %s", path, exc)
        return []
    if not isinstance(raw, list):
        return []
    return [t for t in (Task.from_json(d) for d in raw if isinstance(d, dict)) if t]


def get(task_id: str) -> Task | None:
    return next((t for t in load() if t.id == task_id), None)


def opened(store: Store) -> list[str]:
    raw = store.meta_get(_OPENED_KEY) or ""
    return [x for x in raw.split(",") if x]


def mark_opened(store: Store, task_id: str) -> None:
    """Remember that the bot has taken this run over (its ⏰ row goes for good)."""
    ids = [x for x in opened(store) if x != task_id]
    store.meta_set(_OPENED_KEY, ",".join([*ids, task_id][-_OPENED_CAP:]))


def adopted(store: Store, task: Task) -> bool:
    """The bot has taken the run over: opened once (even if closed since),
    or its session is one of the bot's (after a /clear too)."""
    if task.id in opened(store):
        return True
    return bool(task.session_id) and store.get(store.follow(task.session_id)) is not None


def visible(store: Store, now: float | None = None) -> list[Task]:
    """What /sessions lists: runs going on now (not left behind by a dead
    runner), and runs finished within `VISIBLE_FOR` that wait for a decision
    or failed, left a transcript to continue and the bot has not taken over
    yet. A quiet run is not listed: its report's button opens it. Newest
    first."""
    now = time.time() if now is None else now
    out = []
    for t in load():
        if (t.status == "running" and t.started
                and now - t.started <= STALE_RUNNING) or (
                t.status in ("done", "failed") and not t.quiet and t.session_id
                and t.finished and now - t.finished <= VISIBLE_FOR
                and not adopted(store, t) and find_transcript(t.session_id)):
            out.append(t)
    out.sort(key=lambda t: t.finished or t.started, reverse=True)
    return out


def quiet_sessions() -> dict[str, float]:
    """Transcripts of quiet runs with when each run finished: kept out of 🕘
    history, where a run a day would bury the user's own sessions, unless
    someone wrote in it afterwards (the caller checks). Opening one from its
    report's button just to read it and leaving is not enough (2026-12-19)."""
    return {t.session_id: t.finished for t in load()
            if t.quiet and t.session_id and t.finished}


def limit_waiting(store: Store, done: set[str], now: float | None = None) -> list[Task]:
    """Runs the account limit stopped, still to be handed to the bot's own
    limit wait: failed with kind `limit`, a session id, recent, not adopted,
    not handled before (*done*)."""
    now = time.time() if now is None else now
    return [t for t in load()
            if t.status == "failed" and t.kind == "limit" and t.session_id
            and t.finished and now - t.finished <= VISIBLE_FOR
            and t.id not in done and not adopted(store, t)]
