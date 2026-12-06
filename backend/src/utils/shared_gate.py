"""Process-shared spacing, caps, and refusal state.

One file lock covers every host, so two processes cannot request at the same
time. The lock is held for the short spacing sleep and for the request itself.
A cooldown of minutes is waited outside the lock, and only when the caller
asked to wait. The default is to return ``HostCooldown`` and leave the next
attempt time in ``gate.json``.

``resume`` is the only way out of ``stopped``. A later process does not clear
it. State lives in ``$HRP_STATE_DIR/gate.json``.
"""

from __future__ import annotations

import json
import logging
import os
import random
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from backend.utils.date_utils import TOKYO
from backend.utils.host_policy import (
    GLOBAL_DAILY_CAP,
    GLOBAL_MIN_INTERVAL,
    JRA_DAILY_WARN_AT,
    JRA_RETRY_LIMIT,
    JRA_RETRY_WAITS,
    POLICIES,
    RETRY_AFTER_DAY_STOP,
    CapExceeded,
    GateStateError,
    HostCooldown,
    HostPolicy,
    HostStopped,
    PolicyViolation,
    ResponseRefused,
    ResumeNotConfirmed,
    UnknownHost,
    host_for_url,
    state_dir,
)

logger = logging.getLogger(__name__)

try:
    import fcntl
except ImportError:  # Windows has no fcntl. msvcrt.locking is the fallback.
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

_HISTORY_LIMIT = 400
_LOCK_POLL_SECONDS = 0.05
_LOCK_TIMEOUT_SECONDS = 30.0

Send = Callable[["RequestSpec"], str]


@dataclass(frozen=True)
class RequestSpec:
    """One request the gate may send again unchanged. Headers are not stored."""

    method: str
    url: str
    params: dict[str, str] | None = None
    data: dict[str, str] | None = None
    encoding: str | None = None

    def cname(self) -> str | None:
        for bag in (self.data, self.params):
            if not bag:
                continue
            raw = bag.get("cname")
            if raw:
                return str(raw)
            raw = bag.get("CNAME")
            if raw:
                return str(raw)
        return None


@dataclass(frozen=True)
class WaitPolicy:
    """Default is to record the next attempt and return. Waiting is opt-in."""

    wait_cooldown: bool = False
    max_wait_seconds: float | None = None
    give_up_at: float | None = None


_gate_override: ContextVar[SharedGate | None] = ContextVar("hrp_gate", default=None)
_wait_policy: ContextVar[WaitPolicy | None] = ContextVar("hrp_wait", default=None)
_default_gates: dict[str, SharedGate] = {}
_default_guard = threading.Lock()


def active_wait_policy() -> WaitPolicy:
    policy = _wait_policy.get()
    if policy is None:
        return WaitPolicy()
    return policy


def set_wait_policy(
    wait_cooldown: bool,
    max_wait_seconds: float | None = None,
    give_up_at: float | None = None,
) -> None:
    """CLI sets this before a command. Tests pass a policy into ``transact``."""
    _wait_policy.set(
        WaitPolicy(
            wait_cooldown=wait_cooldown,
            max_wait_seconds=max_wait_seconds,
            give_up_at=give_up_at,
        )
    )


@contextmanager
def use_gate(gate: SharedGate):
    """Make ``active_gate`` return ``gate`` until the block ends."""
    token = _gate_override.set(gate)
    try:
        yield gate
    finally:
        _gate_override.reset(token)


def active_gate() -> SharedGate:
    override = _gate_override.get()
    if override is not None:
        return override
    return default_gate()


def default_gate() -> SharedGate:
    directory = state_dir()
    key = str(directory.expanduser())
    with _default_guard:
        gate = _default_gates.get(key)
        if gate is None:
            gate = SharedGate(directory)
            _default_gates[key] = gate
        return gate


def reset_default_gates() -> None:
    """Drop the cached gate. Tests that change ``HRP_STATE_DIR`` call this."""
    with _default_guard:
        _default_gates.clear()


