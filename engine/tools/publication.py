"""Package publication helpers shared by author tools; credentials stay on the controller."""

from copy import deepcopy
import http.cookiejar
import io
import json
from pathlib import Path
import shutil
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from lifeworld.plugins.packaging import directory_digest
from lifeworld.task_package.requirements import (
    actor_policy_digest,
    projection,
    validate_bindings,
)


def save(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(".pending")
    pending.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    pending.replace(path)


def selections(manifest: dict) -> list[dict]:
    return [
        manifest["persona"],
        *[r["persona"] for r in manifest["actors"]["instances"]],
    ]


def verify_persona_publication(source: Path, selected: dict) -> None:
    """Only the platform-assigned release identity may differ from the source."""
    manifest = json.loads((source / "package.json").read_text())
    prefix = "persona://" + manifest["package_id"] + "@"
    if not selected["ref"].startswith(prefix) or not selected["ref"][len(prefix) :]:
        raise ValueError("Published Persona identity differs from its source")
    with tempfile.TemporaryDirectory(prefix="lifeworld-persona-publication-") as tmp:
        target = Path(tmp) / "source"
        shutil.copytree(source, target)
        manifest["release_id"] = selected["ref"][len(prefix) :]
        save(target / "package.json", manifest)
        if directory_digest(target) != "sha256:" + selected["content_digest"]:
            raise ValueError("Published Persona content changed beyond its release ID")


def bind_publications(original: dict, source: Path, receipt: dict) -> dict:
    """Reseal an already valid author contract after exact dependency rebinding."""
    text = (source / original["instruction"]).read_text()
    evaluation = json.loads((source / original["verifier"]["evaluation"]).read_text())
    validate_bindings(
        original["requirements"],
        text=text,
        evaluation=evaluation,
        actors=original["actors"],
    )
    manifest = deepcopy(original)
    manifest["software"] = [
        receipt["software"][row["kind"] + "/" + row["package_id"]]["selection"]
        for row in original["software"]
    ]
    for selected in selections(manifest):
        publication = receipt["personas"][selected["ref"]]
        if publication["input_digest"] != "sha256:" + selected["content_digest"]:
            raise ValueError("Task Persona lock differs from the published input")
        selected.clear()
        selected.update(publication["selection"])
    actors = manifest["actors"]
    contract = manifest["requirements"]
    contract["actor_policy_sha256"] = actor_policy_digest(actors)
    principal = actors["principal"]
    principal_id = principal["config"]["authority"]["subject_scope"][0]
    for actor_id, row in [
        (principal_id, principal),
        *[(row["actor_id"], row) for row in actors["instances"]],
    ]:
        row["config"]["facts"]["requirements"] = projection(contract, actor_id)
    validate_bindings(contract, text=text, evaluation=evaluation, actors=actors)
    return manifest


def archive(source: Path) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as packed:
        for path in sorted(source.rglob("*")):
            relative = path.relative_to(source)
            if any(
                p in {"__pycache__", ".pytest_cache", ".git"} or p.endswith(".egg-info")
                for p in relative.parts
            ):
                continue
            if path.is_symlink():
                raise ValueError(f"Source archive contains a symbolic link: {path}")
            if path.is_file() and path.suffix != ".pyc":
                packed.write(path, relative)
    return output.getvalue()


class Platform:
    def __init__(self, url: str, username: str):
        self.url = url.rstrip("/")
        self.client = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )
        self.call("/api/login", {"username": username})

    def call(self, path: str, body=None, *, filename: str | None = None):
        headers = {}
        if filename is not None:
            headers = {
                "Content-Type": "application/zip",
                "X-Filename": urllib.parse.quote(filename),
            }
        elif body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(body, ensure_ascii=False).encode()
        request = urllib.request.Request(self.url + path, data=body, headers=headers)
        try:
            with self.client.open(request, timeout=300) as reply:
                return json.load(reply)
        except urllib.error.HTTPError as error:
            raise RuntimeError(
                f"Platform {error.code} for {path}: {error.read().decode()[:5000]}"
            ) from error
