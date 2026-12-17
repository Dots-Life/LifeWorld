"""Prepare UML host capacity before binding a World or starting guest work."""

from pathlib import Path


def prepare_host_resources(memory_mb, *, proc=Path("/proc")):
    if type(memory_mb) is not int or memory_mb < 1024:
        raise ValueError("native provider requires at least 1024 MiB")
    # UML's host stub can map guest memory in individual 4 KiB regions. The
    # distro default (~65k VMAs) can fail with ENOMEM despite free host RAM.
    # Reserve one VMA per guest page plus space for the stub and host libraries.
    required = max(1048576, memory_mb * 256 + 65536)
    setting = proc / "sys/vm/max_map_count"
    before = int(setting.read_text().strip())
    if before < required:
        try:
            setting.write_text(str(required) + "\n")
        except OSError as error:
            raise RuntimeError(
                f"native host requires vm.max_map_count >= {required}; found {before}"
            ) from error
    after = int(setting.read_text().strip())
    if after < required:
        raise RuntimeError("native host mapping capacity change was not applied")
    return {
        "guest_memory_mb": memory_mb,
        "max_map_count_before": before,
        "max_map_count_required": required,
        "max_map_count": after,
    }
