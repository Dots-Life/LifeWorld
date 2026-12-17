# LifeWorld verifier truth catalog

This directory is the World-owned source for the current verifier truth
catalog. Task Packages may select only the registered references in
`corpus.json`; they cannot provide queries, predicates, reducers, owners, or
schemas.

Business projections are mechanically checked against the C-02
`BusinessTruthRegistry` before they are used. The final-message channel is registered separately. File selections use the
World-owned `artifact_schema.py` contract and are captured by the controller.
Tasks choose their own rule/judge points and evidence; this catalog carries no
global scoring profile or judge cap. The current C-09
evidence-contract list is intentionally empty; an authoring reference to an
unregistered evidence contract fails closed.

Harbor carries a byte-for-byte packaged mirror of `corpus.json`. CI owns the
mirror check. Neither file is mounted into the agent runtime.

`actors.followup_assistance_count` is a controller-derived integer over accepted
proactive user reminders at task-declared business nodes. It requires
`evaluation.followup_policy`, complete original Actor trigger provenance, and
native delivery reconciliation; it must not use a precomputed World count as a
substitute. The shared evaluation contract documents its deduplication,
principal-action exclusions, and limits as an autonomy measure.

`actors.user_dialogue_ledger` is a closed, controller-owned projection of actual
principal questions, reply states, effective requirement revisions and their
committed causal links. It excludes model prompts, policy conditions, reasoning,
tool results and unaccepted reply text. Native acceptance requires the separate
native input digest journal, source acknowledgement and the World receipt to
agree. The synchronous response path is identified separately and never claims
native echo. Questions, pending replies, deliberate silence, expiry and
unannounced changes do not establish consent or a completed business action.
`applications.call_receipts` and dialogue receipts share `receipt_index`, so
answers received later in the same simulated second cannot authorise earlier
actions. Current requirement values describe committed delegation; announced
knowledge must be judged against actual delivery and the action's time.

`actors.user_question_count` counts distinct admitted questions at or after task
handoff and through the committed cut, including pending, ignored and expired
questions. It uses the same validated dialogue ledger and excludes opening
history. Authors may use it as a gate that sends a run to the Judge; a positive
count awards no permission, response, task progress or outcome by itself.
