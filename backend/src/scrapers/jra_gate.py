"""Shared-gate failures stay exceptions. A scraper must not turn them into a quiet miss."""

from __future__ import annotations

from backend.utils.host_policy import (
    CapExceeded,
    GateStateError,
    HostCooldown,
    HostStopped,
    PolicyViolation,
)

GATE_EXCEPTIONS = (HostCooldown, HostStopped, CapExceeded, PolicyViolation, GateStateError)


def raise_if_gate(exc: BaseException) -> None:
    """Re-raise a gate failure. Other exceptions are left for the caller."""
    if isinstance(exc, GATE_EXCEPTIONS):
        raise exc


def gate_reason(exc: BaseException) -> str | None:
    """Item text for a gate failure. ``None`` when ``exc`` is not one."""
    if isinstance(exc, HostCooldown):
        return f"jra_cooldown: host={exc.host} next_attempt_at={exc.next_attempt_at}"
    if isinstance(exc, HostStopped):
        return f"jra_stopped: host={exc.host} {exc.stop_reason}"
    if isinstance(exc, CapExceeded):
        return f"missing: {exc.scope}"
    if isinstance(exc, (PolicyViolation, GateStateError)):
        return str(exc)
    return None
