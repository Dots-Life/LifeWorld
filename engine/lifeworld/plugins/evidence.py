"""Explicit, versioned package attestations consumed by shared evidence rules.

The issuer comes from the installed runtime identity, never a record's text.
Exporting a record makes only the declared scalar claims available as evidence;
App/Actor observations still use their separately authorized views.
"""

from copy import deepcopy
from urllib.parse import quote

from worldengine_sdk import PluginError


class RecordEvidence:
    name = "plugins"

    def __init__(self, runtime, record_name, declaration):
        self.runtime, self.record_name = runtime, record_name
        self.declaration = deepcopy(declaration)
        self.kind = (
            "package:"
            + quote(runtime.instance_id, safe="")
            + ":"
            + quote(record_name, safe="")
        )
        expected = {
            "subject_field",
            "claims",
            "valid_when",
            "valid_from_field",
            "valid_until_field",
        }
        schema = runtime.record_schemas.get(record_name, {})
        properties = schema.get("properties", {})
        required = set(schema.get("required", []))
        if set(declaration) != expected:
            self.invalid("evidence declaration has unknown or missing fields")
        self.subject = declaration["subject_field"]
        claims, valid_when = declaration["claims"], declaration["valid_when"]
        if (
            not isinstance(claims, list)
            or not claims
            or any(not isinstance(field, str) for field in claims)
            or len(set(claims)) != len(claims)
        ):
            self.invalid("claims must be unique declared scalar fields")
        if not isinstance(valid_when, dict) or not valid_when:
            self.invalid("valid_when must explicitly name the record's valid state")
        if (
            not isinstance(self.subject, str)
            or self.subject not in required
            or properties.get(self.subject, {}).get("type") != "string"
        ):
            self.invalid("subject_field must be a required string")
        self.fields = {}
        for field in claims:
            kind = properties.get(field, {}).get("type")
            if field not in required or kind not in (
                "string",
                "integer",
                "number",
                "boolean",
            ):
                self.invalid("claims must be required scalar fields")
            self.fields[field] = kind
        from lifeworld.authoring.schema import validate_value

        for field, value in valid_when.items():
            if field not in required:
                self.invalid("valid_when must use required fields")
            try:
                validate_value(value, properties[field])
            except ValueError as exc:
                self.invalid(str(exc))
        for key in ("valid_from_field", "valid_until_field"):
            field = declaration[key]
            if (
                not isinstance(field, str)
                or field
                and (
                    field not in required
                    or properties.get(field, {}).get("type") != "integer"
                )
            ):
                self.invalid(
                    "validity bounds must name required world-second integer fields"
                )

    @staticmethod
    def invalid(message):
        raise PluginError("invalid_record_evidence", message)

    def valid(self, data):
        now = self.runtime.world.clock.seconds()
        start, end = (
            self.declaration["valid_from_field"],
            self.declaration["valid_until_field"],
        )
        return (
            all(data[k] == value for k, value in self.declaration["valid_when"].items())
            and (not start or 0 <= data[start] <= now)
            and (not end or now < data[end])
        )

    def read(self, ref, version):
        row = self.runtime.state["records"].get(self.record_name, {}).get(ref)
        if row is None:
            return None
        data = row["evidence_versions"].get(str(version))
        if data is None:
            return None
        return dict(
            subject_ref=data[self.subject],
            issuer_ref=self.runtime._background_actor_id(),
            current_version=row["revision"],
            valid=self.valid(row["data"]) and self.valid(data),
            claims={key: deepcopy(data[key]) for key in self.fields},
        )

    def validate_write(self, prior, data, operation):
        if operation == "delete":
            self.invalid(
                "evidence records retain identity and history; revoke through their declared state"
            )
        if (
            not data[self.subject].strip()
            or prior
            and prior["data"][self.subject] != data[self.subject]
        ):
            self.invalid("an evidence record requires one immutable nonempty subject")
        start, end = (
            self.declaration["valid_from_field"],
            self.declaration["valid_until_field"],
        )
        if (
            start
            and data[start] < 0
            or end
            and data[end] <= (data[start] if start else 0)
        ):
            self.invalid("evidence requires an ordered validity interval")

    def validate_history(self, row):
        from lifeworld.authoring.schema import validate_value

        revision = row["revision"]
        history = row.get("evidence_versions")
        if (
            type(revision) is not int
            or revision < 1
            or not isinstance(history, dict)
            or set(history) != {str(i) for i in range(1, revision + 1)}
            or history[str(revision)] != row["data"]
        ):
            self.invalid(
                "evidence snapshot requires complete matching revision history"
            )
        prior = None
        for index in range(1, revision + 1):
            data = history[str(index)]
            try:
                validate_value(data, self.runtime.record_schemas[self.record_name])
            except ValueError as exc:
                self.invalid(str(exc))
            self.validate_write(prior, data, "update")
            prior = {"data": data}


def compile_record_evidence(runtime):
    return {
        name: RecordEvidence(runtime, name, declaration)
        for name, declaration in runtime.plugin.record_evidence.items()
    }
