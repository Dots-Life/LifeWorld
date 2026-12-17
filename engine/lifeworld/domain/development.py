"""Bounded personal models with elapsed effort, durable measurement and release.

Models are authored content. The engine does not treat competence as a clinical
record, attendance as learning, or a measured score as an issued credential.
"""

from copy import deepcopy
import json
import math

from ..core.base_system import BaseSystem
from ..core.development_contracts import DEVELOPMENT_EVENTS
from ..core.events import Event
from ..core.rng import _to_tuples
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest
from .development_records import ACTIVITY, MEASUREMENT, ASSESSMENT


class DevelopmentSystem(BaseSystem):
    name = "development"
    business_records = (ACTIVITY, MEASUREMENT, ASSESSMENT)

    def __init__(self, ctx):
        super().__init__(ctx)
        self.models, self.profiles, self.activities = {}, {}, {}
        self.measurements, self.assessments = {}, {}
        self.random_state = {}
        self.active_activities = {}

    def register(self):
        registry = self.ctx.kernel.registry
        for suffix, planner in (
            ("model.define", self.define_model),
            ("profile.enroll", self.enroll),
            ("activity.start", self.start),
            ("activity.cancel", self.cancel),
            ("activity.finish", self.finish),
            ("measure", self.measure),
            ("assessment.prepare", self.prepare),
            ("assessment.publish", self.publish),
            ("assessment.revoke", self.revoke),
        ):
            registry.register_command("development." + suffix, planner)
        for suffix, reader in (
            ("model.read", self.read_model),
            ("activity.read", self.read_activity),
            ("measurement.read", self.read_measurement),
            ("assessment.read", self.read_assessment),
            ("assessment.list", self.list_assessments),
        ):
            registry.register_query("development." + suffix, reader)
        for event in DEVELOPMENT_EVENTS:
            self.ctx.bus.subscribe(
                event, self.reduce, subscriber_name=self.name, priority=5
            )
        registry.register_invariant("personal_development", self.check)
        registry.evidence.register(
            "assessment",
            self.evidence,
            fields=dict(
                model_id="string",
                score="number",
                unit="string",
                passed="boolean",
                status="string",
            ),
        )

    def validate(self, command):
        from ..authoring.contracts import capability

        try:
            capability(command.kind, kind="command").validate_input(command.payload)
        except ValueError as exc:
            raise CommandRejected("invalid_development", str(exc)) from exc

    def known(self, table, key):
        if key not in table:
            raise CommandRejected(
                "development_not_found", "known personal model or record required"
            )
        return table[key]

    def unused(self, table, key):
        if key in table:
            raise CommandRejected(
                "development_exists", "record identity cannot be reused"
            )

    def event(self, name, **payload):
        return Event(name, deepcopy(payload), "system:development")

    @staticmethod
    def profile_key(model, subject):
        return json.dumps([model, subject], ensure_ascii=False)

    def rng(self, subject_ref):
        return self.ctx.rng.stream("development:" + subject_ref)

    def rng_snapshot(self, subject_ref):
        return json.loads(json.dumps(self.rng(subject_ref).getstate()))

    def define_model(self, command):
        self.validate(command)
        p = command.payload
        self.unused(self.models, p["model_id"])
        if command.actor_ref != p["owner_ref"] or not command.actor_ref:
            raise CommandRejected(
                "development_forbidden", "actual model issuer must declare its rules"
            )
        if (
            not p["minimum"] < p["maximum"]
            or not p["minimum"] <= p["baseline"] <= p["maximum"]
            or not p["minimum"] <= p["pass_threshold"] <= p["maximum"]
        ):
            raise CommandRejected(
                "invalid_development",
                "ordered finite bounds, baseline and assessment threshold required",
            )
        numeric = (
            "minimum",
            "maximum",
            "baseline",
            "decay_per_day",
            "measurement_error",
            "measurement_bias",
            "pass_threshold",
        )
        if any(abs(p[key]) > 1e12 for key in numeric) or any(
            abs(row["gain_per_hour"]) > 1e12 for row in p["activities"]
        ):
            raise CommandRejected(
                "invalid_development",
                "model magnitudes must stay within the declared numeric range of 1e12",
            )
        activities = p["activities"]
        if (
            not activities
            or len({row["kind"] for row in activities}) != len(activities)
            or any(
                row["min_duration_sec"] > row["max_duration_sec"] for row in activities
            )
        ):
            raise CommandRejected(
                "invalid_development",
                "unique activity rules with feasible elapsed durations required",
            )
        return CommandPlan(
            dict(model_id=p["model_id"]),
            (self.event("DevelopmentModelDefined", model=p),),
            changed_refs=("development-model:" + p["model_id"],),
        )

    def enroll(self, command):
        self.validate(command)
        model = self.known(self.models, command.payload["model_id"])
        subject = self.ctx.get_system("identity").subject(command.actor_ref)
        if not subject or not subject["active"]:
            raise CommandRejected(
                "development_forbidden",
                "an active personal identity must enroll itself",
            )
        key = self.profile_key(model["model_id"], command.actor_ref)
        self.unused(self.profiles, key)
        row = dict(
            model_id=model["model_id"],
            subject_ref=command.actor_ref,
            value=model["baseline"],
            at_sec=self.ctx.clock.seconds(),
            revision=1,
        )
        return CommandPlan(
            dict(model_id=model["model_id"], subject_ref=command.actor_ref),
            (self.event("DevelopmentProfileEnrolled", profile=row),),
            changed_refs=("development-profile:" + key,),
        )

    def start(self, command):
        self.validate(command)
        p = command.payload
        self.unused(self.activities, p["activity_id"])
        if command.actor_ref in self.active_activities:
            raise CommandRejected(
                "development_state", "an earlier personal activity has not ended"
            )
        if not p["model_ids"] or len(set(p["model_ids"])) != len(p["model_ids"]):
            raise CommandRejected(
                "invalid_development",
                "a nonempty unique list of enrolled models is required",
            )
        rules = {}
        for model_id in p["model_ids"]:
            model = self.known(self.models, model_id)
            self.known(self.profiles, self.profile_key(model_id, command.actor_ref))
            rule = next(
                (row for row in model["activities"] if row["kind"] == p["kind"]), None
            )
            if (
                not rule
                or not rule["min_duration_sec"]
                <= p["duration_sec"]
                <= rule["max_duration_sec"]
            ):
                raise CommandRejected(
                    "invalid_development",
                    "activity duration is outside the declared model rules",
                )
            rules[model_id] = rule
        now = self.ctx.clock.seconds()
        end = now + p["duration_sec"]
        window = self.ctx.get_system("resources").person_time_plan(
            command, command.actor_ref, "development:" + p["activity_id"], now, end
        )
        rates = {
            key: rule["gain_per_hour"]
            / 3600
            * self.rng(command.actor_ref).uniform(
                1 - rule["variability"], 1 + rule["variability"]
            )
            for key, rule in rules.items()
        }
        row = dict(
            activity_id=p["activity_id"],
            model_ids=list(p["model_ids"]),
            kind=p["kind"],
            subject_ref=command.actor_ref,
            started_at_sec=now,
            expected_end_sec=end,
            actual_end_sec=None,
            status="in_progress",
            rates=rates,
        )
        event = self.event(
            "DevelopmentActivityStarted",
            activity=row,
            rng_subject=command.actor_ref,
            rng_state=self.rng_snapshot(command.actor_ref),
        )
        schedule = ScheduleRequest(
            end,
            CommandEnvelope(
                "development.activity.finish",
                dict(activity_id=p["activity_id"]),
                source="system:development",
            ),
            self.name,
            12,
            "development-finish:" + p["activity_id"],
        )
        return CommandPlan(
            dict(activity_id=p["activity_id"], status="in_progress"),
            (*window.events, event),
            (schedule,),
            changed_refs=(*window.changed_refs, "activity:" + p["activity_id"]),
        )

    def _evolve(self, model, value, seconds, rate=0):
        k = model["decay_per_day"] / 86400
        if k:
            weight = -math.expm1(-k * seconds)
            value += (model["baseline"] - value) * weight + rate / k * weight
        else:
            value += rate * seconds
        return max(model["minimum"], min(model["maximum"], value))

    def _at(self, profile, now):
        model = self.models[profile["model_id"]]
        cursor, value = profile["at_sec"], profile["value"]
        active = self.activities.get(self.active_activities.get(profile["subject_ref"]))
        if active and model["model_id"] not in active["model_ids"]:
            active = None
        if active:
            left, right = (
                max(cursor, active["started_at_sec"]),
                min(now, active["expected_end_sec"]),
            )
            if left > cursor:
                value = self._evolve(model, value, left - cursor)
                cursor = left
            if right > cursor:
                value = self._evolve(
                    model, value, right - cursor, active["rates"][model["model_id"]]
                )
                cursor = right
        if now > cursor:
            value = self._evolve(model, value, now - cursor)
        return {
            **deepcopy(profile),
            "value": value,
            "at_sec": now,
            "revision": profile["revision"] + 1,
        }

    def _finish(self, command, row, status):
        now = self.ctx.clock.seconds()
        updates = [
            self._at(self.profiles[self.profile_key(model, row["subject_ref"])], now)
            for model in row["model_ids"]
        ]
        released = self.ctx.get_system("resources").release_person_time_plan(
            command, "development:" + row["activity_id"]
        )
        return CommandPlan(
            dict(activity_id=row["activity_id"], status=status),
            (
                *released.events,
                self.event(
                    "DevelopmentActivityFinished",
                    activity_id=row["activity_id"],
                    subject_ref=row["subject_ref"],
                    status=status,
                    at_sec=now,
                    updates=updates,
                    rng_subject=row["subject_ref"],
                    rng_state=self.rng_snapshot(row["subject_ref"]),
                ),
            ),
            changed_refs=(*released.changed_refs, "activity:" + row["activity_id"]),
        )

    def finish(self, command):
        row = self.known(self.activities, command.payload["activity_id"])
        if (
            row["status"] != "in_progress"
            or self.ctx.clock.seconds() < row["expected_end_sec"]
        ):
            return CommandPlan()
        return self._finish(command, row, "completed")

    def cancel(self, command):
        self.validate(command)
        row = self.known(self.activities, command.payload["activity_id"])
        if row["subject_ref"] != command.actor_ref:
            raise CommandRejected(
                "development_forbidden", "only the participant can end this activity"
            )
        if row["status"] != "in_progress":
            raise CommandRejected(
                "development_state", "only an active activity may end early"
            )
        return self._finish(command, row, "cancelled")

    def measure(self, command):
        self.validate(command)
        p = command.payload
        self.unused(self.measurements, p["measurement_id"])
        model = self.known(self.models, p["model_id"])
        profile = self.known(
            self.profiles, self.profile_key(p["model_id"], p["subject_ref"])
        )
        if command.actor_ref == p["subject_ref"]:
            if not model["self_measurement"]:
                raise CommandRejected(
                    "development_forbidden",
                    "this model requires an issuer's measurement",
                )
        elif command.actor_ref != model["owner_ref"] or not self.ctx.get_system(
            "authority"
        ).allows(
            command.actor_ref,
            "development.measure",
            "identity:" + p["subject_ref"],
            principal_ref=p["subject_ref"],
        ):
            raise CommandRejected(
                "development_consent_required",
                "subject must authorize the actual measuring issuer",
            )
        profile = self._at(profile, self.ctx.clock.seconds())
        value = (
            profile["value"]
            + model["measurement_bias"]
            + self.rng(p["subject_ref"]).uniform(
                -model["measurement_error"], model["measurement_error"]
            )
        )
        row = dict(
            measurement_id=p["measurement_id"],
            model_id=p["model_id"],
            subject_ref=p["subject_ref"],
            issuer_ref=command.actor_ref,
            value=value,
            unit=model["unit"],
            taken_at_sec=self.ctx.clock.seconds(),
            profile_revision=profile["revision"],
        )
        return CommandPlan(
            dict(measurement_id=p["measurement_id"]),
            (
                self.event(
                    "DevelopmentMeasurementTaken",
                    measurement=row,
                    profile=profile,
                    rng_subject=p["subject_ref"],
                    rng_state=self.rng_snapshot(p["subject_ref"]),
                ),
            ),
            changed_refs=("measurement:" + p["measurement_id"],),
        )

    def prepare(self, command):
        self.validate(command)
        p = command.payload
        self.unused(self.assessments, p["assessment_id"])
        measured = self.known(self.measurements, p["measurement_id"])
        model = self.models[measured["model_id"]]
        if (
            command.actor_ref != model["owner_ref"]
            or measured["issuer_ref"] != model["owner_ref"]
        ):
            raise CommandRejected(
                "development_forbidden",
                "official assessment requires the model issuer's real measurement",
            )
        valid_until = measured["taken_at_sec"] + model["evidence_valid_sec"]
        if self.ctx.clock.seconds() >= valid_until:
            raise CommandRejected(
                "development_state", "measurement is too old for assessment"
            )
        passed = (
            measured["value"] >= model["pass_threshold"]
            if model["higher_is_better"]
            else measured["value"] <= model["pass_threshold"]
        )
        row = dict(
            assessment_id=p["assessment_id"],
            measurement_id=p["measurement_id"],
            model_id=model["model_id"],
            subject_ref=measured["subject_ref"],
            issuer_ref=command.actor_ref,
            score=measured["value"],
            unit=model["unit"],
            passed=passed,
            status="prepared",
            prepared_at_sec=self.ctx.clock.seconds(),
            published_at_sec=None,
            valid_until_sec=valid_until,
            history=[],
        )
        return CommandPlan(
            dict(assessment_id=p["assessment_id"], status="prepared"),
            (self.event("DevelopmentAssessmentPrepared", assessment=row),),
            changed_refs=("assessment:" + p["assessment_id"],),
        )

    def _assessment_change(self, command, kind, status):
        self.validate(command)
        row = self.known(self.assessments, command.payload["assessment_id"])
        if command.actor_ref != row["issuer_ref"]:
            raise CommandRejected(
                "development_forbidden",
                "only the assessing issuer can release or revoke",
            )
        expected = "prepared" if status == "published" else "published"
        if (
            row["status"] != expected
            or status == "published"
            and self.ctx.clock.seconds() >= row["valid_until_sec"]
        ):
            raise CommandRejected(
                "development_state", "assessment cannot make this transition"
            )
        payload = {
            key: row[key] for key in ("assessment_id", "subject_ref", "issuer_ref")
        }
        if status == "revoked":
            payload["reason"] = command.payload["reason"]
        return CommandPlan(
            dict(assessment_id=row["assessment_id"], status=status),
            (self.event(kind, **payload, at_sec=self.ctx.clock.seconds()),),
            changed_refs=("assessment:" + row["assessment_id"],),
        )

    def publish(self, command):
        return self._assessment_change(
            command, "DevelopmentAssessmentPublished", "published"
        )

    def revoke(self, command):
        return self._assessment_change(
            command, "DevelopmentAssessmentRevoked", "revoked"
        )

    def read_model(self, payload, actor_ref, resource_ref, constraints):
        return {"model": deepcopy(self.models.get(payload["model_id"]))}

    def read_activity(self, payload, actor_ref, resource_ref, constraints):
        row = self.activities.get(payload["activity_id"])
        return {
            "activity": {k: deepcopy(v) for k, v in row.items() if k != "rates"}
            if row and row["subject_ref"] == actor_ref
            else None
        }

    def read_measurement(self, payload, actor_ref, resource_ref, constraints):
        row = self.measurements.get(payload["measurement_id"])
        return {
            "measurement": deepcopy(row)
            if row and actor_ref in (row["subject_ref"], row["issuer_ref"])
            else None
        }

    def read_assessment(self, payload, actor_ref, resource_ref, constraints):
        row = self.assessments.get(payload["assessment_id"])
        allowed = row and (
            actor_ref == row["issuer_ref"]
            or actor_ref == row["subject_ref"]
            and row["status"] != "prepared"
        )
        return {"assessment": deepcopy(row) if allowed else None}

    def list_assessments(self, payload, actor_ref, resource_ref, constraints):
        return {
            "assessments": [
                row
                for key in sorted(self.assessments)
                if (
                    row := self.read_assessment(
                        {"assessment_id": key}, actor_ref, resource_ref, constraints
                    )["assessment"]
                )
                is not None
            ]
        }

    def evidence(self, ref, version):
        row = self.assessments.get(ref)
        if not row or version != 1:
            return None
        return dict(
            subject_ref=row["subject_ref"],
            issuer_ref=row["issuer_ref"],
            current_version=1,
            valid=row["status"] == "published"
            and self.ctx.clock.seconds() < row["valid_until_sec"],
            claims={
                key: row[key]
                for key in ("model_id", "score", "unit", "passed", "status")
            },
        )

    def reduce(self, event):
        p, name = event.payload, event.type
        if "rng_state" in p:
            self.random_state[p["rng_subject"]] = deepcopy(p["rng_state"])
            self.rng(p["rng_subject"]).setstate(_to_tuples(p["rng_state"]))
        if name == "DevelopmentModelDefined":
            self.models[p["model"]["model_id"]] = deepcopy(p["model"])
        elif name == "DevelopmentProfileEnrolled":
            row = deepcopy(p["profile"])
            self.profiles[self.profile_key(row["model_id"], row["subject_ref"])] = row
        elif name == "DevelopmentActivityStarted":
            self.activities[p["activity"]["activity_id"]] = deepcopy(p["activity"])
            self.active_activities[p["activity"]["subject_ref"]] = p["activity"][
                "activity_id"
            ]
        elif name == "DevelopmentActivityFinished":
            row = dict(self.activities[p["activity_id"]])
            self.activities[p["activity_id"]] = row
            if row["status"] != "in_progress" or row["subject_ref"] != p["subject_ref"]:
                raise ValueError("activity completion differs from its owner or state")
            row.update(status=p["status"], actual_end_sec=p["at_sec"])
            self.active_activities.pop(row["subject_ref"])
            for profile in p["updates"]:
                self.profiles[
                    self.profile_key(profile["model_id"], profile["subject_ref"])
                ] = deepcopy(profile)
        elif name == "DevelopmentMeasurementTaken":
            row = p["measurement"]
            self.measurements[row["measurement_id"]] = deepcopy(row)
            self.profiles[self.profile_key(row["model_id"], row["subject_ref"])] = (
                deepcopy(p["profile"])
            )
        elif name == "DevelopmentAssessmentPrepared":
            self.assessments[p["assessment"]["assessment_id"]] = deepcopy(
                p["assessment"]
            )
        else:
            row = deepcopy(self.assessments[p["assessment_id"]])
            self.assessments[p["assessment_id"]] = row
            if (row["subject_ref"], row["issuer_ref"]) != (
                p["subject_ref"],
                p["issuer_ref"],
            ):
                raise ValueError("assessment release identities differ")
            row["status"] = (
                "published" if name == "DevelopmentAssessmentPublished" else "revoked"
            )
            if row["status"] == "published":
                row["published_at_sec"] = p["at_sec"]
            row["history"].append(dict(kind=name, **deepcopy(p)))

    def check(self):
        for row in self.profiles.values():
            model = self.models[row["model_id"]]
            if (
                not math.isfinite(row["value"])
                or not model["minimum"] <= row["value"] <= model["maximum"]
            ):
                raise ValueError("latent personal state exceeds declared bounds")
        resources = self.ctx.get_system("resources")
        for row in self.activities.values():
            window = resources.hold_record("development:" + row["activity_id"])
            if not window or (window["status"] == "held") != (
                row["status"] == "in_progress"
            ):
                raise ValueError("actual effort and person-time occupancy disagree")



    def snapshot(self):
        return deepcopy(
            {
                key: getattr(self, key)
                for key in (
                    "models",
                    "profiles",
                    "activities",
                    "measurements",
                    "assessments",
                    "random_state",
                )
            }
        )

    def restore(self, state):
        required = {
            "models",
            "profiles",
            "activities",
            "measurements",
            "assessments",
            "random_state",
        }
        if type(state) is not dict or set(state) != required:
            raise ValueError("current personal development snapshot required")
        for key in required:
            setattr(self, key, deepcopy(state[key]))

        self.active_activities = {
            row["subject_ref"]: key
            for key, row in self.activities.items()
            if row["status"] == "in_progress"
        }
