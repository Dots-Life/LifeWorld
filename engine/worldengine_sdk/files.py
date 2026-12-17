"""File capabilities bound to the calling app and person."""

from __future__ import annotations


class FileStoreUnavailable(RuntimeError):
    pass


class Files:
    def __init__(self, store, owner_id: str, app_id: str, clock, *, require_write=None):
        if store is None:
            raise FileStoreUnavailable("file storage is not configured for this world")
        self._require_write = require_write
        self._store, self._owner, self._app, self._clock = (
            store,
            owner_id,
            app_id,
            clock,
        )

    def put(
        self, display_name: str, content: bytes, mime: str = "application/octet-stream"
    ):
        if self._require_write is not None:
            self._require_write()
        return self._store.put(
            owner_id=self._owner,
            app_id=self._app,
            display_name=display_name,
            mime=mime,
            content=content,
            world_time=self._clock.iso(),
        )

    def read(self, handle: str) -> bytes:
        # A missing or foreign handle is an ordinary capability rejection.
        # Check metadata separately so corrupt or unreadable backing bytes
        # still fail as a storage fault, rather than a business rejection.
        self.get(handle)
        return self._store.read(handle, owner_id=self._owner, app_id=self._app)

    def get(self, handle: str):
        from . import PluginError

        try:
            return self._store.public_record(
                handle, owner_id=self._owner, app_id=self._app
            )
        except (KeyError, PermissionError) as error:
            raise PluginError(
                "file_unavailable", "文件不存在或尚未授权给当前应用。"
            ) from error

    def share(self, handle: str, target_app_id: str, *, delivery_id: str):
        if self._require_write is not None:
            self._require_write()
        self.get(handle)
        return self._store.share(
            handle,
            owner_id=self._owner,
            app_id=self._app,
            target_app_id=target_app_id,
            delivery_id=delivery_id,
            world_time=self._clock.iso(),
        )
