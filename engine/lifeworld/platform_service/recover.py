"""Restore a verified checkpoint and reconcile disk loss before serving traffic."""

import json
import os
from pathlib import Path

from .checkpoint import atomic_bytes, restore_latest


def main():
    database = Path(os.environ["LIFEWORLD_ARCHIVE_DATABASE"])
    state = Path(os.environ["LIFEWORLD_DEVELOPMENT_ROOT"])
    backups = Path(os.environ["LIFEWORLD_DB_BACKUP_DIR"])
    ledger = Path(os.environ["LIFEWORLD_RESOURCE_LEDGER_ROOT"])
    database.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    pending = database.parent / "cold-reconciliation.pending.json"
    if not database.exists() and not pending.exists():
        atomic_bytes(pending, json.dumps({"reason": "local_database_missing"}).encode())
    restored = restore_latest(database, backups)
    state.mkdir(parents=True, exist_ok=True)
    link = state / "development.sqlite3"
    if not link.is_symlink():
        if link.exists():
            raise ValueError(
                "platform catalog must point to its configured local database"
            )
        link.symlink_to(database)
    if link.resolve() != database.resolve():
        raise ValueError("platform database symlink points to another local owner")
    if pending.exists():
        from harbor.content_development.cold_recovery import (
            replay_control,
            reconcile_lost_spool,
        )
        from harbor.content_development.store import DevelopmentStore

        store = DevelopmentStore(state)
        try:
            admitted = replay_control(store, ledger)
            lost = reconcile_lost_spool(
                store, Path(os.environ["LIFEWORLD_TRIAL_SPOOL_ROOT"]), admitted
            )
        finally:
            store.close()
        atomic_bytes(
            database.parent / "cold-reconciliation.json",
            json.dumps(
                {
                    "checkpoint": restored,
                    "durable_allocations": len(admitted),
                    "unavailable_evidence_trials": lost,
                }
            ).encode(),
        )
        pending.unlink()
        print(
            json.dumps({"recovered": True, "unavailable_evidence_trials": len(lost)}),
            flush=True,
        )
    else:
        print(
            json.dumps({"recovered": False, "local_database_verified": True}),
            flush=True,
        )


if __name__ == "__main__":
    main()
