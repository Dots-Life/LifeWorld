"""Artifact placement is independent of globally unique runtime identities."""

from pathlib import Path
import re
import unicodedata


def directory_component(value: str) -> str:
    if (
        not value
        or value != value.strip()
        or value in {".", ".."}
        or value.startswith(".")
        or len(value.encode("utf-8")) > 160
        or any(c in "/\\:" or unicodedata.category(c).startswith("C") for c in value)
        or unicodedata.normalize("NFC", value) != value
    ):
        raise ValueError(
            "目录名称不能为空、包含路径分隔符或控制字符，且须为 NFC 格式、最多 160 字节"
        )
    return value


def validate_artifact_subdir(value: str | None) -> str | None:
    if value is not None:
        parts = value.split("/")
        base = parts
        # A retry suffix is recognised by its marker, so the base may also
        # carry a model level (experiment/task/model/harness).
        if len(parts) >= 4 and (
            parts[-2] == "attempts" or re.fullmatch(r"attempt-.*", parts[-1])
        ):
            if (
                parts[-2] != "attempts"
                or not re.fullmatch(r"attempt-[0-9]{3}", parts[-1])
                or int(parts[-1][-3:]) < 2
            ):
                raise ValueError(
                    "重试制品路径必须以 attempts/attempt-NNN 结尾，序号至少为 002"
                )
            base = parts[:-2]
        elif len(parts) == 5:
            raise ValueError(
                "重试制品路径必须以 attempts/attempt-NNN 结尾，序号至少为 002"
            )
        if len(base) not in {2, 3, 4} or "attempts" in base:
            raise ValueError(
                "实验制品路径必须为 实验名/任务包名[/模型]/harness 或 实验名/任务包名"
            )
        for part in parts:
            directory_component(part)
    return value


def trial_directory(root: Path, trial_id: str, subdir: str | None = None) -> Path:
    relative = (
        validate_artifact_subdir(subdir)
        if subdir is not None
        else directory_component(trial_id)
    )
    configured_root = root
    root = root.resolve()
    target = root / str(relative)
    # Symlinks are not an alternative directory layout, even within the root.
    current = root
    for part in Path(str(relative)).parts:
        current /= part
        if current.is_symlink():
            raise ValueError("运行目录不能经过符号链接")
    if not target.resolve().is_relative_to(root):
        raise ValueError("运行目录越出了制品根目录")
    return configured_root / str(relative)
