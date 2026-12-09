"""FR-208, FR-209 (M62): a stored run rebuilt turn by turn from what Postgres holds, and checked
against the run's stored state.

Messages and events are two sequence spaces with no order between them (`postgres.py`), so a
turn is assembled by pairing: each `ModelCalled` opens a turn holding every event up to the next
one, and its assistant message is found by pairing the two lists in order (FR-208). A check
reports what disagrees, never raises or repairs, and counts what each rule examined and exempted,
so an empty report is never vacuous (FR-209).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from .executor import idempotency_key

_TERMINAL = {"RunCompleted", "RunFailed", "RunCancelled"}
_STATUS_OF = {"RunCompleted": "completed", "RunFailed": "failed", "RunCancelled": "cancelled"}
_UNFINISHED = {"max_tokens", "content_filter"}  # FR-26's stop reasons, as `ModelCalled` stores them
_SUMMARY = "--- summary of earlier turns (compaction "
# Results whose call never reached step 6, told apart before M63 by their source (FR-209).
_NOT_RUN = ("ToolApprovalCheckFailed", "WorkspaceLost")


@dataclass(frozen=True)
class Discrepancy:
    """One place the rebuild disagrees with the stored state (FR-209)."""

    subject: str
    expected: Any
    found: Any


@dataclass
class CheckReport:
    """FR-209: every discrepancy, and per rule how many subjects it examined and exempted."""

    discrepancies: list[Discrepancy] = field(default_factory=list)
    examined: dict[str, int] = field(default_factory=dict)
    exempted: dict[str, int] = field(default_factory=dict)

    def _count(self, rule: str, exempt: bool = False) -> None:
        book = self.exempted if exempt else self.examined
        book[rule] = book.get(rule, 0) + 1

    def _report(self, subject: str, expected: Any, found: Any) -> None:
        self.discrepancies.append(Discrepancy(subject, expected, found))


@dataclass
class ToolCallRecord:
    """A call of an assistant message, its result, and the events matched to it (FR-208)."""

    position: int
    call: dict[str, Any]
    key: str | None
    result: dict[str, Any] | None = None
    tool_called: list[dict[str, Any]] = field(default_factory=list)
    commands_ended: list[dict[str, Any]] = field(default_factory=list)
    interruptions: list[dict[str, Any]] = field(default_factory=list)
    commands: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Turn:
    """One model call of the run's loop and what followed it (FR-208). A compaction is a turn of
    its own; a turn with no `model_called` is an assistant message whose event was never stored."""

    model_called: dict[str, Any] | None
    message: dict[str, Any] | None = None
    compaction: bool = False
    summary: dict[str, Any] | None = None
    calls: list[ToolCallRecord] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    results: list[dict[str, Any]] = field(default_factory=list)
    user_messages: list[dict[str, Any]] = field(default_factory=list)
    resumed: bool = False
    turn_record: dict[str, Any] | None = None  # an open turn's paused_turns row (FR-202)
    answer: dict[str, Any] | None = None  # its model_answers row, from M63 (FR-211)


@dataclass
class RunRecord:
    """FR-208: everything stored of one run, rebuilt turn by turn."""

    run_id: str
    tenant_id: str
    project_id: str
    status: str
    owner: str | None
    lease_expires_at: Any
    parent_run_id: str | None
    usage: dict[str, Any]
    cost_usd: Any
    manifest: dict[str, Any] | None
    task: dict[str, Any] | None
    children: list[str]
    plans: list[dict[str, Any]]
    nodes: list[dict[str, Any]]
    paused_turn: dict[str, Any] | None
    turns: list[Turn]
    preamble: list[dict[str, Any]]
    messages: list[dict[str, Any]]
    events: list[dict[str, Any]]
    interruptions: list[dict[str, Any]]
    unmatched: list[dict[str, Any]] = field(default_factory=list)  # ToolCalled events matching no call
    answers: list[dict[str, Any]] = field(default_factory=list)  # model_answers rows, from M63 (FR-211)
    skips: dict[str, int] = field(default_factory=dict)

    def check(self) -> CheckReport:
        """FR-209: the rebuild against the stored state. Reads nothing more."""
        report = CheckReport()
        for rule in (_results, _usage_and_cost, _end, _approvals, _keys, _turns, _setup):
            rule(self, report)
        for name, count in self.skips.items():
            report.exempted[f"skip:{name}"] = count
        return report


def build(raw: dict[str, Any]) -> RunRecord:
    """FR-208: a `RunRecord` from `postgres.run_record`'s rows."""
    messages, events = raw["messages"], raw["events"]
    skips: dict[str, int] = {}

    def skip(name: str) -> None:
        skips[name] = skips.get(name, 0) + 1

    # Events: each ModelCalled opens a turn; those before the first are the record's own.
    preamble: list[dict[str, Any]] = []
    turns: list[Turn] = []
    for event in events:
        if event["event_type"] == "ModelCalled":
            turns.append(Turn(model_called=event,
                              compaction=event["payload"].get("purpose") == "compaction"))
        elif turns:
            turns[-1].events.append(event)
        else:
            preamble.append(event)
    for turn in turns:
        turn.resumed = any(e["event_type"] == "RunResumed" for e in turn.events)
    # From M63 (FR-211): a ModelCalled is joined to its model_answers row by event_seq; one with no row
    # was written before M63 (or under a sink that could not join), and is paired as before.
    answers = list(raw.get("answers") or ())
    by_event = {a["event_seq"]: a for a in answers if a.get("event_seq") is not None}
    called = {turn.model_called["sequence_no"] for turn in turns}
    for answer in answers:
        if answer.get("event_seq") not in called:  # none, or one naming no ModelCalled (M63 r1 N3)
            skip("answer with no event")
    for turn in turns:
        turn.answer = by_event.get(turn.model_called["sequence_no"])

    # Pairing (before M63, FR-208): non-compaction ModelCalled with assistant messages, in order,
    # walking the events so compactions and message-only turns keep their places.
    assistants = [m for m in messages if m["role"] == "assistant"]
    left = sum(1 for t in turns if not t.compaction)
    ordered: list[Turn] = []
    j = 0
    calling = [t for t in turns if not t.compaction]
    for turn in turns:
        if turn.compaction:
            ordered.append(turn)
            continue
        if turn.answer is not None:
            # FR-208, from M63: its assistant message is the one its answer's message_seq names, none
            # when that is null; an assistant message before it that no turn claims has no event.
            left -= 1
            seq = turn.answer.get("message_seq")
            if seq is not None:
                while j < len(assistants) and assistants[j]["sequence_no"] < seq:
                    ordered.append(Turn(model_called=None, message=assistants[j]))
                    j += 1
                if j < len(assistants) and assistants[j]["sequence_no"] == seq:
                    turn.message = assistants[j]
                    j += 1
                else:
                    skip("answer message")
            ordered.append(turn)
            continue
        while j < len(assistants) and len(assistants) - j > left and not _same_calls(turn, assistants[j]):
            ordered.append(Turn(model_called=None, message=assistants[j]))  # its event never stored
            j += 1
        left -= 1
        if j < len(assistants):
            following = calling[calling.index(turn) + 1] if calling.index(turn) + 1 < len(calling) else None
            unstored = len(assistants) - j <= left and _ends_before_message(turn)
            if unstored and (not _same_calls(turn, assistants[j]) or _ran_later(turn, following, assistants[j])):
                pass  # more events than messages left, this one directly followed by a resume or the end, and
                # the next message not its own (other calls, or calls whose events the next turn holds): a
                # call whose message was never stored (a HALT, a raise, a crash)
            elif _same_calls(turn, assistants[j]):
                if unstored and not _ran_here(turn, assistants[j]):
                    skip("pairing")  # this call or the next same-named one: no event decides it (M62 r2 F1)
                turn.message = assistants[j]
                j += 1
            else:
                skip("pairing")  # a hook rewrote the calls: paired by order
                turn.message = assistants[j]
                j += 1
        ordered.append(turn)
    ordered.extend(Turn(model_called=None, message=m) for m in assistants[j:])
    by_message = {t.message["sequence_no"]: t for t in ordered if t.message is not None}
    # Messages after an assistant message, up to the next, belong to its turn (FR-208).
    task = messages[0] if messages and messages[0]["role"] == "user" else None
    owner: Turn | None = None
    compactions = iter([t for t in turns if t.compaction and
                        any(e["event_type"] == "ContextCompacted" for e in t.events)])
    for message in messages:
        if message is task:
            continue
        if message["role"] == "assistant":
            owner = by_message.get(message["sequence_no"])
            continue
        if message["role"] == "user" and (message.get("content") or "").startswith(_SUMMARY):
            compaction = next(compactions, None)
            if compaction is None:
                skip("summary")
            else:
                compaction.summary = message
            continue
        if owner is None:
            skip("message")
            continue
        if message["role"] == "tool":
            owner.results.extend(message["tool_results"])
        else:
            owner.user_messages.append(message)
    # Calls, their results and events, matched by tool_call_id within the turn, then by order.
    commands = list(raw["commands"])
    interruptions = list(raw["interruptions"])
    # From M63 (FR-211): an interruption belongs to the call its message_seq and position name.
    calls_at = {}
    open_seq = (raw["paused_turn"] or {}).get("sequence_no")
    unmatched = [e for e in preamble if e["event_type"] == "ToolCalled"]  # before any model call
    for turn in ordered:
        if turn.message is None:
            unmatched.extend(e for e in turn.events if e["event_type"] == "ToolCalled")
            continue
        if turn.message["sequence_no"] == open_seq:
            turn.turn_record = raw["paused_turn"]
        number = turn.message["sequence_no"]
        for position, call in enumerate(turn.message["tool_calls"]):
            turn.calls.append(ToolCallRecord(position, call, idempotency_key(raw["run_id"], number, position)))
            calls_at[(number, position)] = turn.calls[-1]
        _match(turn.calls, turn.results, lambda r: r.get("tool_call_id"), "result")
        for kind, attribute in (("ToolCalled", "tool_called"), ("WorkspaceCommandEnded", "commands_ended")):
            for event in [e for e in turn.events if e["event_type"] == kind]:
                record = _find(turn.calls, event["payload"].get("tool_call_id") or event.get("tool_call_id"),
                               attribute)
                if record is None and kind == "ToolCalled":
                    unmatched.append(event)
                elif record is None:
                    skip(f"unmatched {kind}")
                else:
                    getattr(record, attribute).append(event)
        # A child's approval events, written to its parent's stream too (FR-120), name interruptions of
        # another run: skipped, counted.
        own = {str(e["interruption"].get("interruption_id")) for e in raw["interruptions"]}
        named = set()
        for event in turn.events:
            if event["event_type"] in ("ApprovalRequested", "ApprovalDecided"):
                named_id = str(event["payload"].get("interruption"))  # as loop.py writes it
                if named_id in own:
                    named.add(named_id)
                else:
                    skip("child approval event")
        for record in turn.calls:
            for entry in list(interruptions):
                item = entry["interruption"]
                if item.get("message_seq") is not None:
                    continue  # from M63: placed by its message_seq and position, below
                if item.get("tool_call_id") == record.call.get("id") and str(item.get("interruption_id")) in named:
                    record.interruptions.append(entry)
                    interruptions.remove(entry)
            for command in list(commands):
                if command.get("tool_call_id") == record.call.get("id"):
                    record.commands.append(command)
                    commands.remove(command)
    for entry in list(interruptions):
        item = entry["interruption"]
        if item.get("message_seq") is None:
            continue  # written before M63, or an input request (FR-133): placed below
        interruptions.remove(entry)
        record = calls_at.get((item["message_seq"], item.get("position")))
        if record is None:
            skip("interruption")
        else:
            record.interruptions.append(entry)
    reported = []
    for event in unmatched:
        if _criterion(event, raw):
            skip("criterion ToolCalled")  # an orchestrator's tool_succeeds check, no model call's
        else:
            reported.append(event)  # the keys rule reports it (FR-209)
    for command in commands:
        skip("unmatched command")
    # Interruptions no approval event placed (input requests among them): by tool_call_id within the
    # run's turns, an ambiguous one counted as a skip.
    for entry in interruptions:
        candidates = [r for t in ordered for r in t.calls if r.call.get("id") == entry["interruption"].get("tool_call_id")]
        if len(candidates) == 1:
            candidates[0].interruptions.append(entry)
        else:
            skip("interruption")
    return RunRecord(
        run_id=raw["run_id"], tenant_id=raw["tenant_id"], project_id=raw["project_id"], status=raw["status"],
        owner=raw["owner"], lease_expires_at=raw["lease_expires_at"], parent_run_id=raw["parent_run_id"],
        usage=raw["usage"], cost_usd=raw["cost_usd"], manifest=raw["manifest"], task=task,
        children=raw["children"], plans=raw["plans"], nodes=raw["nodes"], paused_turn=raw["paused_turn"],
        turns=ordered, preamble=preamble, messages=messages, events=events,
        interruptions=raw["interruptions"], unmatched=reported, answers=answers, skips=skips)


