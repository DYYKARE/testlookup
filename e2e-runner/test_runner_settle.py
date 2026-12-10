"""The runner starts its cases only after readiness has held, and its clients retry a failed connect."""

import importlib.util
from pathlib import Path

import httpx

import run


class Reply:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def scripted(monkeypatch, answers):
    """Serve one scripted readiness answer per probe and count the probes."""
    seen = []

    def urlopen(url, timeout):
        seen.append(url)
        answer = answers[min(len(seen), len(answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return Reply(answer)

    monkeypatch.setattr(run, "urlopen", urlopen)
    monkeypatch.setattr(run.time, "sleep", lambda seconds: None)
    return seen


def test_a_failed_probe_restarts_the_count(monkeypatch):
    # Four ready answers, one name-service failure, then ready: the streak
    # must begin again, so five further probes are needed.
    seen = scripted(monkeypatch, [200, 200, 200, 200, OSError("name resolution"), 200])
    assert run.settle("http://backend:8000", needed=5)
    assert len(seen) == 10
    assert set(seen) == {"http://backend:8000/health/ready"}


def test_a_not_ready_answer_does_not_count(monkeypatch):
    seen = scripted(monkeypatch, [200, 503, 200])
    assert run.settle("http://backend:8000", needed=3)
    assert len(seen) == 5


def test_an_api_that_never_settles_is_reported_not_waited_on_forever(monkeypatch):
    scripted(monkeypatch, [OSError("refused")])
    clock = iter(range(1000))
    monkeypatch.setattr(run.time, "monotonic", lambda: next(clock))
    assert run.settle("http://backend:8000", needed=5, seconds=20) is False


def test_live_clients_retry_a_connection_that_could_not_be_opened():
    path = Path(__file__).parent / "live" / "conftest.py"
    spec = importlib.util.spec_from_file_location("live_conftest", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    transport = module.connecting_transport()
    assert isinstance(transport, httpx.HTTPTransport)
    assert transport._pool._retries == 5
    # Idle connections are still not kept between calls.
    assert transport._pool._max_keepalive_connections == 0
