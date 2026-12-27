"""Loads the signed-in developer's own records and how far they are covered.

Read-only, and only rows of the developer's own partition
(``owner_id == developer_id == developer``).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    JOB_KIND_DEEP,
    Commit,
    CommitFile,
    Developer,
    ManifestDependency,
    PullRequest,
    PullRequestHead,
    PullRequestReview,
    Repository,
    RepositoryManifest,
    RepositorySyncState,
    SyncJob,
)
from app.services.assessment.coverage import (
    COVERAGE_SYNCED,
    stream_coverage,
    stream_issues,
    sync_state,
)
from app.services.assessment.records import (
    CommitRec,
    DepRec,
    FileRec,
    Inputs,
    ManifestRec,
    PullRec,
    RepoRec,
    ReviewRec,
)
from app.services.deep.coverage import repository_commit_coverage


async def load_inputs(
    session: AsyncSession, developer: Developer
) -> tuple[Inputs, list[PullRequest]]:
    """The developer's own records (owner_id == developer_id == developer)."""
    owner = developer.id
    repos = [
        RepoRec(
            id=r.id,
            full_name=r.full_name,
            html_url=r.html_url,
            is_private=r.is_private,
            is_fork=r.is_fork,
            name_superseded=r.name_superseded_at is not None,
        )
        for r in await session.scalars(
            select(Repository).where(Repository.owner_id == owner)
        )
    ]
    commit_rows = (
        await session.execute(
            select(
                Commit.repository_id,
                Commit.sha,
                Commit.committed_at,
                Commit.parent_shas,
                Commit.author_github_id,
                Commit.html_url,
                Commit.files_status,
            ).where(Commit.owner_id == owner, Commit.developer_id == developer.id)
        )
    ).all()
    commits = [
        CommitRec(
            repository_id=row[0],
            sha=row[1],
            committed_at=row[2],
            parent_shas=tuple(row[3]) if row[3] is not None else None,
            author_github_id=row[4],
            html_url=row[5],
            files_status=row[6],
        )
        for row in commit_rows
    ]
    file_rows = (
        await session.execute(
            select(
                CommitFile.repository_id,
                Commit.sha,
                CommitFile.path,
                CommitFile.status,
                CommitFile.additions,
                CommitFile.deletions,
                CommitFile.is_binary,
                CommitFile.previous_path,
            )
            .join(
                Commit,
                (Commit.id == CommitFile.commit_id)
                & (Commit.owner_id == CommitFile.owner_id),
            )
            .where(
                CommitFile.owner_id == owner,
                Commit.developer_id == developer.id,
            )
        )
    ).all()
    files = [FileRec(*row) for row in file_rows]
    manifests = [
        ManifestRec(
            id=m.id,
            repository_id=m.repository_id,
            path=m.path,
            manifest_type=m.manifest_type,
            parse_status=m.parse_status,
            commit_sha=m.commit_sha,
        )
        for m in await session.scalars(
            select(RepositoryManifest).where(
                RepositoryManifest.owner_id == owner,
                RepositoryManifest.is_current.is_(True),
            )
        )
    ]
    manifest_ids = {m.id for m in manifests}
    deps = [
        DepRec(d.manifest_id, d.repository_id, d.ecosystem, d.name, d.scope)
        for d in await session.scalars(
            select(ManifestDependency).where(ManifestDependency.owner_id == owner)
        )
        if d.manifest_id in manifest_ids
    ]
    pull_rows = list(
        await session.scalars(select(PullRequest).where(PullRequest.owner_id == owner))
    )
    heads: dict[int, list[str]] = defaultdict(list)
    for h in await session.scalars(
        select(PullRequestHead)
        .where(PullRequestHead.owner_id == owner)
        .order_by(PullRequestHead.first_seen_at, PullRequestHead.id)
    ):
        heads[h.pull_request_id].append(h.head_sha)
    pulls = []
    by_id = {}
    for p in pull_rows:
        by_id[p.id] = p
        shas = list(heads.get(p.id, ()))
        if p.head_sha and p.head_sha not in shas:
            shas.append(p.head_sha)
        pulls.append(
            PullRec(
                repository_id=p.repository_id,
                number=p.number,
                title=p.title,
                developer_authored=p.developer_authored,
                state=p.state,
                created_at=p.gh_created_at,
                merged_at=p.merged_at,
                head_shas=tuple(shas),
                author_login=p.author_login,
            )
        )
    reviews: list[ReviewRec] = []
    if developer.github_id is not None:
        for rv in await session.scalars(
            select(PullRequestReview).where(
                PullRequestReview.owner_id == owner,
                PullRequestReview.reviewer_github_id == developer.github_id,
            )
        ):
            p = by_id.get(rv.pull_request_id)
            if p is None:
                continue
            reviews.append(
                ReviewRec(
                    repository_id=rv.repository_id,
                    pull_number=p.number,
                    github_id=rv.github_id,
                    state=rv.state,
                    submitted_at=rv.submitted_at,
                    pull_title=p.title,
                    pull_author_login=p.author_login,
                    pull_developer_authored=p.developer_authored,
                )
            )
    return Inputs(
        developer_github_id=developer.github_id,
        repositories=repos,
        commits=commits,
        files=files,
        manifests=manifests,
        dependencies=deps,
        pulls=pulls,
        reviews=reviews,
    ), pull_rows


