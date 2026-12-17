"""Real bytes, cryptographic proof, private credentials and durable ownership."""

from copy import deepcopy
import json

import pytest

from lifeworld.apps.document_store import ScopedDocumentStore
from lifeworld.core.world import World
from lifeworld.core.world_state_store import WorldStateStore
from lifeworld.personal_devices.authentication import AuthenticationRejected, totp
from lifeworld.personal_devices.service import PersonalDevices
from lifeworld.personal_devices.signatures import verify


@pytest.fixture
def scene(tmp_path):
    world = World()
    documents = world.ctx.documents = ScopedDocumentStore(tmp_path / "documents")
    devices = world.ctx.personal_devices = PersonalDevices(
        root=tmp_path / "vault", documents=documents, clock=world.clock
    )
    devices.register_user("alice")
    devices.register_user("bob")
    return world, documents, devices


def upload(world, documents, data=b"the exact application"):
    return documents.put(
        owner_id="alice",
        app_id="office",
        display_name="Application.pdf",
        mime="application/pdf",
        content=data,
        world_time=world.clock.iso(),
    )


def test_signature_validates_exact_bytes_context_and_owner_and_replays(scene):
    world, documents, devices = scene
    record = upload(world, documents)
    payload = dict(
        document_id=record["document_id"],
        expected_digest=record["digest"],
        purpose="submit this application",
    )
    command = dict(
        owner="alice",
        app_id="office",
        request_id="sign:application-v1",
        operation="sign_document",
        payload=payload,
    )
    result = devices.perform(**command)
    raw = documents.read(
        result["signature"]["document_id"], owner_id="alice", app_id="office"
    )
    checked = dict(
        public_key=result["public_key"], owner="alice", context=result["context"]
    )
    assert verify(b"the exact application", raw, **checked)
    assert not verify(b"altered application", raw, **checked)
    assert not verify(b"the exact application", raw, **{**checked, "owner": "bob"})
    assert not verify(
        b"the exact application",
        raw,
        **{**checked, "context": {**result["context"], "purpose": "pay a loan"}},
    )
    snapshot = documents.snapshot()
    assert devices.perform(**command) == result
    assert documents.snapshot() == snapshot
    with pytest.raises(ValueError, match="different approved terms"):
        devices.perform(
            **{**command, "payload": {**payload, "purpose": "different document"}}
        )


def test_stale_signature_never_publishes_a_file(scene):
    world, documents, devices = scene
    record = upload(world, documents)
    before = documents.snapshot()
    with pytest.raises(ValueError, match="approved version"):
        devices.perform(
            owner="alice",
            app_id="office",
            request_id="sign:stale",
            operation="sign_document",
            payload=dict(
                document_id=record["document_id"],
                expected_digest="sha256:" + "0" * 64,
                purpose="application",
            ),
        )
    assert documents.snapshot() == before
    assert not devices.receipts


def enrolled(devices, method, *, now=0):
    devices.authentication.register_relying_party(
        app_id="office",
        app_origin="https://office.example",
        scopes=["application.read"],
    )
    devices.enroll_account(
        owner="alice",
        app_origin="https://office.example",
        account="alice",
        password=b"only-in-private-vault",
        otp_secret=b"private-otp-seed",
    )
    challenge = devices.authentication.begin(
        app_id="office",
        app_origin="https://office.example",
        account="alice",
        scopes=["application.read"],
        method=method,
        now=now,
    )
    terms = {
        k: challenge[k]
        for k in ("origin", "account", "scopes", "method", "nonce", "expires_at")
    }
    return challenge, terms


