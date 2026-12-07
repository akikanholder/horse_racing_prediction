"""Shared host gate: spacing, caps, JRA retries, and URL refusal.

Clocks and sleepers are injected. Nothing here opens a remote socket.
"""

from __future__ import annotations

import json
import multiprocessing
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

from backend.scrapers.page_fallback import PageFallback
from backend.utils.date_utils import TOKYO
from backend.utils.host_policy import (
    CapExceeded,
    GateStateError,
    HostCooldown,
    HostStopped,
    PolicyViolation,
    ResponseRefused,
    ResumeNotConfirmed,
    host_for_url,
    tool_user_agent,
)
from backend.utils.http_client import HTTPClient
from backend.utils.shared_gate import RequestSpec, SharedGate, WaitPolicy, use_gate

JRA = "https://www.jra.go.jp/keiba/"
OIKIRI = "https://race.netkeiba.com/race/oikiri.html"
TRACE = "https://www.cloudflare.com/cdn-cgi/trace"


class _Clock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleeper(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def _gate(tmp_path: Path, clock: _Clock | None = None, **kwargs: object) -> SharedGate:
    holder = clock or _Clock()
    return SharedGate(
        tmp_path,
        clock=holder.clock,
        sleeper=holder.sleeper,
        jitter=lambda: 0.0,
        **kwargs,  # type: ignore[arg-type]
    )


def _script(statuses: list[object]) -> tuple[list[str], object]:
    sent: list[str] = []

    def send(spec: RequestSpec) -> str:
        sent.append(spec.url)
        if not statuses:
            return "ok"
        item = statuses.pop(0)
        if isinstance(item, Exception):
            raise item
        if item == 403:
            raise ResponseRefused("returned 403", status=403, reason="http_403")
        if item == 429:
            raise ResponseRefused("returned 429", status=429, reason="http_429", retry_after=1000)
        if item == "captcha":
            raise ResponseRefused("returned a captcha", status=None, reason="captcha")
        if item == "challenge":
            raise ResponseRefused("returned a challenge", status=None, reason="challenge")
        if isinstance(item, ResponseRefused):
            raise item
        return "ok"

    return sent, send


def test_tool_user_agent_names_the_tool_and_not_a_browser():
    agent = tool_user_agent()
    assert agent.startswith("horse_racing_prediction/")
    assert "https://github.com/akikanholder/horse_racing_prediction" in agent
    assert "Mozilla" not in agent
    assert "Chrome/" not in agent


def test_url_guard_refuses_without_a_request(tmp_path: Path):
    clock = _Clock()
    gate = _gate(tmp_path, clock)
    sent, send = _script([])
    for url in (
        "https://p.keibabook.co.jp/cyuou/cyokyo/0/0/1",
        "https://speedkeiba.com/week/sprinters",
        "https://race.netkeiba.com/race/shutuba.html",
        "https://db.netkeiba.com/horse/1",
        "https://nar.netkeiba.com/race/shutuba.html",
        "https://example.com/",
    ):
        with pytest.raises(PolicyViolation):
            gate.transact(RequestSpec("GET", url), send)
    assert sent == []


def test_training_path_and_jra_are_allowed(tmp_path: Path):
    gate = _gate(tmp_path)
    sent, send = _script([])
    assert gate.transact(RequestSpec("GET", OIKIRI), send) == "ok"
    assert gate.transact(RequestSpec("GET", JRA), send) == "ok"
    assert gate.transact(RequestSpec("GET", TRACE), send) == "ok"
    assert sent == [OIKIRI, JRA, TRACE]
    assert host_for_url(OIKIRI) == "netkeiba"
    assert host_for_url("https://jra.jp/keiba/") == "jra"


def test_jra_403_waits_300_seconds_then_resends(tmp_path: Path):
    clock = _Clock()
    gate = _gate(tmp_path, clock)
    sent, send = _script([403, "ok"])
    body = gate.transact(
        RequestSpec("GET", JRA),
        send,
        wait=WaitPolicy(wait_cooldown=True),
    )
    assert body == "ok"
    assert sent == [JRA, JRA]
    assert clock.slept == [300]
    host = gate.snapshot()["hosts"]["jra"]
    assert host["status"] == "ok"
    assert host["refusals"] == 0
    assert host["pending"] is None


def test_five_jra_retries_then_stopped(tmp_path: Path):
    clock = _Clock()
    gate = _gate(tmp_path, clock)
    sent, send = _script([403, 403, 403, 403, 403, 403])
    with pytest.raises(ResponseRefused):
        gate.transact(
            RequestSpec("GET", JRA),
            send,
            wait=WaitPolicy(wait_cooldown=True),
        )
    assert len(sent) == 6
    assert clock.slept == [300, 600, 1200, 2400, 3600]
    host = gate.snapshot()["hosts"]["jra"]
    assert host["status"] == "stopped"
    assert host["refusals"] == 6
    assert host["stop_reason"]
    before = len(sent)
    with pytest.raises(HostStopped):
        gate.transact(RequestSpec("GET", JRA), send)
    assert len(sent) == before


def test_success_in_the_middle_clears_refusals(tmp_path: Path):
    clock = _Clock()
    gate = _gate(tmp_path, clock)
    sent, send = _script([403, 403, "ok"])
    gate.transact(RequestSpec("GET", JRA), send, wait=WaitPolicy(True))
    assert gate.snapshot()["hosts"]["jra"]["refusals"] == 0
    assert len(sent) == 3


def test_retry_after_uses_the_longer_wait(tmp_path: Path):
    clock = _Clock()
    gate = _gate(tmp_path, clock)
    sent, send = _script([429])
    started = clock.now
    with pytest.raises(ResponseRefused):
        gate.transact(RequestSpec("GET", JRA), send)
    host = gate.snapshot()["hosts"]["jra"]
    assert host["status"] == "cooldown"
    assert host["next_attempt_at"] == started + 1000
    assert host["last_refusal"]["retry_after"] == 1000
    assert host["stopped_until"] is None
    assert sent == [JRA]


def test_retry_after_over_six_hours_sets_stopped_until(tmp_path: Path):
    clock = _Clock()
    gate = _gate(tmp_path, clock)
    sent, send = _script(
        [ResponseRefused("returned 429", status=429, reason="http_429", retry_after=7 * 3600)]
    )
    started = clock.now
    with pytest.raises(ResponseRefused):
        gate.transact(RequestSpec("GET", JRA), send)
    host = gate.snapshot()["hosts"]["jra"]
    assert host["refusals"] == 1
    assert host["status"] == "cooldown"
    assert host["stopped_until"] == started + 7 * 3600
    assert host["next_attempt_at"] == host["stopped_until"]
    assert sent == [JRA]


def test_captcha_and_challenge_follow_the_jra_ladder(tmp_path: Path):
    clock = _Clock()
    gate = _gate(tmp_path, clock)
    for reason in ("captcha", "challenge"):
        sent, send = _script([reason])
        with pytest.raises(ResponseRefused):
            gate.transact(RequestSpec("GET", JRA), send)
        host = gate.snapshot()["hosts"]["jra"]
        assert host["status"] == "cooldown"
        assert host["last_refusal"]["reason"] == reason
        gate.resume("jra", confirm=True)
        assert sent == [JRA]


def test_cooldown_blocks_another_caller_with_zero_requests(tmp_path: Path):
    clock = _Clock()
    gate = _gate(tmp_path, clock)
    sent, send = _script([403])
    with pytest.raises(ResponseRefused):
        gate.transact(RequestSpec("GET", JRA), send)
    assert sent == [JRA]

    def other() -> None:
        with pytest.raises(HostCooldown):
            gate.transact(RequestSpec("GET", "https://www.jra.go.jp/keiba/baba/"), send)

    thread = threading.Thread(target=other)
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert sent == [JRA]


def test_manual_resume_is_the_only_clear(tmp_path: Path):
    gate = _gate(tmp_path)
    sent, send = _script([403, 403, 403, 403, 403, 403, "ok"])
    with pytest.raises(ResponseRefused):
        gate.transact(RequestSpec("GET", JRA), send, wait=WaitPolicy(True))
    with pytest.raises(ResumeNotConfirmed):
        gate.resume("jra", confirm=False)
    assert gate.snapshot()["hosts"]["jra"]["status"] == "stopped"
    gate.resume("jra", confirm=True)
    assert gate.snapshot()["hosts"]["jra"]["status"] == "ok"
    assert gate.transact(RequestSpec("GET", JRA), send) == "ok"


def test_give_up_when_the_wait_exceeds_max_wait(tmp_path: Path):
    clock = _Clock()
    gate = _gate(tmp_path, clock)
    sent, send = _script([403, "ok"])
    with pytest.raises(HostCooldown) as caught:
        gate.transact(
            RequestSpec("GET", JRA),
            send,
            wait=WaitPolicy(wait_cooldown=True, max_wait_seconds=60),
        )
    assert caught.value.gave_up is True
    assert sent == [JRA]
    assert clock.slept == []


def test_give_up_at_skips_the_wait(tmp_path: Path):
    clock = _Clock()
    gate = _gate(tmp_path, clock)
    sent, send = _script([403])
    with pytest.raises(HostCooldown) as caught:
        gate.transact(
            RequestSpec("GET", JRA),
            send,
            wait=WaitPolicy(wait_cooldown=True, give_up_at=clock.now + 30),
        )
    assert caught.value.gave_up is True
    assert sent == [JRA]


def test_netkeiba_and_egress_stop_on_the_first_refusal(tmp_path: Path):
    gate = _gate(tmp_path)
    for url in (OIKIRI, TRACE):
        sent, send = _script([403])
        with pytest.raises(ResponseRefused):
            gate.transact(RequestSpec("GET", url), send)
        host_id = host_for_url(url)
        assert gate.snapshot()["hosts"][host_id]["status"] == "stopped"
        with pytest.raises(HostStopped):
            gate.transact(RequestSpec("GET", url), send)
        assert sent == [url]
        gate.resume(host_id, confirm=True)


def test_login_does_not_start_the_retry_ladder(tmp_path: Path):
    gate = _gate(tmp_path)
    sent, send = _script(
        [ResponseRefused("requires login", status=401, reason="login")]
    )
    with pytest.raises(ResponseRefused):
        gate.transact(RequestSpec("GET", JRA), send)
    host = gate.snapshot()["hosts"]["jra"]
    assert host["status"] == "ok"
    assert host["refusals"] == 0
    assert sent == [JRA]


def test_daily_hourly_and_global_caps(tmp_path: Path):
    clock = _Clock()
    gate = _gate(tmp_path, clock)
    day = datetime.fromtimestamp(clock.now, TOKYO).date().isoformat()
    hour = datetime.fromtimestamp(clock.now, TOKYO).strftime("%Y-%m-%dT%H")
    gate.path.write_text(
        json.dumps(
            {
                "version": 1,
                "last_request_at": None,
                "hosts": {
                    "jra": {
                        "last_request_at": None,
                        "days": {day: 1499},
                        "hours": {hour: 799},
                        "status": "ok",
                        "refusals": 0,
                    }
                },
                "history": [],
            }
        ),
        encoding="utf-8",
    )
    sent, send = _script([])
    assert gate.transact(RequestSpec("GET", JRA), send) == "ok"
    with pytest.raises(CapExceeded) as daily:
        gate.transact(RequestSpec("GET", JRA), send)
    assert daily.value.scope == "daily_cap"
    assert len(sent) == 1

    gate.path.write_text(
        json.dumps(
            {
                "version": 1,
                "last_request_at": None,
                "hosts": {
                    "jra": {
                        "last_request_at": None,
                        "days": {day: 10},
                        "hours": {hour: 800},
                        "status": "ok",
                        "refusals": 0,
                    }
                },
                "history": [],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(CapExceeded) as hourly:
        gate.transact(RequestSpec("GET", JRA), send)
    assert hourly.value.scope == "hourly_cap"

    gate.path.write_text(
        json.dumps(
            {
                "version": 1,
                "last_request_at": None,
                "hosts": {
                    "jra": {
                        "last_request_at": None,
                        "days": {day: 1499},
                        "hours": {},
                        "status": "ok",
                        "refusals": 0,
                    },
                    "netkeiba": {
                        "last_request_at": None,
                        "days": {day: 101},
                        "hours": {},
                        "status": "ok",
                        "refusals": 0,
                    },
                },
                "history": [],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(CapExceeded) as overall:
        gate.transact(RequestSpec("GET", JRA), send)
    assert overall.value.scope == "daily_cap"
    assert len(sent) == 1


def test_corrupt_state_sends_nothing(tmp_path: Path):
    gate = _gate(tmp_path)
    gate.directory.mkdir(parents=True, exist_ok=True)
    gate.path.write_text("{", encoding="utf-8")
    sent, send = _script([])
    with pytest.raises(GateStateError):
        gate.transact(RequestSpec("GET", JRA), send)
    assert sent == []


def test_callers_are_serialized(tmp_path: Path):
    gate = SharedGate(tmp_path, jitter=lambda: 0.0)
    order: list[str] = []
    started = threading.Event()

    def send(spec: RequestSpec) -> str:
        order.append("start")
        if len(order) == 1:
            started.set()
            time.sleep(0.2)
        order.append("end")
        return spec.url

    def worker() -> None:
        gate.transact(RequestSpec("GET", JRA), send)

    first = threading.Thread(target=worker)
    second = threading.Thread(target=worker)
    first.start()
    assert started.wait(2)
    second.start()
    first.join(timeout=15)
    second.join(timeout=15)
    assert order == ["start", "end", "start", "end"]


def _process_send(directory: str, log_path: str) -> None:
    gate = SharedGate(Path(directory), jitter=lambda: 0.0)

    def send(spec: RequestSpec) -> str:
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(f"{time.time():.6f}\n")
        return spec.url

    gate.transact(RequestSpec("GET", "https://www.jra.go.jp/keiba/"), send)


def test_two_processes_keep_at_least_three_seconds(tmp_path: Path):
    log_path = tmp_path / "times.txt"
    log_path.write_text("", encoding="utf-8")
    ctx = multiprocessing.get_context("fork")
    procs = [
        ctx.Process(target=_process_send, args=(str(tmp_path), str(log_path)))
        for _ in range(2)
    ]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(20)
        assert proc.exitcode == 0
    stamps = [float(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line]
    assert len(stamps) == 2
    assert abs(stamps[1] - stamps[0]) >= 3.0


def test_http_client_records_a_captcha_and_blocks_the_next_call(tmp_path: Path, monkeypatch):
    clock = _Clock()
    gate = _gate(tmp_path, clock)

    class _Response:
        status_code = 200
        headers: dict[str, str] = {}
        content = "<html><title>CAPTCHA認証</title></html>".encode()
        text = content.decode()

        def raise_for_status(self) -> None:
            return None

    class _Session:
        headers: dict[str, str] = {}

        def mount(self, *_args: object, **_kwargs: object) -> None:
            return None

        def get(self, *_args: object, **_kwargs: object) -> _Response:
            return _Response()

        def close(self) -> None:
            return None

    monkeypatch.setattr(HTTPClient, "_get_session", lambda self: _Session())
    client = HTTPClient(gate=gate, min_request_interval=0)
    with use_gate(gate):
        with pytest.raises(ResponseRefused) as caught:
            client.get(JRA)
    assert caught.value.reason == "captcha"
    assert gate.snapshot()["hosts"]["jra"]["status"] == "cooldown"
    with pytest.raises(HostCooldown):
        client.get(JRA)


def test_http_client_refuses_keibabook_before_a_session(tmp_path: Path):
    gate = _gate(tmp_path)
    client = HTTPClient(gate=gate, min_request_interval=0)
    with pytest.raises(PolicyViolation):
        client.get("https://p.keibabook.co.jp/login/login")
    assert client._session is None


def test_page_fallback_does_not_open_headless_after_a_jra_refusal():
    class _Client:
        def get(self, url: str, params=None, headers=None, encoding=None) -> str:
            raise ResponseRefused("returned 403", status=403, reason="http_403")

    def _render(url: str) -> str:
        raise AssertionError(url)

    fallback = PageFallback(_Client(), site="jra", headless_render=_render)
    fetched = fallback.load(
        url=JRA,
        params=None,
        headers=None,
        encoding=None,
        fetched_at=datetime.now(TOKYO),
        should_fallback=lambda _html: True,
    )
    assert fetched.status == "blocked"
    assert fetched.blocked_reason == "http_403"
    assert fetched.pages == []


def test_pending_replay_uses_the_same_request(tmp_path: Path):
    clock = _Clock()
    gate = _gate(tmp_path, clock)
    seen: list[tuple[str, str | None]] = []

    def send(spec: RequestSpec) -> str:
        seen.append((spec.url, spec.cname()))
        if len(seen) == 1:
            raise ResponseRefused("returned 403", status=403, reason="http_403")
        return "ok"

    spec = RequestSpec("POST", "https://www.jra.go.jp/JRADB/accessD.html", data={"cname": "pw01"})
    with pytest.raises(ResponseRefused):
        gate.transact(spec, send)
    clock.now += 300
    assert gate.transact(RequestSpec("GET", "https://www.jra.go.jp/keiba/"), send) == "ok"
    assert seen[0] == ("https://www.jra.go.jp/JRADB/accessD.html", "pw01")
    assert seen[1][0] == "https://www.jra.go.jp/JRADB/accessD.html"
    assert seen[2][0] == "https://www.jra.go.jp/keiba/"
