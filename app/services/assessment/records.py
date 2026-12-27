"""The stored records an assessment reads, as plain values, and evidence ids.

Every engineering domain reads the same records of the developer's own
partition; nothing here knows what a domain counts as evidence.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime

from app.models import FILES_COMPLETE


@dataclass(frozen=True)
class RepoRec:
    id: int
    full_name: str
    html_url: str | None = None
    is_private: bool = False
    is_fork: bool = False
    name_superseded: bool = False


@dataclass(frozen=True)
class CommitRec:
    repository_id: int
    sha: str
    committed_at: datetime
    parent_shas: tuple[str, ...] | None
    author_github_id: int | None
    html_url: str | None = None
    files_status: str = FILES_COMPLETE


@dataclass(frozen=True)
class FileRec:
    repository_id: int
    sha: str
    path: str
    status: str
    additions: int | None = None
    deletions: int | None = None
    is_binary: bool | None = None
    previous_path: str | None = None


@dataclass(frozen=True)
class ManifestRec:
    id: int
    repository_id: int
    path: str
    manifest_type: str
    parse_status: str
    commit_sha: str


@dataclass(frozen=True)
class DepRec:
    manifest_id: int
    repository_id: int
    ecosystem: str
    name: str
    scope: str = "dependencies"


@dataclass(frozen=True)
class PullRec:
    repository_id: int
    number: int
    title: str
    developer_authored: bool
    state: str
    created_at: datetime
    merged_at: datetime | None
    head_shas: tuple[str, ...] = ()
    author_login: str | None = None


@dataclass(frozen=True)
class ReviewRec:
    repository_id: int
    pull_number: int
    github_id: int
    state: str
    submitted_at: datetime | None
    pull_title: str = ""
    pull_author_login: str | None = None
    pull_developer_authored: bool = False


@dataclass
class Inputs:
    developer_github_id: int | None
    repositories: list[RepoRec] = field(default_factory=list)
    commits: list[CommitRec] = field(default_factory=list)
    files: list[FileRec] = field(default_factory=list)
    manifests: list[ManifestRec] = field(default_factory=list)
    dependencies: list[DepRec] = field(default_factory=list)
    pulls: list[PullRec] = field(default_factory=list)
    reviews: list[ReviewRec] = field(default_factory=list)


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()  # noqa: S324 - id only


def file_evidence_id(repository_id: int, sha: str, path: str) -> str:
    return f"file:{repository_id}:{sha}:{_md5(path)}"


def commit_evidence_id(repository_id: int, sha: str) -> str:
    return f"commit:{repository_id}:{sha}"


def dependency_evidence_id(dep: DepRec) -> str:
    return f"dep:{dep.repository_id}:{dep.manifest_id}:{dep.ecosystem}:{dep.name}"


def pull_evidence_id(repository_id: int, number: int) -> str:
    return f"pr:{repository_id}:{number}"


def review_evidence_id(repository_id: int, github_id: int) -> str:
    return f"review:{repository_id}:{github_id}"
