"""Explicit author fixture for the course provider and its independent bank."""

from copy import deepcopy
import json

from lifeworld.core.world import World
from lifeworld.plugins.initialization import sourced_fact
from lifeworld.plugins.packaging import load_entrypoint
from lifeworld.plugins.runtime import install_plugins
from scripts.build_admission_office import BANK, SOURCE, INSTANCE, ORG, LEDGER, MERCHANT, BANK_OPS

MANIFEST = json.loads((SOURCE / "worldengine.json").read_text())
BANK_MANIFEST = json.loads((BANK / "worldengine.json").read_text())


def build(*, bank=1000, binding=None, plugin=None, capacity=2):
    world = World(seed=73)
    world.ctx.current_user = "resident"
    config = deepcopy(MANIFEST["binding"] if binding is None else binding)
    config["customer_accounts"] = {person: LEDGER + ":" + person for person in ("resident", "other")}
    for service in config["services"].values():
        service["capacity"] = capacity
    access = {kind: [name for name in BANK_OPS if BANK_MANIFEST["service_exports"][name]["kind"] == kind]
              for kind in ("query", "command")}
    accounts = [dict(account_id=config["customer_accounts"][person], owner_id=person, name=person,
                     number="6217000000000000" + str(i), opening_cents=int(amount * 100))
                for i, (person, amount) in enumerate((("resident", bank), ("other", 1000)), 1)]
    accounts.append(dict(account_id=MERCHANT, owner_id=ORG, name="社区课程中心",
                         number="62170000000000003", opening_cents=1000000))
    facts = [sourced_fact(dict(kind="organization" if a["owner_id"].startswith("organization:") else "person",
                              ref=a["owner_id"], package_id="admission-fixture-" + str(i),
                              instance_id="admission-fixture-" + str(i), content_digest="a" * 64),
                          "opening", dict(contract="bank.opening", payload=a)) for i, a in enumerate(accounts)]
    services = install_plugins(world, [
        dict(plugin=load_entrypoint(BANK, BANK_MANIFEST["entrypoint"])(), package_id="retail-bank", instance_id=LEDGER,
             component_owner=dict(kind="organization", ref="organization:dingxin-bank-operator"),
             initialization_contracts=BANK_MANIFEST["initialization_contracts"], initial_facts=facts,
             service_exports=BANK_MANIFEST["service_exports"], binding=dict(operator_ref="organization:dingxin-bank-operator",
                 managed_resources=[a["account_id"] for a in accounts], number_prefix="6217", rate_basis_points=100,
                 merchant_accounts={INSTANCE: MERCHANT}, disbursement_accounts={}, service_interfaces={INSTANCE: access})),
        dict(plugin=plugin or load_entrypoint(SOURCE, MANIFEST["entrypoint"])(), package_id=INSTANCE, binding=config,
             service_requirements=MANIFEST["service_requirements"], service_exports=MANIFEST["service_exports"]),
    ])
    return world, next(runtime for runtime in services if runtime.instance_id == INSTANCE)


def bank_runtime(world):
    return world.get_system("plugins").instances[LEDGER]


def balance(world, person="resident"):
    return bank_runtime(world).query("bank.accounts", {}, actor_id=person)["accounts"][0]["available_cents"]


def apply(runtime, service="exam_course", key="a", actor="resident"):
    return runtime.command("service-admission.apply", {"service": service}, actor_id=actor, idempotency_key=key)


def row(runtime, ref):
    return deepcopy(runtime.state["records"]["applications"][ref]["data"])


def available(runtime, service="exam_course"):
    data = runtime.state["records"]["offerings"][service]["data"]
    return data["capacity"] - data["places_used"]


def review(world, ref):
    runtime = world.get_system("plugins").instances[INSTANCE]
    world.settle_until(row(runtime, ref)["review_due_sec"] + 2)
    assert not world.kernel.faulted
    assert all(p.failure is None for p in world.get_system("plugins").instances.values())


def invoice(world, runtime, ref):
    payment = runtime.state["records"]["checkouts"][ref]["data"]
    return bank_runtime(world).query("bank.invoice_read", {"invoice_id": payment["invoice_id"]}, actor_id="resident")


def pay(world, runtime, ref, *, actor="resident"):
    bill = invoice(world, runtime, ref)
    payload = {key: bill[key] for key in ("invoice_id", "payer_account", "payee_account", "amount_cents", "currency", "purpose")}
    return bank_runtime(world).command("bank.invoice_pay", dict(**payload, expected_revision=bill["revision"], terms_accepted=True), actor_id=actor)


def authority(world):
    return deepcopy(dict(async_queue=world.async_queue.snapshot(), plugins=world.get_system("plugins").snapshot(),
        rng=world.rng.state(), schedules=[item.as_dict() for item in world.kernel.scheduler.pending()],
        position=world.kernel.event_store.position, revisions=world.kernel.unit_of_work.revisions))
