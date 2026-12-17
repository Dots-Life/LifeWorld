"""Synchronize one requested alias in a worker without replacing its Router."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from weakref import WeakKeyDictionary

from .configuration import model_digest
from .registry import bound_registry, registered_snapshot, resolved_model

_locks = WeakKeyDictionary()


async def ensure_model(state, name):
    if bound_registry(state) is None:
        return None
    loop = asyncio.get_running_loop()
    lock = _locks.setdefault(loop, asyncio.Lock())
    async with lock:
        snapshot = await asyncio.to_thread(registered_snapshot, state)
        model = next(
            (row for row in snapshot["models"] if row["model_name"] == name), None
        )
        if model is None:
            raise ValueError("model alias is not registered")
        from litellm.proxy import proxy_server

        router = proxy_server.llm_router
        if router is None:
            raise RuntimeError("model router is not ready")
        from .registry import model_version

        version = model_version(snapshot, name)
        # The version is part of the identity: a key rotation keeps the
        # definition digest but must still load the new private credential.
        wanted = "lifeworld-" + model_digest(model) + ("" if version == 1 else f"-v{version}")
        loaded = [
            row for row in router.model_list if row.get("model_name") == name
        ]
        if not any(
            (row.get("model_info") or {}).get("id") == wanted for row in loaded
        ):
            from litellm.types.router import Deployment

            deployment = await asyncio.to_thread(resolved_model, model)
            deployment = deepcopy(deployment)
            deployment["model_info"]["id"] = wanted
            # An edited alias (new registry version) replaces its deployment.
            # Requests already routed keep the deployment object they hold.
            for row in loaded:
                router.delete_deployment((row.get("model_info") or {}).get("id"))
            router.add_deployment(Deployment(**deployment))
            if name not in router.get_model_names():
                raise RuntimeError("new model deployment was not registered")
            # The request selector consults both Router and proxy model list.
            if proxy_server.llm_model_list is None:
                raise RuntimeError("model proxy list is not ready")
            proxy_server.llm_model_list[:] = [
                row
                for row in proxy_server.llm_model_list
                if row.get("model_name") != name
            ] + [deepcopy(model)]
        return {
            "schema_id": "lifeworld.model-registry",
            "revision": snapshot["revision"],
            "model": model,
            "version": version,
            "availability": snapshot["availability"][name],
            "digest": model_digest(model),
        }
