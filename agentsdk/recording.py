"""FR-211 (M63): what a run records for a re-run -- each model call's answer and request hash, each
call result's stage and call hash (P6-D32).

The hashes are SHA-256 over canonical JSON: keys sorted, no whitespace, enums as their values. A tool
call's arguments are hashed as the store would return them, so JSONB's normalisation of numbers
cannot make a stored hash and a re-run's differ: `normalise` maps a list of argument documents to
their stored form (the Postgres store passes one that round-trips them through `jsonb`). Nothing here
does I/O, and nothing here runs in memory, where nothing is recorded.
"""

from __future__ import annotations

import enum
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .model import ModelRequest
from .primitives import Message, ToolCall

Normalise = Callable[[list[Any]], list[Any]]

# FR-211: how far a call got. `ready` passed steps 1 to 5 and its tool never began; `ran` means the
# tool's own code was invoked.
STAGES = ("resolve", "validate", "permission", "hook", "approval", "ready", "ran", "cancelled", "unknown", "lost")


def _plain(value: Any) -> Any:
    if isinstance(value, enum.Enum):
        return value.value
    raise TypeError(f"{type(value).__name__} has no canonical JSON form")


def canonical(value: Any) -> str | None:
    """The canonical JSON of `value`, or None when it has none (NaN, an object JSON cannot hold)."""
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                          allow_nan=False, default=_plain)
    except (TypeError, ValueError, RecursionError):  # M63 r1 N2: a self-referencing or too-deep value
        return None


def _digest(value: Any) -> str | None:
    text = canonical(value)
    return None if text is None else hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _same(arguments: list[Any]) -> list[Any]:
    return arguments


def _message(message: Message, arguments: list[Any]) -> dict[str, Any]:
    calls = [{"id": c.id, "name": c.name, "arguments": arguments.pop(0)} for c in message.tool_calls]
    results = [{"id": r.tool_call_id, "content": r.content, "is_error": r.is_error} for r in message.tool_results]
    return {"role": message.role, "content": message.content, "tool_calls": calls, "tool_results": results}


def request_hash(request: ModelRequest, normalise: Normalise = _same) -> str | None:
    """FR-211: the request the client receives, after any before_model hook -- its messages (role,
    content, tool calls with id, name and arguments, tool results with id, content and is_error;
    provenance excluded), tool schemas, instructions, output schema, `strict_output` (P6-D41) and
    model settings. `provider_state` and `metadata` are excluded. None when it has no canonical JSON."""
    try:
        arguments = normalise([c.arguments for m in request.messages for c in m.tool_calls])
        document = {
            "messages": [_message(m, arguments) for m in request.messages],
            "tools": list(request.tools),
            "instructions": request.instructions,
            "output_schema": request.output_schema,
            "strict_output": request.strict_output,
            "model_settings": request.model_settings,
        }
        return _digest(document)
    except Exception:  # noqa: BLE001 - a request that cannot be put in canonical form records no hash
        return None


def call_hash(call: ToolCall | None, normalise: Normalise = _same) -> str | None:
    """FR-211: a call after its before_tool hook -- its id, name, arguments and arguments_error --
    or None for a call step 5 never produced."""
    if call is None:
        return None
    try:
        [arguments] = normalise([call.arguments])
        return _digest({"id": call.id, "name": call.name, "arguments": arguments,
                        "arguments_error": call.arguments_error})
    except Exception:  # noqa: BLE001
        return None


@dataclass(frozen=True)
class CallStage:
    """One call result's stage, with the post-hook call its hash is taken of, or, for a result read
    back from a turn record, the hash already taken (`call` None)."""

    stage: str
    call: ToolCall | None = None
    call_hash: str | None = None

    def hashed(self, normalise: Normalise = _same) -> str | None:
        return self.call_hash if self.call is None else call_hash(self.call, normalise)


def stage_of(outcome: Any) -> CallStage | None:
    """The stage an executor outcome carries (FR-211), or None for a result finished before M63."""
    stage = getattr(outcome, "stage", None)
    if stage is None:
        return None
    return CallStage(stage, getattr(outcome, "call", None), getattr(outcome, "call_hash", None))


@dataclass(frozen=True)
class ModelAnswer:
    """FR-211: one model call's recording, written with its ModelCalled. `message` is the response's
    before the after_model hook; `usage` and `cost_usd` are as its ModelCalled holds them."""

    request: ModelRequest
    purpose: str
    turn: int
    stop_reason: str
    usage: dict[str, Any]
    cost_usd: str | None
    message: Message
    structured_output: Any = None

