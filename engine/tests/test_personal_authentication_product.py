"""A product request, an actual user Actor decision and scoped client access."""

from copy import deepcopy
import json

import pytest

from tests.participant_fixture import call, context, finished
from lifeworld.actors.runtime import ActorRuntime
from lifeworld.apps.document_store import ScopedDocumentStore
from lifeworld.core.world import World
from lifeworld.personal_devices.service import PersonalDevices
from lifeworld.plugins.runtime import install_plugin
from worldengine_sdk import Plugin, PluginError
from worldengine_sdk.roles import user_role


def obj(**properties):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


TEXT = {"type": "string"}
BOOL = {"type": "boolean"}
EMPTY = obj()
QR = obj(
    document_id=TEXT,
    display_name=TEXT,
    mime=TEXT,
    size={"type": "integer"},
    digest=TEXT,
    uploaded_at=TEXT,
)


@pytest.mark.parametrize("method", ["password", "password_otp", "passkey"])
def test_app_actor_app_authentication_has_real_scope_and_replay(tmp_path, method):
    world = World()
    world.ctx.documents = ScopedDocumentStore(tmp_path / "documents")
    world.ctx.personal_devices = PersonalDevices(
        root=tmp_path / "vault", documents=world.ctx.documents, clock=world.clock
    )
    world.ctx.personal_devices.register_user("alice")
    plugin = Plugin().record("requests", obj(challenge_id=TEXT, qr=QR))
    plugin.record("submissions", obj(owner_id=TEXT))

    @plugin.initialize()
    def initialize(ctx):
        with ctx.transaction() as tx:
            ctx.authentication.configure(
                app_origin="https://office.example",
                scopes=["application.submit"],
                accounts=[
                    {
                        "owner_id": "alice",
                        "account": "alice-account",
                        "second_factor": True,
                    }
                ],
            )
            return tx.finish()

    @plugin.command(
        "office.start", input_schema=EMPTY, output_schema=obj(challenge_id=TEXT, qr=QR)
    )
    def begin(ctx, _):
        with ctx.transaction() as tx:
            challenge = ctx.authentication.begin(
                account="alice-account", scopes=["application.submit"], method=method
            )
            image = ctx.authentication.qr_image(challenge["challenge_id"])
            result = {"challenge_id": challenge["challenge_id"], "qr": image}
            tx.records.insert("requests", challenge["challenge_id"], result)
            return tx.finish(result)

    @plugin.view(
        "office.inbox",
        source_name="Account approval",
        output_schema=obj(challenge_id=TEXT, qr=QR),
    )
    def inbox(ctx, _):
        return ctx.records.list("requests")[0].data

    @plugin.command(
        "office.approve",
        input_schema=obj(challenge_id=TEXT),
        output_schema=obj(approved=BOOL),
    )
    def approve(ctx, request):
        row = ctx.records.get("requests", request.payload["challenge_id"]).data
        challenge = ctx.authentication.inspect(row["challenge_id"])
        terms = {
            key: challenge[key]
            for key in ("origin", "account", "scopes", "method", "nonce", "expires_at")
        }
        with ctx.transaction() as tx:
            result = ctx.personal_device.perform(
                "scan_authentication",
                {
                    "image_document_id": row["qr"]["document_id"],
                    "challenge_id": row["challenge_id"],
                    "approved_terms": terms,
                },
                action_id="approve:" + row["challenge_id"],
            )
            return tx.finish({"approved": result["authenticated"]})

    @plugin.view(
        "office.session",
        source_name="Account session",
        input_schema=obj(challenge_id=TEXT),
        output_schema=obj(
            token=TEXT,
            expires_at={"type": "integer"},
            scopes={"type": "array", "items": TEXT},
        ),
    )
    def session_view(ctx, request):
        return ctx.authentication.session(request.payload["challenge_id"])

    @plugin.view(
        "office.nested",
        source_name="Nested account session",
        input_schema=obj(challenge_id=TEXT),
        output_schema=obj(
            token=TEXT,
            expires_at={"type": "integer"},
            scopes={"type": "array", "items": TEXT},
        ),
    )
    def nested(ctx, request):
        return ctx.query("office.session", request.payload)

    @plugin.command(
        "office.cached_session",
        input_schema=obj(challenge_id=TEXT),
        output_schema=obj(
            token=TEXT,
            expires_at={"type": "integer"},
            scopes={"type": "array", "items": TEXT},
        ),
    )
    def cached_session(ctx, request):
        with ctx.transaction() as tx:
            return tx.finish(ctx.query("office.nested", request.payload))

    @plugin.command(
        "office.submit", input_schema=obj(token=TEXT), output_schema=obj(submitted=BOOL)
    )
    def submit(ctx, request):
        ctx.authentication.authorize(
            request.payload["token"],
            account="alice-account",
            scope="application.submit",
        )
        with ctx.transaction() as tx:
            tx.records.insert("submissions", "application", {"owner_id": ctx.actor_id})
            return tx.finish({"submitted": True})

    package = install_plugin(
        world,
        plugin,
        package_id="office",
        binding={
            "app_interfaces": {
                "office-web": {
                    "query": ["office.session"],
                    "command": [
                        "office.start",
                        "office.submit",
                        "office.cached_session",
                    ],
                }
            },
            "actor_grants": [
                {
                    "actor_id": "alice",
                    "policy_id": "principal.llm",
                    "commands": ["office.approve"],
                    "views": ["office.inbox", "office.session", "office.nested"],
                }
            ],
        },
    )
    start = package.command("office.start", {}, actor_id="alice", app_id="office-web")
    with pytest.raises(PluginError, match="not approved"):
        package.query(
            "office.session",
            {"challenge_id": start["challenge_id"]},
            actor_id="alice",
            app_id="office-web",
        )
    with pytest.raises(PluginError):
        package.command(
            "office.approve",
            {"challenge_id": start["challenge_id"]},
            actor_id="alice",
            app_id="office-web",
        )

    class Model:
        calls = 0

        def run_turn(self, request, execute):
            self.calls += 1
            visible = context(request)["visible_observations"]["packages"]["approval"]
            result = call(
                request,
                execute,
                "office.approve",
                {"challenge_id": visible["challenge_id"]},
                instance_id="office",
            )
            assert result["ok"]
            return finished(request, "我已确认这次提交授权。")

    action = {
        "id": "approve",
        "description": "Approve my current product request",
        "input_schema": obj(challenge_id=TEXT),
        "capability": "office.approve",
        "instance_id": "office",
        "resource_ref": "plugin:office",
        "payload": {"challenge_id": {"$ref": "input.challenge_id"}},
    }
    config = user_role(
        "alice",
        [],
        business_actions=[action],
        package_observations=[
            {
                "id": "approval",
                "instance_id": "office",
                "view": "office.inbox",
                "payload": {},
            }
        ],
    )["config"]
    config.update(
        actor_id="alice", strategy_mode="llm", rules=[], preferences={}, persona={}
    )
    actors = world.attach_actor_runtime(ActorRuntime(world.ctx))
    actors.model = Model()
    actors.configure_principal(actor_id="alice", display_name="Alice", config=config)
    reply = actors.ask(
        "alice",
        "Please confirm this application's QR request.",
        request_id="native-session:tool:1",
    )
    assert (
        actors.ask(
            "alice",
            "Please confirm this application's QR request.",
            request_id="native-session:tool:1",
        )
        == reply
    )
    assert actors.model.calls == 1
    session = package.observe(
        "office.session",
        {"challenge_id": start["challenge_id"]},
        actor_id="alice",
        app_id="office-web",
    )
    with pytest.raises(PluginError, match="product client"):
        package.command(
            "office.cached_session",
            {"challenge_id": start["challenge_id"]},
            actor_id="alice",
            app_id="office-web",
            idempotency_key="must-not-cache-token",
        )
    assert session["token"] not in json.dumps(world.snapshot())
    assert not world.kernel.faulted
    assert session["token"] not in json.dumps(world.kernel.projections.snapshot())
    for read_path in ("office.session", "office.nested"):
        with pytest.raises(PluginError, match="product client"):
            package.observe_actor(
                read_path,
                {"challenge_id": start["challenge_id"]},
                actor_id="alice",
                policy_id="principal.llm",
            )
    assert session["token"] not in json.dumps(world.kernel.projections.snapshot())
    assert package.command(
        "office.submit",
        {"token": session["token"]},
        actor_id="alice",
        app_id="office-web",
    ) == {"submitted": True}
    assert package.state["records"]["submissions"]["application"]["data"] == {
        "owner_id": "alice"
    }
    before = deepcopy(world.ctx.personal_devices.snapshot())
    world.restore(world.snapshot())
    assert world.ctx.personal_devices.snapshot() == before
    assert not world.kernel.faulted