class SharedGate:
    """Spacing, counters, and refusal state shared across processes."""

    def __init__(
        self,
        directory: Path | None = None,
        *,
        clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], None] | None = None,
        jitter: Callable[[], float] | None = None,
    ):
        self.directory = Path(directory) if directory is not None else state_dir()
        self.path = self.directory / "gate.json"
        self._clock = clock or time.time
        self._sleeper = sleeper or time.sleep
        self._jitter = jitter or _default_jitter
        self._thread = threading.RLock()

    def transact(
        self,
        spec: RequestSpec,
        send: Send,
        *,
        wait: WaitPolicy | None = None,
        on_success: Callable[[RequestSpec, str], None] | None = None,
    ) -> str:
        """Send ``spec`` once the shared rules allow it.

        ``send`` is called with the spec that is actually sent. After a
        cooldown, a different caller first resends the pending request.
        A 2xx clears the refusal count. ``on_success`` sees that body so a
        page cache can keep the replay as well as the caller's page.
        """
        host_id = host_for_url(spec.url)
        if host_id is None:
            body = send(spec)
            if on_success is not None:
                on_success(spec, body)
            return body
        decision = wait if wait is not None else active_wait_policy()
        while True:
            sleep_for: float | None = None
            with self._exclusive():
                state = self._load()
                self._ensure_host(state, host_id)
                sleep_for = self._cooldown_sleep(state, host_id, decision)
                if sleep_for is None:
                    replay = self._pending_replay(state, host_id, spec)
                    target = replay or spec
                    target_host = host_for_url(target.url)
                    if target_host is None:
                        raise PolicyViolation(target.url, "this host is not fetched")
                    self._ensure_host(state, target_host)
                    policy = POLICIES[target_host]
                    self._reject_if_capped(state, target_host, policy)
                    self._pace(state, target_host, policy)
                    self._charge(state, target_host, policy)
                    self._save(state)
                    try:
                        body = send(target)
                    except ResponseRefused as refused:
                        self._note_refusal(state, target_host, target, refused)
                        self._save(state)
                        if (
                            decision.wait_cooldown
                            and _status_of(state, target_host) == "cooldown"
                        ):
                            sleep_for = self._cooldown_sleep(state, target_host, decision)
                            if sleep_for is None:
                                raise
                        else:
                            raise
                    else:
                        self._note_success(state, target_host)
                        self._save(state)
                        if on_success is not None:
                            on_success(target, body)
                        if replay is not None and not _same_request(replay, spec):
                            continue
                        return body
            if sleep_for:
                self._sleeper(sleep_for)

    def snapshot(self) -> dict[str, Any]:
        with self._exclusive():
            return self._load()

    def history(self) -> list[dict[str, Any]]:
        with self._exclusive():
            state = self._load()
            rows = state.get("history")
            if not isinstance(rows, list):
                return []
            return [dict(row) for row in rows if isinstance(row, dict)]

    def resume(self, host_id: str, *, confirm: bool) -> dict[str, Any]:
        """Clear a stop. Without ``confirm`` the file is left unchanged."""
        if host_id not in POLICIES:
            raise UnknownHost(host_id)
        if not confirm:
            raise ResumeNotConfirmed(host_id)
        with self._exclusive():
            state = self._load()
            host = self._ensure_host(state, host_id)
            host["status"] = "ok"
            host["refusals"] = 0
            host["next_attempt_at"] = None
            host["pending"] = None
            host["stopped_at"] = None
            host["stop_reason"] = None
            host["stopped_until"] = None
            self._append(
                state,
                {
                    "event": "resume",
                    "host": host_id,
                    "at": self._clock(),
                },
            )
            self._save(state)
            return host

    def _cooldown_sleep(
        self,
        state: dict[str, Any],
        host_id: str,
        decision: WaitPolicy,
    ) -> float | None:
        """Seconds to sleep outside the lock, or None when the caller may send.

        Raises ``HostCooldown`` when the caller did not ask to wait, or the
        wait would pass ``give_up_at`` or ``max_wait_seconds``.
        """
        host = state["hosts"][host_id]
        now = self._clock()
        if host.get("status") == "stopped":
            raise HostStopped(host_id, str(host.get("stop_reason") or "stopped"))
        ready_at = _ready_at(host)
        if ready_at is None or ready_at <= now:
            return None
        delay = ready_at - now
        if not decision.wait_cooldown:
            raise HostCooldown(host_id, ready_at)
        if decision.give_up_at is not None and ready_at > decision.give_up_at:
            raise HostCooldown(host_id, ready_at, gave_up=True)
        if decision.max_wait_seconds is not None and delay > decision.max_wait_seconds:
            raise HostCooldown(host_id, ready_at, gave_up=True)
        return delay

    def _pending_replay(
        self,
        state: dict[str, Any],
        host_id: str,
        spec: RequestSpec,
    ) -> RequestSpec | None:
        host = state["hosts"][host_id]
        pending = host.get("pending")
        if not isinstance(pending, dict):
            return None
        if host.get("status") not in {"cooldown", "ok"}:
            return None
        ready_at = _ready_at(host)
        if ready_at is not None and ready_at > self._clock():
            return None
        replay = _spec_from_pending(pending)
        if replay is None or _same_request(replay, spec):
            return None
        return replay

    def _reject_if_capped(self, state: dict[str, Any], host_id: str, policy: HostPolicy) -> None:
        host = state["hosts"][host_id]
        now = self._clock()
        day = _day_key(now)
        hour = _hour_key(now)
        if int(host["days"].get(day, 0)) >= policy.daily_cap:
            self._note_cap(state, host_id, "daily_cap")
            self._save(state)
            raise CapExceeded(host_id, "daily_cap")
        if int(host["hours"].get(hour, 0)) >= policy.hourly_cap:
            self._note_cap(state, host_id, "hourly_cap")
            self._save(state)
            raise CapExceeded(host_id, "hourly_cap")
        if _global_day_count(state, day) >= GLOBAL_DAILY_CAP:
            self._note_cap(state, host_id, "daily_cap")
            self._save(state)
            raise CapExceeded(host_id, "daily_cap")

    def _pace(self, state: dict[str, Any], host_id: str, policy: HostPolicy) -> None:
        now = self._clock()
        delay = 0.0
        global_last = state.get("last_request_at")
        if isinstance(global_last, (int, float)):
            delay = max(
                delay,
                float(global_last) + GLOBAL_MIN_INTERVAL + self._sample_jitter(1.0) - now,
            )
        host_last = state["hosts"][host_id].get("last_request_at")
        if isinstance(host_last, (int, float)):
            extra = self._sample_jitter(policy.jitter_seconds)
            delay = max(delay, float(host_last) + policy.min_interval + extra - now)
        if delay > 0:
            self._sleeper(delay)

    def _sample_jitter(self, span: float) -> float:
        if span <= 0:
            return 0.0
        sample = self._jitter()
        if sample < 0:
            return 0.0
        return min(span, sample)

    def _charge(self, state: dict[str, Any], host_id: str, policy: HostPolicy) -> None:
        now = self._clock()
        day = _day_key(now)
        hour = _hour_key(now)
        host = state["hosts"][host_id]
        host["last_request_at"] = now
        state["last_request_at"] = now
        host["days"][day] = int(host["days"].get(day, 0)) + 1
        host["hours"][hour] = int(host["hours"].get(hour, 0)) + 1
        if host_id == "jra" and host["days"][day] == JRA_DAILY_WARN_AT:
            logger.warning(
                "JRA requests reached 80%% of the daily cap (%s/%s)",
                JRA_DAILY_WARN_AT,
                policy.daily_cap,
            )

    def _note_success(self, state: dict[str, Any], host_id: str) -> None:
        host = state["hosts"][host_id]
        host["status"] = "ok"
        host["refusals"] = 0
        host["next_attempt_at"] = None
        host["pending"] = None
        host["stopped_at"] = None
        host["stop_reason"] = None
        host["stopped_until"] = None

    def _note_refusal(
        self,
        state: dict[str, Any],
        host_id: str,
        spec: RequestSpec,
        refused: ResponseRefused,
    ) -> None:
        host = state["hosts"][host_id]
        now = self._clock()
        record = {
            "url": spec.url,
            "at": now,
            "status": refused.status,
            "reason": refused.reason,
            "retry_after": refused.retry_after,
        }
        host["last_refusal"] = record
        self._append(state, {"event": "refusal", "host": host_id, **record})
        if refused.status == 401 or refused.reason == "login":
            return
        policy = POLICIES[host_id]
        host["refusals"] = int(host.get("refusals") or 0) + 1
        host["pending"] = _pending_from_spec(spec)
        stop = policy.refusal != "retry" or int(host["refusals"]) > JRA_RETRY_LIMIT
        if stop:
            host["status"] = "stopped"
            host["stopped_at"] = now
            host["next_attempt_at"] = None
            host["stop_reason"] = _stop_text(record)
            self._append(
                state,
                {
                    "event": "stopped",
                    "host": host_id,
                    "at": now,
                    "stop_reason": host["stop_reason"],
                },
            )
            return
        table = JRA_RETRY_WAITS[int(host["refusals"]) - 1]
        wait = float(table)
        if refused.retry_after is not None:
            wait = max(wait, float(refused.retry_after))
        if refused.retry_after is not None and float(refused.retry_after) > RETRY_AFTER_DAY_STOP:
            host["stopped_until"] = now + float(refused.retry_after)
            wait = float(refused.retry_after)
        host["status"] = "cooldown"
        host["next_attempt_at"] = now + wait

    def _note_cap(self, state: dict[str, Any], host_id: str, scope: str) -> None:
        self._append(
            state,
            {
                "event": "cap",
                "host": host_id,
                "at": self._clock(),
                "scope": scope,
            },
        )

    def _append(self, state: dict[str, Any], event: dict[str, Any]) -> None:
        rows = state.setdefault("history", [])
        if not isinstance(rows, list):
            rows = []
            state["history"] = rows
        rows.append(event)
        if len(rows) > _HISTORY_LIMIT:
            del rows[: len(rows) - _HISTORY_LIMIT]

    def _ensure_host(self, state: dict[str, Any], host_id: str) -> dict[str, Any]:
        hosts = state.setdefault("hosts", {})
        host = hosts.get(host_id)
        if not isinstance(host, dict):
            host = _blank_host()
            hosts[host_id] = host
        host.setdefault("days", {})
        host.setdefault("hours", {})
        host.setdefault("status", "ok")
        host.setdefault("refusals", 0)
        return host

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return _empty_state()
        try:
            raw = self.path.read_text(encoding="utf-8")
        except OSError as exc:
            raise GateStateError(f"cannot read {self.path}") from exc
        if not raw.strip():
            return _empty_state()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise GateStateError(f"{self.path.name} is corrupt") from exc
        if not isinstance(data, dict) or not isinstance(data.get("hosts"), dict):
            raise GateStateError(f"{self.path.name} is corrupt")
        return data

    def _save(self, state: dict[str, Any]) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
        tmp = self.directory / f".gate.{os.getpid()}.tmp"
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self.path)

    @contextmanager
    def _exclusive(self):
        """Thread re-entry plus an exclusive file lock for other processes."""
        self.directory.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(self.path.name + ".lock")
        with self._thread:
            handle = open(lock_path, "a+b")
            try:
                _lock_exclusive(handle)
                try:
                    yield
                finally:
                    _unlock(handle)
            finally:
                handle.close()


