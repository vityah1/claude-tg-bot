"""Inline keyboards. Callback payloads stay well under Telegram's 64-byte cap."""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from .i18n import _, language_name, offered
from .sessions import DirStat, SessionView, dir_key
from .status_feed import TZ

# Models and effort levels are NOT listed here. They come from Claude Code's
# `get_server_info()` (`CCBot._model_list`, `models.py`), and
# only the newest of each family (`latest_models`), because a table in the source
# is a table that goes stale.
# The permission modes, in the order the picker offers them.
MODES = [
    ("⏵⏵ auto", "auto"),
    ("⏸ plan", "plan"),
    ("⏵⏵ accept edits", "acceptEdits"),
    ("⏸ manual", "manual"),
]

# The one thing a glance at the list has to find is where plain text goes, so
# the active session gets the only green mark on it; the idle state, the most
# common one, stays grey ("☑️", not "✅") and does not compete with it.
ACTIVE_ICON = "🟢"

STATUS_ICON = {
    "busy": "⚡",
    "idle": "☑️",
    "waiting": "⏸",
    "starting": "🔄",
    "done": "🏁",
    "parked": "⏳",
    "closed": "🕘",
    "app": "📱",
}


# Telegram truncates long button captions, and a phone shows fewer characters
# than a desktop — so trim deliberately instead of letting it happen at random.
_BUTTON_CHARS = 46


def _fit(text: str, suffix: str = "") -> str:
    tail = f" · {suffix}" if suffix else ""
    room = _BUTTON_CHARS - len(tail)
    if len(text) > room:
        text = text[:room - 1].rstrip() + "…"
    return text + tail


def _distinct_name(name: str, folder: str) -> str:
    """Drop the folder prefix the bot itself put in the session name.

    "finman · finman-a3f2" wastes the little space a button has; the folder is
    already the first field.
    """
    for sep in ("-", "_", " "):
        prefix = folder + sep
        if name.startswith(prefix) and len(name) > len(prefix):
            return name[len(prefix):]
    return name


def sid8(session_id: str) -> str:
    return session_id[:8]


def _named(v: SessionView) -> str:
    """A row's name, marked when it is the one the user gave it themselves."""
    return f"✏️ {v.name}" if v.saved_name else v.name


# A claude-later run on /sessions: how it ended (or that it still runs).
LATER_ICON = {"running": "⚡", "done": "✅", "ask": "❓", "failed": "🔴"}


def _clock(at: float) -> str:
    """When, in the bot's clock (`TZ`): the time, with the date if not today."""
    if not at:
        return ""
    dt = datetime.fromtimestamp(at, TZ)
    today = datetime.now(TZ).date()
    return dt.strftime("%H:%M" if dt.date() == today else "%d.%m %H:%M")


def later_row_text(v: SessionView) -> str:
    """`✅ ⏰ finman · <title> · 10:52` — the time it finished (started, if
    running); a day other than today adds the date (`17.12 10:52`)."""
    return _fit(f"{LATER_ICON.get(v.status, '•')} ⏰ {v.dir_name} · {v.name}",
                _clock(v.mtime))


def _row_mark(v: SessionView, active: bool) -> str:
    """The start of a session's row. State icons always stand on the left, in
    one column (2026-12-29): the active session wears 🟢 instead of its own
    icon, but what its agent said of the task (🏁, ⏳) stays, before the 🟢.
    """
    icon = STATUS_ICON.get(v.mark, "•")
    if not active:
        return icon
    return f"{icon} {ACTIVE_ICON}" if v.mark in ("done", "parked") else ACTIVE_ICON


