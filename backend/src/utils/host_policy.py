"""Per-host fetch policy for the public racing pages this tool may open.

The tool names itself in the User-Agent. It does not impersonate a browser,
solve a captcha, use a proxy, or rotate addresses. Hosts that are not listed
are refused before a socket is opened. Loopback is left to the caller: unit
tests speak to 127.0.0.1 and that is not a remote site.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

TOOL_NAME = "horse_racing_prediction"
TOOL_CONTACT = "https://github.com/akikanholder/horse_racing_prediction"
GLOBAL_DAILY_CAP = 1600
GLOBAL_MIN_INTERVAL = 3.0
JRA_RETRY_WAITS = (300, 600, 1200, 2400, 3600)
JRA_RETRY_LIMIT = len(JRA_RETRY_WAITS)
RETRY_AFTER_DAY_STOP = 6 * 60 * 60
JRA_DAILY_WARN_AT = 1200  # 80% of the 1,500 daily cap

_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})
_NETKEIBA_TRAINING_PATHS = frozenset({"/race/oikiri.html"})
NETKEIBA_OIKIRI_ORIGIN = "https://race.netkeiba.com"
_EGRESS_TRACE_HOSTS = frozenset({"cloudflare.com", "www.cloudflare.com"})
_EGRESS_TRACE_PATH = "/cdn-cgi/trace"
_RDAP_HOSTS = frozenset(
    {
        "rdap.org",
        "www.rdap.org",
        "rdap.arin.net",
        "rdap.apnic.net",
        "rdap.db.ripe.net",
        "rdap.afrinic.net",
        "rdap.lacnic.net",
    }
)


@dataclass(frozen=True)
class HostPolicy:
    """Limits for one logical host. ``refusal`` is ``retry`` or ``stop``."""

    host_id: str
    min_interval: float
    jitter_seconds: float
    daily_cap: int
    hourly_cap: int
    refusal: str


POLICIES: dict[str, HostPolicy] = {
    "jra": HostPolicy("jra", 3.0, 1.0, 1500, 800, "retry"),
    "netkeiba": HostPolicy("netkeiba", 3.0, 1.0, 80, 40, "stop"),
    "egress-check": HostPolicy("egress-check", 5.0, 0.0, 20, 10, "stop"),
}

KNOWN_HOSTS = frozenset(POLICIES)


class PolicyViolation(Exception):
    """The URL is not fetched. No socket is opened."""

    def __init__(self, url: str, message: str, *, host: str | None = None):
        super().__init__(message)
        self.url = url
        self.host = host


class ResponseRefused(Exception):
    """The server or the page body refused this one request.

    ``response`` is set when an HTTP status was observed, so callers that
    already read ``exc.response.status_code`` keep working. A captcha page
    served as 200 leaves ``status`` null and sets ``reason``.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None,
        reason: str,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.status = status if status in {401, 403, 429} else None
        self.reason = reason
        self.retry_after = retry_after
        self.response = _StatusResponse(self.status) if self.status is not None else None


class _StatusResponse:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class HostCooldown(Exception):
    """The host is waiting out a refusal. The default is to return, not to sleep."""

    def __init__(
        self,
        host: str,
        next_attempt_at: float,
        *,
        gave_up: bool = False,
    ):
        super().__init__(f"{host} cooldown until {next_attempt_at}")
        self.host = host
        self.next_attempt_at = next_attempt_at
        self.gave_up = gave_up


class HostStopped(Exception):
    """Refusals stopped this host. Only ``host-state resume --confirm`` clears it."""

    def __init__(self, host: str, stop_reason: str):
        super().__init__(f"{host} stopped: {stop_reason}")
        self.host = host
        self.stop_reason = stop_reason


class CapExceeded(Exception):
    """A daily, hourly, or overall cap was already reached. Nothing is sent."""

    def __init__(self, host: str, scope: str):
        super().__init__(f"{host} {scope}")
        self.host = host
        self.scope = scope


class GateStateError(Exception):
    """The shared state file cannot be trusted. Do not send a request."""


class ResumeNotConfirmed(Exception):
    """``resume`` without ``--confirm`` does not change the stopped state."""


class UnknownHost(Exception):
    """``host-state`` was asked about a host this policy does not track."""


def package_version() -> str:
    """Version from the installed distribution, then ``pyproject.toml``."""
    try:
        from importlib.metadata import version

        return version("horse-racing-prediction")
    except Exception:
        pass
    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    try:
        text = pyproject.read_text(encoding="utf-8")
    except OSError:
        return "1.0.0"
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("version") and "=" in stripped:
            raw = stripped.split("=", 1)[1].strip().strip('"').strip("'")
            if raw:
                return raw
    return "1.0.0"


def tool_user_agent() -> str:
    """Identify the tool and a contact URL. This is not a browser string."""
    return f"{TOOL_NAME}/{package_version()} (+{TOOL_CONTACT})"


def state_dir() -> Path:
    """``$HRP_STATE_DIR`` or ``~/.local/state/horse_racing_prediction``."""
    raw = os.environ.get("HRP_STATE_DIR")
    if raw is not None and raw.strip():
        return Path(raw).expanduser()
    return Path.home() / ".local" / "state" / "horse_racing_prediction"


def _hostname(url: str) -> str | None:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"}:
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    return host or None


def _path(url: str) -> str:
    path = urlsplit(url).path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path[:-1]
    return path


def _is_loopback(host: str) -> bool:
    if host in _LOOPBACK or host.endswith(".localhost"):
        return True
    return host.startswith("127.")


def _is_jra(host: str) -> bool:
    return host == "jra.go.jp" or host.endswith(".jra.go.jp") or host == "jra.jp" or host.endswith(".jra.jp")


def _is_netkeiba(host: str) -> bool:
    return host == "netkeiba.com" or host.endswith(".netkeiba.com")


def _is_keibabook(host: str) -> bool:
    return host == "keibabook.co.jp" or host.endswith(".keibabook.co.jp")


def _is_speedkeiba(host: str) -> bool:
    return host == "speedkeiba.com" or host.endswith(".speedkeiba.com")


def _is_rdap(host: str) -> bool:
    return host in _RDAP_HOSTS or host.endswith(".rdap.org")


def host_for_url(url: str) -> str | None:
    """Logical host for a URL the gate may send, or None when the gate does not apply.

    Raises:
        PolicyViolation: keibabook, speedkeiba, a non-training netkeiba path,
        or any other remote host. Nothing is sent.
    """
    host = _hostname(url)
    if host is None or _is_loopback(host):
        return None
    if _is_jra(host):
        return "jra"
    if _is_netkeiba(host):
        if _path(url) in _NETKEIBA_TRAINING_PATHS:
            return "netkeiba"
        raise PolicyViolation(
            url,
            "netkeiba is training-only; this path is not fetched",
            host="netkeiba",
        )
    if host in _EGRESS_TRACE_HOSTS and _path(url) == _EGRESS_TRACE_PATH:
        return "egress-check"
    if _is_rdap(host):
        return "egress-check"
    if _is_keibabook(host):
        raise PolicyViolation(url, "keibabook is not fetched", host="keibabook")
    if _is_speedkeiba(host):
        raise PolicyViolation(url, "speedkeiba is not fetched", host="speedkeiba")
    raise PolicyViolation(url, "this host is not fetched", host=host)


def retry_after_seconds(value: str | None, now: float) -> float | None:
    """Seconds from a Retry-After header. HTTP-date is measured from ``now``."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        seconds = None
    else:
        if seconds < 0 or seconds != seconds or seconds == float("inf"):
            return None
        return seconds
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return max(0.0, parsed.timestamp() - now)
