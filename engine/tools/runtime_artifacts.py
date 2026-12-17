"""Bind the saved Task's exact private dataset snapshots for author checks."""

from contextlib import contextmanager
import json
import os
from pathlib import Path


@contextmanager
def sealed_datasets(engine_dir):
    engine_dir = Path(engine_dir).resolve()
    output = engine_dir.parents[2]
    report = json.loads((output / "report.json").read_text())
    projection = json.loads((engine_dir / "task.json").read_text())
    declared = report["environment_kwargs"]["engine_dataset_bindings"]
    expected = {row["ref"] for row in projection["data_plan"]["datasets"]}
    if set(declared) != expected:
        raise ValueError("Saved dataset bindings do not match the Task lock")
    bindings = {}
    for reference, row in declared.items():
        path = Path(row["controller_path"]).resolve()
        if not path.is_relative_to(output) or not path.is_dir():
            raise ValueError("Dataset snapshot is missing or outside the saved Task")
        bindings[reference] = str(path)
    key = "LIFEWORLD_DATASET_BINDINGS"
    previous = os.environ.get(key)
    os.environ[key] = json.dumps(bindings)
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = previous