def _row_hint(v: SessionView) -> str:
    """The end of a session's row: what it waits for, since when it is quiet."""
    if v.status == "waiting":
        return _("waiting")
    if v.mark == "done":
        return _clock(v.quiet_since)
    if v.mark == "parked":
        return _("waiting")
    if v.status == "idle" and v.quiet_since:
        hours = int((time.time() - v.quiet_since) // 3600)
        if hours >= 48:
            return _("quiet {days} d").format(days=hours // 24)
        if hours >= 1:
            return _("quiet {hours} h").format(hours=hours)
    return ""


def sessions_kb(managed: list[SessionView],
                active: str | None = None,
                scheduled: list[SessionView] | tuple[SessionView, ...] = (),
                outdated: frozenset[str] | set[str] = frozenset(),
                ) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for v in managed:
        label = _distinct_name(v.name, v.dir_name)
        hint = _row_hint(v)
        # A session a restart would update: in the suffix, so a long name is
        # cut before the mark is.
        if v.session_id in outdated:
            hint = f"{hint} · ⬆️" if hint else "⬆️"
        # 🟢 marks where plain text goes; everything else needs a reply.
        # A tap makes the session active at once (`sp:`): a separate «Open»
        # step drew its button on the list, often far up the chat, and text
        # typed next went to the old session (2026-11-25).
        mark = _row_mark(v, v.session_id == active)
        kb.row(InlineKeyboardButton(
            text=_fit(f"{mark} {v.dir_name} · {label}", hint),
            callback_data=f"sp:{sid8(v.session_id)}",
        ))
    finished = sum(v.mark == "done" for v in managed)
    if finished:
        # Shows what would end and asks (`CCBot._ask_finish`).
        kb.row(InlineKeyboardButton(
            text=_("🧹 End the finished ({count})").format(count=finished),
            callback_data="fin"))
    # claude-later runs (`later.py`): a tap opens the run's own session.
    for v in scheduled:
        kb.row(InlineKeyboardButton(text=later_row_text(v),
                                    callback_data=f"lt:{v.task_id}"[:64]))
    kb.row(
        InlineKeyboardButton(text=_("➕ New session"), callback_data="new"),
        InlineKeyboardButton(text=_("🕘 Recent"), callback_data="hist"),
    )
    # The phone client loses the "/" button beside the input box now and
    # then, and the bot cannot see it; re-pushing it needs a tap (2026-12-12).
    kb.row(
        InlineKeyboardButton(text=_("🔄 Refresh"), callback_data="ls"),
        InlineKeyboardButton(text=_("🔧 Restore the menu"), callback_data="menufix"),
    )
    kb.row(InlineKeyboardButton(text=_("📱 Claude app"), callback_data="ap:ls"))
    return kb.as_markup()


def finish_kb() -> InlineKeyboardMarkup:
    """Yes for ending every finished session listed above it, or the list."""
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text=_("🧹 Yes, end them"), callback_data="fin:ok"))
    kb.row(InlineKeyboardButton(text=_("⬅️ Back"), callback_data="ls"))
    return kb.as_markup()


def closed_kb(session_id: str, back: str = "hist") -> InlineKeyboardMarkup:
    """A closed session's detail card: resume it, or go back to the list."""
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text=_("▶️ Resume"), callback_data=f"dores:{sid8(session_id)}"),
        InlineKeyboardButton(text=_("⬅️ Back"), callback_data=back),
    )
    return kb.as_markup()


def reroute_kb(tok: str) -> InlineKeyboardMarkup:
    """«📋 To another session» on a cancelled batch: no typing it again."""
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text=_("📋 To another session"), callback_data=f"xr:{tok}"))
    return kb.as_markup()


def cancel_kb(tok: str) -> InlineKeyboardMarkup:
    """«↩️ Cancel» on a sent message the session has not taken in yet."""
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text=_("↩️ Cancel"), callback_data=f"x:{tok}"))
    return kb.as_markup()


def session_kb(v: SessionView, asking: bool = False,
               has_transcript: bool = True, app_url: str = "") -> InlineKeyboardMarkup:
    """A session's controls. «📜 Where it stopped» is the recap read from its
    transcript — there is no screen to show — so a session that has not
    written one yet (a fresh launch) does not get the button.
    A session in the Claude app is not the host's: the model, the mode and
    the rest act through the host, so only the way back is offered."""
    s = sid8(v.session_id)
    kb = InlineKeyboardBuilder()
    if v.status == "app":
        _app_rows(kb, v.session_id, app_url)
        if has_transcript:
            kb.row(InlineKeyboardButton(text=_("📜 Where it stopped"),
                                        callback_data=f"k:{s}:recap"))
        kb.row(InlineKeyboardButton(text=_("🚪 End"), callback_data=f"k:{s}:close"),
               InlineKeyboardButton(text=_("⬅️ Sessions"), callback_data="ls"))
        return kb.as_markup()
    if asking:
        # The session waits on a question whose card may be far up the chat
        # by now; this sends it again at the bottom (`CCBot._show_question`).
        kb.row(InlineKeyboardButton(text=_("🔔 Show the question"),
                                    callback_data=f"k:{s}:ask"))
    if has_transcript:
        kb.row(InlineKeyboardButton(text=_("📜 Where it stopped"),
                                    callback_data=f"k:{s}:recap"))
    kb.row(InlineKeyboardButton(text=_("✏️ Rename"), callback_data=f"ren:{s}"),
           InlineKeyboardButton(text=_("🧠 Model"), callback_data=f"cfg:{s}:model"),
           InlineKeyboardButton(text=_("◉ Effort"), callback_data=f"cfg:{s}:effort"))
    kb.row(InlineKeyboardButton(text=_("🚪 End"), callback_data=f"k:{s}:close"))
    kb.row(InlineKeyboardButton(text=_("🛠 More…"), callback_data=f"k:{s}:more"),
           InlineKeyboardButton(text=_("⬅️ Sessions"), callback_data="ls"))
    return kb.as_markup()