def _same_calls(turn: Turn, message: dict[str, Any]) -> bool:
    return turn.model_called["payload"].get("tool_calls", []) == [c.get("name") for c in message["tool_calls"]]


def _ends_before_message(turn: Turn) -> bool:
    """A call whose message was never stored is followed directly by a resume or the terminal event."""
    return bool(turn.events) and turn.events[0]["event_type"] in _TERMINAL | {"RunResumed"}


def _called_ids(turn: Turn | None) -> set[str]:
    return {str(e["payload"].get("tool_call_id")) for e in (turn.events if turn else [])
            if e["event_type"] == "ToolCalled"}


def _ran_later(turn: Turn, following: Turn | None, message: dict[str, Any]) -> bool:
    """Same-named calls: the message is the next turn's when only that turn holds its calls' events."""
    ids = {str(c.get("id")) for c in message["tool_calls"]}
    return bool(ids) and not (_called_ids(turn) & ids) and bool(_called_ids(following) & ids)


def _ran_here(turn: Turn, message: dict[str, Any]) -> bool:
    """Same-named calls: the message is this turn's when this turn holds its calls' events."""
    return bool(_called_ids(turn) & {str(c.get("id")) for c in message["tool_calls"]})


def _criterion(event: dict[str, Any], raw: dict[str, Any]) -> bool:
    """A plan run orchestrator's acceptance-criterion ToolCalled, which no model call issued (FR-209)."""
    return bool(raw["plans"]) and str(event["payload"].get("tool_call_id") or "").startswith("criterion-")