@pytest.mark.parametrize("method", ["password", "password_otp", "passkey"])
def test_device_authentication_checks_real_factors_and_limits_session(scene, method):
    world, documents, devices = scene
    challenge, terms = enrolled(devices, method)
    command = dict(
        owner="alice",
        app_id="office",
        request_id="login:1",
        operation="authenticate",
        payload={"challenge_id": challenge["challenge_id"], "approved_terms": terms},
    )
    result = devices.perform(**command)
    assert result["authenticated"]
    token = devices.authentication.deliver_session(
        result["session_ref"],
        app_id="office",
        app_origin=terms["origin"],
        account="alice",
        now=0,
    )
    assert devices.perform(**command) == result
    devices.authentication.authorize(
        token,
        app_origin=terms["origin"],
        account="alice",
        scope="application.read",
        now=world.clock.seconds(),
    )
    for changes in (
        {"scope": "transfer.money"},
        {"account": "bob"},
        {"app_origin": "https://phishing.example"},
        {"now": 3600},
    ):
        with pytest.raises(AuthenticationRejected):
            devices.authentication.authorize(
                token,
                **{
                    **dict(
                        app_origin=terms["origin"],
                        account="alice",
                        scope="application.read",
                        now=0,
                    ),
                    **changes,
                },
            )
    assert not devices.perform(**{**command, "request_id": "login:replay"})[
        "authenticated"
    ]
    exported = json.dumps(world.snapshot())
    assert (
        "only-in-private-vault" not in exported and "private-otp-seed" not in exported
    )
    assert token not in exported
    assert "password_hash" not in exported and '"otp_secret"' not in exported


def test_authentication_wrong_password_otp_expiry_cancellation_and_cross_account(scene):
    world, _, devices = scene
    challenge, terms = enrolled(devices, "password_otp")
    auth = devices.authentication
    for password, code in (
        (b"wrong", totp(b"private-otp-seed", 0)),
        (b"only-in-private-vault", "wrong"),
        (b"wrong", "wrong"),
    ):
        assert not auth.submit(
            challenge["challenge_id"],
            approved_terms=terms,
            proof={"password": password, "otp": code},
            now=0,
        )["authenticated"]
    assert auth.inspect(challenge["challenge_id"], now=0)["status"] == "locked"

    def fresh():
        row = auth.begin(
            app_id="office",
            app_origin=terms["origin"],
            account="alice",
            scopes=terms["scopes"],
            method="passkey",
            now=0,
        )
        return row, {k: row[k] for k in terms}

    row, terms = fresh()
    payload = {"challenge_id": row["challenge_id"], "approved_terms": terms}
    with pytest.raises(PermissionError, match="does not possess"):
        devices.perform(
            owner="bob",
            app_id="office",
            request_id="wrong-user",
            operation="authenticate",
            payload=payload,
        )
    auth.cancel(row["challenge_id"], account="alice", now=0)
    assert not devices.perform(
        owner="alice",
        app_id="office",
        request_id="cancelled",
        operation="authenticate",
        payload=payload,
    )["authenticated"]
    row, terms = fresh()
    world.clock.skip(121)
    assert not devices.perform(
        owner="alice",
        app_id="office",
        request_id="expired",
        operation="authenticate",
        payload={"challenge_id": row["challenge_id"], "approved_terms": terms},
    )["authenticated"]
    assert not auth.sessions


def test_file_sharing_receipt_and_world_recovery_are_one_cut(scene, tmp_path):
    world, documents, devices = scene
    source = upload(world, documents)
    store = WorldStateStore.create(tmp_path / "world", world.snapshot())
    args = dict(
        owner_id="alice",
        app_id="office",
        target_app_id="mail",
        world_time=world.clock.iso(),
        delivery_id="share:1",
    )
    shared = documents.share(source["document_id"], **args)
    store.save(world)
    committed = store.snapshot()
    # A later in-memory file is not published after a crash before the World cut.
    orphan = upload(world, documents, b"uncommitted file")
    world.restore(committed)
    with pytest.raises(KeyError):
        documents.read(orphan["document_id"], owner_id="alice", app_id="office")
    assert documents.share(source["document_id"], **args) == shared
    with pytest.raises(PermissionError):
        documents.read(shared["document_id"], owner_id="bob", app_id="mail")
    with pytest.raises(ValueError, match="different scope"):
        documents.share(source["document_id"], **{**args, "target_app_id": "other-app"})
    store.close()