def more_kb(session_id: str, working: bool) -> InlineKeyboardMarkup:
    """The card's second screen: whatever cuts the session's work short.

    A card sits in a chat that keeps growing under it — a new message pushes
    it up just as a finger comes down, and a tap meant for «📜 Where it
    stopped» landed on «🔁 Restart» (2026-12-18, 2026-12-20). So these live
    one tap away, and each still asks (`confirm_kb`) before it acts.
    """
    s = sid8(session_id)
    kb = InlineKeyboardBuilder()
    if working:
        # Idle, there is nothing for Esc to stop.
        kb.row(InlineKeyboardButton(text=_("⏸ Esc — interrupt"),
                                    callback_data=f"k:{s}:esc"))
    kb.row(InlineKeyboardButton(text=_("🔁 Restart"), callback_data=f"k:{s}:restart"))
    kb.row(InlineKeyboardButton(text="🧹 /clear", callback_data=f"k:{s}:clear"),
           InlineKeyboardButton(text="🗜 /compact", callback_data=f"k:{s}:compact"))
    kb.row(InlineKeyboardButton(text=_("📱 To the Claude app"), callback_data=f"k:{s}:app"))
    kb.row(InlineKeyboardButton(text=_("🔐 Mode"), callback_data=f"cfg:{s}:mode"),
           InlineKeyboardButton(text=_("🔑 Other account"), callback_data=f"k:{s}:login"))
    kb.row(InlineKeyboardButton(text=_("⬅️ Back"), callback_data=f"sc:{s}"))
    return kb.as_markup()


def confirm_kb(session_id: str, action: str, label: str, back: str) -> InlineKeyboardMarkup:
    """Yes for one action of a session, or back where the tap came from.

    The yes carries `<action>.ok`, a payload no card ever printed: an old
    card's «🔁 Restart» comes here too instead of acting at once.
    """
    s = sid8(session_id)
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text=label, callback_data=f"k:{s}:{action}.ok"))
    kb.row(InlineKeyboardButton(text=_("⬅️ Back"), callback_data=back))
    return kb.as_markup()


def end_anyway_kb(session_id: str, action: str, keep: str) -> InlineKeyboardMarkup:
    """Under the question before an unfinished session is ended: keep it
    (*keep*, a callback), or end it all the same (`<action>.ok`)."""
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text=_("Do not end"), callback_data=keep),
           InlineKeyboardButton(text=_("End anyway"),
                                callback_data=f"k:{sid8(session_id)}:{action}.ok"))
    return kb.as_markup()


def _home_label(path: str) -> str:
    """A path as a button shows it: the home directory as "~"."""
    home = str(Path.home())
    return ("~" + path[len(home):]) if path.startswith(home) else path


def _app_rows(kb: InlineKeyboardBuilder, session_id: str, url: str) -> None:
    kb.row(InlineKeyboardButton(text=_("↩️ Back to Telegram"),
                                callback_data=f"k:{sid8(session_id)}:home"))
    if url:
        kb.row(InlineKeyboardButton(text=_("🔗 Open in the app"), url=url))


def app_kb(session_id: str, url: str = "") -> InlineKeyboardMarkup:
    """Under a session that is in the Claude app: the way back, and its link."""
    kb = InlineKeyboardBuilder()
    _app_rows(kb, session_id, url)
    return kb.as_markup()


def app_wait_kb(session_id: str) -> InlineKeyboardMarkup:
    """While the way back waits for the app's reply to finish."""
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text=_("⏹ Stop it and bring it back"),
                                callback_data=f"k:{sid8(session_id)}:homenow"))
    return kb.as_markup()


