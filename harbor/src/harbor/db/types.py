"""Auto-generated Supabase types. Do not edit manually.

Regenerate with:
    npx supabase gen types --lang python \
        --db-url "postgresql://postgres:$SUPABASE_DB_PASSWORD@$SUPABASE_DB_HOST:5432/postgres"
"""

from __future__ import annotations

import datetime
import uuid
from typing import (
    Annotated,
    Any,
    Literal,
    NotRequired,
    TypeAlias,
    TypedDict,
)

from pydantic import BaseModel, Field, Json

PublicOrgRole: TypeAlias = Literal["owner", "publisher"]

PublicPackageType: TypeAlias = Literal["task", "dataset"]

PublicPackageVisibility: TypeAlias = Literal["public", "private"]


class PublicOrganization(BaseModel):
    created_at: datetime.datetime | None = Field(alias="created_at")
    display_name: str | None = Field(alias="display_name")
    id: uuid.UUID = Field(alias="id")
    name: str = Field(alias="name")


class PublicOrganizationInsert(TypedDict):
    created_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="created_at")]
    ]
    display_name: NotRequired[Annotated[str | None, Field(alias="display_name")]]
    id: NotRequired[Annotated[uuid.UUID, Field(alias="id")]]
    name: Annotated[str, Field(alias="name")]


class PublicOrganizationUpdate(TypedDict):
    created_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="created_at")]
    ]
    display_name: NotRequired[Annotated[str | None, Field(alias="display_name")]]
    id: NotRequired[Annotated[uuid.UUID, Field(alias="id")]]
    name: NotRequired[Annotated[str, Field(alias="name")]]


class PublicUser(BaseModel):
    avatar_url: str | None = Field(alias="avatar_url")
    created_at: datetime.datetime | None = Field(alias="created_at")
    display_name: str | None = Field(alias="display_name")
    github_id: int | None = Field(alias="github_id")
    github_username: str | None = Field(alias="github_username")
    id: uuid.UUID = Field(alias="id")


class PublicUserInsert(TypedDict):
    avatar_url: NotRequired[Annotated[str | None, Field(alias="avatar_url")]]
    created_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="created_at")]
    ]
    display_name: NotRequired[Annotated[str | None, Field(alias="display_name")]]
    github_id: NotRequired[Annotated[int | None, Field(alias="github_id")]]
    github_username: NotRequired[Annotated[str | None, Field(alias="github_username")]]
    id: Annotated[uuid.UUID, Field(alias="id")]


class PublicUserUpdate(TypedDict):
    avatar_url: NotRequired[Annotated[str | None, Field(alias="avatar_url")]]
    created_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="created_at")]
    ]
    display_name: NotRequired[Annotated[str | None, Field(alias="display_name")]]
    github_id: NotRequired[Annotated[int | None, Field(alias="github_id")]]
    github_username: NotRequired[Annotated[str | None, Field(alias="github_username")]]
    id: NotRequired[Annotated[uuid.UUID, Field(alias="id")]]


class PublicTaskVersion(BaseModel):
    agent_config: Json[Any] | None = Field(alias="agent_config")
    archive_path: str = Field(alias="archive_path")
    authors: Json[Any] | None = Field(alias="authors")
    content_hash: str = Field(alias="content_hash")
    description: str | None = Field(alias="description")
    environment_config: Json[Any] | None = Field(alias="environment_config")
    id: uuid.UUID = Field(alias="id")
    instruction: str | None = Field(alias="instruction")
    keywords: list[str] | None = Field(alias="keywords")
    metadata: Json[Any] | None = Field(alias="metadata")
    package_id: uuid.UUID = Field(alias="package_id")
    published_at: datetime.datetime | None = Field(alias="published_at")
    published_by: uuid.UUID | None = Field(alias="published_by")
    readme: str | None = Field(alias="readme")
    revision: int = Field(alias="revision")
    verifier_config: Json[Any] | None = Field(alias="verifier_config")
    yanked_at: datetime.datetime | None = Field(alias="yanked_at")
    yanked_by: uuid.UUID | None = Field(alias="yanked_by")
    yanked_reason: str | None = Field(alias="yanked_reason")