def _find(records: list[ToolCallRecord], call_id: Any, attribute: str) -> ToolCallRecord | None:
    """The first call of `call_id` not yet holding an event of this kind, else the last of that id."""
    same = [r for r in records if r.call.get("id") == call_id]
    for record in same:
        if not getattr(record, attribute):
            return record
    return same[-1] if same else None


def _match(records: list[ToolCallRecord], results: list[dict[str, Any]], key: Any, attribute: str) -> None:
    for result in results:
        for record in records:
            if record.result is None and record.call.get("id") == key(result):
                record.result = result
                break


# --- FR-209's rules ---------------------------------------------------------------------------


def _ended(record: RunRecord) -> bool:
    return record.status != "running"


def _terminal(record: RunRecord) -> dict[str, Any] | None:
    found = [e for e in record.events if e["event_type"] in _TERMINAL]
    return found[0] if found else None


def _orphan(record: RunRecord) -> bool:
    """A child ended `cancelled` by its parent's claim: no terminal event, no usage (FR-197)."""
    return record.parent_run_id is not None and record.status == "cancelled" and _terminal(record) is None


def _results(record: RunRecord, report: CheckReport) -> None:
    messaged = [t for t in record.turns if t.message is not None]
    for turn in messaged:
        issued = [c.call.get("id") for c in turn.calls]
        got = [r.get("tool_call_id") for r in turn.results]
        subject = f"results: turn of message {turn.message['sequence_no']}"
        if not issued:
            report._count("results")
            if got:  # a result for a call never issued
                report._report(subject, [], got)
            continue
        last = turn is messaged[-1] and record.status in ("cancelled", "failed")
        stop = (turn.model_called or {}).get("payload", {}).get("stop_reason")
        if turn.turn_record is not None or record.status == "running" or last or stop in _UNFINISHED:
            report._count("results", exempt=True)
            continue
        report._count("results")
        if got != issued:
            report._report(subject, issued, got)