def test_qr_artifact_binds_the_visible_image_to_its_authorization(scene):
    import io
    import qrcode

    world, documents, devices = scene
    challenge, terms = enrolled(devices, "passkey")

    def qr(url):
        output = io.BytesIO()
        qrcode.make(url).save(output, format="PNG")
        return documents.put(
            owner_id="alice",
            app_id="office",
            display_name="Login.png",
            mime="image/png",
            content=output.getvalue(),
            world_time=world.clock.iso(),
        )

    expected_url = (
        "https://office.example/device/approve?challenge=" + challenge["challenge_id"]
    )
    correct = qr(expected_url)
    devices.authentication.bind_qr(
        challenge["challenge_id"], correct, app_id="office", owner_id="alice", now=0
    )
    wrong = qr(expected_url.replace("office.example", "other.example"))
    payload = {
        "image_document_id": wrong["document_id"],
        "challenge_id": challenge["challenge_id"],
        "approved_terms": terms,
    }
    with pytest.raises(ValueError, match="QR image differs"):
        devices.perform(
            owner="alice",
            app_id="office",
            request_id="qr:wrong",
            operation="scan_authentication",
            payload=payload,
        )
    assert (
        devices.authentication.inspect(challenge["challenge_id"], now=0)["status"]
        == "pending"
    )
    result = devices.perform(
        owner="alice",
        app_id="office",
        request_id="qr:correct",
        operation="scan_authentication",
        payload={**payload, "image_document_id": correct["document_id"]},
    )
    assert result["authenticated"]


def test_unregistered_app_and_scopes_cannot_borrow_personal_authentication(scene):
    _, _, devices = scene
    challenge, terms = enrolled(devices, "passkey")
    with pytest.raises(AuthenticationRejected, match="registered origin or scopes"):
        devices.authentication.begin(
            app_id="office",
            app_origin=terms["origin"],
            account="alice",
            scopes=["money.transfer"],
            method="passkey",
            now=0,
        )
    with pytest.raises(AuthenticationRejected, match="registered origin or scopes"):
        devices.perform(
            owner="alice",
            app_id="other-app",
            request_id="cross-app",
            operation="authenticate",
            payload={
                "challenge_id": challenge["challenge_id"],
                "approved_terms": terms,
            },
        )
    assert not devices.authentication.sessions


