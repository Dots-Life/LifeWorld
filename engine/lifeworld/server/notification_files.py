"""Export a resident's committed notification projection outside domain reducers."""

import hashlib
from pathlib import Path
import os
import tempfile


def export_notifications(communication, directory, subject_ref):
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    retained = set()
    for row in communication.get_notifications(subject_ref):
        name = (
            "notice-"
            + hashlib.sha256(row["notification_id"].encode()).hexdigest()
            + ".txt"
        )
        retained.add(name)
        destination = root / name
        content = f"[{row['title']}]\n{row['body']}\n"
        if destination.exists() and destination.read_text(encoding="utf-8") == content:
            continue
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=root, prefix=".notice-", delete=False
        ) as handle:
            temporary = Path(handle.name)
            handle.write(content)
        try:
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
    for old in root.glob("notice-*.txt"):
        digest = old.stem.removeprefix("notice-")
        if (
            len(digest) == 64
            and all(char in "0123456789abcdef" for char in digest)
            and old.name not in retained
        ):
            old.unlink()
