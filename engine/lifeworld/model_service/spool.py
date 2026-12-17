"""Local durable events with verified, immutable compressed archive segments.

Only the archive worker touches shared storage during model delivery. A local
segment index is committed before unlinking its events. Readers can therefore
recover an unlink race from that index, and accounting never reads the archive.
A restart can replay any partially published segment without losing evidence.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import gzip
import fcntl
from contextlib import contextmanager
import hashlib
import tarfile
import tempfile
from uuid import uuid4
import json
import os
from pathlib import Path
import shutil
import signal
import time
import threading

_FIELDS = (
    "kind",
    "time",
    "request_id",
    "trial",
    "principal",
    "model",
    "route",
    "usage",
    "cost_usd",
    "error",
    "response_mode",
    "delivery",
    "terminal",
    "parse_complete",
)


def compact(event):
    value = {key: event[key] for key in _FIELDS if key in event}
    if event.get("kind") == "request":
        value["raw"] = {}
    return value


def segments(events):
    return [
        json.loads(p.read_bytes())
        for p in sorted((events.parent / "segments").glob("*.json"))
    ]


def archived_event(events, number, *, accounting, cache):
    # Called on a missing local event, including an archive publication race.
    if "segments" not in cache:
        cache["segments"] = segments(events)
    for segment in cache["segments"]:
        if segment["start"] <= number < segment["end"]:
            index = number - segment["start"]
            if accounting:
                return segment["accounting"][index], segment["digests"][index]
            key = segment["archive"]
            if cache.get("archive_path") != key:
                data = (events.parent / "segments" / key).read_bytes()
                if hashlib.sha256(data).hexdigest() != segment["sha256"]:
                    raise ValueError("model archive digest mismatch")
                cache["archive_path"] = key
                cache["rows"] = gzip.decompress(data).splitlines(keepends=True)
                if len(cache["rows"]) != segment["end"] - segment["start"]:
                    raise ValueError("model archive event count mismatch")
            data = cache["rows"][index]
            if hashlib.sha256(data).hexdigest() != segment["digests"][index]:
                raise ValueError("model archive event digest mismatch")
            return json.loads(data), segment["digests"][index]
    if cache["segments"] != segments(events):
        del cache["segments"]
        return archived_event(events, number, accounting=accounting, cache=cache)
    raise ValueError(
        "model evidence sequence is not contiguous in local storage or archive"
    )


def archive_request(
    events, archive, *, quiet_seconds=15, batch_events=256, batch_bytes=64 * 1024 * 1024
):
    from .blobs import scope_owner

    try:
        with scope_owner(events.parent.parent, nonblocking=True):
            return _archive_request_owned(
                events,
                archive,
                quiet_seconds=quiet_seconds,
                batch_events=batch_events,
                batch_bytes=batch_bytes,
            )
    except BlockingIOError:
        return 0


def _archive_request_owned(
    events, archive, *, quiet_seconds, batch_events, batch_bytes
):
    from .dump import _publish_event, _read_head

    count, _ = _read_head(events)
    committed = segments(events)
    start = committed[-1]["end"] if committed else 0
    # Recover a crash after index publication and before local reclamation.
    for path in events.glob("*.json"):
        if int(path.stem) < start:
            path.unlink(missing_ok=True)
    if start == count:
        return 0
    quiet = time.time() - (events.parent / "head.json").stat().st_mtime >= quiet_seconds
    if count - start < batch_events and not quiet:
        return 0
    rows, digests, accounting = [], [], []
    size = 0
    for number in range(start, min(count, start + batch_events)):
        data = (events / f"{number:08d}.json").read_bytes()
        rows.append(data)
        digests.append(hashlib.sha256(data).hexdigest())
        accounting.append(compact(json.loads(data)))
        size += len(data)
        if size >= batch_bytes:
            break
    end = start + len(rows)
    packed = gzip.compress(b"".join(rows), compresslevel=1, mtime=0)
    digest = hashlib.sha256(packed).hexdigest()
    destination = (
        archive
        / events.parent.parent.name
        / events.parent.name
        / f"{start:08d}-{end:08d}-{digest}.jsonl.gz"
    )
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if destination.exists():
        if hashlib.sha256(destination.read_bytes()).hexdigest() != digest:
            raise ValueError("published model archive differs from local evidence")
    else:
        _publish_event(destination, packed)
    index = events.parent / "segments" / f"{start:08d}.json"
    index.parent.mkdir(exist_ok=True, mode=0o700)
    _publish_event(
        index,
        (
            json.dumps(
                {
                    "start": start,
                    "end": end,
                    "archive": os.path.relpath(destination, index.parent),
                    "sha256": digest,
                    "digests": digests,
                    "accounting": accounting,
                },
                ensure_ascii=False,
            )
            + "\n"
        ).encode(),
    )
    for number in range(start, end):
        (events / f"{number:08d}.json").unlink(missing_ok=True)
    return size


@contextmanager
def participant_guard(root, owner, *, exclusive=False):
    directory = root / "participant-locks"
    directory.mkdir(exist_ok=True, mode=0o700)
    with (directory / (owner + ".lock")).open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield


def archive_participant(root, owner, archive):
    with participant_guard(root, owner, exclusive=True):
        _archive_participant(root, owner, archive)


def participant_evidence_paths(source):
    """One allowlist for live export and sealed participant archives."""
    return [
        source / "scope.json",
        *source.glob("closed.json"),
        *source.glob("turns/*.json"),
        *source.glob("sessions/*/identity.json"),
        *source.glob("sessions/*/native.jsonl"),
    ]


def _archive_participant(root, owner, archive):
    """Reclaim a closed SDK session only after its scoped evidence is verified."""
    from .dump import _publish_event

    source = root / "participants" / owner
    index = root / "participant-archives" / (owner + ".json")
    if index.exists():
        # Crash after the archive/index commits, before local reclamation.
        if source.exists():
            shutil.rmtree(source)
        return
    scope = json.loads((source / "scope.json").read_bytes())
    if not (source / "closed.json").is_file():
        raise ValueError("participant archive requires a closed session receipt")
    with tempfile.TemporaryDirectory(prefix="participant-pack-", dir=root) as temporary:
        packed = Path(temporary) / "evidence.tar.gz"
        with tarfile.open(packed, mode="w:gz", compresslevel=1) as bundle:
            for path in participant_evidence_paths(source):
                bundle.add(path, arcname=str(path.relative_to(source)), recursive=False)
        with packed.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        destination = archive / "participants" / (owner + "-" + digest + ".tar.gz")
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        staging = destination.with_name("." + uuid4().hex + ".tmp")
        try:
            with packed.open("rb") as incoming, staging.open("xb") as outgoing:
                shutil.copyfileobj(incoming, outgoing, 1024 * 1024)
                outgoing.flush()
                os.fsync(outgoing.fileno())
            with staging.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    raise ValueError("participant archive readback mismatch")
            staging.replace(destination)
            descriptor = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        finally:
            staging.unlink(missing_ok=True)
    index.parent.mkdir(exist_ok=True, mode=0o700)
    _publish_event(
        index,
        (
            json.dumps(
                {
                    "scope": scope,
                    "archive": os.path.relpath(destination, index.parent),
                    "sha256": digest,
                }
            )
            + "\n"
        ).encode(),
    )
    shutil.rmtree(source)


def export_participant_archive(index, destination):
    value = json.loads(index.read_bytes())
    archive = index.parent / value["archive"]
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != value["sha256"]:
            raise ValueError("participant archive digest mismatch")
    with tarfile.open(archive, mode="r:gz") as bundle:
        for member in bundle:
            path = Path(member.name)
            if not member.isfile() or path.is_absolute() or ".." in path.parts:
                raise ValueError("invalid participant archive member")
            target = destination / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with bundle.extractfile(member) as stream, target.open("wb") as output:
                shutil.copyfileobj(stream, output, 1024 * 1024)


def admission_error(root):
    """Capacity failures reject new work, but never cancel admitted writes."""
    if not os.environ.get("LIFEWORLD_MODEL_EVIDENCE_DIR"):
        return None
    reserve = int(
        os.environ.get("LIFEWORLD_MODEL_SPOOL_RESERVE_BYTES", str(16 * 1024**3))
    )
    if shutil.disk_usage(root).free < reserve:
        return "local evidence reserve exhausted"
    return None


class CompactionScanner:
    """Bounded concurrent spool compactor with O(1) stat skip cache for idle dirs."""

    def __init__(
        self,
        *,
        max_workers: int = 4,
        max_dirs_per_pass: int = 128,
        quiet_seconds: float = 15.0,
    ):
        self.max_workers = max(1, int(max_workers))
        self.max_dirs_per_pass = max(1, int(max_dirs_per_pass))
        self.quiet_seconds = float(quiet_seconds)
        # Map head.json path -> (st_mtime_ns, st_size) for dirs already caught up.
        self._caught_up: dict[Path, tuple[int, int]] = {}
        self._lock = threading.Lock()

    def _is_fully_compacted(self, events_dir: Path) -> bool:
        try:
            return next(events_dir.glob("*.json"), None) is None
        except OSError:
            return False

    def scan_gateway(
        self,
        gateway: Path,
        *,
        stopped: threading.Event | None = None,
    ) -> tuple[int, list[str]]:
        if (gateway / "dump").is_symlink():
            return 0, []
        errors: list[str] = []
        sealed = gateway / "sealed"
        try:
            for closed in (gateway / "participants").glob("*/closed.json"):
                if stopped is not None and stopped.is_set():
                    return 0, errors
                archive_participant(gateway, closed.parent.name, sealed)
        except Exception as failure:
            errors.append(type(failure).__name__ + ": " + str(failure)[:512])

        candidates: list[tuple[Path, tuple[int, int]]] = []
        live_heads: set[Path] = set()
        try:
            for head in (gateway / "dump").glob("*/*/head.json"):
                if stopped is not None and stopped.is_set():
                    return 0, errors
                live_heads.add(head)
                try:
                    st = head.stat()
                except OSError:
                    continue
                sig = (st.st_mtime_ns, st.st_size)
                with self._lock:
                    if self._caught_up.get(head) == sig:
                        continue
                candidates.append((head, sig))
        except Exception as failure:
            errors.append(type(failure).__name__ + ": " + str(failure)[:512])

        with self._lock:
            for stale in [
                p for p in self._caught_up if p.is_relative_to(gateway) and p not in live_heads
            ]:
                self._caught_up.pop(stale, None)

        if not candidates:
            return 0, errors

        batch = candidates[: self.max_dirs_per_pass]
        compacted_bytes = 0

        def _work(item: tuple[Path, tuple[int, int]]) -> int:
            head, sig = item
            events_dir = head.parent / "events"
            nbytes = archive_request(
                events_dir, sealed, quiet_seconds=self.quiet_seconds
            )
            try:
                post = head.stat()
                post_sig = (post.st_mtime_ns, post.st_size)
            except OSError:
                return nbytes
            if post_sig == sig and self._is_fully_compacted(events_dir):
                with self._lock:
                    self._caught_up[head] = post_sig
            else:
                with self._lock:
                    self._caught_up.pop(head, None)
            return nbytes

        if self.max_workers == 1 or len(batch) == 1:
            for item in batch:
                if stopped is not None and stopped.is_set():
                    break
                try:
                    compacted_bytes += _work(item)
                except Exception as failure:
                    errors.append(type(failure).__name__ + ": " + str(failure)[:512])
        else:
            with ThreadPoolExecutor(
                max_workers=min(self.max_workers, len(batch)),
                thread_name_prefix="spool-compact",
            ) as pool:
                futures = [pool.submit(_work, item) for item in batch]
                for fut in as_completed(futures):
                    try:
                        compacted_bytes += fut.result()
                    except Exception as failure:
                        errors.append(type(failure).__name__ + ": " + str(failure)[:512])
        return compacted_bytes, errors


def run(root, archive):
    from .dump import write_json
    from .archive_workers import ArchiveWorkers

    required = (
        "LIFEWORLD_TRIAL_SPOOL_ROOT",
        "LIFEWORLD_TRIAL_ARCHIVE_DIR",
        "LIFEWORLD_ARCHIVE_DATABASE",
    )
    if any(not os.environ.get(key) for key in required):
        raise ValueError("platform archival requires " + ", ".join(required))
    local = Path(os.environ["LIFEWORLD_TRIAL_SPOOL_ROOT"])
    local.mkdir(parents=True, exist_ok=True)
    # One archive owner across gateway restarts, including recovery of old roots.
    owner = (local / ".archiver.lock").open("a")
    fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
    for gateway in root.parent.glob("lifeworld.*"):
        for pattern in ("cold-snapshot-*", "participant-pack-*"):
            for temporary in gateway.glob(pattern):
                if temporary.is_dir() and not temporary.is_symlink():
                    shutil.rmtree(temporary)
    stopped = threading.Event()
    status = {
        "compaction_error": None,
        "archive_error": None,
        "locally_compacted_bytes": 0,
        "archived_trials": 0,
    }
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())

    scanner = CompactionScanner(
        max_workers=int(os.environ.get("LIFEWORLD_SPOOL_WORKERS", "4")),
        max_dirs_per_pass=int(os.environ.get("LIFEWORLD_SPOOL_MAX_DIRS_PER_PASS", "128")),
    )

    def compact():
        while not stopped.is_set():
            errors = []
            gateways = [
                root,
                *(p for p in root.parent.glob("lifeworld.*") if p != root),
            ]
            for gateway in gateways:
                if stopped.is_set():
                    return
                nbytes, gw_errors = scanner.scan_gateway(gateway, stopped=stopped)
                status["locally_compacted_bytes"] += nbytes
                errors.extend(gw_errors)
            status["compaction_error"] = errors[:20] or None
            stopped.wait(5)

    # A blocked activity copy, slow Trial or long postprocessor must not gate
    # another evidence lane. Liveness and per-owner progress are distinct.
    publishers = ArchiveWorkers(root, archive, stopped)
    publishers.start()
    threading.Thread(target=compact, name="archive-compaction", daemon=True).start()
    while not stopped.is_set():
        lanes = publishers.snapshot()
        status["archived_trials"] = lanes["trials"]["completed"]
        status["archive_error"] = [
            error for lane in lanes.values() for error in lane["errors"]
        ] or None
        write_json(
            root / "archive-status.json", {"at": time.time(), **status, "lanes": lanes}
        )
        stopped.wait(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    args = parser.parse_args()
    run(args.state.resolve(), args.archive.resolve())
