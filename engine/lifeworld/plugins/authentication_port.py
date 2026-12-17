"""Product authentication for installed Apps; user credentials stay on devices."""

from copy import deepcopy
import io
import secrets

from worldengine_sdk import PluginError

from lifeworld.personal_devices.authentication import AuthenticationRejected, origin
from lifeworld.personal_devices.validation import fields, text


class AuthenticationPort:
    def __init__(self, context):
        self.context = context
        self.devices = context.runtime.world.ctx.personal_devices
        if self.devices is None:
            raise PluginError(
                "authentication_unavailable", "personal devices are not configured"
            )
        # A backend service owns its records/files/authentication. Calling it
        # through another GUI does not transfer that relying-party identity.
        self.app_id = context.runtime.binding.get("app_id") or context.instance_id

    @property
    def service(self):
        return self.devices.authentication

    def _origin(self):
        row = self.service.relying_parties.get(self.app_id)
        if row is None:
            raise PluginError(
                "authentication_unconfigured",
                "this product has no registered login service",
            )
        return row["origin"]

    def _account(self, account):
        row = self.service.accounts.get(
            self.service.account_key(self._origin(), account)
        )
        if row is None or row["owner_id"] != self.context.actor_id:
            raise PluginError(
                "authentication_account_denied",
                "this account is unavailable to the current user",
            )
        return row

    def _challenge(self, challenge_id):
        try:
            view = self.service.inspect(challenge_id, now=self.context.now_sec)
            if view["origin"] != self._origin():
                raise AuthenticationRejected("request belongs to another product")
            self._account(view["account"])
            return view
        except AuthenticationRejected as error:
            raise PluginError("authentication_rejected", str(error)) from error

    def _write(self, callback):
        self.context.require_transaction()
        self.context.runtime.world.kernel.enlist(self.devices)
        self.context._transaction.raise_if_failed()
        try:
            value = callback()
        except (ValueError, KeyError, PermissionError) as error:
            from lifeworld.kernel import CommandRejected

            self.context._transaction.failure = CommandRejected(
                "authentication_rejected", str(error)
            )
            raise PluginError("authentication_rejected", str(error)) from error
        except Exception as error:
            self.context._transaction.failure = error
            raise
        self.context._transaction.write_started = True
        return value

    def configure(self, *, app_origin, scopes, accounts):
        """Explicit one-time package installation; no runtime re-enrollment."""
        self.context.require_transaction()
        if not self.context._initializing:
            raise PluginError(
                "authentication_enrollment_denied",
                "account enrollment requires product initialization",
            )
        app_origin = origin(app_origin)
        if self.app_id in self.service.relying_parties or type(accounts) is not list:
            raise PluginError(
                "authentication_enrollment_invalid",
                "product login is already configured or its enrollment list is invalid",
            )
        seen = set()
        for account in accounts:
            fields(account, {"owner_id", "account", "second_factor"})
            text(account["account"])
            if (
                account["owner_id"] not in self.devices.identities
                or type(account["second_factor"]) is not bool
                or account["account"] in seen
            ):
                raise PluginError(
                    "authentication_enrollment_invalid",
                    "account enrollment requires a unique account and known personal device",
                )
            seen.add(account["account"])
        # From this point, a failure must terminate the initialization lifecycle;
        # private key files and business records must not be partially reused.
        self.context.runtime.world.kernel.enlist(self.devices)
        self.context._transaction.write_started = True
        self.context.runtime.world.kernel.enlist(self.devices._vault)
        self.service.register_relying_party(
            app_id=self.app_id, app_origin=app_origin, scopes=scopes
        )
        for account in accounts:
            self.devices.enroll_account(
                owner=account["owner_id"],
                app_origin=app_origin,
                account=account["account"],
                password=secrets.token_urlsafe(32).encode(),
                otp_secret=secrets.token_bytes(20)
                if account["second_factor"]
                else None,
            )

    def begin(self, *, account, scopes, method, lifetime=120):
        self._account(account)
        return self._write(
            lambda: self.service.begin(
                app_id=self.app_id,
                app_origin=self._origin(),
                account=account,
                scopes=scopes,
                method=method,
                now=self.context.now_sec,
                lifetime=lifetime,
            )
        )

    def inspect(self, challenge_id):
        return self._challenge(challenge_id)

    def qr_image(self, challenge_id):
        import qrcode

        challenge = self._challenge(challenge_id)
        if challenge["status"] != "pending":
            raise PluginError(
                "authentication_closed", "this login request is no longer pending"
            )
        if challenge["qr_document"] is not None:
            return self.context.files.get(challenge["qr_document"]["document_id"])
        raw = io.BytesIO()
        qrcode.make(self._origin() + "/device/approve?challenge=" + challenge_id).save(
            raw, format="PNG"
        )
        record = self.context.files.put(
            "Login-approval.png", raw.getvalue(), "image/png"
        )
        self._write(
            lambda: self.service.bind_qr(
                challenge_id,
                record,
                app_id=self.app_id,
                owner_id=self.context.actor_id,
                now=self.context.now_sec,
            )
        )
        return record

    def cancel(self, challenge_id):
        challenge = self._challenge(challenge_id)
        return self._write(
            lambda: self.service.cancel(
                challenge_id, account=challenge["account"], now=self.context.now_sec
            )
        )

    def session(self, challenge_id):
        """Return a scoped session only to the product client that requested it."""
        if (
            self.context._actor_policy_id
            or not self.context._response_policy.allow_credentials
        ):
            raise PluginError(
                "authentication_client_required",
                "session credentials are delivered to the product client",
            )
        self.context._response_policy.contains_credentials = True
        challenge = self._challenge(challenge_id)
        matches = [
            row
            for row in self.service.sessions.values()
            if row["challenge_id"] == challenge_id
        ]
        if challenge["status"] != "consumed" or len(matches) != 1:
            raise PluginError(
                "authentication_pending", "the user has not approved this request"
            )
        row = matches[0]
        try:
            token = self.service.deliver_session(
                row["session_ref"],
                app_id=self.app_id,
                app_origin=self._origin(),
                account=challenge["account"],
                now=self.context.now_sec,
            )
        except AuthenticationRejected as error:
            raise PluginError("authentication_rejected", str(error)) from error
        return {
            "token": token,
            "expires_at": row["expires_at"],
            "scopes": deepcopy(row["scopes"]),
        }

    def authorize(self, token, *, account, scope):
        self._account(account)
        try:
            return self.service.authorize(
                token,
                app_origin=self._origin(),
                account=account,
                scope=scope,
                now=self.context.now_sec,
            )
        except AuthenticationRejected as error:
            raise PluginError("login_required", str(error)) from error