def apps_kb(folders: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    """/app: the folders the Claude app can start sessions in, (path, state)."""
    kb = InlineKeyboardBuilder()
    for path, state in folders:
        label = _home_label(path)
        icon = {"running": "🟢", "starting": "🔄", "failed": "🔴"}.get(state, "⚪")
        kb.row(InlineKeyboardButton(text=_fit(f"{icon} {label}"),
                                    callback_data=f"ap:f:{dir_key(path)}"))
    kb.row(InlineKeyboardButton(text=_("➕ Add a folder"), callback_data="ap:add"))
    kb.row(InlineKeyboardButton(text=_("⬅️ Sessions"), callback_data="ls"))
    return kb.as_markup()


def app_add_kb(dirs: list[str], page: int = 0) -> InlineKeyboardMarkup:
    """One page of the folders that can be added to /app."""
    kb = InlineKeyboardBuilder()
    page, pages, shown = _page_of(dirs, page)
    for _i, d in shown:
        label = _home_label(d)
        kb.row(InlineKeyboardButton(text=_fit(f"📁 {label}"),
                                    callback_data=f"ap:a:{dir_key(d)}"))
    _pager(kb, page, pages, "ap:add:")
    kb.row(InlineKeyboardButton(text=_("⬅️ Back"), callback_data="ap:ls"))
    return kb.as_markup()


def app_folder_kb(path: str, state: str, worktree: bool) -> InlineKeyboardMarkup:
    """One /app folder: start or stop its server, its spawn mode, remove it."""
    k = dir_key(path)
    kb = InlineKeyboardBuilder()
    if state in ("running", "starting"):
        kb.row(InlineKeyboardButton(text=_("⏹ Stop"), callback_data=f"ap:stop:{k}"),
               InlineKeyboardButton(text=_("🔄 Restart"), callback_data=f"ap:go:{k}"))
    else:
        kb.row(InlineKeyboardButton(text=_("▶️ Start"), callback_data=f"ap:go:{k}"))
    kb.row(InlineKeyboardButton(
        text=_("🌿 Each session in its own worktree: yes") if worktree
        else _("🌿 Each session in its own worktree: no"),
        callback_data=f"ap:wt:{k}"))
    kb.row(InlineKeyboardButton(text=_("🗑 Remove"), callback_data=f"ap:rm:{k}"),
           InlineKeyboardButton(text=_("⬅️ Back"), callback_data="ap:ls"))
    return kb.as_markup()


def choice_kb(session_id: str, kind: str, current: str = "") -> InlineKeyboardMarkup:
    """Picker for the permission mode — the one setting with no dialog of its own."""
    s = sid8(session_id)
    kb = InlineKeyboardBuilder()
    items = MODES
    for label, value in items:
        mark = "✅ " if value == current or (label.endswith(current) and current) else ""
        kb.row(InlineKeyboardButton(
            text=f"{mark}{label}", callback_data=f"set:{s}:{kind}:{value}",
        ))
    kb.row(InlineKeyboardButton(text=_("⬅️ Back"), callback_data=f"sc:{s}"))
    return kb.as_markup()


def route_kb(active: str = "", owner: tuple[str, str] | None = None) -> InlineKeyboardMarkup:
    """Where a forwarded batch should go — asked before it is sent anywhere.

    Forwarding a conversation is how a session is *started* on somebody
    else's words, so the destination is a choice, not the session that
    happens to be active. The active one is still offered first: it is the
    one-tap answer, and its name is on the button because "current" alone
    does not say which project that is.
    """
    kb = InlineKeyboardBuilder()
    if owner:
        # (label, session_id): the session whose question the text was for.
        kb.row(InlineKeyboardButton(
            text=_fit(_("▶️ To {name}").format(name=owner[0])),
            callback_data=f"fwd:to:{sid8(owner[1])}"))
    if active:
        kb.row(InlineKeyboardButton(
            text=_fit(_("▶️ Current: {name}").format(name=active)),
            callback_data="fwd:cur"))
    kb.row(InlineKeyboardButton(text=_("📋 Another session"),
                                callback_data="fwd:list"))
    kb.row(InlineKeyboardButton(text=_("🗑 Discard"), callback_data="fwd:drop"))
    return kb.as_markup()


def route_pick_kb(managed: list[SessionView], active: str | None = None,
                  back: bool = True) -> InlineKeyboardMarkup:
    """The session list, but every row is a destination for the held batch.

    A new session and the recent ones are both offered, because "the
    context to start from" usually means exactly that — a session that does
    not exist yet, or one to come back to.
    Without *back* the list is the question itself (no session is active, so
    there is no shorter card to go back to) and ends in «🗑 Discard» instead.
    """
    kb = InlineKeyboardBuilder()
    for v in managed:
        if v.status == "app":
            continue        # in the Claude app: nothing can be sent to it from here
        icon = STATUS_ICON.get(v.status, "•")
        label = _distinct_name(v.name, v.dir_name)
        mark = ACTIVE_ICON if v.session_id == active else icon
        kb.row(InlineKeyboardButton(
            text=_fit(f"{mark} {v.dir_name} · {label}",
                      _("waiting") if v.status == "waiting" else ""),
            callback_data=f"fwd:to:{sid8(v.session_id)}",
        ))
    kb.row(
        InlineKeyboardButton(text=_("➕ New session"), callback_data="fwd:new"),
        InlineKeyboardButton(text=_("🕘 Recent"), callback_data="fwd:hist"),
    )
    if back:
        kb.row(InlineKeyboardButton(text=_("⬅️ Back"),
                                    callback_data="fwd:back"))
    else:
        kb.row(InlineKeyboardButton(text=_("🗑 Discard"),
                                    callback_data="fwd:drop"))
    return kb.as_markup()


def menu_kb(session_id: str) -> InlineKeyboardMarkup:
    """A single way into the session's controls.

    Sent under the "context cleared" note: the cards printed before the clear
    are answered by the alias table, but the new id deserves a card of its
    own — the buttons a person reaches for after a clear are right here.
    """
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text=_("🎛 Session controls"),
                                callback_data=f"sc:{sid8(session_id)}"))
    return kb.as_markup()