def _usage_and_cost(record: RunRecord, report: CheckReport) -> None:
    called = [e["payload"] for e in record.events if e["event_type"] == "ModelCalled"]
    if not _ended(record) or _orphan(record):
        report._count("usage", exempt=True)
        report._count("cost", exempt=True)  # the clause exempts both (M62 r2 F2)
        return
    sums = {}
    for column in record.usage:
        known = [v for v in ((c.get("usage") or {}).get(column) for c in called) if v is not None]
        sums[column] = sum(known) if known else None
    last = next((t for t in reversed(record.turns) if not t.compaction), None)
    traceless = last is None or last.message is not None  # a call failed in its hook writes its ModelCalled alone
    if record.status == "failed" and traceless and any(
            stored is not None and (sums[column] or 0) < stored for column, stored in record.usage.items()):
        # A billed call whose ModelCalled is not stored: a hook's failure whose lone write was swallowed, or a
        # store failure in that write, which the stored rows cannot tell apart (owner, M62 r1 N1). Declared.
        # A last turn with no message holds the failing call's own ModelCalled: every call has its event.
        report._count("usage", exempt=True)
        report._count("cost", exempt=True)
        return
    report._count("usage")
    for column, stored in record.usage.items():
        if stored is None:
            report._count("usage: column", exempt=True)  # written before the column existed (migration 0003)
            continue
        if (stored or None) != (sums[column] or None):
            report._report(f"usage: {column}", sums[column], stored)
    if record.cost_usd is None:
        report._count("cost", exempt=True)  # unknown cost is never a discrepancy (NFR-11)
        return
    model_costs = [c.get("cost_usd") for c in called]
    if any(cost is None for cost in model_costs):
        report._count("cost", exempt=True)
        return
    report._count("cost")
    commands = [e["payload"].get("cost_usd") for e in record.events if e["event_type"] == "WorkspaceCommandEnded"]
    expected = sum((Decimal(str(c)) for c in model_costs + [c for c in commands if c is not None]), Decimal(0))
    if Decimal(str(record.cost_usd)) != expected:
        report._report("cost_usd", str(expected), str(record.cost_usd))