class PublicTaskVersionInsert(TypedDict):
    agent_config: NotRequired[Annotated[Json[Any] | None, Field(alias="agent_config")]]
    archive_path: Annotated[str, Field(alias="archive_path")]
    authors: NotRequired[Annotated[Json[Any] | None, Field(alias="authors")]]
    content_hash: Annotated[str, Field(alias="content_hash")]
    description: NotRequired[Annotated[str | None, Field(alias="description")]]
    environment_config: NotRequired[
        Annotated[Json[Any] | None, Field(alias="environment_config")]
    ]
    id: NotRequired[Annotated[uuid.UUID, Field(alias="id")]]
    instruction: NotRequired[Annotated[str | None, Field(alias="instruction")]]
    keywords: NotRequired[Annotated[list[str] | None, Field(alias="keywords")]]
    metadata: NotRequired[Annotated[Json[Any] | None, Field(alias="metadata")]]
    package_id: Annotated[uuid.UUID, Field(alias="package_id")]
    published_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="published_at")]
    ]
    published_by: NotRequired[Annotated[uuid.UUID | None, Field(alias="published_by")]]
    readme: NotRequired[Annotated[str | None, Field(alias="readme")]]
    revision: Annotated[int, Field(alias="revision")]
    verifier_config: NotRequired[
        Annotated[Json[Any] | None, Field(alias="verifier_config")]
    ]
    yanked_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="yanked_at")]
    ]
    yanked_by: NotRequired[Annotated[uuid.UUID | None, Field(alias="yanked_by")]]
    yanked_reason: NotRequired[Annotated[str | None, Field(alias="yanked_reason")]]


class PublicTaskVersionUpdate(TypedDict):
    agent_config: NotRequired[Annotated[Json[Any] | None, Field(alias="agent_config")]]
    archive_path: NotRequired[Annotated[str, Field(alias="archive_path")]]
    authors: NotRequired[Annotated[Json[Any] | None, Field(alias="authors")]]
    content_hash: NotRequired[Annotated[str, Field(alias="content_hash")]]
    description: NotRequired[Annotated[str | None, Field(alias="description")]]
    environment_config: NotRequired[
        Annotated[Json[Any] | None, Field(alias="environment_config")]
    ]
    id: NotRequired[Annotated[uuid.UUID, Field(alias="id")]]
    instruction: NotRequired[Annotated[str | None, Field(alias="instruction")]]
    keywords: NotRequired[Annotated[list[str] | None, Field(alias="keywords")]]
    metadata: NotRequired[Annotated[Json[Any] | None, Field(alias="metadata")]]
    package_id: NotRequired[Annotated[uuid.UUID, Field(alias="package_id")]]
    published_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="published_at")]
    ]
    published_by: NotRequired[Annotated[uuid.UUID | None, Field(alias="published_by")]]
    readme: NotRequired[Annotated[str | None, Field(alias="readme")]]
    revision: NotRequired[Annotated[int, Field(alias="revision")]]
    verifier_config: NotRequired[
        Annotated[Json[Any] | None, Field(alias="verifier_config")]
    ]
    yanked_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="yanked_at")]
    ]
    yanked_by: NotRequired[Annotated[uuid.UUID | None, Field(alias="yanked_by")]]
    yanked_reason: NotRequired[Annotated[str | None, Field(alias="yanked_reason")]]


class PublicDatasetVersion(BaseModel):
    authors: Json[Any] | None = Field(alias="authors")
    content_hash: str | None = Field(alias="content_hash")
    description: str | None = Field(alias="description")
    id: uuid.UUID = Field(alias="id")
    package_id: uuid.UUID = Field(alias="package_id")
    published_at: datetime.datetime | None = Field(alias="published_at")
    published_by: uuid.UUID | None = Field(alias="published_by")
    revision: int = Field(alias="revision")


