"""Publish transport grants within the existing Environment/Engine lifetime."""

import os
from urllib.parse import urlsplit


class RuntimeIngress:
    def __init__(self, environment, root, base_url):
        from lifeworld.service_ingress.registry import Registry

        parsed = urlsplit(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("runtime ingress requires an HTTP(S) origin")
        if parsed.query or parsed.fragment or parsed.username or parsed.password:
            raise ValueError("runtime ingress URL cannot contain credentials or query")
        if ".." in parsed.path.split("/"):
            raise ValueError("runtime ingress URL path is invalid")
        self.environment = environment
        self.registry = Registry(root)
        self.base_url = base_url.rstrip("/")
        self.grants = {}

    @classmethod
    def configured(cls, environment):
        root = os.environ.get("LIFEWORLD_RUNTIME_INGRESS_STATE")
        base = os.environ.get("LIFEWORLD_RUNTIME_INGRESS_URL")
        if bool(root) != bool(base):
            raise ValueError("runtime ingress requires both state and public origin")
        return cls(environment, root, base) if root else None

    def register(self, scope, url, *, hosts=()):
        env = self.environment
        grant = self.registry.register(
            env.session_id,
            scope,
            url=url,
            lifetime_sec=int(env._kwargs.get("native_host_lifetime_sec", 86400)),
            hosts=hosts,
        )
        self.grants[scope] = {
            "url": self.base_url + grant["url_path"],
            "headers": grant["headers"],
        }

    def prepare(self):
        env = self.environment
        if (
            env._engine.config.gateway_url_template
            or env._engine.config.native_gateway_url_template
        ):
            raise ValueError(
                "runtime ingress requires direct controller Engine destinations, not public URL templates"
            )
        self.register("artifacts", env._kwargs["native_bundle"]["url"])
        self.register("models", os.environ["LIFEWORLD_MODEL_BASE_URL"])

    def bind_engine(self):
        engine = self.environment._engine
        # These remain the DSW-reachable resolved service endpoints. The guest
        # transport is constructed separately; controller diagnostics stay direct.
        self.register(
            "products",
            engine.public_base_url,
            hosts=[host for _, host in engine.config.gui_hosts],
        )
        self.register("time", engine.native_base_url)

    def upstream(self, scope):
        return {
            **self.grants[scope],
            "host_mode": "upstream",
            "forward_product_host": scope == "products",
        }

    def native_time(self):
        direct = self.environment._engine.native_time_connection()
        grant = self.grants["time"]
        return {
            "url": grant["url"] + "/native-time",
            "headers": {**direct["headers"], **grant["headers"]},
        }

    def bundle(self):
        grant = self.grants["artifacts"]
        return {"url": grant["url"] + "/bundle", "headers": grant["headers"]}

    def renew_workspace(self, seconds):
        if not self.environment.persistent_workspace:
            raise ValueError("only the Workspace owner can extend service retention")
        from lifeworld.service_ingress.registry import TOKEN_HEADER

        return {
            scope: self.registry.renew(
                self.environment.session_id,
                scope,
                token=grant["headers"][TOKEN_HEADER],
                lifetime_sec=seconds,
            )
            for scope, grant in self.grants.items()
        }

    def bind_workspace_execution(self, run_id, token, seconds):
        if not self.environment.persistent_workspace:
            raise ValueError("benchmark grants cannot bind personal executions")
        self.registry.bind_execution(
            self.environment.session_id, run_id, token=token, lifetime_sec=seconds
        )

    def renew_workspace_execution(self, run_id, seconds):
        if not self.environment.persistent_workspace:
            raise ValueError("benchmark executions cannot renew workspace authority")
        return self.registry.renew_execution(
            self.environment.session_id, run_id, lifetime_sec=seconds
        )

    def release_workspace_execution(self, run_id):
        digest = self.registry.release_execution(self.environment.session_id, run_id)
        if digest is None:
            return
        import json
        from pathlib import Path

        path = (
            Path(os.environ["LIFEWORLD_MODEL_GATEWAY_STATE"])
            / "identities"
            / (digest + ".json")
        )
        if path.exists():
            identity = json.loads(path.read_text())
            if identity.get("trial") != run_id or identity.get("principal") != "agent":
                raise ValueError("model credential does not belong to the retired Run")
            path.unlink()
