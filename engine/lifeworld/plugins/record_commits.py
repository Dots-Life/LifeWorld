"""Derive provider records from committed host events for audit and recovery."""

from copy import deepcopy

from worldengine_sdk import PluginError
from lifeworld.authoring.schema import validate_value


def write_origin(context):
    transaction = context._transaction
    return {
        "instance_id": context.instance_id,
        "commit_id": transaction.commit_id,
        "commit_seq": transaction.commit_seq,
        "world_sec": context.now_sec,
        "actor_id": context.actor_id,
        "app_id": context.app_id,
        "caller_instance_id": context.caller_instance_id,
    }


class CommittedRecords:
    """Incremental index of a journal prefix; not another writable data owner."""

    def __init__(self, world):
        self.world = world
        self.position = -1
        self.records = {}
        self.initializations = {}

    def refresh(self):
        if self.world.bus.in_transaction:
            raise PluginError(
                "uncommitted_record_projection", "Audit requires a committed boundary"
            )
        store = self.world.kernel.event_store
        if store.position < self.position:
            raise PluginError(
                "record_journal_rewound",
                "Record audit index requires explicit restoration",
            )
        for commit in store.tail(self.position):
            for event in commit["events"]:
                if event["type"] != "PluginStateUpdated":
                    continue
                instance_id = event["payload"]["instance_id"]
                if (
                    event["source"] != "system:plugins"
                    or event["aggregate_ref"] != "plugin:" + instance_id
                ):
                    raise PluginError(
                        "record_source_invalid", "Record event has a different provider"
                    )
                tables = self.records.setdefault(instance_id, {})
                initialization = self.initializations.setdefault(
                    instance_id, {"initialized": False, "receipts": {}}
                )
                for change in event["payload"]["changes"]:
                    path = change["path"]
                    if path == ["initialized"]:
                        initialization["initialized"] = change["value"]
                    elif len(path) == 2 and path[0] == "initial_fact_receipts":
                        initialization["receipts"][path[1]] = deepcopy(change["value"])
                    if path[0] != "records":
                        continue
                    if len(path) not in {2, 3}:
                        raise PluginError(
                            "record_source_invalid", "Invalid committed record path"
                        )
                    table = path[1]
                    if len(path) == 2:
                        if change["operation"] != "set" or table in tables:
                            raise PluginError(
                                "record_source_invalid",
                                "Record collections must be created once",
                            )
                        values = change["value"]
                    else:
                        if change["operation"] == "delete":
                            del tables[table][path[2]]
                            continue
                        values = {path[2]: change["value"]}
                    for key, row in values.items():
                        origin = row.get("origin")
                        if (
                            type(origin) is not dict
                            or set(origin)
                            != {
                                "instance_id",
                                "commit_id",
                                "commit_seq",
                                "world_sec",
                                "actor_id",
                                "app_id",
                                "caller_instance_id",
                            }
                            or any(
                                origin.get(field) != value
                                for field, value in {
                                    "instance_id": instance_id,
                                    "commit_id": commit["commit_id"],
                                    "commit_seq": commit["commit_seq"],
                                    "world_sec": commit["world_sec"],
                                }.items()
                            )
                        ):
                            raise PluginError(
                                "record_source_invalid",
                                "Record source does not match its commit",
                            )
                        tables.setdefault(table, {})[key] = deepcopy(row)
            self.position = commit["commit_seq"]

    def validate(self, runtime, records, record_type=None):
        self.refresh()
        expected = self.records.get(runtime.instance_id, {})
        if record_type is not None:
            records = (
                {record_type: records[record_type]} if record_type in records else {}
            )
            expected = (
                {record_type: expected[record_type]} if record_type in expected else {}
            )
        if records != expected:
            raise PluginError(
                "record_commit_mismatch",
                "Provider records differ from their committed source",
            )
        for name, rows in records.items():
            if name not in runtime.record_schemas or type(rows) is not dict:
                raise PluginError(
                    "record_schema_mismatch", "Provider record type is not declared"
                )
            for key, row in rows.items():
                if (
                    type(key) is not str
                    or not key
                    or type(row["revision"]) is not int
                    or row["revision"] < 1
                ):
                    raise PluginError(
                        "record_identity_invalid", "Invalid committed record identity"
                    )
                validate_value(
                    row["data"],
                    runtime.record_schemas[name],
                    path=f"records/{name}/{key}",
                )

    def validate_initialization(self, runtime, state):
        self.refresh()
        expected = self.initializations.get(
            runtime.instance_id, {"initialized": False, "receipts": {}}
        )
        if state["initial_fact_receipts"] != expected["receipts"] or (
            runtime.plugin.initializer is not None
            and state["initialized"] != expected["initialized"]
        ):
            raise PluginError(
                "initialization_commit_mismatch",
                "Initialization differs from its committed source",
            )


def validate_committed(runtime, *, records=None, record_type=None):
    index = runtime.host.record_commits
    index.validate(
        runtime,
        runtime.state["records"] if records is None else records,
        record_type,
    )