def _default_jitter() -> float:
    return random.uniform(0, 1)


def _empty_state() -> dict[str, Any]:
    return {"version": 1, "last_request_at": None, "hosts": {}, "history": []}


def _blank_host() -> dict[str, Any]:
    return {
        "last_request_at": None,
        "days": {},
        "hours": {},
        "status": "ok",
        "refusals": 0,
        "next_attempt_at": None,
        "pending": None,
        "last_refusal": None,
        "stopped_at": None,
        "stop_reason": None,
        "stopped_until": None,
    }


def _day_key(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, TOKYO).date().isoformat()


def _hour_key(epoch: float) -> str:
    moment = datetime.fromtimestamp(epoch, TOKYO)
    return moment.strftime("%Y-%m-%dT%H")


def _global_day_count(state: dict[str, Any], day: str) -> int:
    total = 0
    hosts = state.get("hosts")
    if not isinstance(hosts, dict):
        return 0
    for host in hosts.values():
        if isinstance(host, dict):
            days = host.get("days")
            if isinstance(days, dict):
                total += int(days.get(day, 0) or 0)
    return total


def _ready_at(host: dict[str, Any]) -> float | None:
    moments = []
    for key in ("next_attempt_at", "stopped_until"):
        raw = host.get(key)
        if isinstance(raw, (int, float)):
            moments.append(float(raw))
    if not moments:
        return None
    return max(moments)


