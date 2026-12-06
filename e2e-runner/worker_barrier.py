"""Hold and release the disposable stack's ingestion worker by explicit handshake.

A release test runs on the stack's private network and cannot reach the
container engine. To observe a genuinely pending upload receipt it writes a
request file into a control directory shared with the orchestrator. The
orchestrator stops or starts only this run's ``worker`` service and answers
with an acknowledgement file. The test proceeds on the acknowledgement, never
on elapsed time, and the orchestrator restores the worker when it exits.
"""

import json
import os
from pathlib import Path
import re
import threading
import time
import uuid

ENVIRONMENT = "TL_CONTROL_DIR"
ACTIONS = ("hold", "release")
REQUEST = re.compile(r"(hold|release)-([0-9a-f]{32})\.request")


def _write(path, payload):
    pending = path.with_name(path.name + ".tmp")
    pending.write_text(json.dumps(payload), encoding="utf-8")
    pending.replace(path)


class BarrierServer:
    """Orchestrator side. ``stop`` and ``start`` act on the owned worker only."""

    def __init__(self, directory, *, stop, start, interval=0.1):
        self.directory = Path(directory)
        self._stop_worker = stop
        self._start_worker = start
        self._interval = interval
        self._finished = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self.held = False

    def __enter__(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        # The runner container may write as a different user.
        self.directory.chmod(0o777)
        self._thread.start()
        return self

    def __exit__(self, *_exception):
        self._finished.set()
        self._thread.join()
        if self.held:
            # A runner that exited mid-hold must not leave the stack degraded.
            self._start_worker()
            self.held = False

    def _serve(self):
        while not self._finished.is_set():
            self.handle_pending()
            self._finished.wait(self._interval)

    def handle_pending(self):
        for request in sorted(self.directory.glob("*.request")):
            match = REQUEST.fullmatch(request.name)
            if match is None:
                continue
            action = match.group(1)
            answer = {"action": action, "ok": True}
            try:
                if action == "hold" and not self.held:
                    self._stop_worker()
                    self.held = True
                elif action == "release" and self.held:
                    self._start_worker()
                    self.held = False
            except Exception as error:  # noqa: BLE001 - report the type, never engine output
                answer = {"action": action, "ok": False, "error": type(error).__name__}
            answer["held"] = self.held
            _write(request.with_suffix(".ack"), answer)
            request.unlink()


class WorkerBarrier:
    """Test side. Every call returns only after the orchestrator acknowledged it."""

    def __init__(self, directory, *, timeout=180, interval=0.1):
        self.directory = Path(directory)
        self.timeout = timeout
        self.interval = interval

    @classmethod
    def from_environment(cls, environment=os.environ):
        directory = environment.get(ENVIRONMENT)
        if not directory or not Path(directory).is_dir():
            return None
        return cls(directory)

    def _call(self, action):
        if action not in ACTIONS:
            raise ValueError("Unknown barrier action")
        name = f"{action}-{uuid.uuid4().hex}"
        _write(self.directory / (name + ".request"), {"action": action})
        acknowledgement = self.directory / (name + ".ack")
        deadline = time.monotonic() + self.timeout
        while not acknowledgement.is_file():
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Worker {action} was not acknowledged")
            time.sleep(self.interval)
        answer = json.loads(acknowledgement.read_text(encoding="utf-8"))
        if not answer.get("ok"):
            raise RuntimeError(f"Worker {action} failed: {answer.get('error')}")
        return answer

    def hold(self):
        answer = self._call("hold")
        if answer["held"] is not True:
            raise RuntimeError("Worker hold was not applied")
        return answer

    def release(self):
        answer = self._call("release")
        if answer["held"] is not False:
            raise RuntimeError("Worker release was not applied")
        return answer
