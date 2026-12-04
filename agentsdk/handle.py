"""Run handles: a run already under way, its events as they happen, and cancellation
(FR-48, FR-49, FR-50).

`Runner.start` returns a `RunHandle` for a run it has started without waiting for
it; `Runner.run` is a run started that way and awaited to its end. A run belongs to
the event loop that started it.

Cancellation is cooperative (DECISION-29e21dd0). Asking for it marks the run and,
when the run is waiting on something that can be interrupted -- a model call, a
provider slot, a tool, a slot for a tool -- cancels the run's task so that wait ends.
Store writes are never interrupted: one already started finishes, and the run then
stops at its next checkpoint, before any further model or tool call starts. A tool
that catches `CancelledError` and carries on delays the end of its run for as long
as it runs.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from .events import EventSink, EventType, RunEvent
from .model import Usage

if TYPE_CHECKING:
    from .api import RunResult, RunStatus


class RunControl:
    """One run's cancellation state and progress, shared by the Runner, the loop and
    the executor. Internal: callers hold a RunHandle."""

    def __init__(self) -> None:
        self.task: asyncio.Task[Any] | None = None
        # The run's coroutine has begun. Before that, cancelling its task would end
        # it without a row or an event, so a request only marks the run and the run
        # records itself cancelled at its first checkpoint.
        self.started = False
        self.requested = False
        self.reason: object = None
        # Set immediately before a terminal event is written. From then on a request
        # has no effect: the run ends as it was already ending (FR-50).
        self.terminal = False
        # Set once a terminal event has actually been WRITTEN, which `terminal`
        # above does not mean: it is set before the write, so that a cancellation
        # arriving during it has no effect. A failure after this one is set must
        # not write a second terminal event over the first (round 4, J1).
        self.terminal_written = False
        # A model call is in flight from entering ModelClient.send until it returns
        # (P2-D7); waiting for a provider slot is not in flight.
        self.in_flight = False
        self.cancelled_in_flight = False
        # FR-220 (M70): where the loop sends the text pieces of its turn calls; set by
        # Runner.start for a run with stream_text, None for every other run.
        self.on_text: Callable[[Any], None] | None = None
        self.turns = 0
        # M19, FR-75: why this run has failed although its model may still answer,
        # set by the plan tool through its scope while the run's plan is unresolved
        # and cleared when a later version succeeds. A final answer with this set
        # ends the run failed with it, so a failed plan is never a silent success.
        self.failure: str | None = None
        # When the run's coroutine began (FR-57): wall clock for the terminal event, and
        # the performance counter its duration is measured from.
        self.started_at: str | None = None
        self.started_ns: int | None = None
        # The event loop the run belongs to (FR-48), set by Runner.start.
        self.loop: asyncio.AbstractEventLoop | None = None
        # FR-191 (M55): another owner took the run over. Its work is cancelled and nothing more
        # is written; the run ends raising RunLeaseLost naming `lost_to`.
        self.lease_lost = False
        # FR-191: the run's owner on Postgres, for writes made as the run outside the loop (MCP).
        self.owner: str | None = None
        self.lost_to: object = None
        # FR-193 (M57): the run's turn has its paused_turns row (set by the loop), and whether
        # aclose() detached it: from then on nothing is written, and the run ends RunDetached.
        self.paused = False
        # DECISION-7b17c266 (M61): its pause's write is under way, which may commit before `paused` is
        # set: aclose() waits for it to return before judging the run paused or not.
        self.pausing = False
        self.detached = False
        self.run_id: str | None = None

    def detach(self) -> None:
        """FR-193: aclose() stops a paused durable run, from any thread, as lose() does, and every
        write after it is suppressed: the run stays `running` and resumable once its lease lapses."""
        if self.requested or self.lease_lost or self.terminal or (self.task is not None and self.task.done()):
            return  # pre-review F2-1: a cancel under way stays a cancel
        self.detached = True
        self.lose(None)
        if not self.lease_lost:  # pre-review N3: its terminal event came first; it ends as it was ending
            self.detached = False

    def lose(self, owner: object = None) -> None:
        """FR-191: the run was taken over. A silent stop: its work is cancelled, from any
        thread, and no cancellation is recorded. No effect once its terminal event is being
        written, or once it has ended."""
        task = self.task
        if self.lease_lost or self.terminal or (task is not None and task.done()):
            return
        self.lease_lost, self.lost_to = True, owner
        if task is None or not self.started:
            return
        loop = self.loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is not None and running is not loop:
            try:
                loop.call_soon_threadsafe(self._cancel, task)
            except RuntimeError:  # the loop has closed, and the run with it
                pass
        elif task is not asyncio.current_task():
            task.cancel()

    def request(self, reason: object = None) -> None:
        """Ask the run to stop. Idempotent; no effect once the run has ended or its
        terminal event is being written. Safe to call from any thread."""
        task = self.task
        if self.requested or self.terminal or (task is not None and task.done()):
            return
        self.requested = True
        self.reason = reason
        if task is None or not self.started:
            return
        loop = self.loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is not None and running is not loop:
            # Called from another thread (M12 review round 1, C1). asyncio lets a
            # task be cancelled only on its own loop's thread: from elsewhere the
            # cancel took effect only when the loop next woke for some other
            # reason, and under asyncio debug mode Task.cancel raised RuntimeError
            # and left the run unable to end. The loop is handed the cancel instead,
            # which also wakes it, as PublishingSink hands it events.
            try:
                loop.call_soon_threadsafe(self._cancel, task)
            except RuntimeError:  # the loop has closed, and the run with it
                pass
            return
        # Asked from inside the run itself -- a hook -- there is nothing to interrupt:
        # the next checkpoint stops it, before the next model or tool call.
        if task is not asyncio.current_task():
            task.cancel()

    def _cancel(self, task: asyncio.Task[Any]) -> None:
        """A cancel handed over from another thread, run on the loop's own thread."""
        if not task.done() and not self.terminal:
            task.cancel()

    def checkpoint(self) -> None:
        """Stop here if the run has been asked to stop, or was taken over (FR-191)."""
        if self.requested or self.lease_lost:
            raise asyncio.CancelledError()

    async def store(self, function: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        """A store call on a worker thread (FR-20) that, once started, completes even if
        the run is cancelled meanwhile (FR-50).

        Cancelling an asyncio.to_thread call does not stop a thread already running it
        and drops one still queued (KNOWLEDGE-e22f787f): a write could vanish or land
        after the run's terminal event. So the call is shielded, a cancellation that
        arrives meanwhile is absorbed until it finishes, and the run -- which the
        request has already marked -- stops at its next checkpoint instead.
        """
        if self.detached:
            # FR-193: a detached run writes nothing more; a write already begun is not recalled.
            from .errors import RunLeaseLost

            raise RunLeaseLost(self.run_id or "", None)
        future = asyncio.ensure_future(asyncio.to_thread(function, *args, **kwargs))
        absorbed = 0
        try:
            while not future.done():
                try:
                    await asyncio.shield(future)
                except asyncio.CancelledError:
                    if future.cancelled():
                        raise
                    absorbed += 1
            result = future.result()
            if absorbed and not (self.requested or self.lease_lost):
                # M58: a cancel nothing marked -- the loop shut down, or the task cancelled directly --
                # has no checkpoint to stop the run, so absorbing it lost it and the run waited on
                # forever. Obeyed instead, once the write has landed.
                absorbed = 0
                raise asyncio.CancelledError()
            return result
        except Exception as exc:
            from .errors import RunLeaseLost

            if isinstance(exc, RunLeaseLost):
                # FR-191: an owned write found the run taken over. Marked here, so a caller that
                # absorbs the failure still stops the run at its next checkpoint (M55 pre-review
                # S1: the failure used to leave through the shield, past this mark).
                self.lease_lost, self.lost_to = True, exc.owner
            raise
        finally:
            task = asyncio.current_task()
            while absorbed and task is not None and task.cancelling():
                task.uncancel()
                absorbed -= 1


class StoredEmit:
    """An event written as `RunControl.store(write, kind, payload)`, whose write a caller can gate on
    its worker thread: given a `gate`, the write asks `gate.enter()` there, just before it begins, and
    is not made when it answers False (M44 round 5 B1, DECISION-5c68ddfb). A write already begun
    cannot be recalled, so this is the one place a run's end can still stop it."""

    def __init__(self, store: Callable[..., Awaitable[Any]], write: Callable[..., Any]) -> None:
        self.store, self.write = store, write

    async def __call__(self, event_type: Any, payload: dict[str, Any], gate: Any = None) -> Any:
        return await self.store(self._gated, gate, event_type, payload)

    def _gated(self, gate: Any, event_type: Any, payload: dict[str, Any]) -> Any:
        if gate is None:
            return self.write(event_type, payload)
        if not gate.enter():
            return None
        try:
            return self.write(event_type, payload)
        finally:
            gate.leave()


async def through(awaitable: Awaitable[Any]) -> Any:
    """Runs `awaitable` to its end even when its caller is cancelled meanwhile; that cancel is then
    raised (M44 round 5, DECISION-0d5473ef). Only a cancel of the work itself ends it early. A held
    cancel wins over the work's own failure, raised chained from it, so neither is lost (round 6,
    DECISION-5445c8d0)."""
    work = asyncio.ensure_future(awaitable)
    cancelled = False
    while not work.done():
        try:
            await asyncio.shield(work)
        except asyncio.CancelledError:
            if work.cancelled():
                raise
            cancelled = True
        except Exception:  # noqa: BLE001 - the work's own failure, now done: raised below
            pass
    if cancelled:
        raise asyncio.CancelledError() from (None if work.cancelled() else work.exception())
    return work.result()


async def settle(task: asyncio.Future[Any], seconds: float, stop: Callable[[], None]) -> bool:
    """Waits for a task that writes through `RunControl.store`, which is never cancelled to end it:
    the store absorbs a cancel so its write lands, and the task carries on, so `cancel(); await
    task` can wait forever (M44 round 1 F1, DECISION-a7a1b37b). It ends by itself within `seconds`;
    past them `stop()` tells it to end after its current write, and it is waited for once more
    within `seconds`, then left to finish alone. True when it ended. Never raises but for its
    caller's own cancellation, which leaves the task running."""
    done, _ = await asyncio.wait({task}, timeout=seconds)
    if not done:
        stop()
        done, _ = await asyncio.wait({task}, timeout=seconds)
    task.add_done_callback(lambda ended: ended.cancelled() or ended.exception())
    return bool(done)


@dataclass(frozen=True)
class RunState:
    """A snapshot of a run (FR-49): whether it is still running or its terminal
    status, and the usage, cost and turns recorded so far. The cost is None while a
    model call is in flight, because that call may already be billed."""

    running: bool
    status: RunStatus | None
    usage: Usage
    cost_usd: Decimal | None
    turns: int


class PublishingSink:
    """An event sink that also hands every recorded event to its run's handle.

    Emits run on worker threads, so the handle is told on the event loop's thread,
    through call_soon_threadsafe, before the emit returns to the run.
    """

    def __init__(self, sink: EventSink, publish: Callable[[RunEvent], None], loop: asyncio.AbstractEventLoop) -> None:
        self._sink, self._publish, self._loop = sink, publish, loop

    def emit(self, event_type: EventType, payload: dict[str, Any] | None = None, **identifiers: Any) -> RunEvent:
        event = self._sink.emit(event_type, payload, **identifiers)
        try:
            self._loop.call_soon_threadsafe(self._publish, event)
        except RuntimeError:  # the loop has closed; nobody is left to stream to
            pass
        return event

    def events(self) -> tuple[RunEvent, ...]:
        return self._sink.events()

    @property
    def scope(self) -> Any:
        return getattr(self._sink, "scope", None)

    def __getattr__(self, name: str) -> Any:
        """M20a: `write` and `stored`, only when the wrapped sink has them, so a message
        and its event can be written in one transaction; the event reaches the handle
        once stored, as an emitted one does."""
        if name == "write":
            return self._sink.write
        if name == "stored":
            inner = self._sink.stored

            def stored(event: RunEvent) -> None:
                inner(event)
                try:
                    self._loop.call_soon_threadsafe(self._publish, event)
                except RuntimeError:  # the loop has closed; nobody is left to stream to
                    pass

            return stored
        raise AttributeError(name)


class RunHandle:
    """A run under way (FR-48, FR-49, FR-50). Returned by `Runner.start`."""

    def __init__(self, run_id: str, control: RunControl, meter: Any, *, runner: Any = None,
                 tenant_id: str | None = None, project_id: str | None = None) -> None:
        self.run_id = run_id
        self._control = control
        self._meter = meter
        # FR-115 (M30): approve and reject decide through the Runner that started the run.
        self._runner, self._tenant_id, self._project_id = runner, tenant_id, project_id
        self._events: dict[int, RunEvent] = {}
        self._deltas: list[Any] = []  # FR-220: the run's TextDeltas, in the order written
        self._waiters: list[asyncio.Future[None]] = []
        self._ended = False
        self._resumed = False  # FR-197: set by Runner.resume, whose stream starts at RunResumed

    def events(self) -> AsyncIterator[RunEvent]:
        """Every event of the run in sequence_no order, from its first, whenever this is
        called; then each new one as it is recorded. Ends after the run's terminal
        event, or after its last recorded event if the terminal event could not be
        recorded. Cancelling the iteration does not cancel the run."""
        return self._stream()

    async def _stream(self) -> AsyncIterator[RunEvent]:
        # A resumed run's handle (FR-197) starts at RunResumed, whose sequence number continues the
        # run's, so it begins at the first event it holds; every other handle at 1.
        number = None if self._resumed else 1
        while True:
            if number is None and self._events:
                number = min(self._events)
            event = None if number is None else self._events.get(number)
            if event is not None:
                number += 1
                yield event
            elif self._ended:
                return
            else:
                waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
                self._waiters.append(waiter)
                try:
                    await waiter
                finally:
                    if waiter in self._waiters:
                        self._waiters.remove(waiter)

    def text(self) -> AsyncIterator[Any]:
        """FR-220 (M70): every TextDelta of the run from its first, whenever this is called,
        then each new one as the model writes it. Ends when the run ends. Cancelling the
        iteration does not cancel the run. A run without stream_text yields none."""
        return self._text()

    async def _text(self) -> AsyncIterator[Any]:
        index = 0
        while True:
            if index < len(self._deltas):
                index += 1
                yield self._deltas[index - 1]
            elif self._ended:
                return
            else:
                waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
                self._waiters.append(waiter)
                try:
                    await waiter
                finally:
                    if waiter in self._waiters:
                        self._waiters.remove(waiter)

    def _delta(self, delta: Any) -> None:
        self._deltas.append(delta)
        self._wake()

    async def result(self) -> RunResult:
        """The run's RunResult, the same object however often it is awaited.
        Cancelling the coroutine awaiting it does not cancel the run."""
        assert self._control.task is not None
        return await asyncio.shield(self._control.task)

    def state(self) -> RunState:
        task = self._control.task
        turns = self._control.turns
        if task is not None and task.done():
            if not task.cancelled() and task.exception() is None:
                result = task.result()
                return RunState(False, result.status, result.usage, result.cost_usd, turns)
            return RunState(False, None, self._meter.usage, None, turns)
        cost = None if self._control.in_flight else self._meter.cost_usd
        return RunState(True, None, self._meter.usage, cost, turns)

    def cancel(self, reason: object = None) -> None:
        """Ask the run to stop (FR-50). Idempotent; no effect on a run that has ended or
        whose terminal event is being written. Await result() for its outcome.

        May be called from any thread: off the run's own event loop thread, the
        cancellation is handed to that loop rather than applied from the calling
        thread (M12 review round 1, C1)."""
        self._control.request(reason)

    async def approve(self, interruption_id: str, *, principal: Any, message: str | None = None,
                      sticky: bool = False) -> Any:
        """FR-115: Runner.decide for this run's interruption, approving."""
        return await self._decide(interruption_id, True, principal, message, sticky)

    async def reject(self, interruption_id: str, *, principal: Any, message: str | None = None,
                     sticky: bool = False) -> Any:
        """FR-115: Runner.decide for this run's interruption, rejecting."""
        return await self._decide(interruption_id, False, principal, message, sticky)

    async def respond(self, interruption_id: str, *, action: str, content: Any = None, principal: Any) -> Any:
        """FR-133: Runner.respond for this run's input request."""
        await self._mine(interruption_id)
        return await self._runner.respond(self._tenant_id, self._project_id, interruption_id, action=action,
                                          content=content, principal=principal)

    async def _mine(self, interruption_id: str) -> None:
        """An interruption whose top-level run is not this run is refused as unknown."""
        from .interruptions import UnknownInterruption

        if self._runner is None:
            raise UnknownInterruption(f"no interruption {interruption_id} for this run")
        store = self._runner._interruption_store()
        view = await asyncio.to_thread(store.interruption, self._tenant_id, self._project_id, interruption_id)
        if self.run_id not in (view.interruption.run_id, view.interruption.top_run_id):
            raise UnknownInterruption(f"no interruption {interruption_id} for this run")

    async def _decide(self, interruption_id: str, approve: bool, principal: Any, message: str | None,
                      sticky: bool) -> Any:
        """An interruption whose top-level run is not this run is refused as unknown, so
        one handle never decides another run's calls."""
        from .interruptions import UnknownInterruption

        if self._runner is None:
            raise UnknownInterruption(f"no interruption {interruption_id} for this run")
        store = self._runner._interruption_store()
        view = await asyncio.to_thread(store.interruption, self._tenant_id, self._project_id, interruption_id)
        if self.run_id not in (view.interruption.run_id, view.interruption.top_run_id):
            raise UnknownInterruption(f"no interruption {interruption_id} for this run")
        return await self._runner.decide(self._tenant_id, self._project_id, interruption_id, approve=approve,
                                         principal=principal, message=message, sticky=sticky)

    async def _settled(self) -> None:
        """Wait until the run has ended, whatever cancels this wait meanwhile."""
        task = self._control.task
        assert task is not None
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except BaseException:  # noqa: BLE001 - result() reports it
                return

    def _publish(self, event: RunEvent) -> None:
        number = getattr(event, "sequence_no", None)
        if isinstance(number, int) and number not in self._events:
            self._events[number] = event
        self._wake()

    def _finished(self, task: asyncio.Task[Any]) -> None:
        self._ended = True
        self._wake()

    def _wake(self) -> None:
        """Wake every iterator waiting for the next event.

        Called on the run's own loop. An iterator can be waiting on another loop -- FR-48 keeps
        a run on one loop, not its readers -- so each waiter is resolved on the loop it belongs
        to, and one whose loop has closed is skipped. Before round 2 a waiter that could not be
        resolved raised out of this loop and stranded every waiter after it (M14 review round
        1, C1).
        """
        waiters, self._waiters = self._waiters, []
        try:
            here = asyncio.get_running_loop()
        except RuntimeError:
            here = None
        for waiter in waiters:
            try:
                if waiter.done():
                    continue
                owner = waiter.get_loop()
                if owner is here:
                    waiter.set_result(None)
                else:
                    owner.call_soon_threadsafe(_resolve, waiter)
            except Exception:  # noqa: BLE001 - its loop has closed: no one is left to wake
                continue


def _resolve(waiter: asyncio.Future[None]) -> None:
    """Resolve a waiter on its own loop, unless it was cancelled meanwhile."""
    if not waiter.done():
        waiter.set_result(None)
