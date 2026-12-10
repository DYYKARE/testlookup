"""The worker barrier acts only on an acknowledged request and always restores the worker."""

import json
from pathlib import Path
import subprocess
import threading
from types import SimpleNamespace

import pytest

from worker_barrier import BarrierServer, FrozenWorker, WorkerBarrier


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


class Engine:
    """Records what the frozen-worker hold asks of Compose and of the engine."""

    def __init__(self, listed="0f3c\n"):
        self.listed = listed
        self.calls = []
        self.fail_unpause = False

    def compose(self, *arguments, **options):
        self.calls.append(("compose", arguments))
        return SimpleNamespace(stdout=self.listed if arguments[0] == "ps" else "")

    def run(self, argv, *, check):
        self.calls.append(("engine", tuple(argv)))
        if argv[1] == "unpause" and self.fail_unpause and check:
            raise subprocess.CalledProcessError(125, argv)
        return SimpleNamespace(returncode=0)

    def frozen(self):
        return FrozenWorker("podman", self.compose, 300, run=self.run)


CONFIRM = ("up", "-d", "--no-deps", "--no-recreate", "--wait", "--wait-timeout", "300", "worker")


def test_hold_freezes_the_listed_worker_through_the_engine():
    engine = Engine()
    frozen = engine.frozen()
    frozen.hold()
    assert engine.calls == [
        ("compose", ("ps", "--quiet", "worker")),
        ("engine", ("podman", "pause", "0f3c")),
    ]
    assert frozen.container == "0f3c"


def test_release_thaws_through_the_engine_before_compose_confirms():
    engine = Engine()
    frozen = engine.frozen()
    frozen.hold()
    del engine.calls[:]
    frozen.release()
    # Compose refuses to start a frozen container, so the thaw comes first.
    assert engine.calls == [("engine", ("podman", "unpause", "0f3c")), ("compose", CONFIRM)]
    assert frozen.container is None


def test_worker_is_never_stopped_or_thawed_through_compose():
    engine = Engine()
    frozen = engine.frozen()
    frozen.hold()
    frozen.release()
    verbs = {arguments[0] for kind, arguments in engine.calls if kind == "compose"}
    # A stop takes the container off the networks; Compose cannot thaw on Podman.
    assert verbs == {"ps", "up"}


@pytest.mark.parametrize("listed", ["", "0f3c\n9a1b\n"])
def test_hold_refuses_unless_exactly_one_worker_is_running(listed):
    engine = Engine(listed)
    frozen = engine.frozen()
    with pytest.raises(RuntimeError, match="exactly one"):
        frozen.hold()
    assert [kind for kind, _ in engine.calls] == ["compose"]
    assert frozen.container is None


def test_failed_thaw_stays_known_for_the_final_cleanup():
    engine = Engine()
    frozen = engine.frozen()
    frozen.hold()
    engine.fail_unpause = True
    with pytest.raises(subprocess.CalledProcessError):
        frozen.release()
    assert frozen.container == "0f3c"
    assert ("compose", CONFIRM) not in engine.calls
    # The cleanup before ``down`` tries once more and never raises.
    frozen.thaw(check=False)
    assert frozen.container is None
    # Nothing is left to thaw, so a further cleanup asks the engine nothing.
    frozen.thaw(check=False)
    thaws = [call for call in engine.calls if call == ("engine", ("podman", "unpause", "0f3c"))]
    assert len(thaws) == 2


def test_barrier_holds_and_restores_a_frozen_worker(tmp_path):
    engine = Engine()
    frozen = engine.frozen()
    with BarrierServer(tmp_path, stop=frozen.hold, start=frozen.release, interval=0.01):
        WorkerBarrier(tmp_path, timeout=5, interval=0.01).hold()
        assert frozen.container == "0f3c"
    # The runner left during the hold: the worker is thawed and confirmed.
    assert engine.calls[-2:] == [("engine", ("podman", "unpause", "0f3c")), ("compose", CONFIRM)]
    assert frozen.container is None


def test_orchestrator_freezes_the_worker_and_thaws_before_removal():
    source = (Path(__file__).parent / "ephemeral.py").read_text(encoding="utf-8")
    assert "BarrierServer(control, stop=frozen.hold, start=frozen.release)" in source
    assert '"stop"' not in source
    assert source.index("frozen.thaw(check=False)") < source.index('invoke("down"')