class PublicDatasetVersionInsert(TypedDict):
    authors: NotRequired[Annotated[Json[Any] | None, Field(alias="authors")]]
    content_hash: NotRequired[Annotated[str | None, Field(alias="content_hash")]]
    description: NotRequired[Annotated[str | None, Field(alias="description")]]
    id: NotRequired[Annotated[uuid.UUID, Field(alias="id")]]
    package_id: Annotated[uuid.UUID, Field(alias="package_id")]
    published_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="published_at")]
    ]
    published_by: NotRequired[Annotated[uuid.UUID | None, Field(alias="published_by")]]
    revision: Annotated[int, Field(alias="revision")]


class PublicDatasetVersionUpdate(TypedDict):
    authors: NotRequired[Annotated[Json[Any] | None, Field(alias="authors")]]
    content_hash: NotRequired[Annotated[str | None, Field(alias="content_hash")]]
    description: NotRequired[Annotated[str | None, Field(alias="description")]]
    id: NotRequired[Annotated[uuid.UUID, Field(alias="id")]]
    package_id: NotRequired[Annotated[uuid.UUID, Field(alias="package_id")]]
    published_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="published_at")]
    ]
    published_by: NotRequired[Annotated[uuid.UUID | None, Field(alias="published_by")]]
    revision: NotRequired[Annotated[int, Field(alias="revision")]]


class PublicTaskVersionFile(BaseModel):
    content_hash: str = Field(alias="content_hash")
    created_at: datetime.datetime | None = Field(alias="created_at")
    id: uuid.UUID = Field(alias="id")
    path: str = Field(alias="path")
    size_bytes: int | None = Field(alias="size_bytes")
    storage_path: str | None = Field(alias="storage_path")
    task_version_id: uuid.UUID | None = Field(alias="task_version_id")


class PublicTaskVersionFileInsert(TypedDict):
    content_hash: Annotated[str, Field(alias="content_hash")]
    created_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="created_at")]
    ]
    id: NotRequired[Annotated[uuid.UUID, Field(alias="id")]]
    path: Annotated[str, Field(alias="path")]
    size_bytes: NotRequired[Annotated[int | None, Field(alias="size_bytes")]]
    storage_path: NotRequired[Annotated[str | None, Field(alias="storage_path")]]
    task_version_id: NotRequired[
        Annotated[uuid.UUID | None, Field(alias="task_version_id")]
    ]


class PublicTaskVersionFileUpdate(TypedDict):
    content_hash: NotRequired[Annotated[str, Field(alias="content_hash")]]
    created_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="created_at")]
    ]
    id: NotRequired[Annotated[uuid.UUID, Field(alias="id")]]
    path: NotRequired[Annotated[str, Field(alias="path")]]
    size_bytes: NotRequired[Annotated[int | None, Field(alias="size_bytes")]]
    storage_path: NotRequired[Annotated[str | None, Field(alias="storage_path")]]
    task_version_id: NotRequired[
        Annotated[uuid.UUID | None, Field(alias="task_version_id")]
    ]


class PublicOrgMembership(BaseModel):
    created_at: datetime.datetime | None = Field(alias="created_at")
    id: uuid.UUID = Field(alias="id")
    org_id: uuid.UUID | None = Field(alias="org_id")
    role: PublicOrgRole = Field(alias="role")
    user_id: uuid.UUID | None = Field(alias="user_id")


class PublicOrgMembershipInsert(TypedDict):
    created_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="created_at")]
    ]
    id: NotRequired[Annotated[uuid.UUID, Field(alias="id")]]
    org_id: NotRequired[Annotated[uuid.UUID | None, Field(alias="org_id")]]
    role: Annotated[PublicOrgRole, Field(alias="role")]
    user_id: NotRequired[Annotated[uuid.UUID | None, Field(alias="user_id")]]


