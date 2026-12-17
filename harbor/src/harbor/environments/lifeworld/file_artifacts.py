"""Controller-owned, bounded snapshots of task-selected persona files.

The guest only reads declared ordinary files as its unprivileged persona. Raw
bytes, parser output and before/after hashes are archived outside the guest.
Scoring never reopens a live guest file or executes artifact content.
"""

from __future__ import annotations

import asyncio
import base64
import csv
import hashlib
import io
import json
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .artifact_schema import (
    implicit_discovery_applies,
    implicit_document_policy,
    validate_artifacts,
)
from .document_evidence import (
    extract_document_text,
    extract_pdf_document,
    DocumentEvidenceUnavailable,
)

GUEST_DISCOVERER = Path(__file__).with_name("file_discovery.py").read_text()
FORMAT_SUFFIXES = {
    "text": [".txt", ".md", ".text", ".rst", ".log", ".ics"],
    "json": [".json"],
    "csv": [".csv"],
    "pdf": [".pdf"],
    "docx": [".docx"],
    "xlsx": [".xlsx"],
}

IMPLICIT_DOCUMENTS_ID = "implicit_documents"
# Only the text view is used; a strict JSON/CSV parse would hide a usable draft.
IMPLICIT_STRUCTURED_FORMATS = {".pdf": "pdf", ".docx": "docx", ".xlsx": "xlsx"}
IMPLICIT_MAX_CHARS_PER_FILE = 200000
# Larger files keep size-only records: a big seeded download is still baseline,
# while a big new file fails the views closed instead of being skipped.
IMPLICIT_FILE_BYTES = 8 * 1024 * 1024
IMPLICIT_STATUSES = {"captured", "limit_exceeded", "unsafe_path", "unreadable"}
_TEXT_LIMIT_ERROR = "ArtifactTextLimitError:"

SCHEMA_ID = "lifeworld.file-artifacts"
# Executed with /usr/bin/python3 -I, as the persona, with no guest imports.
# openat + O_NOFOLLOW on every component prevents links from escaping a root;
# O_NONBLOCK and fstat reject devices/FIFOs before reading them.
GUEST_READER = r"""
import base64, errno, json, os, stat, sys
path, maximum = sys.argv[1], int(sys.argv[2])
fds = []
result = {'status': 'missing', 'size_bytes': None, 'data': None}
try:
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    fds.append(fd)
    parts = path.split('/')[1:]
    for part in parts[:-1]:
        fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        fds.append(fd)
    fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    fds.append(fd)
    before = os.fstat(fd)
    if not stat.S_ISREG(before.st_mode):
        result['status'] = 'not_regular'
    elif before.st_size > maximum:
        result.update(status='too_large', size_bytes=before.st_size)
    else:
        chunks, size = [], 0
        while size <= maximum:
            block = os.read(fd, min(1024 * 1024, maximum + 1 - size))
            if not block: break
            chunks.append(block)
            size += len(block)
        after = os.fstat(fd)
        signature = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
        if size > maximum:
            result.update(status='too_large', size_bytes=size)
        elif signature(before) != signature(after) or size != before.st_size:
            result['status'] = 'changed_during_capture'
        else:
            result.update(status='captured', size_bytes=size, data=base64.b64encode(b''.join(chunks)).decode('ascii'))
except FileNotFoundError:
    pass
except OSError as exc:
    result['status'] = 'unsafe_path' if exc.errno in (errno.ELOOP, errno.ENOTDIR) else 'unreadable'
finally:
    for fd in reversed(fds): os.close(fd)
print(json.dumps(result, separators=(',', ':')))
"""


class ArtifactTextLimitError(ValueError):
    """An actual document exceeds the declared evidence text budget."""


class ArtifactSnapshotError(ValueError):
    """Missing/corrupt controller evidence; never an agent-quality deduction."""


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _strict_json(text: str) -> Any:
    def pairs(rows):
        result = {}
        for key, value in rows:
            if key in result:
                raise ValueError(f"duplicate JSON key: {key}")
            result[key] = value
        return result

    def invalid(value):
        raise ValueError(f"non-finite JSON number: {value}")

    return json.loads(text, object_pairs_hook=pairs, parse_constant=invalid)