def model_kb(session_id: str) -> InlineKeyboardMarkup:
    """Under a turn the API refused for its model: the session's model list."""
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text=_("🧠 Change model"),
                                callback_data=f"cfg:{sid8(session_id)}:model"))
    return kb.as_markup()


def service_kb(can_restart: bool) -> InlineKeyboardMarkup:
    """Bot-process actions. Restart is offered only when something can bring
    the bot back — otherwise the button would end the conversation."""
    kb = InlineKeyboardBuilder()
    if can_restart:
        kb.row(InlineKeyboardButton(text=_("🔄 Restart the bot"),
                                    callback_data="svc:ask"))
    kb.row(
        InlineKeyboardButton(text=_("♻️ Refresh"), callback_data="svc:show"),
        InlineKeyboardButton(text=_("⬅️ Sessions"), callback_data="ls"),
    )
    return kb.as_markup()


def latest_models(models: list[dict]) -> list[dict]:
    """Only the newest release of each family, as Claude Code lists them.

    The CLI names the newest by its family alias ("opus", "sonnet") and every
    older release by its full id ("claude-opus-4-8"), so the aliases are the
    list (2026-12-18: "only the latest, not all the previous ones").
    "Default" goes when it resolves to an alias already listed — two buttons
    for one model. A list with no alias at all is shown whole.
    """
    aliases = [m for m in models
               if not str(m.get("value") or "").startswith("claude-")]
    named = {m.get("resolvedModel") for m in aliases if m.get("value") != "default"}
    kept = [m for m in aliases
            if m.get("value") != "default" or m.get("resolvedModel") not in named]
    return kept or models


def chosen_model(models: list[dict], current: str) -> dict | None:
    """The one entry to tick: "Default" resolves to a model listed in its
    own right, and two ticks read as two choices in force. An exact match
    wins over the same model without its "[1m]"."""
    for want in dict.fromkeys((current, current.partition("[")[0])):
        hits = [m for m in models if m.get("resolvedModel") == want]
        if hits:
            return next((m for m in hits if m.get("value") != "default"), hits[0])
    return None


def setup_models_kb(session_id: str, models: list[dict], current: str,
                    keep: str) -> InlineKeyboardMarkup:
    """A new session's first question: its model, two to a row; a tap leads
    to the effort question. The ticked button keeps the model the session has
    (`nsk:` — nothing is set, a "[1m]" stays). «▶️ Keep …» gets a row of its
    own only when no button stands for that model: a second button for the
    ticked one was noise (2026-12-23)."""
    s = sid8(session_id)
    chosen = chosen_model(models, current)
    buttons = []
    kept = False
    for m in models:
        value = str(m.get("value") or "")
        if not value or len(f"nsm:{s}:{value}".encode()) > 64:
            continue
        label = str(m.get("displayName") or value)
        if m is chosen:
            kept = True
            buttons.append(InlineKeyboardButton(text=f"✅ {label}"[:30],
                                                callback_data=f"nsk:{s}"))
        else:
            buttons.append(InlineKeyboardButton(text=label[:30],
                                                callback_data=f"nsm:{s}:{value}"))
    kb = InlineKeyboardBuilder()
    for i in range(0, len(buttons), 2):
        kb.row(*buttons[i:i + 2])
    if not kept:
        kb.row(InlineKeyboardButton(text=keep[:60], callback_data=f"nsk:{s}"))
    return kb.as_markup()


def setup_effort_kb(session_id: str, levels: list[str], now: str) -> InlineKeyboardMarkup:
    """A new session's second question: its reasoning effort; «⬅️ Model»
    goes back to the first one."""
    s = sid8(session_id)
    buttons = [InlineKeyboardButton(text=("✅ " if lv == now else "") + lv,
                                    callback_data=f"nse:{s}:{lv}") for lv in levels]
    kb = InlineKeyboardBuilder()
    for i in range(0, len(buttons), 3):
        kb.row(*buttons[i:i + 3])
    kb.row(InlineKeyboardButton(text=_("⬅️ Model"), callback_data=f"nsb:{s}"))
    return kb.as_markup()


def sdk_models_kb(session_id: str, models: list[dict],
                  current: str) -> InlineKeyboardMarkup:
    """The models an SDK session can switch to, as Claude Code lists them."""
    s = sid8(session_id)
    kb = InlineKeyboardBuilder()
    chosen = chosen_model(models, current)
    for m in models:
        value = str(m.get("value") or "")
        mark = "✅ " if m is chosen else ""
        if value and len(f"smd:{s}:{value}".encode()) <= 64:
            kb.row(InlineKeyboardButton(text=f"{mark}{m.get('displayName') or value}"[:60],
                                        callback_data=f"smd:{s}:{value}"))
    kb.row(InlineKeyboardButton(text=_("⬅️ Back"), callback_data=f"sc:{s}"))
    return kb.as_markup()