class PublicOrgMembershipUpdate(TypedDict):
    created_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="created_at")]
    ]
    id: NotRequired[Annotated[uuid.UUID, Field(alias="id")]]
    org_id: NotRequired[Annotated[uuid.UUID | None, Field(alias="org_id")]]
    role: NotRequired[Annotated[PublicOrgRole, Field(alias="role")]]
    user_id: NotRequired[Annotated[uuid.UUID | None, Field(alias="user_id")]]


class PublicDatasetVersionTask(BaseModel):
    created_at: datetime.datetime | None = Field(alias="created_at")
    dataset_version_id: uuid.UUID = Field(alias="dataset_version_id")
    task_version_id: uuid.UUID = Field(alias="task_version_id")


class PublicDatasetVersionTaskInsert(TypedDict):
    created_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="created_at")]
    ]
    dataset_version_id: Annotated[uuid.UUID, Field(alias="dataset_version_id")]
    task_version_id: Annotated[uuid.UUID, Field(alias="task_version_id")]


class PublicDatasetVersionTaskUpdate(TypedDict):
    created_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="created_at")]
    ]
    dataset_version_id: NotRequired[
        Annotated[uuid.UUID, Field(alias="dataset_version_id")]
    ]
    task_version_id: NotRequired[Annotated[uuid.UUID, Field(alias="task_version_id")]]


class PublicTaskVersionDownload(BaseModel):
    downloaded_at: datetime.datetime | None = Field(alias="downloaded_at")
    id: int = Field(alias="id")
    task_version_id: uuid.UUID | None = Field(alias="task_version_id")


class PublicTaskVersionDownloadInsert(TypedDict):
    downloaded_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="downloaded_at")]
    ]
    id: NotRequired[Annotated[int, Field(alias="id")]]
    task_version_id: NotRequired[
        Annotated[uuid.UUID | None, Field(alias="task_version_id")]
    ]


class PublicTaskVersionDownloadUpdate(TypedDict):
    downloaded_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="downloaded_at")]
    ]
    id: NotRequired[Annotated[int, Field(alias="id")]]
    task_version_id: NotRequired[
        Annotated[uuid.UUID | None, Field(alias="task_version_id")]
    ]


class PublicPackage(BaseModel):
    created_at: datetime.datetime | None = Field(alias="created_at")
    id: uuid.UUID = Field(alias="id")
    name: str = Field(alias="name")
    org_id: uuid.UUID = Field(alias="org_id")
    type: PublicPackageType = Field(alias="type")
    visibility: PublicPackageVisibility = Field(alias="visibility")


class PublicPackageInsert(TypedDict):
    created_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="created_at")]
    ]
    id: NotRequired[Annotated[uuid.UUID, Field(alias="id")]]
    name: Annotated[str, Field(alias="name")]
    org_id: Annotated[uuid.UUID, Field(alias="org_id")]
    type: Annotated[PublicPackageType, Field(alias="type")]
    visibility: NotRequired[
        Annotated[PublicPackageVisibility, Field(alias="visibility")]
    ]


class PublicPackageUpdate(TypedDict):
    created_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="created_at")]
    ]
    id: NotRequired[Annotated[uuid.UUID, Field(alias="id")]]
    name: NotRequired[Annotated[str, Field(alias="name")]]
    org_id: NotRequired[Annotated[uuid.UUID, Field(alias="org_id")]]
    type: NotRequired[Annotated[PublicPackageType, Field(alias="type")]]
    visibility: NotRequired[
        Annotated[PublicPackageVisibility, Field(alias="visibility")]
    ]


class PublicDatasetVersionFile(BaseModel):
    content_hash: str = Field(alias="content_hash")
    created_at: datetime.datetime | None = Field(alias="created_at")
    dataset_version_id: uuid.UUID = Field(alias="dataset_version_id")
    id: uuid.UUID = Field(alias="id")
    path: str = Field(alias="path")
    size_bytes: int | None = Field(alias="size_bytes")
    storage_path: str = Field(alias="storage_path")