def _end(record: RunRecord, report: CheckReport) -> None:
    terminal = _terminal(record)
    if terminal is not None:
        after = [e for e in record.events if e["sequence_no"] > terminal["sequence_no"]]
        if after:
            report._report("end: events after the terminal event", [], [e["event_type"] for e in after])
        if record.status == "running":
            report._count("end", exempt=True)  # a stored terminal event `resume` will finish (FR-204)
            return
        report._count("end")
        expected = terminal["payload"].get("status") or _STATUS_OF[terminal["event_type"]]
        if expected != record.status:
            report._report("end: status", expected, record.status)
        return
    if not _ended(record) or _orphan(record):
        report._count("end", exempt=True)
        return
    report._count("end")
    report._report("end: no terminal event", "a terminal event", None)


# FR-211 (M63): stages whose call may have run, so that are not judged.
_UNJUDGED_STAGES = ("cancelled", "unknown")


def _ran(call: ToolCallRecord) -> bool | None:
    """Whether a call reached step 6: from M63 by its result's stored stage (`ran` ran; `approval`, as
    every stage before step 6, did not; one that may have run is unjudged); before M63 by its
    ToolCalled, else by its result's source."""
    stage = (call.result or {}).get("stage")
    if stage is not None:
        return None if stage in _UNJUDGED_STAGES else stage == "ran"
    if call.tool_called:
        return call.tool_called[-1]["payload"].get("started_at") is not None
    if call.result is None:
        return None
    source = str(((call.result.get("provenance") or {}).get("source_uri")) or "")
    if source.startswith("urn:agentsdk:decision:") or any(
            source.startswith(f"urn:agentsdk:tool-error:{kind}") for kind in _NOT_RUN):
        return False
    return None