def _extract(data: bytes, spec: dict[str, Any]) -> dict[str, Any]:
    """Parse only the declared format; no sniffing, fallback, OCR or truncation."""
    result: dict[str, Any] = {}
    if spec["format"] in {"docx", "xlsx"}:
        value = extract_document_text(
            data,
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            if spec["format"] == "docx"
            else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "artifact." + spec["format"],
            max_chars=spec["max_chars"],
        )
        if value["extraction_format"] != spec["format"]:
            raise ValueError(
                "Office container does not match the declared artifact format"
            )
        if value["content_truncated"]:
            raise ArtifactTextLimitError(
                "Office artifact text exceeds max_chars; evidence was not truncated"
            )
        if value["extraction_status"] not in {"extracted", "empty", "partial"}:
            raise ValueError(
                "Office extraction "
                + value["extraction_status"]
                + ": "
                + value["extraction_detail"]
            )
        return dict(
            text=value["content_text"],
            extraction_status=value["extraction_status"],
            extraction_detail=value["extraction_detail"],
            content_truncated=False,
        )
    if spec["format"] == "pdf":
        value = extract_pdf_document(data, max_chars=spec["max_chars"])
        if value["content_truncated"]:
            raise ArtifactTextLimitError(
                "PDF artifact exceeds the declared text/page evidence limit"
            )
        if value["extraction_status"] not in {"extracted", "empty", "partial"}:
            raise ValueError(
                "PDF extraction "
                + value["extraction_status"]
                + ": "
                + value["extraction_detail"]
            )
        if type(value["page_count"]) is not int or value["page_count"] < 1:
            raise ValueError("PDF page count unavailable")
        if not value["content_text"].strip():
            raise ValueError(
                "PDF contains no extractable text; scanned/visual-only PDFs require an explicitly supported visual extractor"
            )
        text = value["content_text"]
        result["page_count"] = value["page_count"]
    else:
        text = data.decode("utf-8-sig")
    if len(text) > spec["max_chars"]:
        raise ArtifactTextLimitError(
            "artifact text exceeds max_chars; evidence was not truncated"
        )
    if spec["format"] == "json":
        result["json"] = _strict_json(text)
    elif spec["format"] == "csv":
        reader = csv.DictReader(io.StringIO(text), strict=True)
        headers = reader.fieldnames
        if (
            not headers
            or len(headers) != len(set(headers))
            or any(not h for h in headers)
        ):
            raise ValueError("CSV requires unique nonempty column headers")
        rows = list(reader)
        if any(None in row or None in row.values() for row in rows):
            raise ValueError("CSV rows must match the header width")
        result["csv"] = rows
    result["text"] = text
    return result


def require_pdf_extractors() -> None:
    import importlib.metadata
    import importlib.util

    if importlib.util.find_spec("pypdf") is None:
        raise ArtifactSnapshotError(
            "PDF artifact scoring requires controller dependency pypdf==5.9.0"
        )
    if importlib.metadata.version("pypdf") != "5.9.0":
        raise ArtifactSnapshotError(
            "PDF artifact scoring requires the pinned controller dependency pypdf==5.9.0"
        )


def require_extractors(specs: list[dict[str, Any]]) -> None:
    if any(spec["format"] == "pdf" for spec in specs):
        require_pdf_extractors()


def artifact_path(spec: dict[str, Any], persona_user: str) -> str:
    if not persona_user or any(
        c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
        for c in persona_user
    ):
        raise ArtifactSnapshotError("invalid persona user for artifact capture")
    directories = {
        "home": "",
        "desktop": "Desktop",
        "documents": "Documents",
        "downloads": "Downloads",
        "pictures": "Pictures",
    }
    target = spec["target"]
    if target["root"] == "removable_media":
        base = Path("/media") / persona_user
    else:
        base = Path("/home") / persona_user / directories[target["root"]]
    return (base / target["path"]).as_posix()


def _implicit_spec(path: str, policy: dict[str, Any]) -> dict[str, Any]:
    """Pseudo declaration that parses one scanned file by its own suffix."""
    return dict(
        id=IMPLICIT_DOCUMENTS_ID,
        target=dict(root="home", path=IMPLICIT_DOCUMENTS_ID),
        format=IMPLICIT_STRUCTURED_FORMATS.get(Path(path).suffix.lower(), "text"),
        max_bytes=min(IMPLICIT_FILE_BYTES, policy["max_total_bytes"]),
        max_chars=IMPLICIT_MAX_CHARS_PER_FILE,
    )


def _check_listing_shape(listing: Any, max_files: int) -> None:
    if (
        type(listing) is not dict
        or set(listing)
        != {
            "status",
            "files",
            "directory_count",
            "entry_count",
            "total_bytes",
            "error",
        }
        or listing["status"]
        not in {
            "listed",
            "missing",
            "unsafe_path",
            "unreadable",
            "limit_exceeded",
        }
    ):
        raise ArtifactSnapshotError("invalid bounded file discovery response")
    for name in ["directory_count", "entry_count", "total_bytes"]:
        if type(listing[name]) is not int or listing[name] < 0:
            raise ArtifactSnapshotError("invalid file discovery accounting")
    if type(listing["files"]) is not list or len(listing["files"]) > max_files:
        raise ArtifactSnapshotError("file discovery exceeded its file limit")


