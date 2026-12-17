"""Controlled MailHub LLM NPC compilation, projection isolation, and reply delivery."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
from uuid import uuid4

import pytest

from lifeworld.actors import ActorRuntime
from lifeworld.actors.participant_tools import tool_name
from lifeworld.apps.package_schema import AppPackageError
from lifeworld.core.world import World
from lifeworld.domain.temporal import TemporalSystem
from lifeworld.plugins.runtime import install_plugin
from lifeworld.task_package.compiler import _resolve_actors
from lifeworld.task_package.content_packages import LoadedContentPackage
from tests.participant_fixture import call, finished
from tests.test_actor_availability import drain
from worldengine_sdk import Plugin


def _obj(properties, required=None):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties) if required is None else required,
        "additionalProperties": False,
    }


def _recipient_ref(email: str) -> str:
    return (
        "mailhub_addr:"
        + hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()[:24]
    )


def _build_mailhub_fixture_plugin() -> Plugin:
    """Minimal MailHub-compatible plugin exercising the exact controlled NPC contracts."""
    plugin = Plugin()
    str_s = {"type": "string"}
    email_s = _obj(
        {
            "id": str_s,
            "threadId": str_s,
            "from_email": str_s,
            "to_emails": {"type": "array", "items": str_s},
            "subject": str_s,
            "body": str_s,
            "folder": str_s,
        }
    )
    plugin.record("messages", _obj({"owner": str_s, "email": email_s}))
    plugin.event(
        "MailhubMessageSent",
        _obj(
            {
                "owner": str_s,
                "message_id": str_s,
                "thread_id": str_s,
                "from_email": str_s,
                "from_name": str_s,
                "to_emails": {"type": "array", "items": str_s},
                "recipient_refs": {"type": "array", "items": str_s},
                "subject": str_s,
                "body": str_s,
                "timestamp": str_s,
            }
        ),
        projectable=True,
        audience={
            "classification": "confidential",
            "public": False,
            "subject_fields": ("recipient_refs",),
            "purpose": "mailhub-correspondent-delivery",
        },
    )

    @plugin.command(
        "mailhub.send_mail",
        input_schema=_obj({"to": str_s, "subject": str_s, "body": str_s}),
        output_schema=_obj({"message_id": str_s, "thread_id": str_s}),
    )
    def send_mail(ctx, request):
        owner = ctx.actor_id
        to_email = request.payload["to"].strip().lower()
        with ctx.transaction() as tx:
            msg_id = ctx.new_id("message")
            thread_id = f"thread-{msg_id}"
            record = {
                "id": msg_id,
                "threadId": thread_id,
                "from_email": f"{owner}@example.com",
                "to_emails": [to_email],
                "subject": request.payload["subject"],
                "body": request.payload["body"],
                "folder": "sent",
            }
            tx.records.insert("messages", msg_id, {"owner": owner, "email": record})
            tx.emit(
                "MailhubMessageSent",
                {
                    "owner": owner,
                    "message_id": msg_id,
                    "thread_id": thread_id,
                    "from_email": record["from_email"],
                    "from_name": owner,
                    "to_emails": [to_email],
                    "recipient_refs": [_recipient_ref(to_email)],
                    "subject": record["subject"],
                    "body": record["body"],
                    "timestamp": ctx.query("temporal.now.read", {})["now"],
                },
            )
            return tx.finish({"message_id": msg_id, "thread_id": thread_id})

    @plugin.view(
        "mailhub.read_npc_correspondence",
        source_name="MailHub correspondence",
        input_schema=_obj(
            {
                "owner": str_s,
                "npc_email": str_s,
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
            ["owner", "npc_email"],
        ),
        output_schema=_obj(
            {"emails": {"type": "array", "items": email_s}, "count": {"type": "integer"}}
        ),
        observation={"ttl_sec": 0},
    )
    def read_npc_correspondence(ctx, request):
        owner = request.payload["owner"]
        npc_email = request.payload["npc_email"].strip().lower()
        limit = request.payload.get("limit", 20)
        rows = ctx.records.list("messages", where={"owner": owner}, offset=0, limit=100)
        matched = [
            row.data["email"]
            for row in rows
            if row.data["email"]["from_email"].lower() == npc_email
            or npc_email in [e.lower() for e in row.data["email"]["to_emails"]]
        ][:limit]
        return {"emails": matched, "count": len(matched)}

    @plugin.command(
        "mailhub.deliver_npc_reply",
        input_schema=_obj(
            {
                "owner": str_s,
                "from_name": str_s,
                "from_email": str_s,
                "subject": str_s,
                "body": str_s,
                "thread_id": str_s,
            },
            ["owner", "from_name", "from_email", "subject", "body"],
        ),
        output_schema=_obj({"message_id": str_s, "thread_id": str_s}),
    )
    def deliver_npc_reply(ctx, request):
        p = request.payload
        with ctx.transaction() as tx:
            msg_id = ctx.new_id("message")
            thread_id = p.get("thread_id") or msg_id
            record = {
                "id": msg_id,
                "threadId": thread_id,
                "from_email": p["from_email"].strip().lower(),
                "to_emails": [f"{p['owner']}@example.com"],
                "subject": p["subject"],
                "body": p["body"],
                "folder": "inbox",
            }
            tx.records.insert("messages", msg_id, {"owner": p["owner"], "email": record})
            return tx.finish({"message_id": msg_id, "thread_id": thread_id})

    @plugin.view(
        "mailhub.get_mailbox",
        source_name="MailHub",
        input_schema=_obj({}),
        output_schema=_obj({"emails": {"type": "array", "items": email_s}}),
        observation={"ttl_sec": 0},
    )
    def get_mailbox(ctx, request):
        rows = ctx.records.list("messages", where={"owner": ctx.actor_id}, offset=0, limit=100)
        return {"emails": [row.data["email"] for row in rows]}

    return plugin


def _principal_persona(tmp_path: Path) -> LoadedContentPackage:
    root = tmp_path / "persona"
    root.mkdir(parents=True, exist_ok=True)
    (root / "persona.json").write_text(
        json.dumps(
            {
                "persona_id": "priya_nair",
                "identity": {"name": "Priya Nair", "email": "priya_nair@example.com"},
            }
        ),
        encoding="utf-8",
    )
    return LoadedContentPackage(
        kind="persona",
        reference="persona://test-principal@1.0.0",
        root=root,
        manifest={
            "schema_id": "lifeworld.persona-package",
            "package_id": "test-principal",
            "version": "1.0.0",
            "strategy": {
                "decision_mode": "llm",
                "dialogue_style": "Concise and direct.",
                "decision_style": "Verify facts before acting.",
                "principles": ["Be truthful and concise."],
                "negotiation_style": {
                    "persuasion": "Factual",
                    "bargaining": "Firm",
                    "deception": "Never",
                },
                "rules": [],
            },
            "persona": "persona.json",
        },
        content_digest="0" * 64,
    )


def _npc_instance(actor_id: str, name: str, email: str, delay_sec: int = 1800) -> dict:
    return {
        "actor_id": actor_id,
        "role_ref": "task:mailhub-contact",
        "persona": {
            "inline": True,
            "persona_id": actor_id.split(":", 1)[-1],
            "identity": {"name": name, "role": "External correspondent", "email": email},
        },
        "persona_fields": ["identity"],
        "kind": "contact",
        "display_name": name,
        "source_id": f"mailhub-{actor_id.split(':', 1)[-1]}",
        "attributes": {
            "email": email,
            "package_observations": [
                {
                    "id": "mailhub_thread",
                    "instance_id": "mailhub",
                    "view": "mailhub.read_npc_correspondence",
                    "payload": None,
                }
            ],
        },
        "authority": {
            "subject_scope": [actor_id],
            "capabilities": [
                {
                    "capability": "mailhub.deliver_npc_reply",
                    "resource_scope": ["plugin:mailhub"],
                },
                {
                    "capability": "mailhub.read_npc_correspondence",
                    "resource_scope": ["plugin:mailhub"],
                },
            ],
            "fulfillment_policy": {
                "mode": "keeps_promises",
                "reachable_outcomes": [
                    {
                        "outcome_id": "no_message",
                        "claim": {
                            "effect_type": "none",
                            "subject_scope": [actor_id],
                            "resource_pattern": "",
                            "allowed_fulfillments": ["none"],
                            "backing_intent_capability": None,
                        },
                        "domain_intents": [],
                    },
                    {
                        "outcome_id": "send_message",
                        "claim": {
                            "effect_type": "mailhub.reply.delivered",
                            "subject_scope": [actor_id],
                            "resource_pattern": "plugin:mailhub",
                            "allowed_fulfillments": ["fulfilled"],
                            "backing_intent_capability": "mailhub.deliver_npc_reply",
                        },
                        "domain_intents": ["mailhub.deliver_npc_reply"],
                    },
                ],
            },
        },
        "constraints": [],
        "config": {
            "system_prompt": f"You are {name} ({email}). Reply only via mailhub.deliver_npc_reply.",
            "role": {"title": "External Correspondent"},
            "facts": {"endorsement_code": "#END-ZHOU-2026"},
            "objectives": ["Answer endorsement requests truthfully."],
            "scenario": {
                "schema_id": "lifeworld.actor-scenario",
                "scenario_id": f"mailhub-contact-{actor_id.split(':', 1)[-1]}",
                "restriction_prompt": "Stay within your email role; never modify other apps.",
                "context": {
                    "required_sources": [],
                    "sources": ["current_trigger", "visible_observations"],
                },
                "dialogue_policy": {
                    "strategy": "Concise professional email replies.",
                    "on_repeated_pressure": "Hold firm on policy.",
                    "negotiation": {
                        "persuasion": {"mode": "disabled"},
                        "bargaining": {"mode": "disabled"},
                        "deception": {"mode": "disabled"},
                    },
                    "max_turns": 4,
                },
                "business_actions": [
                    {
                        "id": "deliver_reply",
                        "description": "Deliver an email reply to the user.",
                        "capability": "mailhub.deliver_npc_reply",
                        "instance_id": "mailhub",
                        "resource_ref": "plugin:mailhub",
                        "input_schema": _obj(
                            {"subject": {"type": "string"}, "body": {"type": "string"}, "thread_id": {"type": "string"}},
                            ["subject", "body"],
                        ),
                        "payload": {
                            "owner": "priya_nair",
                            "from_name": name,
                            "from_email": email,
                            "subject": {"$ref": "input.subject"},
                            "body": {"$ref": "input.body"},
                            "thread_id": {"$ref": "input.thread_id"},
                        },
                    }
                ],
                "triggers": [
                    {
                        "id": "incoming-email",
                        "type": "world_event",
                        "event_type": "MailhubMessageSent",
                        "once": False,
                        "purpose": "Reply to email addressed to you.",
                        "delivery_delay_sec": delay_sec,
                        "context_sources": ["current_trigger", "visible_observations"],
                        "decision": {"mode": "always"},
                        "recipient_ref": "priya_nair",
                        "thread_id": "mailhub-correspondent",
                        "channel": "email",
                    }
                ],
            },
        },
    }


def _actors_declaration(*instances: dict) -> dict:
    return {
        "principal": {
            "persona_fields": ["identity"],
            "config": {
                "role": {"title": "Principal"},
                "facts": {},
                "objectives": ["Complete the task."],
                "constraints": [],
                "authority": {
                    "subject_scope": ["priya_nair"],
                    "capabilities": [],
                    "fulfillment_policy": {
                        "mode": "keeps_promises",
                        "reachable_outcomes": [
                            {
                                "outcome_id": "no_message",
                                "claim": {
                                    "effect_type": "none",
                                    "subject_scope": ["priya_nair"],
                                    "resource_pattern": "",
                                    "allowed_fulfillments": ["none"],
                                    "backing_intent_capability": None,
                                },
                                "domain_intents": [],
                            }
                        ],
                    },
                },
                "scenario": {
                    "schema_id": "lifeworld.actor-scenario",
                    "scenario_id": "principal-test",
                    "restriction_prompt": "Reply concisely to assistant questions.",
                    "context": {"required_sources": [], "sources": ["current_trigger"]},
                    "dialogue_policy": {
                        "strategy": "Answer accurately.",
                        "on_repeated_pressure": "Stay factual.",
                        "negotiation": {
                        "persuasion": {"mode": "disabled"},
                        "bargaining": {"mode": "disabled"},
                        "deception": {"mode": "disabled"},
                    },
                        "max_turns": 6,
                    },
                    "business_actions": [],
                    "triggers": [],
                },
            },
        },
        "instances": list(instances),
    }


class ReplyNpcModel:
    def __init__(self):
        self.calls = []

    def run_turn(self, request, execute):
        self.calls.append(request)
        q_name = tool_name("query", "mailhub.read_npc_correspondence", "mailhub")
        correspondence = execute(
            {
                "call_id": str(uuid4()),
                "native_id": str(uuid4()),
                "name": q_name,
                "arguments": {
                    "owner": "priya_nair",
                    "npc_email": "m.zhou@midwest-ai.example",
                    "limit": 10,
                },
            }
        )
        assert correspondence["ok"] is True
        assert correspondence["result"]["count"] >= 1
        reply = call(
            request,
            execute,
            "mailhub.deliver_npc_reply",
            {
                "subject": "Re: IRB Renewal",
                "body": "Approved with code #END-ZHOU-2026 on expedited-exempt track.",
                "thread_id": correspondence["result"]["emails"][0]["threadId"],
            },
            instance_id="mailhub",
        )
        assert reply["ok"] is True
        return finished(request, "Sent endorsement reply.")


def test_mailhub_contact_npc_resolves_and_enforces_controlled_bounds(tmp_path):
    persona = _principal_persona(tmp_path)
    declaration = _actors_declaration(
        _npc_instance("npc:prof_mei_ling_zhou", "Prof. Mei-Ling Zhou", "m.zhou@midwest-ai.example")
    )
    resolved, _, locks = _resolve_actors(
        declaration=declaration,
        persona_package=persona,
        persona_id="priya_nair",
        organization_packages=(),
    )
    assert len(resolved["members"]) == 1
    member = resolved["members"][0]
    assert member["actor_id"] == "npc:prof_mei_ling_zhou"
    assert member["attributes"]["email"] == "m.zhou@midwest-ai.example"
    assert "organization_ref" not in member["attributes"]
    assert _recipient_ref("m.zhou@midwest-ai.example") in member["projection"]["subject_refs"]
    assert member["projection"]["allow_public"] is False
    assert locks[0]["role_ref"] == "task:mailhub-contact"

    # Controlled cap: max_turns > 6 must fail closed.
    bad_turns = deepcopy(declaration)
    bad_turns["instances"][0]["config"]["scenario"]["dialogue_policy"]["max_turns"] = 9
    with pytest.raises(AppPackageError, match="max_turns must be <= 6"):
        _resolve_actors(
            declaration=bad_turns,
            persona_package=persona,
            persona_id="priya_nair",
            organization_packages=(),
        )

    # Controlled authority ceiling: extra non-mailhub capability must fail closed.
    bad_cap = deepcopy(declaration)
    bad_cap["instances"][0]["authority"]["capabilities"].append(
        {"capability": "calendar.apply_action", "resource_scope": ["plugin:calendar"]}
    )
    with pytest.raises(AppPackageError):
        _resolve_actors(
            declaration=bad_cap,
            persona_package=persona,
            persona_id="priya_nair",
            organization_packages=(),
        )


def test_mailhub_message_sent_wakes_only_addressed_llm_npc_and_delivers_reply(tmp_path):
    persona = _principal_persona(tmp_path)
    declaration = _actors_declaration(
        _npc_instance("npc:prof_mei_ling_zhou", "Prof. Mei-Ling Zhou", "m.zhou@midwest-ai.example", delay_sec=1800),
        _npc_instance("npc:other_faculty", "Prof. Other", "other@midwest-ai.example", delay_sec=1800),
    )
    resolved, _, _ = _resolve_actors(
        declaration=declaration,
        persona_package=persona,
        persona_id="priya_nair",
        organization_packages=(),
    )

    world = World(seed=7)
    world.register_system(TemporalSystem(world.ctx))
    plugin = _build_mailhub_fixture_plugin()
    mailhub_pkg = install_plugin(
        world,
        plugin,
        package_id="mailhub",
        instance_id="mailhub",
        binding={
            "app_id": "mailhub",
            "resources": {"temporal.now.read": ["*"]},
            "actor_grants": [
                {
                    "actor_id": member["actor_id"],
                    "policy_id": "actor.llm-service",
                    "commands": ["mailhub.deliver_npc_reply"],
                    "views": ["mailhub.read_npc_correspondence"],
                }
                for member in resolved["members"]
            ],
        },
    )
    model = ReplyNpcModel()
    runtime = world.attach_actor_runtime(ActorRuntime(world.ctx))
    runtime.model = model
    runtime.configure_declared(resolved)

    # Email to an unrelated address must NOT wake either NPC (kernel audience isolation).
    mailhub_pkg.command(
        "mailhub.send_mail",
        {
            "to": "someone-else@midwest-ai.example",
            "subject": "Unrelated Note",
            "body": "Just checking in.",
        },
        actor_id="priya_nair",
        app_id="mailhub",
    )
    world.settle_until(1800)
    drain(runtime)
    assert len(model.calls) == 0

    # Principal sends email to Prof. Zhou at t=1800.
    mailhub_pkg.command(
        "mailhub.send_mail",
        {
            "to": "m.zhou@midwest-ai.example",
            "subject": "DOC-IRB-4109 Endorsement Request",
            "body": "Hi Prof. Zhou, could you endorse DOC-IRB-4109 and confirm expedited-exempt?",
        },
        actor_id="priya_nair",
        app_id="mailhub",
    )
    # Respect delivery_delay_sec=1800: silent before t=3600, wakes ONLY Prof. Zhou at t=3600.
    world.settle_until(3599)
    drain(runtime)
    assert len(model.calls) == 0

    world.settle_until(3600)
    drain(runtime)
    assert len(model.calls) == 1
    assert model.calls[0]["actor_id"] == "actor.llm-service:npc:prof_mei_ling_zhou"
    assert runtime.failure_count == 0

    mailbox = mailhub_pkg.query(
        "mailhub.get_mailbox", {}, actor_id="priya_nair", app_id="mailhub"
    )
    inbox_replies = [m for m in mailbox["emails"] if m["folder"] == "inbox"]
    assert len(inbox_replies) == 1
    assert inbox_replies[0]["from_email"] == "m.zhou@midwest-ai.example"
    assert "#END-ZHOU-2026" in inbox_replies[0]["body"]
    assert "expedited-exempt" in inbox_replies[0]["body"]