def sdk_effort_kb(session_id: str, levels: list[str], now: str) -> InlineKeyboardMarkup:
    """The effort levels the session's model takes."""
    s = sid8(session_id)
    kb = InlineKeyboardBuilder()
    for lv in levels:
        kb.row(InlineKeyboardButton(text=("✅ " if lv == now else "") + lv,
                                    callback_data=f"sef:{s}:{lv}"))
    kb.row(InlineKeyboardButton(text=_("⬅️ Back"), callback_data=f"sc:{s}"))
    return kb.as_markup()


def auth_link_kb(url: str, serial: int) -> InlineKeyboardMarkup:
    """The sign-in page of `claude auth login`, and a way out of that one login."""
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text=_("🔑 Open the sign-in page"), url=url))
    kb.row(InlineKeyboardButton(text=_("✖️ Cancel"), callback_data=f"alg:cancel:{serial}"))
    return kb.as_markup()


def auth_retry_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text=_("🔁 Try again with a new link"),
                                callback_data="alg:retry"))
    return kb.as_markup()


def _is_ask(button: InlineKeyboardButton) -> bool:
    data = button.callback_data or ""
    return data.startswith("k:") and data.endswith(":ask")


def has_ask(kb: InlineKeyboardMarkup | None) -> bool:
    """Does the keyboard carry «🔔 Show the question»?"""
    return kb is not None and any(_is_ask(b) for row in kb.inline_keyboard for b in row)


def without_ask(kb: InlineKeyboardMarkup) -> InlineKeyboardMarkup | None:
    """The same keyboard with «🔔 Show the question» taken out: the question
    it would post is closed, and a button still standing reads as a new one
    (2026-12-18). None when nothing else is left."""
    rows = [[b for b in row if not _is_ask(b)] for row in kb.inline_keyboard]
    rows = [row for row in rows if row]
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def recap_kb(session_id: str, asking: bool, can_end: bool) -> InlineKeyboardMarkup | None:
    """Under «📜 Where it stopped»: «🔔 Show the question» for a waiting
    session, «🚪 End» for one that has finished — a recap is mostly read to
    make sure the work is done, and then the session is left (2026-11-25)."""
    kb = InlineKeyboardBuilder()
    if asking:
        kb.row(InlineKeyboardButton(text=_("🔔 Show the question"),
                                    callback_data=f"k:{sid8(session_id)}:ask"))
    if can_end:
        kb.row(InlineKeyboardButton(text=_("🚪 End"),
                                    callback_data=f"k:{sid8(session_id)}:quit"))
    return kb.as_markup() if asking or can_end else None


def held_kb(session_id: str, free_text: bool) -> InlineKeyboardMarkup:
    """What to do with text sent while the session has a question open.

    Sent along it would land in the middle of the question, so it waits for
    one of these. "This answers the question" is offered only for a question
    that takes a typed answer, and for a single batch.
    """
    sid = sid8(session_id)
    kb = InlineKeyboardBuilder()
    if free_text:
        kb.row(InlineKeyboardButton(text=_("✏️ This answers the question"),
                                    callback_data=f"hold:ans:{sid}"))
    kb.row(InlineKeyboardButton(text=_("💬 Close the question and send"),
                                callback_data=f"hold:esc:{sid}"))
    kb.row(InlineKeyboardButton(text=_("⏳ Send after the answer"),
                                callback_data=f"hold:wait:{sid}"))
    kb.row(InlineKeyboardButton(text=_("🗑 Don't send"),
                                callback_data=f"hold:drop:{sid}"))
    return kb.as_markup()


def held_wait_kb(session_id: str) -> InlineKeyboardMarkup:
    """The waiting line keeps a way out: a decision taken is not a trap."""
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text=_("🗑 Don't send"),
                                callback_data=f"hold:drop:{sid8(session_id)}"))
    return kb.as_markup()


def done_kb(label: str) -> InlineKeyboardMarkup:
    """The keyboard of a settled card: one button that says how it settled.

    Stripping the buttons alone leaves a question with no answer on it, and
    the chat no longer says what happened; the button keeps the choice in
    view and answers a tap with a note (`done` does nothing else).
    """
    label = " ".join(label.split())
    if len(label) > 60:
        label = label[:59].rstrip() + "…"
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text=label, callback_data="done"))
    return kb.as_markup()


def cancel_rename_kb(session_id: str) -> InlineKeyboardMarkup:
    """A way out of "send me a name" that does not need a message.

    Any button clears a half-finished prompt (see `_on_callback`), so going
    back to the card is itself the cancellation.
    """
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text=_("⬅️ Cancel"),
                                callback_data=f"sc:{sid8(session_id)}"))
    return kb.as_markup()