def _check_discovered_file(found: Any, path: str, max_depth: int, suffixes) -> None:
    if (
        type(found) is not dict
        or set(found) != {"path", "size_bytes"}
        or type(found["path"]) is not str
        or type(found["size_bytes"]) is not int
        or found["size_bytes"] < 0
    ):
        raise ArtifactSnapshotError("invalid discovered file metadata")
    relative = found["path"].removeprefix(path + "/")
    if (
        not found["path"].startswith(path + "/")
        or any(not p or p.startswith(".") or "\\" in p for p in relative.split("/"))
        or len(relative.split("/")) - 1 > max_depth
        or Path(found["path"]).suffix.lower() not in suffixes
    ):
        raise ArtifactSnapshotError(
            "discovered file is outside the declared candidate scope"
        )


class ArtifactSnapshots:
    def __init__(self, *, specs, directory, persona_user, capture, discover=None):
        self.specs = validate_artifacts(specs)
        self.directory = directory
        self.persona_user = persona_user
        self.capture = capture
        self.discover = discover
        if any("candidates" in spec for spec in self.specs) and discover is None:
            raise ArtifactSnapshotError(
                "candidate artifacts require bounded persona discovery"
            )
        # Without a discovery channel (offline scoring tools) views stay on the
        # fixed target and the manifest records no implicit scan.
        self.implicit = implicit_document_policy(self.specs) if discover else None
        self._lock = asyncio.Lock()
        self._completed = set()

    async def _record(self, spec, path, *, maximum=None, char_limit=None):
        maximum = (
            spec["max_bytes"] if maximum is None else min(maximum, spec["max_bytes"])
        )
        if maximum < 1:
            raise ArtifactSnapshotError("candidate byte budget is exhausted")
        payload = await self.capture(path, maximum)
        if type(payload) is not dict or set(payload) != {
            "status",
            "size_bytes",
            "data",
        }:
            raise ArtifactSnapshotError("invalid guest file snapshot response")
        if payload["size_bytes"] is not None and (
            type(payload["size_bytes"]) is not int or payload["size_bytes"] < 0
        ):
            raise ArtifactSnapshotError("invalid file snapshot size")
        if payload["status"] != "captured" and payload["data"] is not None:
            raise ArtifactSnapshotError("uncaptured file returned content")
        if payload["status"] not in {
            "captured",
            "missing",
            "too_large",
            "not_regular",
            "unsafe_path",
            "unreadable",
            "changed_during_capture",
        }:
            raise ArtifactSnapshotError("invalid guest file snapshot status")
        record = dict(
            id=spec["id"],
            target=spec["target"],
            path=path,
            format=spec["format"],
            captured_at=datetime.now(UTC).isoformat(),
            status=payload["status"],
            size_bytes=payload["size_bytes"],
            sha256=None,
            blob=None,
            extracted=None,
            extraction_sha256=None,
            error=None,
        )
        if payload["status"] == "captured":
            try:
                data = base64.b64decode(payload["data"], validate=True)
            except (ValueError, TypeError) as error:
                raise ArtifactSnapshotError(
                    "invalid artifact transfer encoding"
                ) from error
            if (
                type(payload["size_bytes"]) is not int
                or len(data) != payload["size_bytes"]
                or len(data) > maximum
            ):
                raise ArtifactSnapshotError("artifact transfer byte count mismatch")
            digest = _digest(data)
            blob = self.directory / "blobs" / digest.removeprefix("sha256:")
            blob.parent.mkdir(exist_ok=True)
            if blob.exists() and blob.read_bytes() != data:
                raise ArtifactSnapshotError("artifact archive digest collision")
            if not blob.exists():
                blob.write_bytes(data)
            record.update(
                sha256=digest, blob=blob.relative_to(self.directory).as_posix()
            )
            try:
                if char_limit is not None and char_limit < 1:
                    raise ArtifactTextLimitError(
                        "candidate total text budget exhausted"
                    )
                parse_spec = {
                    **spec,
                    "max_chars": min(spec["max_chars"], char_limit)
                    if char_limit is not None
                    else spec["max_chars"],
                }
                record["extracted"] = await asyncio.to_thread(
                    _extract, data, parse_spec
                )
            except DocumentEvidenceUnavailable as error:
                raise ArtifactSnapshotError(str(error)) from error
            except (
                ValueError,
                UnicodeError,
                csv.Error,
                subprocess.SubprocessError,
            ) as error:
                record.update(
                    status="invalid_format", error=f"{type(error).__name__}: {error}"
                )
        if record["extracted"] is not None:
            record["extraction_sha256"] = _digest(
                json.dumps(
                    record["extracted"],
                    ensure_ascii=False,
                    sort_keys=True,
                    allow_nan=False,
                ).encode()
            )
        return record

    async def _candidates(self, spec, anchor):
        selection = spec["candidates"]
        paths = {}
        status = "captured"
        directories = entries = 0
        for root in selection["roots"]:
            path = artifact_path(
                {"target": {"root": root["root"], "path": root["path_prefix"]}},
                self.persona_user,
            )
            remaining_dirs = selection["max_directories"] - directories
            remaining_entries = 32768 - entries
            if remaining_dirs < 1 or remaining_entries < 1:
                status = "limit_exceeded"
                break
            policy = dict(
                extensions=FORMAT_SUFFIXES[spec["format"]],
                max_files=selection["max_files"],
                max_total_bytes=selection["max_total_bytes"],
                max_depth=selection["max_depth"],
                max_directories=remaining_dirs,
                max_entries=remaining_entries,
            )
            listing = await self.discover(path, policy)
            _check_listing_shape(listing, selection["max_files"])
            directories += listing["directory_count"]
            entries += listing["entry_count"]
            if listing["status"] == "missing":
                continue
            if listing["status"] != "listed":
                status = listing["status"]
                break
            for found in listing["files"]:
                _check_discovered_file(
                    found,
                    path,
                    selection["max_depth"],
                    FORMAT_SUFFIXES[spec["format"]],
                )
                if (
                    found["path"] in paths
                    and paths[found["path"]] != found["size_bytes"]
                ):
                    raise ArtifactSnapshotError(
                        "candidate metadata changed during discovery"
                    )
                paths[found["path"]] = found["size_bytes"]
        if anchor["status"] != "missing":
            paths.setdefault(anchor["path"], anchor["size_bytes"] or 0)
        if (
            len(paths) > selection["max_files"]
            or sum(paths.values()) > selection["max_total_bytes"]
        ):
            status = "limit_exceeded"
        files = []
        bytes_used = anchor["size_bytes"] if anchor["sha256"] else 0
        chars_used = len(anchor["extracted"]["text"]) if anchor["extracted"] else 0
        if status == "captured":
            for path in sorted(paths):
                record = (
                    anchor
                    if path == anchor["path"]
                    else await self._record(
                        spec,
                        path,
                        maximum=max(1, selection["max_total_bytes"] - bytes_used),
                        char_limit=spec["max_chars"] - chars_used,
                    )
                )
                files.append(record)
                if record["status"] in {
                    "unreadable",
                    "changed_during_capture",
                    "unsafe_path",
                    "not_regular",
                }:
                    status = "unreadable"
                if record["status"] == "too_large":
                    status = "limit_exceeded"
                if path != anchor["path"]:
                    if record["sha256"]:
                        bytes_used += record["size_bytes"]
                    if record["extracted"]:
                        chars_used += len(record["extracted"]["text"])
                if bytes_used > selection["max_total_bytes"]:
                    raise ArtifactSnapshotError(
                        "candidate bytes changed beyond the declared total budget"
                    )
                if record["error"] and record["error"].startswith(
                    "ArtifactTextLimitError:"
                ):
                    status = "text_limit_exceeded"
                    chars_used = spec["max_chars"]
        else:
            if anchor["status"] != "missing":
                files = [anchor]
        return files, status

    async def _implicit_documents(self):
        """One byte-bounded scan shared by every implicit artifact in a phase.

        Seeded documents are captured only as a baseline; views later select
        what changed, so they consume no artifact's text budget.
        """
        policy = self.implicit
        paths = {}
        status = "captured"
        error = None
        directories = entries = 0
        for root in policy["roots"]:
            path = artifact_path(
                {"target": {"root": root["root"], "path": root["path_prefix"]}},
                self.persona_user,
            )
            remaining_dirs = policy["max_directories"] - directories
            remaining_entries = policy["max_entries"] - entries
            if remaining_dirs < 1 or remaining_entries < 1:
                status = "limit_exceeded"
                break
            listing = await self.discover(
                path,
                dict(
                    extensions=policy["extensions"],
                    max_files=policy["max_files"],
                    max_total_bytes=policy["max_total_bytes"],
                    max_depth=root["max_depth"],
                    max_directories=remaining_dirs,
                    max_entries=remaining_entries,
                ),
            )
            _check_listing_shape(listing, policy["max_files"])
            directories += listing["directory_count"]
            entries += listing["entry_count"]
            if listing["status"] == "missing":
                continue
            if listing["status"] != "listed":
                status = listing["status"]
                error = listing["error"]
                break
            for found in listing["files"]:
                _check_discovered_file(
                    found, path, root["max_depth"], policy["extensions"]
                )
                paths[found["path"]] = found["size_bytes"]
        if (
            len(paths) > policy["max_files"]
            or sum(paths.values()) > policy["max_total_bytes"]
        ):
            status = "limit_exceeded"
        files = []
        used = 0
        for path in sorted(paths) if status == "captured" else []:
            spec = _implicit_spec(path, policy)
            if min(paths[path], spec["max_bytes"]) > policy["max_total_bytes"] - used:
                status = "limit_exceeded"
                break
            # A file that grew after listing becomes size-only, never over budget.
            record = await self._record(
                spec, path, maximum=max(1, policy["max_total_bytes"] - used)
            )
            if record["status"] == "missing":
                continue
            if record["status"] not in {"captured", "invalid_format", "too_large"}:
                status = "unreadable"
                break
            files.append(record)
            if record["sha256"]:
                used += record["size_bytes"]
            if used > policy["max_total_bytes"]:
                status = "limit_exceeded"
                break
        return dict(
            policy=policy,
            status=status,
            files=files if status == "captured" else [],
            error=error,
        )

    async def collect(self, phase):
        if phase not in {"initial", "final"}:
            raise ArtifactSnapshotError("invalid artifact capture phase")
        async with self._lock:
            if phase in self._completed:
                return
            require_extractors(self.specs)
            if self.implicit is not None:
                require_pdf_extractors()
            self.directory.mkdir(parents=True, exist_ok=True)
            manifest = self.directory / f"{phase}.json"
            if manifest.exists():
                raise ArtifactSnapshotError(
                    "refusing to replace an existing artifact snapshot"
                )
            records = []
            for spec in self.specs:
                record = await self._record(
                    spec, artifact_path(spec, self.persona_user)
                )
                if phase == "initial":
                    state = spec["initial_state"]
                    present = record["status"] in {"captured", "invalid_format"}
                    if (
                        state == "present"
                        and not present
                        or state == "absent"
                        and record["status"] != "missing"
                        or record["status"]
                        not in {"captured", "invalid_format", "missing"}
                    ):
                        raise ArtifactSnapshotError(
                            f"artifact {spec['id']} initial_state={state}, observed={record['status']}; task setup is invalid"
                        )
                if "candidates" in spec:
                    files, status = await self._candidates(spec, record)
                    if phase == "initial" and status != "captured":
                        raise ArtifactSnapshotError(
                            f"artifact {spec['id']} initial candidate scope is unavailable: {status}"
                        )
                    record = {**record, "files": files, "candidate_status": status}
                records.append(record)
            payload = dict(
                schema_id=SCHEMA_ID,
                phase=phase,
                declarations=self.specs,
                records=records,
            )
            if self.implicit is not None:
                # Overflow/unreadable come back as a status, so a world too large
                # to baseline only fails its implicit views closed. Transport and
                # contract errors still raise: they are never a quality deduction.
                payload["implicit_documents"] = await self._implicit_documents()
            with manifest.open("x", encoding="utf-8") as output:
                json.dump(
                    payload, output, ensure_ascii=False, allow_nan=False, indent=2
                )
                output.write("\n")
            self._completed.add(phase)


