"""Long-running applications, reviews, documents, appeals, and deadlines."""

from __future__ import annotations
from copy import deepcopy
from ..core.base_system import BaseSystem
from ..core.business_truth import (
    BusinessLifecycle,
    BusinessProjection,
    BusinessRecordContract,
    reference_field,
    scalar_field,
    BusinessStateEffect,
    command_trigger,
    event_trigger,
)
from ..core.events import CATEGORY_SYSTEM, Event
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest


class CaseManagementSystem(BaseSystem):
    name = "cases"
    business_records = (
        BusinessRecordContract(
            "cases.case",
            "case_id",
            (
                scalar_field("case_id", "scalar.identifier"),
                scalar_field("metadata", "scalar.object"),
                reference_field(
                    "organization_ref", "organizations.organization", optional=True
                ),
                scalar_field("status", "scalar.state"),
                scalar_field("workflow_id", "scalar.identifier"),
            ),
            BusinessLifecycle(
                "status",
                ("approved", "draft", "needs_information", "queued", "under_review"),
                ("draft",),
                ("approved",),
                (
                    BusinessStateEffect(
                        command_trigger("case.create"), "", "draft", False
                    ),
                    BusinessStateEffect(
                        command_trigger("case.submit"), "draft", "queued", False
                    ),
                    BusinessStateEffect(
                        command_trigger("case.submit"), "draft", "under_review", False
                    ),
                    BusinessStateEffect(
                        command_trigger("case.submit"),
                        "needs_information",
                        "queued",
                        False,
                    ),
                    BusinessStateEffect(
                        command_trigger("case.submit"),
                        "needs_information",
                        "under_review",
                        False,
                    ),
                    BusinessStateEffect(
                        event_trigger("CapacityReserved"),
                        "queued",
                        "under_review",
                        False,
                    ),
                    BusinessStateEffect(
                        command_trigger("case.review.complete"),
                        "under_review",
                        "approved",
                        False,
                    ),
                    BusinessStateEffect(
                        command_trigger("case.review.complete"),
                        "under_review",
                        "needs_information",
                        False,
                    ),
                ),
            ),
            (
                BusinessProjection(
                    "case.list",
                    "cases[]",
                    (
                        "case_id",
                        "metadata",
                        "organization_ref",
                        "status",
                        "workflow_id",
                    ),
                ),
            ),
        ),
    )

    def __init__(self, ctx):
        super().__init__(ctx)
        self.workflows = {}
        self.cases = {}

    def register(self):
        for t, h in (
            ("CaseWorkflowRegistered", self._on_workflow),
            ("CaseCreated", self._on_created),
            ("CaseDocumentAttached", self._on_document),
            ("CaseDocumentDetached", self._on_document_detached),
            ("CaseStatusChanged", self._on_status),
            ("CapacityReserved", self._on_capacity_reserved),
        ):
            self.ctx.bus.subscribe(t, h, subscriber_name=self.name, priority=9)
        r = self.ctx.kernel.registry
        r.register_command("case.workflow.register", self._plan_workflow)
        r.register_command("case.create", self._plan_create)
        r.register_command("case.document.attach", self._plan_attach)
        r.register_command("case.document.detach", self._plan_detach)
        r.register_command("case.submit", self._plan_submit)
        r.register_command("case.review.complete", self._plan_review)
        r.register_command("case.appeal", self._plan_appeal)
        r.register_query("case.read", self._query_read)
        r.register_query("case.list", self._query_list)

    def add_workflow(
        self,
        workflow_id,
        name,
        required_documents=None,
        review_seconds=86400,
        review_resource_id="",
        allow_appeal=True,
        submission_modes=None,
        center_place_id="",
        mail_service=None,
        qualification_policy=None,
    ):
        from ..authoring.schema import object_schema, array_schema, validate_value

        policy = deepcopy(qualification_policy or {})
        if policy:
            validate_value(
                policy,
                object_schema(
                    {
                        "kind": {"type": "string", "minLength": 1},
                        "issuers": {
                            **array_schema({"type": "string", "minLength": 1}),
                            "minItems": 1,
                        },
                    },
                    ("kind", "issuers"),
                ),
            )
        self.workflows[workflow_id] = {
            "qualification_policy": policy,
            "workflow_id": workflow_id,
            "name": name,
            "required_documents": list(required_documents or []),
            "review_seconds": max(1, int(review_seconds)),
            "review_resource_id": review_resource_id,
            "allow_appeal": bool(allow_appeal),
            "submission_modes": list(submission_modes or ["in_person"]),
            "center_place_id": str(center_place_id),
            "mail_service": deepcopy(mail_service or {}),
        }

    def _plan_workflow(self, command):
        p = command.payload
        if (
            not str(p.get("workflow_id", "")).strip()
            or not str(p.get("name", "")).strip()
        ):
            raise CommandRejected("invalid_workflow", "workflow_id and name required")
        return CommandPlan(
            {"workflow_id": p["workflow_id"]},
            (
                Event(
                    "CaseWorkflowRegistered", dict(p), command.source, CATEGORY_SYSTEM
                ),
            ),
            changed_refs=(f"case-workflow:{p['workflow_id']}",),
        )

    def _plan_create(self, command):
        p = command.payload
        wid = str(p.get("workflow_id", ""))
        if wid not in self.workflows:
            raise CommandRejected("workflow_not_found", "workflow is unavailable")
        cid = str(p.get("case_id") or f"case-{command.command_id[:12]}")
        if cid in self.cases:
            raise CommandRejected("case_id_conflict", "case identity already exists")
        value = {
            "case_id": cid,
            "workflow_id": wid,
            "subject_ref": str(p.get("subject_ref") or command.actor_ref),
            "owner_ref": command.actor_ref,
            "organization_ref": str(p.get("organization_ref", "")),
            "title": str(p.get("title") or self.workflows[wid]["name"]),
            "metadata": dict(p.get("metadata") or {}),
        }
        return CommandPlan(
            {"status": "draft", "case_id": cid},
            (Event("CaseCreated", value, command.source, CATEGORY_SYSTEM),),
            changed_refs=(f"case:{cid}",),
        )

    def _plan_attach(self, command):
        p = command.payload
        cid = str(p.get("case_id", ""))
        did = str(p.get("document_id", ""))
        case = self.cases.get(cid)
        if (
            not case
            or case["owner_ref"] != command.actor_ref
            or case["status"] not in {"draft", "needs_information", "appeal_draft"}
        ):
            raise CommandRejected("case_unavailable", "case does not accept documents")
        document = self.ctx.get_system("documents").documents.get(did)
        if (
            not document
            or document["owner_ref"] != command.actor_ref
            or not self.ctx.get_system("documents").valid(did)
        ):
            raise CommandRejected("invalid_document", "valid owned document required")
        return CommandPlan(
            {"case_id": cid, "document_id": did, "status": "attached"},
            (
                Event(
                    "CaseDocumentAttached",
                    {
                        "case_id": cid,
                        "document_id": did,
                        "document_type": document["document_type"],
                        "document_version": document["version"],
                        "document_handle": document["document_handle"],
                        "file": deepcopy(document["file"]),
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"case:{cid}",),
        )

    def _plan_detach(self, command):
        p = command.payload
        cid, did = str(p.get("case_id", "")), str(p.get("document_id", ""))
        version = p.get("document_version")
        case = self.cases.get(cid)
        if (
            not case
            or case["owner_ref"] != command.actor_ref
            or case["status"] not in {"draft", "needs_information", "appeal_draft"}
        ):
            raise CommandRejected(
                "case_unavailable",
                "materials can be withdrawn only while this case accepts edits",
            )
        if type(version) is not int or not any(
            row["document_id"] == did and row["document_version"] == version
            for row in case["documents"]
        ):
            raise CommandRejected(
                "case_material_not_found",
                "the specified submitted document version is unavailable",
            )
        value = {"case_id": cid, "document_id": did, "document_version": version}
        return CommandPlan(
            {**value, "status": "detached"},
            (Event("CaseDocumentDetached", value, command.source, CATEGORY_SYSTEM),),
            changed_refs=(f"case:{cid}",),
        )

    def _missing(self, case):
        required = self.workflows[case["workflow_id"]]["required_documents"]
        present = set()
        for attached in case["documents"]:
            fact = self.ctx.get_system("documents").evidence(
                attached["document_id"], attached["document_version"]
            )
            if fact and fact["valid"] and fact["subject_ref"] == case["owner_ref"]:
                present.add(fact["claims"]["document_type"])
        return [kind for kind in required if kind not in present]

    def _review_schedule(self, case, delay, attempt):
        return ScheduleRequest(
            self.ctx.clock.seconds() + delay,
            CommandEnvelope(
                "case.review.complete",
                {"case_id": case["case_id"], "attempt": attempt},
                source="system:cases",
                aggregate_ref=f"case:{case['case_id']}",
            ),
            self.name,
            30,
            f"case-review:{case['case_id']}:{attempt}",
        )

    def _submission(self, command, case):
        workflow = self.workflows[case["workflow_id"]]
        mode = str(command.payload.get("submission_mode", "in_person"))
        if mode not in workflow.get("submission_modes", ["in_person"]):
            raise CommandRejected(
                "invalid_submission_mode", "submission mode is unavailable"
            )
        evidence = str(command.payload.get("submission_evidence_ref", ""))
        accepted_place_id = str(command.payload.get("accepted_place_id", ""))
        if mode == "mail":
            mail = dict(workflow.get("mail_service") or {})
            if not mail.get("enabled", False) or not evidence.startswith("order:"):
                raise CommandRejected(
                    "invalid_mail_submission", "a supported shipment is required"
                )
            order_id = evidence.removeprefix("order:")
            order = self.ctx.get_system("orders").get(order_id)
            fulfillment = self.ctx.get_system("fulfillment").get(order_id)
            if (
                not order
                or order.get("user") != command.actor_ref
                or order.get("channel") != "parcel"
                or order.get("category") != "document_shipment"
            ):
                raise CommandRejected(
                    "invalid_mail_submission",
                    "shipment does not contain owned application documents",
                )
            if not fulfillment or fulfillment.get("status") != "delivered":
                raise CommandRejected(
                    "mail_not_delivered", "shipment has not reached the intake point"
                )
            allowed = {
                str(workflow.get("center_place_id", "")),
                str(mail.get("handoff_place_id", "")),
            }
            allowed.discard("")
            if str(order.get("destination_place_id", "")) not in allowed:
                raise CommandRejected(
                    "invalid_mail_destination",
                    "shipment destination is not an intake point",
                )
            accepted_place_id = str(order["destination_place_id"])
        return mode, evidence, accepted_place_id

    def _plan_submit(self, command):
        cid = str(command.payload.get("case_id", ""))
        case = self.cases.get(cid)
        if (
            not case
            or case["owner_ref"] != command.actor_ref
            or case["status"] not in {"draft", "needs_information", "appeal_draft"}
        ):
            raise CommandRejected("case_unavailable", "case cannot be submitted")
        missing = self._missing(case)
        if missing:
            raise CommandRejected(
                "documents_incomplete", "missing documents: " + ", ".join(missing)
            )
        workflow = self.workflows[case["workflow_id"]]
        delay = workflow["review_seconds"]
        resource = workflow.get("review_resource_id", "")
        capacity = self.ctx.get_system("capacity") if resource else None
        resource_record = capacity.get(resource) if capacity else None
        if resource and not resource_record:
            raise CommandRejected(
                "case_resource_unavailable", "review resource must be configured"
            )
        queued = bool(resource_record)
        attempt = int(case.get("review_attempt", 0)) + 1
        submission_mode, evidence, accepted_place_id = self._submission(command, case)
        status = "queued" if queued else "under_review"
        due = self.ctx.clock.seconds() + delay
        value = dict(
            case_id=cid,
            status=status,
            review_attempt=attempt,
            submission_mode=submission_mode,
            submission_evidence_ref=evidence,
            accepted_place_id=accepted_place_id,
            review_due_sec=None if queued else due,
        )
        events = [Event("CaseStatusChanged", value, command.source, CATEGORY_SYSTEM)]
        if queued:
            events.extend(
                capacity.request_plan(command, resource, f"case:{cid}:{attempt}").events
            )
        return CommandPlan(
            {
                "case_id": cid,
                "status": status,
                "expected_by": self.ctx.clock.iso_at(
                    due
                    + (capacity.estimate_wait_minutes(resource) * 60 if queued else 0)
                ),
            },
            tuple(events),
            () if queued else (self._review_schedule(case, delay, attempt),),
            changed_refs=(f"case:{cid}",),
        )

    def _on_capacity_reserved(self, event):
        request = event.payload["reservation_id"]
        if not request.startswith("case:"):
            return
        cid, attempt = request.removeprefix("case:").rsplit(":", 1)
        case = self.cases.get(cid)
        if (
            not case
            or case["status"] != "queued"
            or str(case["review_attempt"]) != attempt
        ):
            return
        workflow = self.workflows[case["workflow_id"]]
        if event.payload["resource_id"] != workflow["review_resource_id"]:
            raise ValueError("case capacity grant references another resource")
        due = self.ctx.clock.seconds() + workflow["review_seconds"]
        self._publish(
            Event(
                "CaseStatusChanged",
                dict(
                    case_id=cid,
                    status="under_review",
                    review_attempt=int(attempt),
                    review_due_sec=due,
                ),
                "system:cases",
                CATEGORY_SYSTEM,
            )
        )
        self.ctx.kernel.scheduler.schedule(
            self._review_schedule(case, workflow["review_seconds"], int(attempt))
        )

    def _plan_review(self, command):
        cid = str(command.payload.get("case_id", ""))
        case = self.cases.get(cid)
        if not case or case["status"] != "under_review":
            raise CommandRejected("case_unavailable", "case is not under review")
        workflow = self.workflows[case["workflow_id"]]
        if self.ctx.clock.seconds() < case["review_due_sec"]:
            raise CommandRejected(
                "case_review_not_due", "review duration has not elapsed"
            )
        if command.payload.get("attempt", 1) != case["review_attempt"]:
            raise CommandRejected("case_stale_review", "review attempt was superseded")
        status = "needs_information" if self._missing(case) else "approved"
        policy = workflow["qualification_policy"]
        if policy and not self.ctx.get_system("identity").qualifies(
            case["subject_ref"], policy["kind"], policy["issuers"]
        ):
            status = "needs_information"
        events = [
            Event(
                "CaseStatusChanged",
                {
                    "case_id": cid,
                    "status": status,
                    "review_attempt": command.payload.get("attempt", 1),
                },
                command.source,
                CATEGORY_SYSTEM,
            )
        ]
        resource = workflow.get("review_resource_id", "")
        if resource:
            events.append(
                self.ctx.get_system("capacity").release_request(
                    resource, f"case:{cid}:{case['review_attempt']}", command.source
                )
            )
        return CommandPlan(
            {"case_id": cid, "status": status},
            tuple(events),
            changed_refs=(f"case:{cid}",),
        )

    def _plan_appeal(self, command):
        cid = str(command.payload.get("case_id", ""))
        case = self.cases.get(cid)
        if (
            not case
            or case["owner_ref"] != command.actor_ref
            or case["status"] != "rejected"
            or not self.workflows[case["workflow_id"]]["allow_appeal"]
        ):
            raise CommandRejected("appeal_unavailable", "case cannot be appealed")
        return CommandPlan(
            {"case_id": cid, "status": "appeal_draft"},
            (
                Event(
                    "CaseStatusChanged",
                    {
                        "case_id": cid,
                        "status": "appeal_draft",
                        "reason": str(command.payload.get("reason", "")),
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"case:{cid}",),
        )

    def _on_workflow(self, event):
        p = event.payload
        self.add_workflow(
            p["workflow_id"],
            p["name"],
            p.get("required_documents"),
            p.get("review_seconds", 86400),
            p.get("review_resource_id", ""),
            p.get("allow_appeal", True),
            p.get("submission_modes"),
            p.get("center_place_id", ""),
            p.get("mail_service"),
            p.get("qualification_policy"),
        )

    def _on_created(self, event):
        self.cases[event.payload["case_id"]] = {
            **deepcopy(event.payload),
            "status": "draft",
            "documents": [],
            "history": [{"status": "draft", "at": self.ctx.clock.iso()}],
            "review_attempt": 0,
        }

    def _on_document(self, event):
        self.cases[event.payload["case_id"]]["documents"].append(
            {
                "document_id": event.payload["document_id"],
                "document_type": event.payload["document_type"],
                "document_version": event.payload["document_version"],
                "document_handle": event.payload["document_handle"],
                "file": deepcopy(event.payload["file"]),
                "attached_at": self.ctx.clock.iso(),
            }
        )

    def _on_document_detached(self, event):
        p = event.payload
        case = self.cases[p["case_id"]]
        case["documents"] = [
            row
            for row in case["documents"]
            if not (
                row["document_id"] == p["document_id"]
                and row["document_version"] == p["document_version"]
            )
        ]
        case["history"].append(
            {
                "status": case["status"],
                "action": "material_detached",
                "document_id": p["document_id"],
                "document_version": p["document_version"],
                "at": self.ctx.clock.iso(),
            }
        )

    def _on_status(self, event):
        case = self.cases[event.payload["case_id"]]
        case["status"] = event.payload["status"]
        if "review_due_sec" in event.payload:
            case["review_due_sec"] = event.payload["review_due_sec"]
        case["review_attempt"] = int(
            event.payload.get("review_attempt", case.get("review_attempt", 0))
        )
        if event.payload.get("submission_mode"):
            case["submission_mode"] = event.payload["submission_mode"]
            case["submission_evidence_ref"] = event.payload.get(
                "submission_evidence_ref", ""
            )
            case["accepted_place_id"] = event.payload.get("accepted_place_id", "")
        case["history"].append(
            {
                "status": case["status"],
                "at": self.ctx.clock.iso(),
                "reason": event.payload.get("reason", ""),
                "submission_mode": event.payload.get("submission_mode", ""),
                "submission_evidence_ref": event.payload.get(
                    "submission_evidence_ref", ""
                ),
            }
        )

    def _query_read(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        case = self.cases.get(str(payload.get("case_id", "")))
        return {
            "case": deepcopy(case) if case and case["owner_ref"] == actor_ref else None
        }

    def _query_list(self, payload, actor_ref, resource_ref, constraints):
        del payload, resource_ref, constraints
        return {
            "cases": [
                deepcopy(v) for v in self.cases.values() if v["owner_ref"] == actor_ref
            ]
        }

    def snapshot(self):
        return {"workflows": self.workflows, "cases": self.cases}

    def restore(self, state):
        self.workflows = deepcopy(state.get("workflows", {}))
        self.cases = deepcopy(state.get("cases", {}))