def update_kb(session_id: str | None, outdated: int,
              release: str = "") -> InlineKeyboardMarkup:
    """Actions on the Claude Code version card.

    A restart button appears only for a session that is both behind and idle:
    offering it for one that is working would promise something the bot then
    refuses to do.
    """
    kb = InlineKeyboardBuilder()
    if release:
        kb.row(InlineKeyboardButton(
            text=_("⬇️ Update to {version}").format(version=release),
            callback_data="upd:get"))
    if session_id:
        kb.row(InlineKeyboardButton(
            text=_("⬆️ Restart this session"),
            callback_data=f"upd:one:{sid8(session_id)}"))
    # With a "this session" button already there, "all" is only worth showing
    # when it would do more than that button does.
    if outdated > (1 if session_id else 0):
        kb.row(InlineKeyboardButton(
            text=_("⬆️ Restart all idle ({count})").format(count=outdated),
            callback_data="upd:all"))
    kb.row(InlineKeyboardButton(text=_("🔄 Check for updates"),
                                callback_data="upd:check"))
    kb.row(
        InlineKeyboardButton(text=_("🆕 What's new"), callback_data="upd:news"),
        InlineKeyboardButton(text=_("♻️ Refresh"), callback_data="upd:show"),
    )
    kb.row(InlineKeyboardButton(text=_("⬅️ Sessions"), callback_data="ls"))
    return kb.as_markup()


def release_notice_kb() -> InlineKeyboardMarkup:
    """The button under "a new release is out"."""
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text=_("⬇️ Update"), callback_data="upd:get"))
    return kb.as_markup()


def updated_kb(idle: int) -> InlineKeyboardMarkup:
    """What is left to do once the new release is on disk."""
    kb = InlineKeyboardBuilder()
    if idle:
        kb.row(InlineKeyboardButton(
            text=_("⬆️ Restart all idle ({count})").format(count=idle),
            callback_data="upd:all"))
    kb.row(InlineKeyboardButton(text=_("⬆️ Update sessions"),
                                callback_data="upd:show"))
    return kb.as_markup()


def update_notice_kb() -> InlineKeyboardMarkup:
    """The one button the "a new version is out" message needs."""
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text=_("⬆️ Update sessions"),
                                callback_data="upd:show"))
    return kb.as_markup()


def restart_confirm_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text=_("✅ Yes, restart"), callback_data="svc:go"),
        InlineKeyboardButton(text=_("⬅️ Cancel"), callback_data="svc:show"),
    )
    return kb.as_markup()


def project_dirs_kb(dirs: list[str], discovered: bool) -> InlineKeyboardMarkup:
    """Manage the shortlist of project directories."""
    kb = InlineKeyboardBuilder()
    for i, d in enumerate(dirs):
        label = _home_label(d)
        kb.row(InlineKeyboardButton(
            text=f"➖ {label}", callback_data=f"rmdir:{i}",
        ))
    kb.row(InlineKeyboardButton(text=_("➕ Add a directory"), callback_data="adddir"))
    if dirs:
        kb.row(InlineKeyboardButton(text=_("🔄 Reset to autodiscovery"),
                                    callback_data="cleardirs"))
    kb.row(InlineKeyboardButton(text=_("⬅️ Sessions"), callback_data="ls"))
    return kb.as_markup()


# How many folders one page of a folder picker holds.
DIR_PAGE = 8