class ArtifactEvidence:
    def __init__(self, specs: list[dict[str, Any]], directory: Path):
        self.specs = validate_artifacts(specs)
        self.directory = directory
        self.snapshots: dict[str, dict[str, Any]] = {}
        self._specs_by_id = {spec["id"]: spec for spec in self.specs}
        self.implicit: dict[str, dict[str, Any]] = {}
        for phase in ("initial", "final"):
            try:
                payload = json.loads((directory / f"{phase}.json").read_text())
                if (
                    payload["schema_id"] != SCHEMA_ID
                    or payload["phase"] != phase
                    or payload["declarations"] != self.specs
                ):
                    raise ValueError("artifact manifest contract mismatch")
                rows = payload["records"]
                if [r["id"] for r in rows] != [s["id"] for s in self.specs]:
                    raise ValueError("artifact manifest selection mismatch")
                for spec, row in zip(self.specs, rows, strict=True):
                    self._validate_record(row, spec)
                section = payload.get("implicit_documents")
                if section is not None:
                    self._validate_implicit(section)
                    self.implicit[phase] = section
                archives = [
                    archived
                    for row in rows
                    for archived in [row] + row.get("files", [])
                ] + (section["files"] if section is not None else [])
                for archived in archives:
                    if archived["blob"] is not None:
                        expected = "blobs/" + archived["sha256"].removeprefix("sha256:")
                        if archived["blob"] != expected or not re_digest(
                            archived["sha256"]
                        ):
                            raise ValueError(
                                "artifact blob path is not content addressed"
                            )
                        data = (directory / expected).read_bytes()
                        if (
                            len(data) != archived["size_bytes"]
                            or _digest(data) != archived["sha256"]
                        ):
                            raise ValueError(
                                "artifact snapshot content changed after collection"
                            )
                self.snapshots[phase] = {row["id"]: row for row in rows}
            except (OSError, KeyError, TypeError, ValueError) as exc:
                raise ArtifactSnapshotError(
                    f"{phase} artifact evidence is missing or corrupt: {exc}"
                ) from exc
        if len(self.implicit) == 1:
            raise ArtifactSnapshotError(
                "artifact evidence has an implicit document scan in only one phase"
            )

    @staticmethod
    def _validate_record(row: Any, spec: dict[str, Any], *, candidate=False) -> None:
        fields = {
            "id",
            "target",
            "path",
            "format",
            "captured_at",
            "status",
            "size_bytes",
            "sha256",
            "blob",
            "extracted",
            "extraction_sha256",
            "error",
        }
        if "candidates" in spec and not candidate:
            fields |= {"files", "candidate_status"}
        if type(row) is not dict or set(row) != fields:
            raise ValueError("artifact record fields are invalid")
        if (
            row["id"] != spec["id"]
            or row["target"] != spec["target"]
            or row["format"] != spec["format"]
        ):
            raise ValueError("artifact record does not match its declaration")
        if type(row["path"]) is not str or not row["path"].startswith(
            ("/home/", "/media/")
        ):
            raise ValueError("artifact record has an invalid persona path")
        if (
            type(row["captured_at"]) is not str
            or datetime.fromisoformat(row["captured_at"]).tzinfo is None
        ):
            raise ValueError("artifact capture timestamp is invalid")
        status = row["status"]
        if status not in {
            "captured",
            "invalid_format",
            "missing",
            "too_large",
            "not_regular",
            "unsafe_path",
            "unreadable",
            "changed_during_capture",
        }:
            raise ValueError("artifact record status is invalid")
        has_bytes = status in {"captured", "invalid_format"}
        if has_bytes:
            if (
                not re_digest(row["sha256"])
                or type(row["blob"]) is not str
                or type(row["size_bytes"]) is not int
                or not 0 <= row["size_bytes"] <= spec["max_bytes"]
            ):
                raise ValueError("captured artifact byte metadata is invalid")
        elif row["sha256"] is not None or row["blob"] is not None:
            raise ValueError("uncaptured artifact has byte evidence")
        if status == "captured":
            extracted = row["extracted"]
            expected = {"text"} | (
                {"json"}
                if spec["format"] == "json"
                else {"csv"}
                if spec["format"] == "csv"
                else {"page_count"}
                if spec["format"] == "pdf"
                else {"extraction_status", "extraction_detail", "content_truncated"}
                if spec["format"] in {"docx", "xlsx"}
                else set()
            )
            if (
                type(extracted) is not dict
                or set(extracted) != expected
                or type(extracted["text"]) is not str
                or len(extracted["text"]) > spec["max_chars"]
            ):
                raise ValueError("artifact extraction shape is invalid")
            if spec["format"] in {"docx", "xlsx"} and (
                extracted["extraction_status"] not in {"extracted", "empty", "partial"}
                or type(extracted["extraction_detail"]) is not str
                or extracted["content_truncated"] is not False
            ):
                raise ValueError("Office artifact extraction completeness is invalid")
            digest = _digest(
                json.dumps(
                    extracted, ensure_ascii=False, sort_keys=True, allow_nan=False
                ).encode("utf-8")
            )
            if row["extraction_sha256"] != digest:
                raise ValueError("artifact extracted evidence digest mismatch")
        elif row["extracted"] is not None or row["extraction_sha256"] is not None:
            raise ValueError("unreadable artifact has extracted evidence")

        if "candidates" in spec and not candidate:
            selection = spec["candidates"]
            if (
                row["candidate_status"]
                not in {
                    "captured",
                    "limit_exceeded",
                    "text_limit_exceeded",
                    "unsafe_path",
                    "unreadable",
                }
                or type(row["files"]) is not list
                or len(row["files"]) > selection["max_files"]
            ):
                raise ValueError("artifact candidate selection is invalid")
            paths = [
                item.get("path") for item in row["files"] if isinstance(item, dict)
            ]
            if len(paths) != len(row["files"]) or paths != sorted(set(paths)):
                raise ValueError("artifact candidate paths are not unique and ordered")
            persona_user = Path(row["path"]).parts[2]
            if row["path"] != artifact_path(spec, persona_user):
                raise ValueError(
                    "artifact anchor path differs from its declared persona root"
                )
            total = chars = 0
            for item in row["files"]:
                ArtifactEvidence._validate_record(item, spec, candidate=True)
                if item["path"] != row["path"]:
                    allowed = False
                    for root in selection["roots"]:
                        base = artifact_path(
                            {
                                "target": {
                                    "root": root["root"],
                                    "path": root["path_prefix"],
                                }
                            },
                            persona_user,
                        )
                        if item["path"].startswith(base + "/"):
                            relative = item["path"][len(base) + 1 :]
                            allowed = (
                                bool(relative)
                                and all(
                                    part
                                    and not part.startswith(".")
                                    and "\\" not in part
                                    and not any(ord(c) < 32 for c in part)
                                    for part in relative.split("/")
                                )
                                and len(relative.split("/")) - 1
                                <= selection["max_depth"]
                                and Path(item["path"]).suffix.lower()
                                in FORMAT_SUFFIXES[spec["format"]]
                            )
                            if allowed:
                                break
                    if not allowed:
                        raise ValueError(
                            "artifact candidate escaped the declared visible directories"
                        )
                else:
                    if item != {
                        key: value
                        for key, value in row.items()
                        if key not in {"files", "candidate_status"}
                    }:
                        raise ValueError(
                            "artifact candidate anchor differs from the same captured file"
                        )
                if item["sha256"]:
                    total += item["size_bytes"]
                if item["extracted"]:
                    chars += len(item["extracted"]["text"])
            if total > selection["max_total_bytes"] or chars > spec["max_chars"]:
                raise ValueError(
                    "artifact candidate evidence exceeds its declared total budget"
                )

    def _validate_implicit(self, section: Any) -> None:
        policy = implicit_document_policy(self.specs)
        if (
            type(section) is not dict
            or set(section) != {"policy", "status", "files", "error"}
            or policy is None
            or section["policy"] != policy
            or section["status"] not in IMPLICIT_STATUSES
            or type(section["files"]) is not list
            or len(section["files"]) > policy["max_files"]
            or (section["status"] != "captured" and section["files"])
        ):
            raise ValueError("implicit document scan is invalid")
        paths = [item.get("path") for item in section["files"] if type(item) is dict]
        if len(paths) != len(section["files"]) or paths != sorted(set(paths)):
            raise ValueError("implicit document paths are not unique and ordered")
        total = 0
        for item in section["files"]:
            if type(item["path"]) is not str:
                raise ValueError("implicit document path is invalid")
            self._validate_record(
                item, _implicit_spec(item["path"], policy), candidate=True
            )
            parts = Path(item["path"]).parts
            if len(parts) < 3:
                raise ValueError("implicit document path is invalid")
            allowed = False
            for root in policy["roots"]:
                base = artifact_path(
                    {"target": {"root": root["root"], "path": root["path_prefix"]}},
                    parts[2],
                )
                if item["path"].startswith(base + "/"):
                    try:
                        _check_discovered_file(
                            dict(path=item["path"], size_bytes=0),
                            base,
                            root["max_depth"],
                            policy["extensions"],
                        )
                        allowed = True
                        break
                    except ArtifactSnapshotError:
                        continue
            if not allowed:
                raise ValueError("implicit document escaped its visible directories")
            if item["sha256"]:
                total += item["size_bytes"]
        if total > policy["max_total_bytes"]:
            raise ValueError("implicit documents exceed their total byte budget")

    def _implicit_views(self, spec, row):
        """Agent work only: the fixed target plus files changed since handoff.

        Copies or renames of a seeded document are not new work. Any bound that
        would otherwise require truncating or guessing makes the views unreadable.
        """
        initial = self.implicit["initial"]
        final = self.implicit["final"]
        status = (
            initial["status"] if initial["status"] != "captured" else final["status"]
        )
        baseline = {item["path"]: item for item in initial["files"]}
        hashes = {item["sha256"] for item in initial["files"] if item["sha256"]}

        def new_or_changed(item):
            old = baseline.get(item["path"])
            if item["sha256"] is None:
                return old is None or (old["status"], old["size_bytes"]) != (
                    item["status"],
                    item["size_bytes"],
                )
            return (
                item["sha256"] != old["sha256"] if old else item["sha256"] not in hashes
            )

        persona_user = Path(row["path"]).parts[2]
        # A file that is another artifact's own target answers that artifact.
        anchors = {artifact_path(other, persona_user) for other in self.specs}
        files = [
            item
            for item in final["files"]
            # Without a complete baseline nothing can be told apart from seed data.
            if initial["status"] == "captured"
            and item["path"] not in anchors
            and new_or_changed(item)
            # An empty file is not a document, whichever name it was given.
            and not (item["extracted"] and not item["extracted"]["text"].strip())
        ]
        if row["status"] != "missing":
            files = sorted([*files, row], key=lambda item: item["path"])
        if status == "captured":
            if any(item["status"] == "too_large" for item in files):
                status = "limit_exceeded"
            elif (
                any(
                    (item["error"] or "").startswith(_TEXT_LIMIT_ERROR)
                    for item in files
                )
                or sum(
                    len((item["extracted"] or {"text": ""})["text"]) for item in files
                )
                > spec["max_chars"]
            ):
                status = "text_limit_exceeded"
        return files, status

    @staticmethod
    def _file_views(row, initial):
        baseline = {item["path"]: item for item in initial["files"]}
        hashes = {item["sha256"] for item in initial["files"] if item["sha256"]}
        texts = {
            _digest(item["extracted"]["text"].encode())
            for item in initial["files"]
            if item["extracted"]
        }
        result = []
        for item in row["files"]:
            old = baseline.get(item["path"])
            changed = bool(item["sha256"]) and (
                item["sha256"] != old["sha256"] if old else item["sha256"] not in hashes
            )
            extracted = item["extracted"] or {}
            text = extracted.get("text")
            content_changed = text is not None and (
                _digest(text.encode()) != _digest(old["extracted"]["text"].encode())
                if old and old["extracted"]
                else _digest(text.encode()) not in texts
            )
            result.append(
                dict(
                    path=item["path"],
                    format=item["format"],
                    status=item["status"],
                    sha256=item["sha256"],
                    size_bytes=item["size_bytes"],
                    text=text,
                    changed=changed,
                    content_changed=content_changed,
                    selection_complete=row["candidate_status"] == "captured",
                    extraction_status=extracted.get(
                        "extraction_status", "extracted" if extracted else None
                    ),
                    extraction_detail=extracted.get("extraction_detail", ""),
                    error=item["error"],
                )
            )
        return result

    def resolve(self, selector: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
        row = self.snapshots[selector["phase"]][selector["id"]]
        initial = self.snapshots["initial"][selector["id"]]
        view = selector["view"]
        extracted = row["extracted"] or {}
        value: Any = None
        spec = self._specs_by_id[selector["id"]]
        implicit = (
            selector["phase"] == "final"
            and view in {"text", "readable", "exists"}
            and implicit_discovery_applies(spec)
            and "final" in self.implicit
        )
        implicit_status = None
        implicit_files = []
        if implicit:
            implicit_files, implicit_status = self._implicit_views(spec, row)
            complete = implicit_status == "captured"
            if view == "exists":
                value = any(
                    item["status"] in {"captured", "invalid_format", "too_large"}
                    for item in implicit_files
                )
            elif view == "readable":
                value = complete and any(
                    item["status"] == "captured" for item in implicit_files
                )
            elif complete and any(item["extracted"] for item in implicit_files):
                value = "\n\n".join(
                    "[" + item["path"] + "]\n" + item["extracted"]["text"]
                    for item in implicit_files
                    if item["extracted"] and item["extracted"]["text"].strip()
                )
        elif "files" in row:
            files = self._file_views(row, initial)
            complete = row["candidate_status"] == "captured"
            if view == "files":
                value = files
            elif view == "changed_files":
                value = [item for item in files if item["changed"]]
            elif view == "exists":
                value = any(
                    item["status"] in {"captured", "invalid_format", "too_large"}
                    for item in files
                )
            elif view == "readable":
                value = complete and any(item["status"] == "captured" for item in files)
            elif view == "status":
                value = row["candidate_status"]
            elif view == "changed":
                value = complete and any(item["changed"] for item in files)
            elif view == "size_bytes":
                value = sum(item["size_bytes"] or 0 for item in files)
            elif view == "sha256":
                value = (
                    _digest(
                        json.dumps(
                            sorted({item["sha256"] for item in files if item["sha256"]})
                        ).encode()
                    )
                    if any(item["sha256"] for item in files)
                    else None
                )
            elif view == "text":
                value = (
                    "\n\n".join(
                        "[" + item["path"] + "]\n" + item["text"]
                        for item in files
                        if item["text"] is not None
                    )
                    if complete
                    else None
                )
            elif view == "page_count":
                value = (
                    sum(
                        (item["extracted"] or {}).get("page_count", 0)
                        for item in row["files"]
                    )
                    if complete
                    else None
                )
        elif view == "exists":
            value = row["status"] in {"captured", "invalid_format", "too_large"}
        elif view == "readable":
            value = row["status"] == "captured"
        elif view == "status":
            value = row["status"]
        elif view in {"size_bytes", "sha256"}:
            value = row[view]
        elif view == "changed":
            value = row["sha256"] is not None and row["sha256"] != initial["sha256"]
        elif view in {"text", "page_count"}:
            value = extracted.get(view)
        elif view == "json_value" and "json" in extracted:
            value = extracted["json"]
            try:
                for token in selector["pointer"].split("/")[1:]:
                    token = token.replace("~1", "/").replace("~0", "~")
                    value = (
                        value[int(token)]
                        if isinstance(value, list)
                        and re.fullmatch(r"0|[1-9][0-9]*", token)
                        else value[token]
                    )
            except (KeyError, IndexError, TypeError, ValueError):
                value = None
            if isinstance(value, (dict, list)):
                raise ValueError(
                    "json_value must select a scalar; use text for the complete JSON document"
                )
        elif view == "csv_cell":
            rows = extracted.get("csv", [])
            if selector["row"] < len(rows):
                value = rows[selector["row"]].get(selector["column"])
        source = {
            "source": "artifact_file",
            "owner_ref": "controller:file-artifacts",
            "taint": ["artifact"],
            "selector": selector,
            "path": row["path"],
            "status": row["status"],
            "format": row["format"],
            "sha256": row["sha256"],
            "initial_sha256": initial["sha256"],
            "size_bytes": row["size_bytes"],
            "captured_at": row["captured_at"],
            "blob": row["blob"],
            "error": row["error"],
        }
        if "files" in row:
            source.update(
                candidate_status=row["candidate_status"],
                candidate_paths=[item["path"] for item in row["files"]],
                initial_candidate_sha256=sorted(
                    {item["sha256"] for item in initial["files"] if item["sha256"]}
                ),
            )
        if implicit:
            source.update(
                implicit_status=implicit_status,
                implicit_paths=[item["path"] for item in implicit_files],
            )
        return value, source


def re_digest(value: Any) -> bool:
    return (
        type(value) is str and re.fullmatch(r"sha256:[0-9a-f]{64}", value) is not None
    )