def _status_of(state: dict[str, Any], host_id: str) -> str:
    host = state["hosts"][host_id]
    status = host.get("status")
    return str(status) if status else "ok"


def _same_request(left: RequestSpec, right: RequestSpec) -> bool:
    return (
        left.method.upper() == right.method.upper()
        and left.url == right.url
        and _canon(left.params) == _canon(right.params)
        and _canon(left.data) == _canon(right.data)
    )


def _canon(bag: dict[str, str] | None) -> tuple[tuple[str, str], ...]:
    if not bag:
        return ()
    return tuple(sorted((str(key), str(value)) for key, value in bag.items()))


def _pending_from_spec(spec: RequestSpec) -> dict[str, Any]:
    return {
        "method": spec.method.upper(),
        "url": spec.url,
        "cname": spec.cname(),
        "params": dict(spec.params) if spec.params else None,
        "data": dict(spec.data) if spec.data else None,
        "encoding": spec.encoding,
    }


def _spec_from_pending(pending: dict[str, Any]) -> RequestSpec | None:
    url = pending.get("url")
    method = pending.get("method")
    if not isinstance(url, str) or not isinstance(method, str):
        return None
    params = pending.get("params")
    data = pending.get("data")
    encoding = pending.get("encoding")
    return RequestSpec(
        method=method,
        url=url,
        params={str(k): str(v) for k, v in params.items()} if isinstance(params, dict) else None,
        data={str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else None,
        encoding=str(encoding) if isinstance(encoding, str) else None,
    )


def _stop_text(record: dict[str, Any]) -> str:
    reason = record.get("reason") or "refusal"
    url = record.get("url") or ""
    status = record.get("status")
    when = record.get("at")
    stamp = ""
    if isinstance(when, (int, float)):
        stamp = datetime.fromtimestamp(float(when), TOKYO).isoformat()
    return f"{reason} status={status} at={stamp} url={url}"


def describe_state(state: dict[str, Any]) -> dict[str, Any]:
    """JSON-ready view. Epoch times become Asia/Tokyo timestamps."""
    day = _day_key(time.time())
    hosts_out: dict[str, Any] = {}
    hosts = state.get("hosts")
    if isinstance(hosts, dict):
        for host_id, host in hosts.items():
            if isinstance(host, dict):
                hosts_out[str(host_id)] = _describe_host(host)
    return {
        "global_daily": _global_day_count(state, day) if isinstance(state.get("hosts"), dict) else 0,
        "global_daily_cap": GLOBAL_DAILY_CAP,
        "last_request_at": _iso(state.get("last_request_at")),
        "hosts": hosts_out,
    }


def _describe_host(host: dict[str, Any]) -> dict[str, Any]:
    days = host.get("days") if isinstance(host.get("days"), dict) else {}
    hours = host.get("hours") if isinstance(host.get("hours"), dict) else {}
    today = _day_key(time.time())
    hour = _hour_key(time.time())
    pending = host.get("pending") if isinstance(host.get("pending"), dict) else None
    return {
        "status": host.get("status") or "ok",
        "refusals": int(host.get("refusals") or 0),
        "daily": int(days.get(today, 0) or 0),
        "hourly": int(hours.get(hour, 0) or 0),
        "last_request_at": _iso(host.get("last_request_at")),
        "next_attempt_at": _iso(host.get("next_attempt_at")),
        "stopped_at": _iso(host.get("stopped_at")),
        "stopped_until": _iso(host.get("stopped_until")),
        "stop_reason": host.get("stop_reason"),
        "pending": pending,
        "last_refusal": _describe_refusal(host.get("last_refusal")),
    }


def _describe_refusal(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    return {
        "url": raw.get("url"),
        "at": _iso(raw.get("at")),
        "status": raw.get("status"),
        "reason": raw.get("reason"),
        "retry_after": raw.get("retry_after"),
    }


def _iso(raw: object) -> str | None:
    if not isinstance(raw, (int, float)):
        return None
    return datetime.fromtimestamp(float(raw), TOKYO).isoformat()


def format_history(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        item = dict(row)
        if isinstance(item.get("at"), (int, float)):
            item["at"] = _iso(item["at"])
        out.append(item)
    return out


def _lock_exclusive(handle: Any) -> None:
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        return
    if msvcrt is not None:
        _lock_msvcrt(handle)
        return
    raise GateStateError("exclusive gate lock needs fcntl.flock or msvcrt.locking")


def _lock_msvcrt(handle: Any) -> None:
    handle.seek(0)
    if handle.read(1) == b"":
        handle.write(b"\0")
        handle.flush()
    handle.seek(0)
    deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
    while True:
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise GateStateError(
                    f"exclusive gate lock timed out after {_LOCK_TIMEOUT_SECONDS:g}s"
                ) from None
            time.sleep(min(_LOCK_POLL_SECONDS, max(deadline - time.monotonic(), 0.0)))


def _unlock(handle: Any) -> None:
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return
    if msvcrt is not None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


# Imported names used by the annotations above. Kept at the bottom so the
# dataclass can name RequestSpec without a circular import inside host_policy.
