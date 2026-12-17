"""App-owned asynchronous work; no access to another App's private future state."""

from .kernel_protocol import CapabilityDenied


class AppAsyncPort:
    def __init__(self, queue, permissions, actor):
        self._queue, self._permissions, self._actor = queue, permissions, actor

    @property
    def app_id(self):
        return self._permissions.app_id

    def _grant(self, operation, ref):
        self._permissions.kernel_grant_for("async.request." + operation, "async:" + ref)

    def _identity(self, app_id, user_ref):
        if app_id != self.app_id or user_ref != self._actor():
            raise CapabilityDenied(
                "an App may only change its own signed-in user's work"
            )

    @property
    def actions(self):
        rows = {}
        for ref, action in self._queue.actions.items():
            if action.app_id == self.app_id and action.user_ref == self._actor():
                self._grant("read", ref)
                rows[ref] = action
        return rows

    def get(self, ref):
        self._grant("read", ref)
        action = self._queue.get(ref)
        if (
            action is None
            or action.app_id != self.app_id
            or action.user_ref != self._actor()
        ):
            return None
        return action

    def submit(self, action):
        self._identity(action.app_id, action.user_ref)
        self._grant("submit", action.ref)
        return self._queue.submit(action)

    def respond(self, ref, *, app_id, user_ref, **options):
        self._identity(app_id, user_ref)
        self._grant("respond", ref)
        if self.get(ref) is None:
            raise CapabilityDenied(
                "asynchronous work does not belong to this App and user"
            )
        return self._queue.respond(ref, app_id=app_id, user_ref=user_ref, **options)

    def cancel(self, ref, *, app_id, user_ref):
        self._identity(app_id, user_ref)
        self._grant("cancel", ref)
        if self.get(ref) is None:
            return False
        return self._queue.cancel(ref, app_id=app_id, user_ref=user_ref)