class PublicDatasetVersionFileInsert(TypedDict):
    content_hash: Annotated[str, Field(alias="content_hash")]
    created_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="created_at")]
    ]
    dataset_version_id: Annotated[uuid.UUID, Field(alias="dataset_version_id")]
    id: NotRequired[Annotated[uuid.UUID, Field(alias="id")]]
    path: Annotated[str, Field(alias="path")]
    size_bytes: NotRequired[Annotated[int | None, Field(alias="size_bytes")]]
    storage_path: Annotated[str, Field(alias="storage_path")]


class PublicDatasetVersionFileUpdate(TypedDict):
    content_hash: NotRequired[Annotated[str, Field(alias="content_hash")]]
    created_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="created_at")]
    ]
    dataset_version_id: NotRequired[
        Annotated[uuid.UUID, Field(alias="dataset_version_id")]
    ]
    id: NotRequired[Annotated[uuid.UUID, Field(alias="id")]]
    path: NotRequired[Annotated[str, Field(alias="path")]]
    size_bytes: NotRequired[Annotated[int | None, Field(alias="size_bytes")]]
    storage_path: NotRequired[Annotated[str, Field(alias="storage_path")]]


class PublicTaskVersionTag(BaseModel):
    created_at: datetime.datetime | None = Field(alias="created_at")
    id: uuid.UUID = Field(alias="id")
    package_id: uuid.UUID = Field(alias="package_id")
    tag: str = Field(alias="tag")
    task_version_id: uuid.UUID = Field(alias="task_version_id")
    updated_at: datetime.datetime | None = Field(alias="updated_at")


class PublicTaskVersionTagInsert(TypedDict):
    created_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="created_at")]
    ]
    id: NotRequired[Annotated[uuid.UUID, Field(alias="id")]]
    package_id: Annotated[uuid.UUID, Field(alias="package_id")]
    tag: Annotated[str, Field(alias="tag")]
    task_version_id: Annotated[uuid.UUID, Field(alias="task_version_id")]
    updated_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="updated_at")]
    ]


class PublicTaskVersionTagUpdate(TypedDict):
    created_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="created_at")]
    ]
    id: NotRequired[Annotated[uuid.UUID, Field(alias="id")]]
    package_id: NotRequired[Annotated[uuid.UUID, Field(alias="package_id")]]
    tag: NotRequired[Annotated[str, Field(alias="tag")]]
    task_version_id: NotRequired[Annotated[uuid.UUID, Field(alias="task_version_id")]]
    updated_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="updated_at")]
    ]


class PublicDatasetVersionTag(BaseModel):
    created_at: datetime.datetime | None = Field(alias="created_at")
    dataset_version_id: uuid.UUID = Field(alias="dataset_version_id")
    id: uuid.UUID = Field(alias="id")
    package_id: uuid.UUID = Field(alias="package_id")
    tag: str = Field(alias="tag")
    updated_at: datetime.datetime | None = Field(alias="updated_at")


class PublicDatasetVersionTagInsert(TypedDict):
    created_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="created_at")]
    ]
    dataset_version_id: Annotated[uuid.UUID, Field(alias="dataset_version_id")]
    id: NotRequired[Annotated[uuid.UUID, Field(alias="id")]]
    package_id: Annotated[uuid.UUID, Field(alias="package_id")]
    tag: Annotated[str, Field(alias="tag")]
    updated_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="updated_at")]
    ]


class PublicDatasetVersionTagUpdate(TypedDict):
    created_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="created_at")]
    ]
    dataset_version_id: NotRequired[
        Annotated[uuid.UUID, Field(alias="dataset_version_id")]
    ]
    id: NotRequired[Annotated[uuid.UUID, Field(alias="id")]]
    package_id: NotRequired[Annotated[uuid.UUID, Field(alias="package_id")]]
    tag: NotRequired[Annotated[str, Field(alias="tag")]]
    updated_at: NotRequired[
        Annotated[datetime.datetime | None, Field(alias="updated_at")]
    ]
