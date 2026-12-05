"""The worker barrier acts only on an acknowledged request and always restores the worker."""

import json
import threading

import pytest

from worker_barrier import BarrierServer, WorkerBarrier


class Worker:
    def __init__(self):
        self.events = []
        self.fail_stop = False

    def stop(self):
        if self.fail_stop:
            raise ConnectionError("private engine output")
        self.events.append("stop")

    def start(self):
        self.events.append("start")


@pytest.fixture
def worker():
    return Worker()


def test_hold_and_release_are_acknowledged_in_order(tmp_path, worker):
    with BarrierServer(tmp_path, stop=worker.stop, start=worker.start, interval=0.01):
        barrier = WorkerBarrier(tmp_path, timeout=5, interval=0.01)
        assert barrier.hold() == {"action": "hold", "ok": True, "held": True}
        assert worker.events == ["stop"]
        # A second hold is acknowledged without stopping the worker again.
        barrier.hold()
        assert worker.events == ["stop"]
        assert barrier.release() == {"action": "release", "ok": True, "held": False}
        assert worker.events == ["stop", "start"]
        barrier.release()
    assert worker.events == ["stop", "start"]
    assert not list(tmp_path.glob("*.request"))


def test_exit_while_held_restores_the_worker(tmp_path, worker):
    with BarrierServer(tmp_path, stop=worker.stop, start=worker.start, interval=0.01):
        WorkerBarrier(tmp_path, timeout=5, interval=0.01).hold()
    assert worker.events == ["stop", "start"]


def test_failed_stop_is_reported_without_engine_output(tmp_path, worker):
    worker.fail_stop = True
    with BarrierServer(tmp_path, stop=worker.stop, start=worker.start, interval=0.01):
        with pytest.raises(RuntimeError, match="ConnectionError") as failure:
            WorkerBarrier(tmp_path, timeout=5, interval=0.01).hold()
    assert "private" not in str(failure.value)
    assert worker.events == []
    (acknowledgement,) = tmp_path.glob("*.ack")
    assert "private" not in acknowledgement.read_text(encoding="utf-8")


def test_unacknowledged_request_times_out_instead_of_assuming_a_hold(tmp_path):
    barrier = WorkerBarrier(tmp_path, timeout=0.05, interval=0.01)
    with pytest.raises(TimeoutError):
        barrier.hold()


def test_foreign_files_are_ignored(tmp_path, worker):
    (tmp_path / "hold-not-a-token.request").write_text("{}", encoding="utf-8")
    (tmp_path / "delete-0123456789abcdef0123456789abcdef.request").write_text("{}", encoding="utf-8")
    server = BarrierServer(tmp_path, stop=worker.stop, start=worker.start)
    server.handle_pending()
    assert worker.events == [] and not list(tmp_path.glob("*.ack"))


def test_environment_selects_the_shared_directory(tmp_path):
    assert WorkerBarrier.from_environment({}) is None
    assert WorkerBarrier.from_environment({"TL_CONTROL_DIR": str(tmp_path / "absent")}) is None
    barrier = WorkerBarrier.from_environment({"TL_CONTROL_DIR": str(tmp_path)})
    assert barrier.directory == tmp_path


def test_acknowledgement_is_written_atomically(tmp_path, worker):
    seen = []
    release = threading.Event()

    def stop():
        seen.extend(path.name for path in tmp_path.glob("*.ack"))
        release.set()

    with BarrierServer(tmp_path, stop=stop, start=worker.start, interval=0.01):
        answer = WorkerBarrier(tmp_path, timeout=5, interval=0.01).hold()
    assert release.is_set() and seen == []
    assert answer["held"] is True
    for path in tmp_path.glob("*.ack"):
        assert json.loads(path.read_text(encoding="utf-8"))["ok"] is True