def _approvals(record: RunRecord, report: CheckReport) -> None:
    for turn in record.turns:
        for call in turn.calls:
            for entry in call.interruptions:
                item, decision = entry["interruption"], entry["decision"]
                if item.get("kind") != "tool_approval":
                    report._count("approvals", exempt=True)
                    continue
                if decision is None:
                    report._count("approvals")
                    if _ran(call):  # a call that ran has an approve, whatever the run's status
                        report._report(f"approvals: call {call.call.get('id')} ran", "approve", None)
                    elif _ended(record):
                        report._report(f"approvals: pending {item.get('interruption_id')}", "a decision", None)
                    continue
                ran = _ran(call)
                if ran is None:
                    report._count("approvals", exempt=True)  # unjudged
                    continue
                report._count("approvals")
                if ran and decision.get("decision") != "approve":
                    report._report(f"approvals: call {call.call.get('id')} ran", "approve", decision.get("decision"))


def _keys(record: RunRecord, report: CheckReport) -> None:
    owners: dict[str, int] = {}
    for event in record.unmatched:  # every ToolCalled matches exactly one call
        report._count("keys")
        report._report(f"keys: ToolCalled {event['payload'].get('tool_call_id')} matches no call", "a call", None)
    for turn in record.turns:
        for call in turn.calls:
            for event in call.tool_called:
                carried = event["payload"].get("idempotency_key")
                if carried is None:
                    report._count("keys", exempt=True)  # written before M59
                    continue
                report._count("keys")
                if carried != call.key:
                    report._report(f"keys: call {call.call.get('id')}", call.key, carried)
                place = id(call)
                if owners.setdefault(carried, place) != place:
                    report._report("keys: carried by two calls", 1, 2)


def _turns(record: RunRecord, report: CheckReport) -> None:
    numbers = [t.model_called["payload"].get("turn") for t in record.turns
               if t.model_called is not None and not t.compaction]
    for before, after in zip(numbers, numbers[1:]):
        if before is None or after is None:
            report._count("turns", exempt=True)  # a ModelCalled written before it carried its turn
            continue
        report._count("turns")
        if after != before + 1:
            report._report("turns", before + 1, after)


def _setup(record: RunRecord, report: CheckReport) -> None:
    report._count("setup")
    if record.manifest is None:
        report._report("setup: manifest", "present", None)
    first = record.messages[0] if record.messages else None
    if first is None or first["role"] != "user":
        report._report("setup: task", "the first message a USER task", None if first is None else first["role"])


__all__ = ["CheckReport", "Discrepancy", "RunRecord", "ToolCallRecord", "Turn", "build"]
