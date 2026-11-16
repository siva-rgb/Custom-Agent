"""Claim-lock: one holder per key, across the tasks of a process and the processes
sharing a database (FR-95, ADR-08, P3-D10, M24; on leases from M56, FR-195).

A key is a resource or a claim within one reach -- a tenant and project, and for SESSION
a top-level run -- so no wait, and no result handed to a waiter, crosses a tenant
(NFR-25). Within a process an asyncio lock per key admits one task at a time. With a
database, the admitted task then takes the key's lease: a `claim_leases` row under a holder
token fresh for the acquisition, taken when the key is free or its lease has lapsed. A waiter
polls, holding no connection between polls and staying cancellable. The holder holds no
pooled connection either (C6): its Runner's renewer extends the lease while its operation
runs, never past the operation's own bound (`within`), and the row is deleted when the
operation ends. A dead holder's lease lapses. The writes made under a key check its lease in
their own transaction (`held`), so a holder whose lease lapsed or was taken writes nothing
and fails `ClaimLeaseLost`, one of the key's attempts.

Waiters run their own operation after the holder, which then finds the holder's result:
a cached version, or the claim to contribute to. When a holder fails, the next waiter
becomes the holder and retries with full jitter -- before its k-th attempt (k from 0) a
random delay between 0 and 0.2 x 2^k seconds -- for at most 3 attempts; if they all fail,
it and every waiter then queued fail naming the key, and none of them retries.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import random
import time
import uuid
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import timedelta
from typing import Any, TypeVar

__all__ = ["ClaimLock", "KeyFailed", "deadline", "held", "lock_key", "within"]

T = TypeVar("T")

BASE_DELAY = 0.2
ATTEMPTS = 3

# FR-195: the lease this task holds, as (key, holder), for the writes made under its key; and
# the bound of the operation it runs in, a time.monotonic() deadline set by the executor from
# the calling tool's timeout (DECISION-031b830c).
_HELD: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar("agentsdk_claim_lease", default=None)
_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar("agentsdk_claim_deadline", default=None)


def held() -> tuple[str, str] | None:
    """The (key, holder token) of the claim lease this operation runs under, or None."""
    return _HELD.get()


def deadline() -> float | None:
    """The time.monotonic() bound of the operation this runs in, or None if it has none."""
    return _DEADLINE.get()


def unbound_context() -> contextvars.Context:
    """A copy of the current context holding no claim lease and no bound: what a run's own task
    starts in, so a run started inside an operation or a timed tool inherits neither (N2,
    DECISION-66f9b517)."""
    context = contextvars.copy_context()
    context.run(_HELD.set, None)
    context.run(_DEADLINE.set, None)
    return context


@contextlib.contextmanager
def within(seconds: float | None) -> Iterator[None]:
    """Runs the block under a bound `seconds` from now, or the enclosing bound if that is nearer.
    None adds none: a tool with no timeout keeps the bound of whatever it runs inside."""
    if seconds is None:
        yield
        return
    bound, current = time.monotonic() + seconds, _DEADLINE.get()
    token = _DEADLINE.set(bound if current is None else min(current, bound))
    try:
        yield
    finally:
        _DEADLINE.reset(token)


class KeyFailed(RuntimeError):
    """Every attempt on a key failed; this call was one of those waiting on it."""

    def __init__(self, key: str, cause: BaseException | None = None) -> None:
        self.key = key
        reason = "" if cause is None else f": {type(cause).__name__}: {cause}"
        super().__init__(f"claim-lock key {key!r} failed after {ATTEMPTS} attempts{reason}")
        # The failure that spent the key's last attempt, whoever raises this (M24a review
        # caveat K1): raised `from` it, and kept here for a key failed before the raise.
        self.__cause__ = cause


def lock_key(*parts: str) -> str:
    """A claim-lock key from its parts, encoded so that no two different lists of parts
    give the same key whatever characters they hold (M24 review caveat C2)."""
    return json.dumps(parts, ensure_ascii=False, separators=(",", ":"))


class _Key:
    __slots__ = ("lock", "users", "holder_failed", "failed", "budget")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.users = 0
        self.holder_failed = False
        self.failed: KeyFailed | None = None
        # Attempts left after a failure, for as long as any call is on the key: None
        # until something fails (M24 review caveats C3, C4).
        self.budget: int | None = None

    def failed_once(self, key: str, exc: BaseException) -> None:
        """An operation on the key failed outside a retry: the holder's, or a waiter's
        own after the holder succeeded. The first opens the budget; any later one
        draws on it rather than opening another."""
        if self.budget is None:
            self.budget = ATTEMPTS
        else:
            self.budget -= 1
        if self.budget <= 0:
            self.failed = KeyFailed(key, exc)
        else:
            self.holder_failed = True


class ClaimLock:
    """Singleflight per key. `run(key, op)` calls `op(waited)`, where `waited` is the
    seconds this call spent waiting for another holder, or None if it waited for none."""

    def __init__(
        self,
        dsn: str | None = None,
        *,
        lease_seconds: float = 30,
        renewer: Callable[[], Any] | None = None,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        random_fraction: Callable[[], float] = random.random,
        poll_seconds: float = 0.02,
    ) -> None:
        from .leases import checked_lease_seconds

        self._dsn, self._sleep, self._random, self._poll = dsn, sleep, random_fraction, poll_seconds
        self._lease = checked_lease_seconds(lease_seconds)
        # FR-195: the Runner's renewer, which renews its claim leases with its runs' (P6-D14);
        # a ClaimLock used without a Runner makes one of its own (DECISION-031b830c).
        self._renewer = renewer
        self._keys: dict[str, _Key] = {}
        # How many calls have waited on another holder: what a contention run reports.
        self.waits = 0

    async def run(self, key: str, op: Callable[[float | None], Awaitable[T]]) -> T:
        entry = self._keys.get(key)
        if entry is None:
            entry = self._keys[key] = _Key()
        entry.users += 1
        started = time.monotonic()
        queued = entry.lock.locked()
        try:
            async with entry.lock:
                if entry.failed is not None:
                    cause = entry.failed.__cause__
                    raise KeyFailed(key, cause) from cause
                async with self._database(key) as (polled, holder):
                    waited = time.monotonic() - started if queued or polled else None
                    self.waits += waited is not None
                    token = _HELD.set(None if holder is None else (key, holder))
                    try:
                        if entry.holder_failed:
                            return await self._retry(key, entry, op, waited)
                        try:
                            return await op(waited)
                        except BaseException as exc:
                            entry.failed_once(key, exc)
                            raise
                    finally:
                        _HELD.reset(token)
        finally:
            entry.users -= 1
            if entry.users == 0 and self._keys.get(key) is entry:
                del self._keys[key]

    async def _retry(self, key: str, entry: _Key, op: Callable[[float | None], Awaitable[T]],
                     waited: float | None) -> T:
        """This call follows a failure: it is the one waiter that retries, drawing on the
        key's budget. An attempt cut off by cancellation counts, and leaves what is left of
        the budget to the next waiter (M24 review caveat C3)."""
        entry.holder_failed = False
        last: BaseException | None = None
        while entry.budget:
            k = ATTEMPTS - entry.budget
            counted = False
            try:
                await self._sleep(self._random() * BASE_DELAY * 2 ** k)
                # An attempt counts once its operation starts: a waiter cancelled in its
                # backoff leaves the budget to the next (M24a review caveat B1).
                entry.budget -= 1
                counted = True
                return await op(waited)
            except Exception as exc:  # noqa: BLE001 - every attempt's failure is the key's
                if not counted:  # a backoff that failed is an attempt spent, or this never ends
                    entry.budget -= 1
                last = exc
            except BaseException as exc:
                if entry.budget:
                    entry.holder_failed = True
                else:
                    entry.failed = KeyFailed(key, exc)
                raise
        entry.failed = KeyFailed(key, last)
        raise KeyFailed(key, last) from last

    def _lease_renewer(self) -> Any:
        if self._renewer is None:
            from .leases import LeaseRenewer
            from .postgres import PostgresRunStore

            own = LeaseRenewer(PostgresRunStore(self._dsn), self._lease)
            weakref.finalize(self, own.stop)
            self._renewer = lambda: own
        return self._renewer()

    @contextlib.asynccontextmanager
    async def _database(self, key: str) -> AsyncIterator[tuple[bool, str | None]]:
        """The key's lease across processes (FR-195); yields whether it had to wait, and the
        holder token, None without a database."""
        if self._dsn is None:
            yield False, None
            return
        dsn, polled, bound = self._dsn, False, deadline()
        while True:
            taken = await _completed(asyncio.to_thread(_take, dsn, key, self._lease, bound),
                                     lambda t: _release(dsn, key, t[0]))
            if taken is not None:
                break
            polled = True
            await self._sleep(self._poll)
        holder, until = taken
        renewer = None
        try:  # a failure from here on still releases the row (N1, DECISION-66f9b517)
            renewer = self._lease_renewer()
            renewer.hold_claim(key, holder, until)
            yield polled, holder
        finally:
            if renewer is not None:
                renewer.release_claim(key, holder)
            await _completed(asyncio.to_thread(_release, dsn, key, holder), None)


async def _finished(future: asyncio.Future) -> BaseException | None:
    """Wait for `future` to finish, however many times the caller is cancelled meanwhile;
    return what interrupted the caller, or None. A thread's work cannot be stopped, so its
    result must be waited for and dealt with (M24 review caveat C1: the first version gave
    up at the second cancellation, and leaked a held lock and a pooled connection).

    An exception raised here is the future's own outcome only when the future is done
    with that very outcome; anything else was delivered to the caller -- a cancellation,
    a timeout, an interrupt -- and is kept for the caller to raise once the work is dealt
    with, never swallowed (M24a review caveat W2). The future being done is not enough:
    it can complete in the same loop iteration as a delivery, before the shield passes
    its result on (M25 review, FR-109)."""
    interrupted: BaseException | None = None
    while not future.done():
        try:
            await asyncio.shield(future)
        except BaseException as exc:  # noqa: BLE001 - raised by the caller once the work is dealt with
            if _own(future, exc):
                continue
            # A delivered exception other than cancellation outranks a cancellation.
            if interrupted is None or (isinstance(interrupted, asyncio.CancelledError)
                                       and not isinstance(exc, asyncio.CancelledError)):
                interrupted = exc
    return interrupted


def _own(future: asyncio.Future, exc: BaseException) -> bool:
    """Whether `exc`, raised by awaiting the shield of `future`, is the future's own
    outcome: its cancellation, or the very exception it failed with (FR-109)."""
    if not future.done():
        return False
    if future.cancelled():
        return isinstance(exc, asyncio.CancelledError)
    return future.exception() is exc


async def _completed(work: Awaitable[Any], undo: Callable[[Any], Any] | None) -> Any:
    """`work` run to the end even if the caller is interrupted meanwhile, with `undo`
    applied to what it produced before the interruption goes on -- also to the end."""
    future = asyncio.ensure_future(work)
    interrupted = await _finished(future)
    if interrupted is None:
        return future.result()
    if undo is not None and not future.cancelled() and future.exception() is None and future.result() is not None:
        undone = asyncio.ensure_future(asyncio.to_thread(undo, future.result()))
        again = await _finished(undone)
        if again is not None and not isinstance(again, asyncio.CancelledError)                 and isinstance(interrupted, asyncio.CancelledError):
            interrupted = again
    raise interrupted


def _take(dsn: str, key: str, lease_seconds: float, bound: float | None) -> tuple[str, Any] | None:
    """The key's lease under a fresh holder token, if the key is free or its lease lapsed: (the
    token, the operation's bound as a database time, or None). None if another holds it.

    `bound` is the operation's time.monotonic() deadline; the time left is read once the
    connection is in hand, so queueing for a thread or a connection never extends it (F2). The
    first expiry is a lease from now, or the bound if nearer. A free key is taken by an insert
    that locks no existing row, a lapsed one by an update whose condition fails, without
    waiting, on a live lease, so a poll never waits on a write in progress; only a taker of a
    lapsed key does (F3, DECISION-66f9b517). The connection is returned at once.

    Every time here is clock_timestamp(), never now(), which is the transaction's start: a take
    that waited is still given its whole lease, and the bound, fixed as a database time at
    checkout, is never stretched by the wait. A bound already passed takes nothing (M56 r1 F-1,
    F-2, DECISION-01b88fa4)."""
    from .postgres import _checkout

    holder = str(uuid.uuid4())
    with _checkout(dsn) as conn:
        remaining = None if bound is None else bound - time.monotonic()
        [at] = conn.execute("SELECT clock_timestamp()").fetchone()
        until = None if remaining is None else at + timedelta(seconds=remaining)
        # LEAST ignores a NULL bound; a take is made only while the bound is still ahead.
        args = {"key": key, "holder": holder, "lease": lease_seconds, "until": until}
        row = conn.execute(
            "INSERT INTO claim_leases (lock_key, holder, expires_at)"
            " SELECT %(key)s, %(holder)s,"
            " LEAST(clock_timestamp() + make_interval(secs => %(lease)s::float8), %(until)s::timestamptz)"
            " WHERE %(until)s::timestamptz IS NULL OR %(until)s::timestamptz > clock_timestamp()"
            " ON CONFLICT (lock_key) DO NOTHING RETURNING 1", args).fetchone()
        if row is None:
            row = conn.execute(
                "UPDATE claim_leases SET holder = %(holder)s, expires_at = clock_timestamp()"
                " WHERE lock_key = %(key)s AND expires_at < now() RETURNING 1", args).fetchone()
            if row is not None:
                # Postgres computes an update's values before it waits for a row a write holds FOR
                # SHARE, and keeps them after: the lease is stamped now that the row is ours, a
                # statement that cannot wait. A bound passed meanwhile frees the key instead.
                row = conn.execute(
                    "UPDATE claim_leases"
                    " SET expires_at = LEAST(clock_timestamp() + make_interval(secs => %(lease)s::float8),"
                    " %(until)s::timestamptz)"
                    " WHERE lock_key = %(key)s AND holder = %(holder)s"
                    " AND (%(until)s::timestamptz IS NULL OR %(until)s::timestamptz > clock_timestamp())"
                    " RETURNING 1", args).fetchone()
                if row is None:
                    conn.execute("DELETE FROM claim_leases WHERE lock_key = %(key)s AND holder = %(holder)s", args)
    if row is None:
        return None
    return holder, until


def _release(dsn: str, key: str, holder: str) -> None:
    """Deletes the key's lease if this holder still holds it."""
    from .postgres import _checkout

    with _checkout(dsn) as conn:
        conn.execute("DELETE FROM claim_leases WHERE lock_key = %s AND holder = %s", (key, holder))
