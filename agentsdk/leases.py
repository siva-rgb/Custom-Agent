"""FR-191 (M55): run leases (P6-D5, P6-D13, P6-D14).

A Runner on Postgres takes a lease on each run it drives and renews it here, on one daemon
thread per Runner and a connection of its own, never the shared pool's (P6-D14). The thread holds
the runs' ids, their owners and, weakly, how to tell each run it was taken over; never the Runner
or a run's control, so a collected Runner's thread ends and a run nothing drives any more is
no longer renewed (NFR-39). A run is held from its start until it ends or stops; one its renewal
no longer returns was taken over, and is told.
"""

from __future__ import annotations

import math
import threading
import uuid
import weakref
from typing import Any, Callable

DEFAULT_LEASE_SECONDS = 30
MIN_LEASE_SECONDS, MAX_LEASE_SECONDS = 5, 3600


def checked_lease_seconds(value: Any) -> float:
    """`lease_seconds` as FR-191 allows it: a finite int or float from 5 to 3600, not a bool."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
            or not MIN_LEASE_SECONDS <= value <= MAX_LEASE_SECONDS:
        raise ValueError(f"lease_seconds must be a finite number from {MIN_LEASE_SECONDS} to "
                         f"{MAX_LEASE_SECONDS}, got {value!r}")
    return float(value)


def new_owner(runner_id: str) -> str:
    """An owner value: host:pid:start as FR-151 reads it (the process's start time), the Runner's
    id, and a token fresh for each acquisition, so a Runner that takes a run again never shares
    an owner value with its earlier hold."""
    from .workspace.owner import this_owner

    return f"{this_owner()}:{runner_id}:{uuid.uuid4().hex[:12]}"


class LeaseRenewer:
    """One Runner's renewals. `runs` is the Postgres run store; each run's `lost(owner)` is a
    bound method of its control, held weakly and called from this thread."""

    def __init__(self, runs: Any, lease_seconds: float) -> None:
        self._runs, self._lease = runs, lease_seconds
        self._lock = threading.Lock()
        self._held: dict[str, tuple[str, Callable[[], Any]]] = {}
        # FR-195 (M56): the claim leases this Runner's operations hold, key -> (holder, bound),
        # renewed with its runs' leases, never past the bound (DECISION-031b830c).
        self._claims: dict[str, tuple[str, Any]] = {}
        self._stop = threading.Event()
        self._wake = threading.Event()  # a tick now: close(), stop(), or the last run released
        self._closing = False
        self._thread: threading.Thread | None = None

    def hold(self, run_id: str, owner: str, lost: Callable[[Any], None]) -> None:
        """Renews the run's lease until it is released. After close() too: a run started then is
        still renewed while it lives (M55 pre-review S2), its thread started again if it had ended."""
        with self._lock:
            if self._stop.is_set():
                return
            self._held[run_id] = (owner, weakref.WeakMethod(lost))
            self._started()

    def hold_claim(self, key: str, holder: str, bound: Any) -> None:
        """Renews the claim lease (key, holder) until it is released, never past `bound`, a
        database time, or None for an operation with no bound (FR-195)."""
        with self._lock:
            if self._stop.is_set():
                return
            self._claims[key] = (holder, bound)
            self._started()

    def _started(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._loop, name="agentsdk-lease-renewer", daemon=True)
            self._thread.start()

    def release(self, run_id: str) -> None:
        with self._lock:
            self._held.pop(run_id, None)
            if not self._held and not self._claims:
                self._wake.set()  # idle: its connection is closed now (M55 r2 NB4)

    def release_claim(self, key: str, holder: str) -> None:
        with self._lock:
            if self._claims.get(key, (None,))[0] == holder:
                del self._claims[key]
            if not self._held and not self._claims:
                self._wake.set()

    def close(self) -> None:
        """Runner.aclose(): no lease is dropped while its run lives; the thread ends once it holds
        no run (owner, 2026-11-13), at once if it holds none now."""
        with self._lock:
            self._closing = True
        self._wake.set()

    def stop(self) -> None:
        """The Runner was collected, so no run of it lives: the thread ends at once."""
        self._stop.set()
        with self._lock:
            self._held.clear()
            self._claims.clear()
        self._wake.set()

    def _loop(self) -> None:
        conn = None  # the renewer's own connection, not the shared pool's (P6-D14)
        try:
            while True:
                # Woken early, it only ticks early: a renewal sooner is harmless.
                self._wake.wait(self._lease / 3)
                self._wake.clear()
                if self._stop.is_set():
                    return
                with self._lock:
                    if not self._held and not self._claims and self._closing:
                        self._thread = None
                        return
                    # A run whose control is gone is driven by nothing: no longer renewed (NFR-39).
                    for run_id in [r for r, (_, lost) in self._held.items() if lost() is None]:
                        self._held.pop(run_id)
                    held, claims = dict(self._held), dict(self._claims)
                if not held and not claims:
                    conn = _closed(conn)  # an idle renewer holds no connection (M55 r2 NB4)
                    continue
                # Runs first, and each kind in its own try: claim leases never cost a run its
                # renewal (F1, DECISION-66f9b517). A failure reconnects and retries at the next tick.
                missing: list[str] = []
                owners: dict[str, Any] = {}
                if held:
                    try:
                        if conn is None:
                            conn = self._runs.lease_connection(self._lease)
                        renewed = self._runs.renew([(run_id, owner) for run_id, (owner, _) in held.items()],
                                                   self._lease, conn=conn)
                        missing = [run_id for run_id in held if run_id not in renewed]
                        owners = self._runs.owners(missing, conn=conn) if missing else {}
                    except Exception:  # noqa: BLE001
                        conn, missing = _closed(conn), []
                if claims:  # one lapsed or taken is not renewed: it stays lost, and its writes fail
                    try:
                        if conn is None:
                            conn = self._runs.lease_connection(self._lease)
                        self._runs.renew_claims(
                            [(key, holder, bound) for key, (holder, bound) in claims.items()], self._lease, conn=conn)
                    except Exception:  # noqa: BLE001
                        conn = _closed(conn)
                for run_id in missing:
                    with self._lock:
                        entry = self._held.get(run_id)
                        if entry is None or entry != held[run_id]:
                            continue  # ended or released meanwhile
                        self._held.pop(run_id, None)
                    lost = entry[1]()
                    try:
                        if lost is not None:
                            lost(owners.get(run_id))
                    except Exception:  # noqa: BLE001 - one run's callback never stops the others' renewals
                        pass
        finally:
            _closed(conn)


def _closed(conn: Any) -> None:
    """Closes the renewer's connection, if it has one; None."""
    try:
        if conn is not None:
            conn.close()
    except Exception:  # noqa: BLE001 - a connection already broken is closed enough
        pass
    return None
