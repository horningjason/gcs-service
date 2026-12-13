"""Cross-process leader election for the GCS's process singletons.

WHAT THIS REPLACES

`src/app/lifecycle.py` previously hung its leader gate on
`i3_fe_core.runtime.worker.SingleWorkerContext`, whose `is_leader()` returns
True unconditionally — core's documented placeholder for "swap this out before
you deploy multi-worker" (i3-fe-core README design rule 4). Under
`GCS_WORKERS=1` that is correct by definition, so the stub was never *wrong*,
only inert: every gate written against it (`maybe_start_sip()`, the §4.12.3
state-change LogEvent gate, the GoingDown announcement) was structurally
present and semantically a no-op the moment `GCS_WORKERS > 1`. Spec decision 109
(§A.4) already describes SIP startup as gated "via the same
`WorkerContext`/`is_leader()` GCS already uses for gunicorn multi-worker
deployment"; this module is what makes that sentence true rather than
aspirational, and spec decision 126 records the correction.

MECHANISM, AND WHY A FILE LOCK RATHER THAN AN ELECTION PROTOCOL

Ported from `lvf-service/src/federation/coverage.py::_acquire_leadership()`.
A non-blocking exclusive `flock()` on a lock file beside the GeoPackage: the
first worker to take it is the leader, every other worker fails the `LOCK_NB`
immediately and reports non-leader. The descriptor is deliberately never
closed — the lock lives exactly as long as the process holding it, and the
kernel releases it on process death, so a crashed leader hands leadership to
whichever worker next calls `acquire_leadership()`, with no lease, heartbeat
or timeout logic to get wrong.

That scope is the point. Core's own docstring reaches for Redis/etcd, which
would be the right answer for leader election *across hosts*. The GCS does not
need that: what is being deduplicated is a set of per-process singletons inside
one gunicorn master's worker pool — a bound UDP/TCP SIP port, and per-worker
duplicate LogEvents for a transition every worker's own StateStore makes
independently. Those workers share a filesystem by construction (they share the
GeoPackage), so a file lock covers exactly the blast radius that exists, with
no new dependency and no new failure mode. A second GCS *host* is a separate
element with its own identity and its own SIP listener, and is supposed to
publish its own state.

PLATFORM

`fcntl` is POSIX-only. On Windows it is absent and this module reports every
process the leader — the same graceful fallback LVF takes, and correct here
rather than merely convenient: multi-worker means gunicorn, gunicorn itself
needs `fcntl`/`os.fork`, so a Windows GCS is single-process by construction and
"always leader" is the true answer, not a degraded one. The consequence for
tests is that genuine contention can only be produced on POSIX — see
`tests/conformance/test_leader_gate.py`, which skips those cases rather than
faking them.

READ THE ELECTION LIVE, NEVER CAPTURE IT

`build_core_components()` runs at import time, long before
`lifespan_startup()` calls `acquire_leadership()`. Anything wiring a leader
gate must therefore pass a *callable* that consults this module at call time
(`is_leader`, the module-level function) and must never capture `is_leader()`'s
value. Until `acquire_leadership()` runs, this module reports False on POSIX —
which is why nothing may emit a leader-gated event before startup.
"""

from __future__ import annotations

import logging
import os
from typing import Optional

from i3_fe_core.runtime.worker import WorkerContext

try:  # POSIX only — see PLATFORM above.
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

_LOCK_FILENAME = ".gcs_leader.lock"


def _leader_lock_path() -> str:
    """Where the lock file lives: beside the GeoPackage, falling back to `data/`.

    Deriving it from `GCS_GPKG_PATH` rather than from a dedicated variable is
    LVF's choice, and is right for the same reason here — the set of workers
    that must elect among themselves is exactly the set sharing one GeoPackage,
    so the data path already identifies the group. It also means two GCS
    instances on one host pointed at different datasets elect independently,
    instead of one silently suppressing the other's SIP listener.
    """
    gpkg_path = os.environ.get("GCS_GPKG_PATH")
    data_dir = (os.path.dirname(gpkg_path) or ".") if gpkg_path else "data"
    return os.path.join(data_dir, _LOCK_FILENAME)


class FileLockWorkerContext(WorkerContext):
    """`WorkerContext` backed by a real, non-blocking exclusive file lock.

    Kept behind core's `WorkerContext` ABC rather than exposed as bare module
    globals (LVF's shape) so the seam `lifecycle.py` already types against does
    not change: swapping this for a Redis/etcd context later is a one-line
    rebinding of `_worker` below, which is precisely the substitution core's
    design rule 4 asks implementations to keep possible.

    `acquire()` is idempotent — a second call reports the decision the first one
    made rather than re-contending, since releasing and re-taking the lock would
    hand leadership away for the window in between.
    """

    def __init__(self) -> None:
        # Held open for the process lifetime — closing it releases the lock.
        self._fd: Optional[int] = None
        self._is_leader: bool = False
        self._decided: bool = False

    # -- WorkerContext ----------------------------------------------------

    def is_leader(self) -> bool:
        return self._is_leader

    def worker_id(self) -> str:
        return f"pid-{os.getpid()}"

    # -- Election ---------------------------------------------------------

    def acquire(self) -> bool:
        """Contend for leadership once; return whether this process won.

        Every failure that is not "another process already holds the lock"
        resolves to leader, deliberately. An unwritable data directory is an
        operational problem, but resolving it to non-leader would leave a
        single-worker deployment with no SIP listener and no state LogEvents at
        all — a silent, total loss of §4.5 publication in exchange for avoiding
        a duplicate. A duplicate is recoverable; silence is not.
        """
        if self._decided:
            return self._is_leader
        self._decided = True

        if _fcntl is None:
            self._is_leader = True
            return True

        path = _leader_lock_path()
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
        except OSError as exc:
            log.warning(
                "Leader election: could not open %s (%s) — assuming leader", path, exc
            )
            self._is_leader = True
            return True

        try:
            _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            self._is_leader = False
            return False

        self._fd = fd  # keep open for the process lifetime — do not close or GC
        self._is_leader = True
        return True


# The process-wide election. Rebind this (and only this) to move to a different
# election mechanism.
_worker: FileLockWorkerContext = FileLockWorkerContext()


def acquire_leadership() -> bool:
    """Run the election for this process. Called once from
    `lifecycle.lifespan_startup()`, before anything consults `is_leader()`."""
    return _worker.acquire()


def is_leader() -> bool:
    """The live leader predicate. Pass this callable — never its result — to
    anything that gates on leadership (see the module docstring)."""
    return _worker.is_leader()


def worker_id() -> str:
    return _worker.worker_id()
