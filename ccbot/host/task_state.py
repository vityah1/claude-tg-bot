"""How a session says that its task is finished (or what it waits for).

A turn's end only says that Claude stopped talking: a session waiting for a
deploy, for another session or for the user looks exactly like one that is
done. Only the agent knows which it is, so every session the host runs gets
one tool, `task_state`, and a paragraph of the system prompt saying when to
call it. The tool itself does nothing — the actor reads the call off the
session's own messages, so a subagent's call never counts.
"""

from __future__ import annotations

from typing import Any

from claude_agent_sdk import create_sdk_mcp_server, tool
from claude_agent_sdk.types import SystemPromptPreset
from mcp.types import ToolAnnotations

from .protocol import TASK_TOOL

SERVER = "ccbot"         # `TASK_TOOL` names it: mcp__<server>__<tool>
STATES = ("done", "waiting")
_NOTE_LIMIT = 200

# Claude Code's own system prompt, as the terminal has it. Left unset, the SDK
# passes `--system-prompt ""`: every SDK session ran without it from the move
# on 2026-11-24 (found the same evening).
SYSTEM_PROMPT: SystemPromptPreset = {
    "type": "preset", "preset": "claude_code",
    "append": f"""# Task state
The user runs many sessions at once and ends the finished ones from a list. \
Tell the list where this one stands: right before the final message of every \
turn, short ones and ones that only ask a question included, call `{TASK_TOOL}` once.
- `done`: everything the user asked for in this session is finished and checked, \
nothing is running or scheduled in this session, and you need nothing from the \
user. The session can be closed with nothing lost. A question you have fully \
answered is done too.
- `waiting`: the work is not over, and it continues after something else: a \
deploy, another session, a background task, an approval, or an answer, step or decision of \
the user (a question you ask in plain text, or uncommitted work you ask about, included).
`note` is one short plain sentence in the user's language: what was done, or \
what it waits for. In doubt between the two, choose `waiting`. Do not mention \
the call in your reply. Only the main agent calls it, never a subagent.""",
}


@tool("task_state",
      "Tell the user's session list whether this session's task is finished "
      "(`done`) or waits for something (`waiting`). Call it once, right before "
      "the final message of a turn.",
      {"type": "object",
       "properties": {
           "state": {"type": "string", "enum": list(STATES)},
           "note": {"type": "string",
                    "description": "One short sentence in the user's language: what "
                                   "was done, or what it waits for."}},
       "required": ["state", "note"]},
      annotations=ToolAnnotations.model_validate({"readOnlyHint": True}))
async def _task_state(_args: dict[str, Any]) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": "Noted."}]}


def servers() -> dict[str, Any]:
    """The `mcp_servers` of a session: added to the user's own, not instead.

    `alwaysLoad` keeps the tool out of the CLI's deferred list; without it
    every call costs a ToolSearch first (checked live, 2026-12-21).
    """
    return {SERVER: {**create_sdk_mcp_server(SERVER, tools=[_task_state]),
                     "alwaysLoad": True}}


def parse(args: Any) -> dict[str, str] | None:
    """The state a call names, or None when it names none."""
    if not isinstance(args, dict) or args.get("state") not in STATES:
        return None
    note = " ".join(str(args.get("note") or "").split())
    return {"state": args["state"], "note": note[:_NOTE_LIMIT]}
