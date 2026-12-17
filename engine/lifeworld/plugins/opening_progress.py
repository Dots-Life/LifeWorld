"""Build-only history telemetry; never attached to World state or Agent output."""

import threading
import time

OPENING_TIMEOUT_SEC = 15 * 60
PROGRESS_INTERVAL_SEC = 10


class OpeningProgress:
    def __init__(self, emit):
        self.emit = emit
        self.started = time.monotonic()
        self.fields = {}
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._heartbeat, daemon=True)

    def update(self, **fields):
        # Replace one detached dictionary; the reporting thread never reads World.
        self.fields = fields

    def report(self):
        self.emit(
            "opening-history",
            "running",
            event="build-progress",
            elapsed_sec=round(time.monotonic() - self.started, 1),
            timeout_sec=OPENING_TIMEOUT_SEC,
            **self.fields,
        )

    def _heartbeat(self):
        while not self.stop.wait(PROGRESS_INTERVAL_SEC):
            self.report()

    def __enter__(self):
        self.report()
        self.thread.start()
        return self.update

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join()
        self.report()
