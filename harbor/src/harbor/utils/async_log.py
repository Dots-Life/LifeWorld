"""Non-blocking per-trial file logging.

The rollout runs a single asyncio event loop on one dedicated thread. A trial
logger backed by a plain ``FileHandler`` does the ``write()`` to 3fs (a slow
fuse-mounted distributed FS) inline on whatever thread emits the record. Under a
failure storm the retry/exception paths emit hundreds of records per second from
inside the loop callback, so the loop thread ends up blocked in kernel
``write()`` on the slow disk and can no longer service sandbox HTTP/SSE
connections. Peers idle-close the connections, harbor maps that to
``EnvironmentStartTimeoutError``, and the resulting failures generate even more
retry logs -- a positive-feedback death spiral.

The fix: each trial logger only holds a ``QueueHandler`` that enqueues records
into a process-wide in-memory queue (a lock-guarded ``put``, never touches disk).
A single background thread (``QueueListener``) drains the queue and performs the
real per-trial file ``write()``. The event loop thread therefore never does a
disk ``write()``.

Per-trial file routing is carried on each record (``record._trial_fh``), tagged
by a filter on the trial's ``QueueHandler``. Clean teardown is a close sentinel
(``record._trial_close``) enqueued on the same FIFO queue, so a trial's file is
closed only after all of its buffered records have been written.
"""

from __future__ import annotations

import atexit
import logging
import logging.handlers
import queue
import threading

# Unbounded so a slow disk never blocks the enqueue side (the loop thread).
_LOG_QUEUE: queue.Queue[logging.LogRecord] = queue.Queue(-1)

_listener: logging.handlers.QueueListener | None = None
_listener_lock = threading.Lock()


class _RoutingHandler(logging.Handler):
    """Runs on the QueueListener background thread only.

    Dispatches each record to the per-trial ``FileHandler`` carried on the
    record, and closes that handler when a close sentinel arrives. The event
    loop thread never enters here.
    """

    def emit(self, record: logging.LogRecord) -> None:
        target = getattr(record, "_trial_fh", None)
        if target is None:
            return
        if getattr(record, "_trial_close", False):
            try:
                target.close()
            except Exception:
                pass
            return
        try:
            target.emit(record)
        except Exception:
            pass


def _ensure_listener() -> None:
    global _listener
    if _listener is not None:
        return
    with _listener_lock:
        if _listener is not None:
            return
        listener = logging.handlers.QueueListener(_LOG_QUEUE, _RoutingHandler())
        listener.start()
        atexit.register(listener.stop)
        _listener = listener


class _TrialTagFilter(logging.Filter):
    """Tags every record on a trial's logger with its target file handler.

    Filters run on the emitting (loop) thread before ``QueueHandler.emit``
    copies the record onto the queue, so the tag rides along to the background
    thread.
    """

    def __init__(self, file_handler: logging.Handler) -> None:
        super().__init__()
        self._file_handler = file_handler

    def filter(self, record: logging.LogRecord) -> bool:
        record._trial_fh = self._file_handler
        return True


def make_trial_queue_handler(file_handler: logging.Handler) -> logging.Handler:
    """Return a QueueHandler that only enqueues (never writes on the caller).

    ``file_handler`` is the real per-trial ``FileHandler``; it is not added to
    any logger -- it is invoked exclusively on the background thread via the
    routing tag. The returned QueueHandler is what gets added to the trial's
    logger.
    """
    _ensure_listener()
    qh = logging.handlers.QueueHandler(_LOG_QUEUE)
    qh.setLevel(file_handler.level)
    qh.addFilter(_TrialTagFilter(file_handler))
    return qh


def close_trial_handler(file_handler: logging.Handler) -> None:
    """Enqueue a close sentinel for ``file_handler``.

    FIFO ordering guarantees the file is closed only after all of the trial's
    previously enqueued records have been written, so no records are lost.
    """
    record = logging.LogRecord(
        name="harbor.trial",
        level=logging.DEBUG,
        pathname="",
        lineno=0,
        msg="",
        args=(),
        exc_info=None,
    )
    record._trial_fh = file_handler
    record._trial_close = True
    _LOG_QUEUE.put(record)