def _page_of(dirs: list[str], page: int) -> tuple[int, int, list[tuple[int, str]]]:
    """*page* kept within range, the number of pages, its numbered folders."""
    pages = max(1, -(-len(dirs) // DIR_PAGE))
    page = max(0, min(page, pages - 1))
    first = page * DIR_PAGE
    return page, pages, list(enumerate(dirs))[first:first + DIR_PAGE]


def _pager(kb: InlineKeyboardBuilder, page: int, pages: int, prefix: str) -> None:
    """The ◀️ page N of M ▶️ row; a tap sends *prefix* and the page number."""
    if pages < 2:
        return
    row = []
    if page > 0:
        row.append(InlineKeyboardButton(text="◀️", callback_data=f"{prefix}{page - 1}"))
    row.append(InlineKeyboardButton(
        text=_("page {page} of {pages}").format(page=page + 1, pages=pages),
        callback_data=f"{prefix}{page}"))
    if page + 1 < pages:
        row.append(InlineKeyboardButton(text="▶️", callback_data=f"{prefix}{page + 1}"))
    kb.row(*row)


def dirs_kb(dirs: list[str], page: int = 0) -> InlineKeyboardMarkup:
    """One page of the folders a new session can start in."""
    kb = InlineKeyboardBuilder()
    page, pages, shown = _page_of(dirs, page)
    for i, d in shown:
        label = _home_label(d)
        kb.row(InlineKeyboardButton(text=f"📁 {label}", callback_data=f"nd:{i}"))
    _pager(kb, page, pages, "ndp:")
    kb.row(InlineKeyboardButton(text=_("✏️ Another path"), callback_data="nd:manual"))
    kb.row(InlineKeyboardButton(text=_("⬅️ Cancel"), callback_data="ls"))
    return kb.as_markup()


def lang_kb(current: str, following: bool = True) -> InlineKeyboardMarkup:
    """Languages the bot can speak, each written in itself.

    A picker that says "Ukrainian" is no use to someone who cannot read
    English, so the endonym is the caption and never goes through gettext.

    Following the Telegram profile is one of the choices, not a state you can
    only leave: the card says that is the default, so it has to be reachable
    again after picking a language.
    """
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(
        text=("✅ " if following else "") + _("🌐 Same as Telegram"),
        callback_data="lang:auto",
    ))
    for code in offered():
        mark = "✅ " if not following and code == current else ""
        kb.row(InlineKeyboardButton(text=f"{mark}{language_name(code)}",
                                    callback_data=f"lang:{code}"))
    kb.row(InlineKeyboardButton(text=_("⬅️ Sessions"), callback_data="ls"))
    return kb.as_markup()


# One page of history. Ten rows plus the navigation still fits a phone
# screen without turning the keyboard into a scroll of its own.
HISTORY_PAGE = 8


def history_kb(views: list[SessionView], key: str = "", page: int = 0,
               pages: int = 1) -> InlineKeyboardMarkup:
    """One page of one project's closed sessions.

    Without *key* the caption carries the directory, because the list then
    spans several of them.
    """
    kb = InlineKeyboardBuilder()
    for v in views:
        # Inside one directory the path is the same on every row: spending a
        # third of the caption on it would cost the part that tells them apart.
        # A working copy is named: agents' sessions often share one title.
        place = (v.copy_name and f"🌿 {v.copy_name}") if key else v.dir_name
        where = f" · {place}" if place else ""
        kb.row(InlineKeyboardButton(
            text=_fit(f"{v.when_short}{where} · {_named(v)}"),
            callback_data=f"res:{sid8(v.session_id)}:{key}:{page}",
        ))
    if key and pages > 1:
        row = []
        if page > 0:
            row.append(InlineKeyboardButton(
                text="◀️", callback_data=f"hd:{key}:{page - 1}"))
        row.append(InlineKeyboardButton(
            text=_("page {page} of {pages}").format(page=page + 1, pages=pages),
            callback_data=f"hd:{key}:{page}"))
        if page + 1 < pages:
            row.append(InlineKeyboardButton(
                text="▶️", callback_data=f"hd:{key}:{page + 1}"))
        kb.row(*row)
    kb.row(
        InlineKeyboardButton(text=_("🔍 Find"), callback_data="hfind"),
        InlineKeyboardButton(text=_("📁 Another directory"),
                             callback_data="hdirs"),
    )
    kb.row(InlineKeyboardButton(text=_("⬅️ Sessions"), callback_data="ls"))
    return kb.as_markup()


def search_kb(views: list[SessionView], page: int = 0,
              pages: int = 1) -> InlineKeyboardMarkup:
    """Search results: every directory at once, so each row carries its own."""
    kb = InlineKeyboardBuilder()
    for v in views:
        kb.row(InlineKeyboardButton(
            text=_fit(f"{v.when_short} · {v.dir_name} · {_named(v)}"),
            callback_data=f"res:{sid8(v.session_id)}:q:{page}",
        ))
    if pages > 1:
        row = []
        if page > 0:
            row.append(InlineKeyboardButton(text="◀️", callback_data=f"hq:{page - 1}"))
        row.append(InlineKeyboardButton(
            text=_("page {page} of {pages}").format(page=page + 1, pages=pages),
            callback_data=f"hq:{page}"))
        if page + 1 < pages:
            row.append(InlineKeyboardButton(text="▶️", callback_data=f"hq:{page + 1}"))
        kb.row(*row)
    kb.row(
        InlineKeyboardButton(text=_("🔍 Search again"), callback_data="hfind"),
        InlineKeyboardButton(text=_("📁 Directories"), callback_data="hdirs"),
    )
    kb.row(InlineKeyboardButton(text=_("⬅️ Sessions"), callback_data="ls"))
    return kb.as_markup()


def history_dirs_kb(dirs: list[DirStat]) -> InlineKeyboardMarkup:
    """Directories that hold closed sessions, with how many and how recent."""
    kb = InlineKeyboardBuilder()
    for d in dirs:
        kb.row(InlineKeyboardButton(
            text=_fit(f"📁 {d.dir_name} · {d.count}", d.when_short),
            callback_data=f"hd:{d.key}:0",
        ))
    kb.row(InlineKeyboardButton(text=_("🔍 Find"), callback_data="hfind"))
    kb.row(InlineKeyboardButton(text=_("⬅️ Sessions"), callback_data="ls"))
    return kb.as_markup()


def later_running_kb(task_id: str) -> InlineKeyboardMarkup:
    """«🔄 Check again» under «still running» for a claude-later run."""
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text=_("🔄 Check again"),
                                callback_data=f"lt:{task_id}"[:64]))
    return kb.as_markup()
