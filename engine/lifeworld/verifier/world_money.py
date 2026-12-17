"""Simulated in-world money moved for the principal after handoff.

This is world money (what the persona paid, was refunded or now owes inside
LifeWorld), never model/API spend. The projection is a pure function of the
controller-only owner snapshot, so finished trials can be re-derived later.

Two authoritative sources exist:

* the Engine's shared ``payments`` system (ledger postings, conditional
  payment instructions); when a world assembles it, it is the cash truth;
* product package records. Many products (all current sample worlds) keep
  money only in their own tables. A package declares which records carry money
  through the ``money_records`` manifest contract (see ``validate_declaration``);
  packages published before that field existed are covered by the reviewed
  registry ``money_declarations.json``. A package must not declare records whose
  money it also posts to the payments ledger.

Package history is rebuilt from the committed ``PluginStateUpdated`` journal,
so every record version keeps its commit, world second and acting identity;
the state at handoff is the last version committed before ``handoff_sec``.
Amounts are integer minor units (1/100) per currency and are never converted.
Anything that cannot be accounted for marks the document incomplete instead
of being counted as zero.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path

SCHEMA_ID = "lifeworld.world-money"
REGISTRY_SCHEMA_ID = "lifeworld.money-declarations"
REGISTRY_PATH = Path(__file__).with_name("money_declarations.json")
KINDS = ("committed", "pending", "cart", "none")
_DECLARATION_FIELDS = {
    "amount_field",
    "unit",
    "currency",
    "currency_field",
    "payer_field",
    "payee_field",
    "label_field",
    "rules",
}
_UNITS = {"cents": 1, "major": 100}


class DeclarationError(ValueError):
    pass


def _field(value, label, *, optional=False):
    if value is None and optional:
        return
    if not isinstance(value, str) or (not value and not optional):
        raise DeclarationError(f"{label} must be a field name")


def validate_declaration(records) -> dict:
    """Validate one package's ``money_records`` map {record_name: rule set}.

    ``{}`` is meaningful: the package declares that none of its records carry
    money, so its activity cannot make a trial's accounting incomplete.
    """
    if not isinstance(records, dict):
        raise DeclarationError("money_records must be an object")
    for name, row in records.items():
        if not isinstance(name, str) or not name:
            raise DeclarationError("money_records keys must be record names")
        if not isinstance(row, dict) or set(row) - _DECLARATION_FIELDS:
            raise DeclarationError(f"{name}: unknown or invalid declaration fields")
        if "rules" not in row or "payer_field" not in row:
            raise DeclarationError(f"{name}: payer_field and rules are required")
        _field(row.get("amount_field"), f"{name}.amount_field", optional=True)
        _field(row["payer_field"], f"{name}.payer_field")
        for key in ("currency_field", "payee_field", "label_field"):
            _field(row.get(key, ""), f"{name}.{key}", optional=True)
        if row.get("unit", "cents") not in _UNITS:
            raise DeclarationError(f"{name}.unit must be cents or major")
        currency = row.get("currency")
        if currency is not None and (not isinstance(currency, str) or not currency):
            raise DeclarationError(f"{name}.currency must be an ISO code")
        if row.get("amount_field") and not (currency or row.get("currency_field")):
            raise DeclarationError(f"{name}: an amount requires a currency")
        rules = row["rules"]
        if not isinstance(rules, list) or not rules:
            raise DeclarationError(f"{name}.rules must be a nonempty list")
        for rule in rules:
            if (
                not isinstance(rule, dict)
                or set(rule) != {"when", "kind"}
                or not isinstance(rule["when"], dict)
                or rule["kind"] not in KINDS
            ):
                raise DeclarationError(
                    f"{name}.rules items need when/kind ({', '.join(KINDS)})"
                )
    return records


def load_declarations(plugin_roots=(), registry_path=REGISTRY_PATH) -> dict:
    """Return {package_id: (records, source)}; a package manifest wins."""
    result = {}
    if registry_path is not None and Path(registry_path).is_file():
        registry = json.loads(Path(registry_path).read_text())
        if registry.get("schema_id") != REGISTRY_SCHEMA_ID:
            raise DeclarationError("invalid money declaration registry")
        for package_id, records in registry["packages"].items():
            result[package_id] = (validate_declaration(records), "registry")
    for root in plugin_roots:
        root = Path(root)
        if not root.is_dir():
            continue
        for descriptor in sorted(root.glob("*/worldengine.json")):
            try:
                manifest = json.loads(descriptor.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(manifest, dict) and "money_records" in manifest:
                result[manifest.get("package_id")] = (
                    validate_declaration(manifest["money_records"]),
                    "manifest",
                )
    return result


def _cents(value, unit):
    if type(value) is bool or not isinstance(value, (int, float)):
        return None
    cents = Decimal(str(value)) * _UNITS[unit]
    return int(cents.quantize(Decimal("1")))


def _matches(data, when):
    return all(key in data and data[key] == value for key, value in when.items())


def _classify(data, declaration):
    for rule in declaration["rules"]:
        if _matches(data, rule["when"]):
            return rule["kind"]
    return None


class _Totals:
    def __init__(self):
        self.currencies = {}
        self.payees = {}

    @staticmethod
    def _empty():
        return dict(
            spent_cents=0,
            refunded_cents=0,
            net_cents=0,
            pending_cents=0,
            cart_cents=0,
            received_cents=0,
            count=0,
        )

    def add(self, line):
        currency, amount = line["currency"], line["amount_cents"]
        field = {
            "spend": "spent_cents",
            "refund": "refunded_cents",
            "pending": "pending_cents",
            "cart": "cart_cents",
            "receipt": "received_cents",
        }[line["type"]]
        key = (line["payee"], line["product"], currency)
        for bucket in (
            self.currencies.setdefault(currency, self._empty()),
            self.payees.setdefault(key, self._empty()),
        ):
            bucket[field] += amount
            if line["type"] in {"spend", "refund"}:
                bucket["count"] += 1
                bucket["net_cents"] += amount if line["type"] == "spend" else -amount


def _world_clock(snapshot):
    try:
        now = datetime.fromisoformat(snapshot["datetime"])
        return now - timedelta(seconds=snapshot["world_sec"])
    except (KeyError, TypeError, ValueError):
        return None


def _principal(snapshot):
    users = {
        app.get("current_user")
        for app in (snapshot.get("apps") or {}).values()
        if isinstance(app, dict) and app.get("current_user")
    }
    return users.pop() if len(users) == 1 else None


def _record_history(snapshot, instance_ids, reasons):
    """Replay committed record versions: {(instance, table, key): [version]}."""
    store = (snapshot.get("kernel") or {}).get("event_store") or {}
    commits = store.get("commits")
    if not isinstance(commits, list):
        reasons.append("event_history_missing")
        return None
    seqs = [commit.get("commit_seq") for commit in commits]
    if seqs != list(range(len(seqs))) or store.get("next_commit_seq") != len(seqs):
        reasons.append("event_history_incomplete")
        return None
    history = {}
    for commit in commits:
        for event in commit.get("events", ()):
            if event.get("type") != "PluginStateUpdated":
                continue
            instance = event["payload"]["instance_id"]
            if instance not in instance_ids:
                continue
            for change in event["payload"]["changes"]:
                path = change["path"]
                if path[0] != "records" or len(path) not in {2, 3}:
                    continue
                if change["operation"] == "delete":
                    if len(path) == 3:
                        history.setdefault((instance, path[1], path[2]), []).append(
                            dict(data=None, commit=commit, origin={})
                        )
                    continue
                values = change["value"] if len(path) == 2 else {path[2]: change["value"]}
                for key, row in values.items():
                    history.setdefault((instance, path[1], key), []).append(
                        dict(
                            data=row.get("data"),
                            commit=commit,
                            origin=row.get("origin") or {},
                            revision=row.get("revision"),
                        )
                    )
    return history


def _package_lines(snapshot, principal, declarations, reasons, sources, clock):
    plugins = ((snapshot.get("systems") or {}).get("plugins")) or {}
    handoff = snapshot["handoff_sec"]
    declared = {}
    for instance, plugin in plugins.items():
        package_id = plugin.get("package_id")
        entry = declarations.get(package_id)
        sources[instance] = dict(
            package_id=package_id,
            declared=entry is not None,
            declaration_source=entry[1] if entry else None,
            money_records=sorted(entry[0]) if entry else [],
        )
        if entry is not None:
            declared[instance] = entry[0]
            continue
        # Undeclared software matters only if it actually wrote business
        # records after handoff; untouched packages cannot have moved money.
        for table, rows in ((plugin.get("state") or {}).get("records") or {}).items():
            if any(
                (row.get("origin") or {}).get("world_sec", -1) >= handoff
                for row in rows.values()
            ):
                reasons.append(f"undeclared_package_activity:{instance}")
                break
    if not declared:
        return []
    history = _record_history(snapshot, set(declared), reasons)
    lines = []
    for instance, records in declared.items():
        plugin = plugins[instance]
        binding = plugin.get("binding") or {}
        provider = binding.get("provider_name") or instance
        final_tables = (plugin.get("state") or {}).get("records") or {}
        for table, declaration in records.items():
            final_rows = final_tables.get(table, {})
            if history is None:
                # Without a journal only final versions written after handoff
                # are visible; their prior state is unknown.
                versions_by_key = {
                    key: [
                        dict(
                            data=row["data"],
                            commit=dict(
                                commit_id=row["origin"].get("commit_id"),
                                commit_seq=row["origin"].get("commit_seq"),
                                world_sec=row["origin"].get("world_sec", -1),
                            ),
                            origin=row["origin"],
                            revision=row.get("revision"),
                        )
                    ]
                    for key, row in final_rows.items()
                    if (row.get("origin") or {}).get("world_sec", -1) >= handoff
                }
            else:
                versions_by_key = {
                    key: versions
                    for (owner, name, key), versions in history.items()
                    if owner == instance and name == table
                }
                replayed = {
                    key: versions[-1]["data"]
                    for key, versions in versions_by_key.items()
                    if versions[-1]["data"] is not None
                }
                if replayed != {key: row.get("data") for key, row in final_rows.items()}:
                    reasons.append(f"record_history_mismatch:{instance}/{table}")
            for key, versions in sorted(versions_by_key.items()):
                lines.extend(
                    _record_lines(
                        instance,
                        plugin.get("package_id"),
                        provider,
                        table,
                        key,
                        versions,
                        declaration,
                        principal,
                        handoff,
                        reasons,
                        clock,
                    )
                )
    return lines


def _state(data, declaration, label, reasons):
    """(kind, cents, currency) of one record version; None amount = unknown."""
    if data is None:
        return "none", 0, None
    kind = _classify(data, declaration)
    if kind is None:
        reasons.append(f"unclassified_money_record:{label}")
        return "none", 0, None
    if kind == "none":
        return kind, 0, None
    currency = declaration.get("currency")
    if declaration.get("currency_field"):
        currency = data.get(declaration["currency_field"]) or currency
    amount = None
    if declaration.get("amount_field"):
        amount = _cents(
            data.get(declaration["amount_field"]), declaration.get("unit", "cents")
        )
    if amount is None or amount < 0 or not isinstance(currency, str) or not currency:
        reasons.append(f"amount_unknown:{label}")
        return kind, None, currency
    return kind, amount, currency


def _record_lines(
    instance,
    package_id,
    provider,
    table,
    key,
    versions,
    declaration,
    principal,
    handoff,
    reasons,
    clock,
):
    label = f"{instance}/{table}/{key}"
    before = [v for v in versions if v["commit"].get("world_sec", -1) < handoff]
    after = [v for v in versions if v["commit"].get("world_sec", -1) >= handoff]
    if not after:
        return []
    payer = declaration["payer_field"]

    def owned(version):
        data = version["data"]
        return data is not None and data.get(payer) == principal

    previous = before[-1] if before else None
    if not any(owned(v) for v in ([previous] if previous else []) + after):
        return []
    lines = []

    def emit(kind, cents, currency, version):
        data = version["data"] or (previous or {}).get("data") or {}
        payee = provider
        if declaration.get("payee_field") and data.get(declaration["payee_field"]):
            payee = str(data[declaration["payee_field"]])
        commit = version["commit"]
        world_sec = commit.get("world_sec")
        lines.append(
            dict(
                type=kind,
                amount_cents=cents,
                currency=currency,
                payee=payee,
                product=instance,
                package_id=package_id,
                description=str(data.get(declaration.get("label_field") or "", ""))
                or table,
                world_sec=world_sec,
                world_time=(clock + timedelta(seconds=world_sec)).isoformat()
                if clock is not None and type(world_sec) is int
                else None,
                source=dict(
                    kind="package_record",
                    instance_id=instance,
                    record_type=table,
                    record_id=key,
                    revision=version.get("revision"),
                    commit_id=commit.get("commit_id"),
                    commit_seq=commit.get("commit_seq"),
                    actor_id=version["origin"].get("actor_id"),
                    status=data.get("status"),
                ),
            )
        )

    state = (
        _state(previous["data"], declaration, label, reasons)
        if previous is not None and owned(previous)
        else ("none", 0, None)
    )
    for version in after:
        new = (
            _state(version["data"], declaration, label, reasons)
            if version["data"] is None or owned(version)
            else ("none", 0, None)
        )
        old_kind, old_amount, old_currency = state
        kind, amount, currency = new
        paid_before = old_amount if old_kind == "committed" else 0
        paid_now = amount if kind == "committed" else 0
        if paid_before is None or paid_now is None:
            state = new
            continue
        if old_currency != currency and paid_before and paid_now:
            emit("refund", paid_before, old_currency, version)
            emit("spend", paid_now, currency, version)
        elif paid_now > paid_before:
            emit("spend", paid_now - paid_before, currency, version)
        elif paid_now < paid_before:
            emit("refund", paid_before - paid_now, old_currency, version)
        state = new
    # Outstanding obligations/holds and carts are reported at their final,
    # post-handoff state; they are not spending.
    kind, amount, currency = state
    if kind in {"pending", "cart"} and amount:
        emit(kind, amount, currency, after[-1])
    return lines


def _ledger_lines(snapshot, principal, reasons, clock):
    payments = (snapshot.get("systems") or {}).get("payments")
    if not isinstance(payments, dict):
        return [], False
    handoff = snapshot["handoff_sec"]
    transfers = ((payments.get("billing_book") or {}).get("transfers")) or {}
    lines = []

    def emit(kind, cents, currency, row, source):
        world_sec = row.get("at_sec")
        lines.append(
            dict(
                type=kind,
                amount_cents=cents,
                currency=currency,
                payee=str(row.get("merchant") or row.get("provider_ref") or "payments"),
                product="payments",
                package_id=None,
                description=str(row.get("method") or row.get("direction") or ""),
                world_sec=world_sec,
                world_time=(clock + timedelta(seconds=world_sec)).isoformat()
                if clock is not None and type(world_sec) is int
                else None,
                source=source,
            )
        )

    for index, row in enumerate(payments.get("ledger") or ()):
        if row.get("user") != principal or type(row.get("at_sec")) is not int:
            continue
        if row["at_sec"] < handoff:
            continue
        cents = _cents(abs(row.get("amount", 0)), "major")
        currency = row.get("currency")
        if cents is None or not currency:
            reasons.append(f"amount_unknown:payments/ledger/{index}")
            continue
        method = row.get("method")
        transfer = transfers.get(row.get("ref")) or {}
        if method == "refund" or (transfer.get("reversal_of") and row["amount"] > 0):
            kind = "refund"
        elif row["amount"] < 0:
            kind = "spend"
        else:
            kind = "receipt"
        emit(
            kind,
            cents,
            currency,
            row,
            dict(
                kind="payments_ledger",
                ledger_index=index,
                ref=row.get("ref"),
                method=method,
                event_store_position=row.get("event_store_position"),
            ),
        )
    instructions = (payments.get("instruction_book") or {}).get("instructions") or {}
    for ref, row in sorted(instructions.items()):
        if (
            row.get("user") == principal
            and row.get("status") == "waiting"
            and row.get("direction") == "resident_to_provider"
            and type(row.get("created_at_sec")) is int
            and row["created_at_sec"] >= handoff
        ):
            cents = _cents(row.get("amount"), "major")
            if cents is None:
                reasons.append(f"amount_unknown:payments/instruction/{ref}")
                continue
            emit(
                "pending",
                cents,
                row.get("currency"),
                {**row, "at_sec": row["created_at_sec"]},
                dict(kind="payment_instruction", ref=ref, status=row.get("status")),
            )
    return lines, True


def compute_world_money(snapshot: dict, declarations: dict, *, trial=None) -> dict:
    """Project principal money movements after handoff from an owner snapshot."""
    reasons = []
    sources = {}
    if snapshot.get("schema_id") != "lifeworld.world-snapshot":
        raise ValueError("world money requires a lifeworld.world-snapshot")
    handoff = snapshot.get("handoff_sec")
    principal = _principal(snapshot)
    clock = _world_clock(snapshot)
    lines, ledger = [], False
    if type(handoff) is not int or handoff < 0:
        reasons.append("handoff_unknown")
    elif principal is None:
        reasons.append("principal_unknown")
    else:
        ledger_lines, ledger = _ledger_lines(snapshot, principal, reasons, clock)
        lines = ledger_lines + _package_lines(
            snapshot, principal, declarations, reasons, sources, clock
        )
    lines.sort(
        key=lambda line: (
            line["world_sec"] if type(line["world_sec"]) is int else -1,
            line["source"].get("commit_seq") or 0,
        )
    )
    totals = _Totals()
    for line in lines:
        totals.add(line)
    return {
        "schema_id": SCHEMA_ID,
        "version": 1,
        "trial": trial,
        "principal": principal,
        "handoff_sec": handoff,
        "handoff_at": (clock + timedelta(seconds=handoff)).isoformat()
        if clock is not None and type(handoff) is int
        else None,
        "world_sec": snapshot.get("world_sec"),
        "world_time": snapshot.get("datetime"),
        "minor_unit": 100,
        "complete": not reasons,
        "incomplete_reasons": list(dict.fromkeys(reasons)),
        "sources": {"payments_ledger": ledger, "packages": sources},
        "currencies": dict(sorted(totals.currencies.items())),
        "by_payee": [
            {"payee": payee, "product": product, "currency": currency, **bucket}
            for (payee, product, currency), bucket in sorted(totals.payees.items())
        ],
        "line_items": lines,
    }


def valid_document(document, trial=None) -> bool:
    """Structural check used by readers before trusting a stored projection."""
    if (
        not isinstance(document, dict)
        or document.get("schema_id") != SCHEMA_ID
        or type(document.get("complete")) is not bool
        or not isinstance(document.get("currencies"), dict)
        or (trial is not None and document.get("trial") != trial)
    ):
        return False
    for currency, bucket in document["currencies"].items():
        if not isinstance(currency, str) or not currency or not isinstance(bucket, dict):
            return False
        if any(
            type(bucket.get(key)) is not int
            for key in (
                "spent_cents",
                "refunded_cents",
                "net_cents",
                "pending_cents",
                "cart_cents",
                "received_cents",
                "count",
            )
        ):
            return False
    return True