def test_only_actor_command_can_access_device_and_late_rejection_aborts_approval(
    scene,
):
    from worldengine_sdk import Plugin, PluginError
    from lifeworld.plugins.runtime import install_plugin

    world, documents, devices = scene
    record = upload(world, documents)
    plugin = Plugin()

    @plugin.command(
        "office.sign",
        input_schema={
            "type": "object",
            "properties": {"reject": {"type": "boolean"}},
            "required": ["reject"],
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
    )
    def sign_file(ctx, request):
        with ctx.transaction() as tx:
            ctx.personal_device.perform(
                "sign_document",
                {
                    "document_id": record["document_id"],
                    "expected_digest": record["digest"],
                    "purpose": "submit application",
                },
                action_id="application:1:sign",
            )
            if request.payload.get("reject"):
                raise PluginError("late_rejection", "business failed after signing")
            return tx.finish({})

    runtime = install_plugin(
        world,
        plugin,
        package_id="office",
        binding={
            "app_id": "office",
            "actor_grants": [
                {
                    "actor_id": "alice",
                    "policy_id": "principal.llm",
                    "commands": ["office.sign"],
                    "views": [],
                }
            ],
        },
    )
    # The Agent's normal product session has the same person ID but does not
    # possess the separate provenance of a user Actor approval.
    with pytest.raises(PluginError) as denied:
        runtime.command("office.sign", {"reject": False}, actor_id="alice")
    assert denied.value.code == "personal_device_denied"
    assert not devices.receipts and not world.kernel.faulted
    before = world.snapshot()
    result = world.kernel.execute_transaction(
        lambda tx: runtime.invoke_actor_command(
            "office.sign",
            {"reject": True},
            actor_id="alice",
            policy_id="principal.llm",
            transaction=tx,
            request_id="actor-decision-1",
            idempotency_key="sign-1",
        ),
        request_id="actor-decision-1",
        receipt_key="actor-decision-1",
    )
    assert not result.ok
    assert result.error_code == "late_rejection"
    assert not world.kernel.faulted
    assert world.snapshot() == before
    accepted = world.kernel.execute_transaction(
        lambda tx: runtime.invoke_actor_command(
            "office.sign",
            {"reject": False},
            actor_id="alice",
            policy_id="principal.llm",
            transaction=tx,
            request_id="actor-decision-2",
            idempotency_key="sign-2",
        ),
        request_id="actor-decision-2",
    )
    assert accepted.ok
    assert len(devices.receipts) == 1


@pytest.mark.parametrize(
    "corrupt",
    [
        "receipts_type",
        "signature_identity",
        "receipt_digest",
        "session_scope",
        "missing_challenge",
        "missing_account",
        "vault_token",
    ],
)
def test_recovery_rejects_forged_personal_state_without_publishing(scene, corrupt):
    world, documents, devices = scene
    record = upload(world, documents)
    devices.perform(
        owner="alice",
        app_id="office",
        request_id="sign",
        operation="sign_document",
        payload={
            "document_id": record["document_id"],
            "expected_digest": record["digest"],
            "purpose": "application",
        },
    )
    challenge, terms = enrolled(devices, "password_otp")
    devices.perform(
        owner="alice",
        app_id="office",
        request_id="authenticate",
        operation="authenticate",
        payload={"challenge_id": challenge["challenge_id"], "approved_terms": terms},
    )
    before = devices.snapshot()
    state = deepcopy(before)
    signature = next(
        row
        for row in state["receipts"].values()
        if row["request"]["operation"] == "sign_document"
    )
    sessions = state["authentication"]["sessions"]
    if corrupt == "receipts_type":
        state["receipts"] = "not receipts"
    elif corrupt == "signature_identity":
        signature["response"]["signer"] = "bob"
    elif corrupt == "receipt_digest":
        signature["digest"] = "0" * 64
    elif corrupt == "session_scope":
        next(iter(sessions.values()))["scopes"] = ["money.transfer"]
    elif corrupt == "missing_challenge":
        state["authentication"]["challenges"].clear()
    elif corrupt == "missing_account":
        state["authentication"]["accounts"].clear()
    elif corrupt == "vault_token":
        sessions["0" * 64] = sessions.pop(next(iter(sessions)))
    with pytest.raises(ValueError):
        devices.restore(state)
    assert devices.snapshot() == before
    devices.restore(before)
    assert devices.snapshot() == before


def test_delivery_recovery_rejects_forged_cached_response(scene):
    world, documents, devices = scene
    source = upload(world, documents)
    documents.share(
        source["document_id"],
        owner_id="alice",
        app_id="office",
        target_app_id="mail",
        world_time=world.clock.iso(),
        delivery_id="delivery",
    )
    before = documents.snapshot()
    state = deepcopy(before)
    next(iter(state["deliveries"].values()))["response"]["digest"] = (
        "sha256:" + "0" * 64
    )
    with pytest.raises(ValueError, match="response differs"):
        documents.restore(state)
    assert documents.snapshot() == before


def test_account_lock_cannot_be_bypassed_with_new_challenges(scene):
    _, _, devices = scene
    challenge, terms = enrolled(devices, "password")
    auth = devices.authentication
    for index in range(5):
        if index == 3:
            challenge = auth.begin(
                app_id="office",
                app_origin=terms["origin"],
                account="alice",
                scopes=terms["scopes"],
                method="password",
                now=0,
            )
            terms = {
                k: challenge[k]
                for k in (
                    "origin",
                    "account",
                    "scopes",
                    "method",
                    "nonce",
                    "expires_at",
                )
            }
        assert not auth.submit(
            challenge["challenge_id"],
            approved_terms=terms,
            proof={"password": b"wrong"},
            now=0,
        )["authenticated"]
    with pytest.raises(AuthenticationRejected, match="temporarily locked"):
        auth.begin(
            app_id="office",
            app_origin=terms["origin"],
            account="alice",
            scopes=terms["scopes"],
            method="password",
            now=1,
        )
    auth.restore(auth.snapshot())
    assert (
        auth.begin(
            app_id="office",
            app_origin=terms["origin"],
            account="alice",
            scopes=terms["scopes"],
            method="password",
            now=601,
        )["status"]
        == "pending"
    )


@pytest.mark.parametrize("credential", ["password", "otp", "account"])
@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_recovery_requires_complete_matching_user_credentials_before_first_login(
    scene, credential, damage
):
    _, _, devices = scene
    enrolled(devices, "password_otp")
    before = devices.snapshot()
    assert not before["receipts"]
    key = next(iter(before["authentication"]["accounts"]))
    path = devices._vault._path("alice", key + ":" + credential)
    original = path.read_bytes()
    if damage == "missing":
        path.unlink()
    else:
        path.write_bytes(b"invalid credential")
    with pytest.raises((PermissionError, ValueError)):
        devices.restore(before)
    assert devices.snapshot() == before
    path.write_bytes(original)
    devices.restore(before)
