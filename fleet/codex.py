"""Parse Codex rollout .jsonl files into TranscriptFacts.

A Codex rollout is a different shape from a Claude transcript: every line is
`{"timestamp", "type", "payload"}`, and the interesting facts are spread over
a handful of record types:

- `turn_context`            — the model for the turn about to run
- `event_msg/task_started`  — a turn opened
- `event_msg/task_complete` — a turn closed normally
- `event_msg/turn_aborted`  — a turn closed by an interrupt
- `event_msg/token_count`   — CUMULATIVE usage for the whole session
- `event_msg/item_completed`— a finished command, MCP call or web search

Codex's own `exec`/`wait` tool calls are JavaScript wrappers around the real
work, so the last tool is taken from `item_completed` instead: it names the
shell command or MCP action that actually ran.
"""
import json

from .timeutil import iso_to_epoch
from .types import ToolCall

_MAX_DETAIL = 90

# Wrapper tools whose arguments are orchestration code, not a useful hint.
# Anything else Codex calls directly is reported by name.
_WRAPPER_TOOLS = ("exec", "wait", "js")


def _clip(value):
    return str(value or "").replace("\n", " ").strip()[:_MAX_DETAIL]


def _command_text(command):
    """`["/bin/zsh", "-lc", "gh auth status"]` -> `gh auth status`."""
    if isinstance(command, list) and command:
        if len(command) >= 3 and command[-2] in ("-c", "-lc"):
            return command[-1]
        return " ".join(str(part) for part in command)
    return command or ""


def item_tool(item, at):
    """The ToolCall a completed item represents, or None if it is not a tool."""
    kind = item.get("type")
    if kind == "CommandExecution":
        return ToolCall(name="Shell", detail=_clip(_command_text(item.get("command"))), at=at)
    if kind == "McpToolCall":
        app = item.get("appName") or item.get("server") or "mcp"
        return ToolCall(name=app, detail=_clip(item.get("actionName") or item.get("tool")), at=at)
    if kind == "Extension":
        return ToolCall(name=item.get("kind") or "extension", detail=_clip(item.get("query")), at=at)
    return None


def parse_codex_lines(lines, facts):
    """Fold rollout lines into `facts`, mutating and returning it.

    Same contract as `transcript.parse_lines`, so `TranscriptCache` can feed it
    only the appended bytes. Token usage is a running total in the rollout, so
    each `token_count` REPLACES the counts rather than adding to them.
    """
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except (ValueError, TypeError):
            facts.malformed_lines += 1
            continue
        if not isinstance(record, dict):
            facts.malformed_lines += 1
            continue

        at = iso_to_epoch(record.get("timestamp"))
        if at is not None:
            if facts.last_line_at is None or at > facts.last_line_at:
                facts.last_line_at = at

        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        rtype = record.get("type")

        if rtype == "turn_context":
            model = payload.get("model")
            if model and model not in facts.models_seen:
                facts.models_seen.append(model)
            continue

        if rtype == "response_item":
            if payload.get("type") == "function_call":
                name = payload.get("name")
                if name and name not in _WRAPPER_TOOLS:
                    facts.last_tool = ToolCall(name=name, detail="", at=at)
            continue

        if rtype != "event_msg":
            continue
        etype = payload.get("type")

        if etype == "task_started":
            facts.turn_open = True
        elif etype in ("task_complete", "turn_aborted"):
            facts.turn_open = False
        elif etype == "token_count":
            _apply_usage(facts, payload.get("info"))
        elif etype == "item_completed":
            item = payload.get("item")
            if isinstance(item, dict):
                tool = item_tool(item, at)
                if tool is not None:
                    facts.last_tool = tool

    return facts


def _apply_usage(facts, info):
    if not isinstance(info, dict):
        return
    usage = info.get("total_token_usage")
    if not isinstance(usage, dict):
        return
    # OpenAI counts cached tokens INSIDE input_tokens; the card's IN column
    # means uncached input, as it does for Claude, so the cached part is
    # moved to CACHE READ instead of being shown twice.
    cached = _int(usage.get("cached_input_tokens"))
    facts.input_tokens = max(0, _int(usage.get("input_tokens")) - cached)
    facts.cache_read_tokens = cached
    facts.cache_creation_tokens = _int(usage.get("cache_write_input_tokens"))
    facts.output_tokens = _int(usage.get("output_tokens"))


def _int(value):
    return value if isinstance(value, int) else 0
