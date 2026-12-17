"""Offline, unprivileged package build hooks and author test execution.

Only trusted pip downloads/installs wheel archives outside this boundary. No
metadata hook, setup.py, conftest or test is imported by the control process.
"""

from importlib import metadata
from pathlib import Path
import os
import shutil
import stat

from packaging.requirements import Requirement, InvalidRequirement
from packaging.utils import canonicalize_name

from .source import IsolatedRuntime, PackageExecutionError, _copy_tree


def requirements(values):
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        raise ValueError("Python requirements must be a list of PEP 508 strings")
    parsed = []
    for value in values:
        try:
            req = Requirement(value)
        except InvalidRequirement as exc:
            raise ValueError(f"Invalid Python requirement: {value}") from exc
        if req.url is not None:
            raise ValueError(
                "Python dependencies must use registry names, not URLs or local paths"
            )
        if req.marker is None or req.marker.evaluate():
            parsed.append(req)
    return parsed


def local_toolchain(values):
    """Return an exact installed distribution closure, or require resolution.

    Host distributions are trusted build tools, never author dependencies added
    to the host interpreter. Unsatisfied requirements use wheel-only resolution.
    """
    pending = requirements(values)
    selected = {}
    while pending:
        req = pending.pop()
        key = canonicalize_name(req.name)
        try:
            dist = metadata.distribution(req.name)
        except metadata.PackageNotFoundError:
            return None
        if dist.version not in req.specifier:
            return None
        if key in selected:
            continue
        if req.extras:
            return None
        selected[key] = dist
        pending.extend(requirements(dist.requires or []))
    return selected


def copy_toolchain(selected, target):
    target.mkdir()
    for dist in selected.values():
        if dist.files is None:
            raise ValueError(f"Build tool has no installed file manifest: {dist.name}")
        for relative in dist.files:
            parts = relative.parts
            # Entry-point scripts are deliberately absent: builds cannot exec.
            if (
                ".." in parts
                or relative.is_absolute()
                or "__pycache__" in parts
                or relative.suffix == ".pyc"
            ):
                continue
            source = Path(dist.locate_file(relative))
            if not source.is_file():
                raise ValueError(f"Missing build tool file: {relative}")
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                if destination.read_bytes() != source.read_bytes():
                    raise ValueError(f"Conflicting build tool files: {relative}")
            else:
                shutil.copyfile(source, destination)
    for path in [target, *target.rglob("*")]:
        path.chmod(0o555 if path.is_dir() else 0o444)


class BuildSandbox(IsolatedRuntime):
    execution_profile = "build"

    def __init__(self, project, toolchain, *, datasets=None):
        super().__init__()
        _copy_tree(toolchain, self.root / "tools")
        work = self.root / "work"
        work.mkdir()
        (self.root / "etc").mkdir(exist_ok=True)
        (self.root / "etc/passwd").write_text(
            "builder:x:65534:65534:Package build:/work/home:/nonexistent\n"
        )
        (self.root / "etc/passwd").chmod(0o444)
        _copy_tree(project, work / "project")
        (work / "tmp").mkdir()
        (work / "home").mkdir()
        (work / "wheels").mkdir()
        for path in [work, *work.rglob("*")]:
            os.chown(path, 65534, 65534)
            path.chmod(0o700 if path.is_dir() else 0o600)
        self.datasets = {}
        for index, (reference, path) in enumerate((datasets or {}).items()):
            destination = self.root / "datasets" / str(index)
            destination.parent.mkdir(exist_ok=True)
            _copy_tree(Path(path), destination)
            self.datasets[reference] = f"/datasets/{index}"
        self.check_limits()

    def check_limits(self):
        total = count = 0
        for directory, dirs, files in os.walk(self.root / "work", followlinks=False):
            for name in dirs + files:
                try:
                    info = (Path(directory) / name).lstat()
                except FileNotFoundError:
                    continue  # A live build may rename or remove scratch files.
                count += 1
                total += info.st_size
                if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                    raise ValueError("Build workspace contains a non-regular file")
                if total > 256 * 1024 * 1024 or count > 20000:
                    raise ValueError(
                        "Build workspace exceeds 256 MiB or 20,000 entries"
                    )

    def run(self, request, logfile):
        from lifeworld.plugins.packaging import PackageBuildError

        try:
            result = self.execute(request, timeout=120)
        except PackageExecutionError as exc:
            logfile.write_text(str(exc) + "\n" + exc.traceback_text)
            raise PackageBuildError(
                f"Isolated execution failed; see {logfile.name}: {exc}",
                stage=logfile.stem,
            ) from exc
        logfile.write_text(result["log"] + result.get("error", ""))
        if not result["ok"]:
            raise PackageBuildError(
                f"Isolated execution failed; see {logfile.name}: {result['error'][-3000:]}",
                stage=logfile.stem,
            )
        return result["value"]

    def export_wheel(self, filename, target):
        if (
            not isinstance(filename, str)
            or Path(filename).name != filename
            or not filename.endswith(".whl")
        ):
            raise ValueError("Build hook did not return a wheel filename")
        wheels = self.root / "work/wheels"
        if sorted(path.name for path in wheels.iterdir()) != [filename]:
            raise ValueError("Build hook must produce exactly its declared wheel")
        self.check_limits()
        shutil.copyfile(wheels / filename, target / filename)


def run_author_tests(project, output, *, datasets):
    from lifeworld.plugins.packaging import PackageBuildError

    selected = local_toolchain(["pytest"])
    if selected is None:
        raise PackageBuildError(
            "Build interpreter lacks the pytest toolchain", stage="tests"
        )
    toolchain = output / "test-tools"
    copy_toolchain(selected, toolchain)
    sandbox = BuildSandbox(project, toolchain, datasets=datasets)
    result = sandbox.run(
        {"action": "build.tests", "datasets": sandbox.datasets}, output / "tests.log"
    )
    if result != 0:
        raise PackageBuildError(
            f"Author tests failed ({result}); see tests.log", stage="tests"
        )