@dataclass(frozen=True)
class Records:
    """What one assessment request reads, before any domain's rules."""

    developer: str
    history_days: int
    inputs: Inputs
    sync: dict[str, Any]
    # One block per repository, and the caveats that follow from them.
    coverage: list[dict[str, Any]]
    caveats: list[dict[str, str]]


async def load_records(
    session: AsyncSession, developer: Developer, *, history_days: int
) -> Records:
    inputs, pull_rows = await load_inputs(session, developer)
    job = await session.scalar(
        select(SyncJob)
        .where(SyncJob.owner_id == developer.id, SyncJob.kind == JOB_KIND_DEEP)
        .order_by(SyncJob.created_at.desc(), SyncJob.id.desc())
        .limit(1)
    )
    sync = sync_state(job)
    states = list(
        await session.scalars(
            select(RepositorySyncState).where(
                RepositorySyncState.owner_id == developer.id
            )
        )
    )
    repos = {r.id: r for r in inputs.repositories}
    state_by_repo = {s.repository_id: s for s in states}
    covered_ids = sorted(
        {s.repository_id for s in states} | {c.repository_id for c in inputs.commits},
        key=lambda rid: (repos[rid].full_name if rid in repos else "", rid),
    )
    coverage_blocks: list[dict[str, Any]] = []
    caveats: list[dict[str, str]] = []
    for rid in covered_ids:
        repo = repos.get(rid)
        if repo is None:
            continue
        cov = await repository_commit_coverage(
            session, owner_id=developer.id, repository_id=rid, history_days=history_days
        )
        block = stream_coverage(
            repo,
            cov,
            [c for c in inputs.commits if c.repository_id == rid],
            [p for p in pull_rows if p.repository_id == rid],
            [m for m in inputs.manifests if m.repository_id == rid],
            state_by_repo.get(rid),
        )
        coverage_blocks.append(block)
        caveats.extend(stream_issues(block))
    return Records(
        developer=developer.username,
        history_days=history_days,
        inputs=inputs,
        sync=sync,
        coverage=coverage_blocks,
        caveats=caveats,
    )


def assessment_response(
    records: Records,
    result: dict[str, Any],
    *,
    rules_version: str,
    limitations: list[str],
) -> dict[str, Any]:
    """A domain's result with the sync state, coverage and caveats around it."""
    for signal in result["signals"]:
        streams = set(signal["streams"])
        signal["caveats"] = [c for c in records.caveats if c["stream"] in streams]

    # Repositories that were never synced (excluded by the cap, outside the
    # window, not reached) are not deep-sync data.
    commits = records.inputs.commits
    has_data = bool(commits) or any(
        b["coverage_state"] == COVERAGE_SYNCED for b in records.coverage
    )
    if not has_data:
        status = "not_available"
    elif result["has_implementation_evidence"]:
        status = "assessed"
    else:
        status = "insufficient_evidence"
    del result["has_implementation_evidence"]

    commit_times = sorted(c.committed_at for c in commits)
    return {
        "developer": records.developer,
        "rules_version": rules_version,
        "assessment_status": status,
        "provisional": records.sync["provisional"],
        "sync": records.sync,
        "period": {
            "start": commit_times[0] if commit_times else None,
            "end": commit_times[-1] if commit_times else None,
            "history_days": records.history_days,
        },
        "coverage": records.coverage,
        **result,
        "limitations": limitations,
    }
