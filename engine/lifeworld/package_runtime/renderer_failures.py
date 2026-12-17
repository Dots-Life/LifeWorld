"""Persistent execution incidents for installed presentation components.

This host state survives HTTP renderer caches and never crosses into a package.
Only failures of renderer code belong here; errors propagated by an App or a
service retain their original owner.
"""

from contextlib import contextmanager
from copy import deepcopy
from functools import wraps

from worldengine_sdk._identifiers import new_identifier
from lifeworld.kernel.component_faults import ComponentUnavailable, validate_history
from .source import PackageExecutionError


def renderer_execution(method):
    @wraps(method)
    def invoke(self, *args, **kwargs):
        with self._failures.execution(self.package):
            return method(self, *args, **kwargs)

    return invoke


class RendererFailures:
    def __init__(self, world):
        self._world = world
        self._records = {}

    @contextmanager
    def execution(self, package):
        identity = package.app_id
        with self._world.kernel._write_lock:
            row = self._records.get(identity)
            if row is not None:
                if row["package_digest"] != package.content_digest:
                    raise ValueError("Renderer package changed during execution")
                if row["failure"] is not None:
                    raise ComponentUnavailable(identity, row["failure"]["incident_id"])
            try:
                yield
            except PackageExecutionError as exc:
                failure = dict(
                    incident_id=new_identifier(),
                    app_id=identity,
                    code=exc.code,
                    message=str(exc),
                    traceback=exc.traceback_text,
                    world_time_sec=self._world.clock.seconds(),
                )
                self._records = {
                    **self._records,
                    identity: {
                        "package_digest": package.content_digest,
                        "failure": failure,
                        "failure_history": [
                            *(row["failure_history"] if row else []),
                            {"incident": deepcopy(failure), "recovered_at_sec": None},
                        ],
                    },
                }
                raise ComponentUnavailable(identity, failure["incident_id"]) from exc

    def retry(self, app_id, incident_id):
        """Trusted recovery only; a browser retry does not erase an incident."""
        with self._world.kernel._write_lock:
            row = self._records.get(app_id)
            if (
                row is None
                or row["failure"] is None
                or (row["failure"]["incident_id"] != incident_id)
            ):
                raise ValueError("Recovery requires the current renderer incident")
            self._records = {
                **self._records,
                app_id: {
                    **row,
                    "failure": None,
                    "failure_history": [
                        *row["failure_history"][:-1],
                        {
                            **row["failure_history"][-1],
                            "recovered_at_sec": self._world.clock.seconds(),
                        },
                    ],
                },
            }

    def histories(self):
        return [
            (identity, deepcopy(row["failure_history"]))
            for identity, row in self._records.items()
        ]

    def signature(self):
        return {
            ("renderer", identity): (
                row["failure"]["incident_id"] if row["failure"] else None,
                len(row["failure_history"]),
            )
            for identity, row in self._records.items()
        }

    def snapshot(self):
        return deepcopy(self._records)

    def restore(self, state):
        if type(state) is not dict:
            raise ValueError("Invalid renderer failure state")
        for identity, row in state.items():
            app = self._world.apps.get(identity)
            package = getattr(app, "_package_manifest", None)
            if (
                package is None
                or not package.client.website_enabled
                or package.client.mode == "static"
                or type(row) is not dict
                or set(row) != {"package_digest", "failure", "failure_history"}
                or row["package_digest"] != package.content_digest
                or not row["failure_history"]
            ):
                raise ValueError("Renderer failure does not match installed package")
            validate_history(
                row["failure_history"],
                row["failure"],
                identity_field="app_id",
                identity=identity,
            )
            now = self._world.clock.seconds()
            if any(
                entry["incident"]["world_time_sec"] > now
                or (entry["recovered_at_sec"] or 0) > now
                for entry in row["failure_history"]
            ):
                raise ValueError("Renderer incident is ahead of the world clock")
        self._records = deepcopy(state)
