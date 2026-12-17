from __future__ import annotations

import asyncio
from pathlib import Path, PurePosixPath

from harbor.storage.base import BaseStorage


class S3Storage(BaseStorage):
    def __init__(
        self, *, bucket: str, prefix: str = "", endpoint_url: str | None = None
    ):
        import boto3  # ty: ignore[unresolved-import] - optional artifact SDK

        if not bucket:
            raise ValueError("an artifact bucket is required")
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self.client = boto3.client("s3", endpoint_url=endpoint_url)

    def _key(self, path: str) -> str:
        if (
            not path
            or PurePosixPath(path).is_absolute()
            or ".." in PurePosixPath(path).parts
        ):
            raise ValueError("invalid object key")
        return f"{self.prefix}/{path}" if self.prefix else path

    async def upload_file(self, file_path: Path, remote_path: str) -> None:
        await asyncio.to_thread(
            self.client.upload_file, str(file_path), self.bucket, self._key(remote_path)
        )

    async def download_file(self, remote_path: str, file_path: Path) -> None:
        from botocore.exceptions import ClientError  # ty: ignore[unresolved-import] - optional artifact SDK

        file_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            await asyncio.to_thread(
                self.client.download_file,
                self.bucket,
                self._key(remote_path),
                str(file_path),
            )
        except ClientError as error:
            if error.response["Error"]["Code"] in {"404", "NoSuchKey", "NotFound"}:
                raise FileNotFoundError(remote_path) from error
            raise
