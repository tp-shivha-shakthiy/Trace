"""Dependency and configuration manifests of one repository (M1.5.4).

Runs last in a repository's deep pass (architecture §10.1 step 4), with the
same run context, state lock and counters. Following the audit's §4.5:

1. read the default branch's head SHA (one request); if its tree was already
   fully processed and no stored manifest needs parsing again, stop;
2. read the recursive tree (one request) and match the manifest allowlist
   (``manifest_parsers.manifest_type``), shallowest first, at most 20;
3. for each match, fetch its blob only when that (path, blob SHA) was never
   parsed by the current parser version, parse it, and write the manifest
   row, its dependencies and the counters in one transaction. The blob's
   text is never stored.

A changed manifest gets a new row (new blob SHA); the previous row and its
dependencies stay as history with ``is_current`` false. A manifest no longer
in a complete tree has no current row any more. The checkpoint is the data:
an interrupted pass re-reads the tree and skips every blob already stored.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, func, select, update

from app.models import (
    PARSE_ERROR,
    PARSE_INVALID,
    PARSE_PARSED,
    PARSE_PRESENCE_ONLY,
    PARSE_TOO_LARGE,
    ManifestDependency,
    RepositoryManifest,
)
from app.services.deep.github_api import (
    REASON_CONFLICT,
    REASON_FORBIDDEN,
    REASON_NOT_FOUND,
    DeepUnavailable,
)
from app.services.deep.manifest_parsers import (
    MAX_MANIFEST_BYTES,
    MAX_MANIFESTS_PER_REPOSITORY,
    PARSER_VERSION,
    Dependency,
    ManifestInvalid,
    is_presence_only,
    manifest_type,
    parse_manifest,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.services.deep.commits import RepositoryCommitIngestor

STATUS_FOR_REASON = {
    REASON_NOT_FOUND: "not_found",
    REASON_FORBIDDEN: "forbidden",
    REASON_CONFLICT: "empty",
}
REASON_TREE_TRUNCATED = "tree_truncated"
REASON_MANIFEST_CAP = "manifest_cap"
# Parse statuses that settle a manifest (anything else is retried or final
# but incomplete).
SETTLED = (PARSE_PARSED, PARSE_PRESENCE_ONLY)


def _dependency_bytes(deps) -> int:
    return sum(
        len(d.name.encode("utf-8")) + len((d.version_spec or "").encode("utf-8"))
        for d in deps
    )


class RepositoryManifestIngestor:
    """The manifest stream of one repository in one run."""

    def __init__(self, base: RepositoryCommitIngestor) -> None:
        self.base = base
        self.run = base.run
        self.repo = base.repo

    async def ingest(self) -> None:
        run = self.run
        run.check_deadline()
        try:
            head = await run.api.head_sha(
                self.repo.full_name, self.repo.default_branch or "HEAD"
            )
        except DeepUnavailable as exc:
            await self._failed(exc)
            return
        state = await self.base._state()
        if head == state.manifests_head_sha and not await self._needs_reparse():
            if run.signals is not None:
                async with run.session_factory() as session, session.begin():
                    await self.base._lock_state(session)
                    await run.signals.confirm_check(
                        session, self.repo.repository_id, head
                    )
            return
        try:
            entries, truncated = await run.api.get_tree(self.repo.full_name, head)
        except DeepUnavailable as exc:
            await self._failed(exc)
            return
        matched = sorted(
            (
                (entry["path"].count("/"), entry["path"], kind, entry)
                for entry in entries
                if isinstance(entry, dict)
                and entry.get("type") == "blob"
                and isinstance(entry.get("path"), str)
                and isinstance(entry.get("sha"), str)
                and (kind := manifest_type(entry["path"])) is not None
            ),
            key=lambda m: (m[0], m[1]),
        )
        for _, path, kind, entry in matched[:MAX_MANIFESTS_PER_REPOSITORY]:
            run.check_deadline()
            await self._ingest_manifest(head, path, kind, entry)
        await self._finish(
            head,
            {path for _, path, _, _ in matched},
            entries,
            truncated=truncated,
            capped=len(matched) > MAX_MANIFESTS_PER_REPOSITORY,
        )

    async def _needs_reparse(self) -> bool:
        """A current manifest whose blob failed, or a newer parser version."""
        async with self.run.session_factory() as session:
            return bool(
                await session.scalar(
                    select(func.count())
                    .select_from(RepositoryManifest)
                    .where(
                        RepositoryManifest.owner_id == self.run.owner_id,
                        RepositoryManifest.repository_id == self.repo.repository_id,
                        RepositoryManifest.is_current.is_(True),
                        (RepositoryManifest.parse_status == PARSE_ERROR)
                        | (RepositoryManifest.parser_version != PARSER_VERSION),
                    )
                )
            )

    async def _existing(self, path: str, blob_sha: str) -> RepositoryManifest | None:
        async with self.run.session_factory() as session:
            return await session.scalar(
                select(RepositoryManifest).where(
                    RepositoryManifest.owner_id == self.run.owner_id,
                    RepositoryManifest.repository_id == self.repo.repository_id,
                    RepositoryManifest.path == path,
                    RepositoryManifest.blob_sha == blob_sha,
                )
            )

    async def _ingest_manifest(
        self, head: str, path: str, kind: str, entry: dict[str, Any]
    ) -> None:
        blob_sha = entry["sha"]
        size = entry.get("size") if isinstance(entry.get("size"), int) else 0
        existing = await self._existing(path, blob_sha)
        if (
            existing is not None
            and existing.parse_status != PARSE_ERROR
            and existing.parser_version == PARSER_VERSION
        ):
            if not existing.is_current:
                await self._write(head, path, kind, blob_sha, size, existing.id)
            return
        deps: list[Dependency] = []
        error = None
        if is_presence_only(kind):
            status = PARSE_PRESENCE_ONLY
        elif size > MAX_MANIFEST_BYTES:
            status = PARSE_TOO_LARGE
        else:
            try:
                raw = await self.run.api.get_blob(self.repo.full_name, blob_sha)
            except DeepUnavailable as exc:
                status, error = PARSE_ERROR, exc.reason
            else:
                try:
                    deps = parse_manifest(kind, raw.decode("utf-8"))
                    status = PARSE_PARSED
                except UnicodeDecodeError:
                    status, error = PARSE_INVALID, "encoding"
                except ManifestInvalid as exc:
                    status, error = PARSE_INVALID, str(exc)[:64]
        await self._write(
            head,
            path,
            kind,
            blob_sha,
            size,
            existing.id if existing else None,
            parsed=(status, error, deps),
        )

    async def _write(
        self,
        head: str,
        path: str,
        kind: str,
        blob_sha: str,
        size: int,
        existing_id: int | None,
        *,
        parsed: tuple[str, str | None, list[Dependency]] | None = None,
    ) -> None:
        """Make (path, blob) the current manifest; with ``parsed``, (re)write
        its status and dependencies. One transaction."""
        run = self.run
        async with run.session_factory() as session, session.begin():
            await self.base._lock_state(session)
            row = (
                await session.get(RepositoryManifest, existing_id, with_for_update=True)
                if existing_id is not None
                else None
            )
            # The path's previous current row becomes history.
            await session.execute(
                update(RepositoryManifest)
                .where(
                    RepositoryManifest.owner_id == run.owner_id,
                    RepositoryManifest.repository_id == self.repo.repository_id,
                    RepositoryManifest.path == path,
                    RepositoryManifest.is_current.is_(True),
                    RepositoryManifest.blob_sha != blob_sha,
                )
                .values(is_current=False)
            )
            new_rows = text_bytes = 0
            if row is None:
                row = RepositoryManifest(
                    owner_id=run.owner_id,
                    repository_id=self.repo.repository_id,
                    path=path,
                    blob_sha=blob_sha,
                    commit_sha=head,
                    first_seen_job_id=run.job_id,
                )
                session.add(row)
                new_rows = 1
                text_bytes += len(path.encode("utf-8"))
            row.manifest_type = kind
            row.size_bytes = size
            row.is_current = True
            removed = added = 0
            if parsed is not None:
                status, error, deps = parsed
                row.parse_status = status
                row.parse_error = error
                row.parser_version = PARSER_VERSION
                row.parsed_at = run.now
                await session.flush()
                if not new_rows:
                    # Parsed again (failed blob, newer parser): replace.
                    old = list(
                        await session.scalars(
                            select(ManifestDependency).where(
                                ManifestDependency.owner_id == run.owner_id,
                                ManifestDependency.manifest_id == row.id,
                            )
                        )
                    )
                    removed = len(old)
                    text_bytes -= _dependency_bytes(old)
                    await session.execute(
                        delete(ManifestDependency).where(
                            ManifestDependency.owner_id == run.owner_id,
                            ManifestDependency.manifest_id == row.id,
                        )
                    )
                session.add_all(
                    ManifestDependency(
                        owner_id=run.owner_id,
                        repository_id=self.repo.repository_id,
                        manifest_id=row.id,
                        ecosystem=d.ecosystem,
                        name=d.name,
                        version_spec=d.version_spec,
                        scope=d.scope,
                    )
                    for d in deps
                )
                added = len(deps)
                text_bytes += _dependency_bytes(deps)
                await self.base._bump_job(session, manifests=1)
            await self.base._bump_usage(
                session,
                manifests=new_rows,
                manifest_dependencies=added - removed,
                text_bytes=text_bytes,
            )

    async def _finish(
        self,
        head: str,
        paths: set[str],
        entries: list[Any],
        *,
        truncated: bool,
        capped: bool,
    ) -> None:
        run = self.run
        async with run.session_factory() as session, session.begin():
            state = await self.base._lock_state(session)
            if not truncated:
                # Manifests deleted from the default branch: kept, not current.
                gone = [
                    RepositoryManifest.owner_id == run.owner_id,
                    RepositoryManifest.repository_id == self.repo.repository_id,
                    RepositoryManifest.is_current.is_(True),
                ]
                if paths:
                    gone.append(RepositoryManifest.path.not_in(paths))
                await session.execute(
                    update(RepositoryManifest).where(*gone).values(is_current=False)
                )
            state.manifests_status = "ok"
            state.manifests_last_error = None
            state.manifests_head_sha = head
            state.manifests_coverage_reason = (
                REASON_TREE_TRUNCATED
                if truncated
                else REASON_MANIFEST_CAP
                if capped
                else None
            )
            if run.signals is not None and not truncated:
                # With the head, so the two never disagree after a crash.
                await run.signals.compare(
                    session, self.repo.repository_id, head, entries
                )

    async def _failed(self, exc: DeepUnavailable) -> None:
        async with self.run.session_factory() as session, session.begin():
            state = await self.base._lock_state(session)
            state.manifests_status = STATUS_FOR_REASON.get(exc.reason, "error")
            state.manifests_last_error = f"{exc.reason} (HTTP {exc.status})"


async def unsettled_manifests(
    session: AsyncSession, owner_id: int, repository_id: int
) -> int:
    """Current manifests neither parsed nor presence-only (too large,
    invalid, or whose blob GitHub did not provide)."""
    return await session.scalar(
        select(func.count())
        .select_from(RepositoryManifest)
        .where(
            RepositoryManifest.owner_id == owner_id,
            RepositoryManifest.repository_id == repository_id,
            RepositoryManifest.is_current.is_(True),
            RepositoryManifest.parse_status.not_in(SETTLED),
        )
    )
