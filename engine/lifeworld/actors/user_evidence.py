"""Minimal user dialogue projection, separate from private model diagnostics."""

from copy import deepcopy


def user_dialogue_evidence(runtime):
    """Project existing committed stores; no new state or inferred consent.

    Async admission already owns the actual question. Synchronous questions
    come only from the reserved controller field written in the Actor commit.
    Model prompts, conditions, reasoning and tool results are never included.
    """
    registrations = list(runtime.registry.registrations())
    principals = {
        r.actor.actor_id for r in registrations if r.actor.kind == "principal"
    }
    requests = {}
    for interaction in runtime.interactions:
        if interaction["actor_id"] not in principals:
            continue
        request = interaction.get("audit", {}).get("user_dialogue_request")
        if request is None:
            continue
        if (
            request["actor_id"] != interaction["actor_id"]
            or request["event_id"] != interaction["trigger"]["event_id"]
        ):
            raise ValueError(
                "User dialogue request does not match its committed interaction"
            )
        requests[request["request_id"]] = (request, interaction)
    questions = []
    for identity, row in runtime.questions.items():
        if row["actor_id"] not in principals:
            continue
        matched = requests.get(identity)
        questions.append(
            dict(
                question_id=identity,
                actor_id=row["actor_id"],
                channel="native_async",
                question=row["question"],
                asked_at_sec=row["asked_at_sec"],
                expires_at_sec=row["expires_at_sec"],
                state=row["state"],
                answered_at_sec=row["answered_at_sec"],
                reply_due_at_sec=row["reply_due_at_sec"],
                message_id=row["message_id"],
                reply_text=None,
                interaction_id=matched[1]["interaction_id"] if matched else None,
                decision_id=matched[1]["decision_id"] if matched else None,
            )
        )
    for identity, (request, interaction) in requests.items():
        if request["channel"] != "sync_response":
            continue
        reply = interaction["human_message"]["body"]
        questions.append(
            dict(
                question_id=identity,
                actor_id=request["actor_id"],
                channel="sync_response",
                question=request["text"],
                asked_at_sec=request["asked_at_sec"],
                expires_at_sec=None,
                state="SYNC_RESPONSE_COMMITTED" if reply else "IGNORED",
                answered_at_sec=request["committed_at_sec"],
                reply_due_at_sec=request["committed_at_sec"],
                message_id=None,
                reply_text=reply or None,
                interaction_id=interaction["interaction_id"],
                decision_id=interaction["decision_id"],
            )
        )
    changes = []
    for registration in registrations:
        if registration.actor.actor_id not in principals:
            continue
        for identity, current in registration.state.get(
            "effective_requirements", {}
        ).items():
            for change in current["changes"]:
                matches = [
                    r
                    for r in runtime.interactions
                    if r["actor_id"] == registration.actor.actor_id
                    and r["trigger"]["event_id"] == change["event_id"]
                ]
                interactions = [r["interaction_id"] for r in matches]
                changes.append(
                    dict(
                        requirement_id=identity,
                        actor_id=registration.actor.actor_id,
                        revision=change["revision"],
                        previous=deepcopy(change["previous"]),
                        values=deepcopy(change["values"]),
                        announcement=change["announcement"],
                        event_id=change["event_id"],
                        committed_at_sec=change["committed_at_sec"],
                        commit_seq=change["commit_seq"],
                        interaction_ids=interactions,
                        message_ids=[
                            m["message_id"]
                            for m in runtime.message_outbox
                            if m["interaction_id"] in interactions
                        ],
                    )
                )
    return dict(
        schema_id="lifeworld.user-dialogue-ledger",
        epoch_at=runtime.ctx.clock.iso_at(0),
        cutoff_at=runtime.ctx.clock.iso(),
        cutoff_sec=runtime.ctx.clock.seconds(),
        principal_ids=sorted(principals),
        questions=sorted(
            questions, key=lambda r: (r["asked_at_sec"], r["question_id"])
        ),
        requirement_changes=changes,
    )
