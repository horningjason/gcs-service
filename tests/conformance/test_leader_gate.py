"""Leader election (src/app/leader.py) and the two things it gates.

WHY THIS TEST LIVES HERE AND NOT IN i3-fe-core

i3-fe-core owns the *gate* — `ElementStateNotifier`/`ServiceStateNotifier` take
an `is_leader` callable and skip the §4.12.3 state-change LogEvent while it
returns False — and core's own suite covers that with a stub predicate. What
core cannot cover is the half this repo owns: that the GCS actually *passes* a
predicate, and that the predicate is backed by the real cross-process election
in `src/app/leader.py` rather than by something that merely happens to be True
in a test. Those are the two ways the gate silently regresses, and both are
invisible from core's side.

The second is not hypothetical here. Until this suite existed the GCS wired
nothing at all, and `lifecycle.is_leader()` was
`SingleWorkerContext().is_leader()` — a hard `return True`. Every leader gate
in the service read as present and correct while gating nothing, which is
exactly the failure mode a test asserting "the leader emits" would have passed
throughout. So these tests drive the election for real: a second process takes
the same `flock()` the leader lock uses, and this process then loses
`acquire_leadership()` the way a non-leader gunicorn worker does. Nothing about
leadership is mocked in the suppression tests.

WHAT IS AND IS NOT GATED. The gate covers the LogEvent (and therefore the POST
to `GCS_LOGGING_SERVICE_URI`) only. Core still fans the NOTIFY body out to
every local subscriber in every worker — `src/notify/`'s `SipWireAdapter`
depends on that — so `test_non_leader_still_fans_out_notify` pins the
distinction. A "fix" that suppressed the callbacks too would pass the
suppression test and break state notification.

PLATFORM. The election is `flock()`-based, so only POSIX can produce a genuine
non-leader: on Windows `leader._fcntl is None` and every process reports itself
leader by design (see that module's PLATFORM note — under gunicorn-only
multi-worker that is the true answer, not a degraded one). The contention tests
skip there; a skip is not a pass. The wiring, the pre-election baseline and the
shutdown-announcement tests run everywhere.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import textwrap

import pytest

from i3_fe_core.state.store import ElementState, ServiceState

from src.app import leader

os.environ.setdefault("GCS_AMBIGUITY_TOLERANCE_M", "150.0")

requires_flock = pytest.mark.skipif(
    leader._fcntl is None,
    reason="leader election is flock()-based — POSIX only (see src/app/leader.py)",
)


class _RecordingLoggingClient:
    """Stands in for LoggingClient at the one call site the gate guards.

    The LOGGING side is stubbed on purpose: what is under test is whether the
    emission happens at all, not what core builds or how it POSTs it.
    """

    def __init__(self) -> None:
        self.events: list[object] = []

    def emit_nowait(self, event):  # mirrors LoggingClient.emit_nowait
        self.events.append(event)
        return {}


# Holds an exclusive flock on the leader lock path, then blocks, so the test
# process contends for leadership against a real lock held by a real other
# process — the same shape as a second gunicorn worker.
_LOCK_HOLDER_SRC = textwrap.dedent(
    """
    import fcntl, os, sys, time
    fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)
    sys.stdout.write("locked\\n")
    sys.stdout.flush()
    time.sleep(120)
    """
)


@pytest.fixture
def leader_state(tmp_path, monkeypatch):
    """Isolate the election in tmp_path with a FRESH, undecided context.

    The module singleton is process-wide and latches its decision on first
    acquire (deliberately — see FileLockWorkerContext.acquire), so a test that
    reused it would inherit whatever an earlier test decided. Replacing
    `leader._worker` rather than resetting its fields also exercises the
    property `core_components.py` depends on: `leader.is_leader` resolves the
    singleton at call time, so a swap is visible through an already-wired
    notifier.
    """
    # _leader_lock_path() derives the lock from the GeoPackage's directory.
    monkeypatch.setenv("GCS_GPKG_PATH", str(tmp_path / "gcs.gpkg"))
    monkeypatch.setenv("GCS_TLS_MODE", "disabled")
    monkeypatch.delenv("GCS_LOGGING_SERVICE_URI", raising=False)

    prev = leader._worker
    fresh = leader.FileLockWorkerContext()
    leader._worker = fresh
    try:
        yield fresh
    finally:
        leader._worker = prev
        if fresh._fd is not None:
            try:
                os.close(fresh._fd)
            except OSError:
                pass


@pytest.fixture
def wired(leader_state):
    """The real build_core_components() wiring, with the logging client spied.

    Built through the production factory rather than by constructing notifiers
    directly: the unwired-gate regression this guards against is precisely a
    missing `is_leader=` argument in that factory.
    """
    from src.core_components import build_core_components

    components = build_core_components()
    recorder = _RecordingLoggingClient()
    components.element_notifier._logging_client = recorder
    components.service_notifier._logging_client = recorder
    return components, recorder


@pytest.fixture
def lock_holder(leader_state):
    """A separate process holding the leader lock for the duration of a test."""
    lock_path = leader._leader_lock_path()
    os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
    proc = subprocess.Popen(
        [sys.executable, "-c", _LOCK_HOLDER_SRC, lock_path],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        ready = proc.stdout.readline()
        assert ready.strip() == "locked", "lock holder failed to take the lock"
        yield proc
    finally:
        proc.kill()
        proc.wait(timeout=10)


# ---------------------------------------------------------------------------
# The election itself
# ---------------------------------------------------------------------------

def test_leadership_is_not_assumed_before_the_election_runs(leader_state):
    """A fresh worker is NOT the leader until acquire_leadership() says so.

    This is the cross-platform guard against regressing to core's
    SingleWorkerContext, whose is_leader() is a hard `return True` and would
    fail this on the first line. It is also a real ordering constraint rather
    than a bookkeeping detail: build_core_components() runs at import time and
    lifespan_startup() elects later, so anything that emitted a leader-gated
    event in between would be emitting on an undecided election.
    """
    assert leader.is_leader() is False

    leader.acquire_leadership()

    # Uncontended, this process wins — on POSIX by taking the lock, on Windows
    # by the documented always-leader fallback.
    assert leader.is_leader() is True


def test_the_election_decides_once_and_does_not_re_contend(leader_state):
    """acquire_leadership() is idempotent.

    Re-contending would mean releasing and re-taking the lock, handing
    leadership away for the window in between — a worker that called startup
    twice would flap the SIP listener rather than no-op.
    """
    assert leader.acquire_leadership() is True
    fd_after_first = leader_state._fd

    assert leader.acquire_leadership() is True
    assert leader_state._fd is fd_after_first


@requires_flock
def test_a_worker_that_loses_the_lock_is_not_the_leader(leader_state, lock_holder):
    """The election is real: another process holding the lock makes this one lose."""
    assert leader.acquire_leadership() is False
    assert leader.is_leader() is False


# ---------------------------------------------------------------------------
# What the election gates: the §4.12.3 state-change LogEvents
# ---------------------------------------------------------------------------

def test_notifiers_are_wired_with_a_leader_gate(leader_state, wired):
    """The gate exists at all — `is_leader=` was actually passed.

    Without this, an unwired notifier (is_leader=None, always emit) would still
    pass the leader case below, and only the POSIX-only contention test would
    catch the regression — i.e. nothing would catch it on Windows.
    """
    components, _ = wired
    assert components.element_notifier._is_leader is not None
    assert components.service_notifier._is_leader is not None
    # And it reads the election live, rather than having captured a bool at
    # construction time — leadership is decided later, in lifespan_startup().
    assert components.element_notifier._is_leader() is False
    assert components.service_notifier._is_leader() is False
    leader.acquire_leadership()
    assert components.element_notifier._is_leader() is True
    assert components.service_notifier._is_leader() is True


def test_leader_emits_state_log_events(leader_state, wired):
    """Baseline: uncontended, this process wins the election and both events go out."""
    components, recorder = wired

    assert leader.acquire_leadership() is True

    components.element_notifier.set_state(ElementState.GOING_DOWN, "graceful shutdown")
    components.service_notifier.set_state(ServiceState.GOING_DOWN, "graceful shutdown")

    assert len(recorder.events) == 2, "leader must emit both state-change LogEvents"


@requires_flock
def test_non_leader_suppresses_state_log_events(wired, lock_holder):
    """A worker that loses the real file-lock election emits neither LogEvent.

    Every GCS worker loads the same GeoPackage and transitions its own
    StateStore off the same events (startup, reload success, reload failure),
    so without the gate one GIS reload produces GCS_WORKERS copies of the same
    §4.12.3 LogEvent at the Logging Service.
    """
    components, recorder = wired

    assert leader.acquire_leadership() is False, (
        "another process holds the leader lock — this process must not be leader"
    )

    components.element_notifier.set_state(ElementState.GOING_DOWN, "graceful shutdown")
    components.service_notifier.set_state(ServiceState.GOING_DOWN, "graceful shutdown")

    assert recorder.events == [], (
        "non-leader worker must not emit state-change LogEvents — the leader "
        "already logs the same transition"
    )


@requires_flock
def test_non_leader_still_fans_out_notify(wired, lock_holder):
    """The gate covers the LogEvent only — local NOTIFY subscribers still fire.

    Every worker runs its own StateStore and its own subscribers; the SIP wire
    adapter is one of them. Suppressing the callbacks alongside the LogEvent
    would silence state notifications on non-leader workers.
    """
    components, recorder = wired
    element_bodies: list[dict] = []
    service_bodies: list[dict] = []
    components.element_notifier.subscribe(element_bodies.append)
    components.service_notifier.subscribe(service_bodies.append)

    assert leader.acquire_leadership() is False

    components.element_notifier.set_state(ElementState.GOING_DOWN, "graceful shutdown")
    components.service_notifier.set_state(ServiceState.GOING_DOWN, "graceful shutdown")

    assert recorder.events == []
    assert len(element_bodies) == 1
    assert len(service_bodies) == 1


# ---------------------------------------------------------------------------
# What the election gates: the shutdown GoingDown announcement
# ---------------------------------------------------------------------------

class _RecordingNotifier:
    def __init__(self, events: list, label: str) -> None:
        self._events = events
        self._label = label

    def set_state(self, state, reason="", immediate=False) -> None:
        self._events.append((self._label, state, reason, immediate))


class _RecordingSipNotifier:
    def __init__(self, events: list) -> None:
        self._events = events

    async def stop(self) -> None:
        self._events.append(("sip-stop",))


@pytest.fixture
def shutdown_events(monkeypatch, leader_state):
    """Record the ordered shutdown side effects of lifespan_shutdown()."""
    from src import runtime_state
    from src.app import lifecycle

    events: list = []
    monkeypatch.setattr(
        runtime_state, "element_notifier", _RecordingNotifier(events, "element")
    )
    monkeypatch.setattr(
        runtime_state, "service_notifier", _RecordingNotifier(events, "service")
    )
    monkeypatch.setattr(lifecycle, "_sip_notifier", _RecordingSipNotifier(events))
    return events


def _run_shutdown() -> None:
    from src.app import lifecycle

    asyncio.run(lifecycle.lifespan_shutdown())


def test_leader_announces_going_down_before_sip_stops(leader_state, shutdown_events):
    """i3 §2.4.1/§2.4.2: the element announces its own departure.

    Order and immediacy are both load-bearing. stop() closes the transport the
    NOTIFY travels over, so the announcement must precede it; and core's RFC
    6446 rate filter would otherwise merely schedule the dispatch on the loop
    that is about to stop, losing it silently.
    """
    leader.acquire_leadership()

    _run_shutdown()

    assert shutdown_events == [
        ("element", ElementState.GOING_DOWN, "graceful shutdown", True),
        ("service", ServiceState.GOING_DOWN, "graceful shutdown", True),
        ("sip-stop",),
    ]


@requires_flock
def test_non_leader_announces_nothing(shutdown_events, lock_holder):
    """A non-leader worker stays silent — the leader announces for the element.

    It has nothing to announce over in any case: maybe_start_sip() binds the
    listener on the leader only.
    """
    assert leader.acquire_leadership() is False

    _run_shutdown()

    assert shutdown_events == [("sip-stop",)]


def test_shutdown_continues_when_the_announcement_raises(
    monkeypatch, leader_state, shutdown_events
):
    """A notifier blowing up must not strand the rest of the shutdown.

    The SIP stop after this point is what releases the bound UDP/TCP listeners
    and lets the worker exit inside gunicorn's graceful_timeout, so an
    exception here has to stay contained.
    """
    from src import runtime_state

    leader.acquire_leadership()

    def _boom(*args, **kwargs):
        raise RuntimeError("notifier exploded")

    monkeypatch.setattr(runtime_state.element_notifier, "set_state", _boom)

    _run_shutdown()

    assert ("sip-stop",) in shutdown_events
    # The service half is independent of the element half and still goes out.
    assert (
        "service",
        ServiceState.GOING_DOWN,
        "graceful shutdown",
        True,
    ) in shutdown_events
