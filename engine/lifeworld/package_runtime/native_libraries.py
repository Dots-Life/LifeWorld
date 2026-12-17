"""Trusted platform C/C++ ABI and interpreter dependencies, never author binaries."""

from functools import lru_cache
from hashlib import sha256
from pathlib import Path
import re
import subprocess
import sysconfig


# This is the host's supported native ABI. Optional industry libraries stay
# inside each package's locked wheels; they are never discovered from the host.
ABI_LIBRARIES = (
    "libc.so.6",
    "libm.so.6",
    "libdl.so.2",
    "libpthread.so.0",
    "librt.so.1",
    "libutil.so.1",
    "libgcc_s.so.1",
    "libstdc++.so.6",
)


@lru_cache(maxsize=1)
def native_libraries():
    stdlib = Path(sysconfig.get_path("stdlib"))
    extensions = sorted((stdlib / "lib-dynload").glob("*.so"))
    if not extensions:
        raise RuntimeError(
            "The native runtime requires a Linux shared-library interpreter"
        )
    linked = subprocess.run(
        ["ldd", *map(str, extensions)], capture_output=True, text=True, check=True
    )
    if "not found" in linked.stdout:
        raise RuntimeError("The trusted interpreter has unresolved native dependencies")
    libraries = {
        Path(raw)
        for raw in re.findall(
            r"^\s*(?:\S+\s+=>\s+)?(/[^\s():]+)\s+\(", linked.stdout, re.MULTILINE
        )
    }
    directories = {path.parent for path in libraries if path.name == "libc.so.6"}
    multiarch = sysconfig.get_config_var("MULTIARCH")
    for directory in (Path("/lib"), Path("/usr/lib")):
        if multiarch:
            directories.add(directory / multiarch)
    directories.update((Path("/lib64"), Path("/usr/lib64")))
    for name in ABI_LIBRARIES:
        candidates = sorted(
            path / name for path in directories if (path / name).is_file()
        )
        if not candidates or len({path.resolve() for path in candidates}) != 1:
            raise RuntimeError(
                f"Native ABI requires one unambiguous system library: {name}"
            )
        libraries.add(candidates[0])
    result = []
    for path in sorted(libraries):
        if not path.is_file():
            raise RuntimeError(f"Missing trusted interpreter library: {path}")
        result.append((str(path), sha256(path.read_bytes()).hexdigest()))
    return tuple(result)
