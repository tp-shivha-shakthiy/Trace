"""Pull requests and their reviews for one selected repository (M1.5.3).

Runs inside a repository's deep pass, after its commits (architecture
§10.1 step 3), with the same run context, state lock and counters.

Listing: ``GET /repos/{r}/pulls?state=all&sort=updated&direction=desc``,
page by page, down to the stream's cursor (the newest stored
``updated_at`` after the last complete listing) or, before the first
complete listing, to the active window's start. The list response carries
every stored field, so no per-PR request is made. Each page is written in
one transaction: new pull requests are inserted, ones whose ``updated_at``
changed are refreshed, unchanged ones are skipped. Inserted or refreshed
pull requests count against the per-run budget (decision 5); when it runs
out the listing stops for this run, and the next run starts over from the
top, skipping what is already stored.

Every head SHA a pull request is seen at is kept in ``pull_request_heads``.
Descriptions are stored only for the developer's own pull requests (§8).

Reviews: every inserted or refreshed pull request gets ``reviews_status =
'pending'``; its reviews are then fetched (all pages) and written with the
status in one transaction, one pull request at a time. The pending status
is the checkpoint: a slice that ends mid-way resumes with the rest.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.models import (
    BODY_EMPTY,
    BODY_OTHER_AUTHOR,
    BODY_STORED,
    BODY_TRUNCATED,
    REVIEWS_COMPLETE,
    REVIEWS_PENDING,
    REVIEWS_UNAVAILABLE,
    PullRequest,
    PullRequestHead,
    PullRequestReview,
)
from app.normalizers import parse_iso
from app.services.deep.github_api import (
    PER_PAGE,
    REASON_FORBIDDEN,
    REASON_NOT_FOUND,
    DeepUnavailable,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.services.deep.commits import RepositoryCommitIngestor

# GitHub limits a description to 65,536 characters; keep at most this many
# bytes of the developer's own (body_status 'truncated' beyond it).
BODY_MAX_BYTES = 65_536
PULLS_STATUS_FOR_REASON = {
    REASON_NOT_FOUND: "not_found",
    REASON_FORBIDDEN: "forbidden",
}


def _login(user: Any) -> tuple[int | None, str | None]:
    if not isinstance(user, dict):
        return None, None
    github_id = user.get("id")
    login = user.get("login")
    return (
        github_id if isinstance(github_id, int) else None,
        login if isinstance(login, str) and len(login) <= 39 else None,
    )


def _ref(side: Any) -> tuple[str | None, str | None]:
    if not isinstance(side, dict):
        return None, None
    ref, sha = side.get("ref"), side.get("sha")
    return (
        ref if isinstance(ref, str) else None,
        sha if isinstance(sha, str) and len(sha) == 40 else None,
    )


@dataclass(frozen=True)
class ListedPull:
    github_id: int
    number: int
    title: str
    author_github_id: int | None
    author_login: str | None
    state: str
    created_at: datetime
    updated_at: datetime
    merged_at: datetime | None
    closed_at: datetime | None
    base_ref: str | None
    head_ref: str | None
    head_sha: str | None
    body: str | None


def parse_listed_pull(raw: Any) -> ListedPull | None:
    if not isinstance(raw, dict):
        return None
    github_id, number = raw.get("id"), raw.get("number")
    created, updated = (
        parse_iso(raw.get("created_at")),
        parse_iso(raw.get("updated_at")),
    )
    state = raw.get("state")
    if (
        not isinstance(github_id, int)
        or not isinstance(number, int)
        or number <= 0
        or created is None
        or updated is None
        or state not in ("open", "closed")
    ):
        return None
    author_github_id, author_login = _login(raw.get("user"))
    base_ref, _ = _ref(raw.get("base"))
    head_ref, head_sha = _ref(raw.get("head"))
    title = raw.get("title")
    body = raw.get("body")
    return ListedPull(
        github_id=github_id,
        number=number,
        title=title if isinstance(title, str) else "",
        author_github_id=author_github_id,
        author_login=author_login,
        state=state,
        created_at=created,
        updated_at=updated,
        merged_at=parse_iso(raw.get("merged_at")),
        closed_at=parse_iso(raw.get("closed_at")),
        base_ref=base_ref,
        head_ref=head_ref,
        head_sha=head_sha,
        body=body if isinstance(body, str) else None,
    )


def stored_body(pull: ListedPull, developer_github_id: int | None):
    """(developer_authored, body, body_status) as stored (architecture §8)."""
    if developer_github_id is None or pull.author_github_id != developer_github_id:
        return False, None, BODY_OTHER_AUTHOR
    if not pull.body:
        return True, None, BODY_EMPTY
    encoded = pull.body.encode("utf-8")
    if len(encoded) <= BODY_MAX_BYTES:
        return True, pull.body, BODY_STORED
    return (
        True,
        encoded[:BODY_MAX_BYTES].decode("utf-8", errors="ignore"),
        BODY_TRUNCATED,
    )


def _text_bytes(*values: str | None) -> int:
    return sum(len(v.encode("utf-8")) for v in values if v)


def _stored_text(row: PullRequest) -> int:
    return _text_bytes(row.title, row.body, row.base_ref, row.head_ref)


class RepositoryPullIngestor:
    """The pull-request stream of one repository in one run."""

    def __init__(self, base: RepositoryCommitIngestor) -> None:
        self.base = base
        self.run = base.run
        self.repo = base.repo

    async def ingest(self) -> None:
        state = await self.base._state()
        if state.pulls_listed_job_id != self.run.job_id:
            await self._list(state.pulls_cursor_updated_at or self.run.window_start)
        await self.fetch_reviews()

    # ------------------------------------------------------------- listing

    async def _list(self, stop_before: datetime) -> None:
        run = self.run
        page = 1
        while True:
            run.check_deadline()
            try:
                result = await run.api.list_pulls(self.repo.full_name, page=page)
            except DeepUnavailable as exc:
                await self._listing_failed(exc)
                return
            listed = [p for p in map(parse_listed_pull, result.items) if p]
            in_range = [p for p in listed if p.updated_at >= stop_before]
            reached_end = (
                len(in_range) < len(listed)
                or not result.has_next
                or len(result.items) < PER_PAGE
            )
            if await self._write_page(in_range):
                await self._listing_ended(complete=False)
                return
            if reached_end:
                await self._listing_ended(complete=True)
                return
            page += 1

    async def _write_page(self, pulls: list[ListedPull]) -> bool:
        """Store one listed page; True when the run's budget ran out."""
        run = self.run
        async with run.session_factory() as session, session.begin():
            state = await self.base._lock_state(session)
            existing = {
                row.number: row
                for row in await session.scalars(
                    select(PullRequest).where(
                        PullRequest.owner_id == run.owner_id,
                        PullRequest.repository_id == self.repo.repository_id,
                        PullRequest.number.in_([p.number for p in pulls]),
                    )
                )
            }
            seen: set[int] = set()
            for pull in pulls:
                if pull.number in seen:
                    continue  # listed twice (it moved between pages)
                seen.add(pull.number)
                row = existing.get(pull.number)
                if row is not None and row.gh_updated_at == pull.updated_at:
                    continue
                if state.run_pulls_used >= run.pull_budget:
                    return True
                is_new = row is None
                text_before = 0 if row is None else _stored_text(row)
                if row is None:
                    row = PullRequest(
                        owner_id=run.owner_id,
                        repository_id=self.repo.repository_id,
                        first_seen_job_id=run.job_id,
                    )
                    session.add(row)
                self._apply(row, pull)
                await session.flush()
                heads = await self._add_head(session, row)
                state.run_pulls_used += 1
                await self.base._bump_usage(
                    session,
                    pull_requests=1 if is_new else 0,
                    pull_heads=heads,
                    text_bytes=_stored_text(row) - text_before,
                )
                await self.base._bump_job(session, pulls=1)
            return False

    def _apply(self, row: PullRequest, pull: ListedPull) -> None:
        run = self.run
        developer_authored, body, body_status = stored_body(
            pull, run.developer_github_id
        )
        row.github_id = pull.github_id
        row.number = pull.number
        row.title = pull.title
        row.author_github_id = pull.author_github_id
        row.author_login = pull.author_login
        row.developer_authored = developer_authored
        row.state = pull.state
        row.gh_created_at = pull.created_at
        row.gh_updated_at = pull.updated_at
        row.merged_at = pull.merged_at
        row.closed_at = pull.closed_at
        row.base_ref = pull.base_ref
        row.head_ref = pull.head_ref
        row.head_sha = pull.head_sha
        row.body = body
        row.body_status = body_status
        row.reviews_status = REVIEWS_PENDING
        row.reviews_status_reason = None
        row.last_seen_job_id = run.job_id
        row.last_seen_at = run.now

    async def _add_head(self, session: AsyncSession, row: PullRequest) -> int:
        """Keep the head SHA as a snapshot; 1 when it is new."""
        if row.head_sha is None:
            return 0
        result = await session.execute(
            pg_insert(PullRequestHead)
            .values(
                owner_id=self.run.owner_id,
                repository_id=self.repo.repository_id,
                pull_request_id=row.id,
                head_sha=row.head_sha,
                first_seen_job_id=self.run.job_id,
            )
            .on_conflict_do_nothing(constraint="uq_pull_request_heads_sha")
            .returning(PullRequestHead.id)
        )
        return len(result.all())

    async def _listing_failed(self, exc: DeepUnavailable) -> None:
        async with self.run.session_factory() as session, session.begin():
            state = await self.base._lock_state(session)
            state.pulls_status = PULLS_STATUS_FOR_REASON.get(exc.reason, "error")
            state.pulls_last_error = f"{exc.reason} (HTTP {exc.status})"

    async def _listing_ended(self, *, complete: bool) -> None:
        run = self.run
        async with run.session_factory() as session, session.begin():
            state = await self.base._lock_state(session)
            state.pulls_status = "ok"
            state.pulls_last_error = None
            state.pulls_listed_job_id = run.job_id
            state.pulls_listing_complete = complete
            if complete:
                newest = await session.scalar(
                    select(func.max(PullRequest.gh_updated_at)).where(
                        PullRequest.owner_id == run.owner_id,
                        PullRequest.repository_id == self.repo.repository_id,
                    )
                )
                if newest is not None:
                    state.pulls_cursor_updated_at = newest

    # ------------------------------------------------------------- reviews

    async def fetch_reviews(self) -> None:
        run = self.run
        while True:
            run.check_deadline()
            async with run.session_factory() as session:
                row = (
                    await session.execute(
                        select(PullRequest.id, PullRequest.number)
                        .where(
                            PullRequest.owner_id == run.owner_id,
                            PullRequest.repository_id == self.repo.repository_id,
                            PullRequest.reviews_status == REVIEWS_PENDING,
                        )
                        .order_by(PullRequest.gh_updated_at.desc(), PullRequest.number)
                        .limit(1)
                    )
                ).first()
            if row is None:
                return
            reviews: dict[int, dict[str, Any]] = {}
            try:
                page = 1
                while True:
                    result = await run.api.list_reviews(
                        self.repo.full_name, row.number, page=page
                    )
                    for raw in result.items:
                        if isinstance(raw, dict) and isinstance(raw.get("id"), int):
                            reviews.setdefault(raw["id"], raw)
                    if not result.has_next or len(result.items) < PER_PAGE:
                        break
                    page += 1
            except DeepUnavailable as exc:
                await self._write_reviews(row.id, None, exc.reason)
                continue
            await self._write_reviews(row.id, list(reviews.values()), None)

    async def _write_reviews(
        self,
        pull_request_id: int,
        reviews: list[dict[str, Any]] | None,
        unavailable_reason: str | None,
    ) -> None:
        run = self.run
        async with run.session_factory() as session, session.begin():
            pull = await session.scalar(
                select(PullRequest)
                .where(
                    PullRequest.id == pull_request_id,
                    PullRequest.owner_id == run.owner_id,
                    PullRequest.repository_id == self.repo.repository_id,
                    PullRequest.reviews_status == REVIEWS_PENDING,
                )
                .with_for_update()
            )
            if pull is None:
                return
            pull.reviews_fetched_at = run.now
            if reviews is None:
                # Retried when the pull request next changes.
                pull.reviews_status = REVIEWS_UNAVAILABLE
                pull.reviews_status_reason = unavailable_reason
                return
            known = {
                r.github_id: r
                for r in await session.scalars(
                    select(PullRequestReview).where(
                        PullRequestReview.owner_id == run.owner_id,
                        PullRequestReview.pull_request_id == pull.id,
                    )
                )
            }
            added = 0
            for raw in reviews:
                reviewer_id, reviewer_login = _login(raw.get("user"))
                state = raw.get("state")
                state = state if isinstance(state, str) and state else "UNKNOWN"
                submitted_at = parse_iso(raw.get("submitted_at"))
                review = known.get(raw["id"])
                if review is None:
                    session.add(
                        PullRequestReview(
                            owner_id=run.owner_id,
                            repository_id=self.repo.repository_id,
                            pull_request_id=pull.id,
                            github_id=raw["id"],
                            reviewer_github_id=reviewer_id,
                            reviewer_login=reviewer_login,
                            state=state[:24],
                            submitted_at=submitted_at,
                            first_seen_job_id=run.job_id,
                        )
                    )
                    added += 1
                else:
                    # A review's state can change (a dismissal).
                    review.state = state[:24]
                    review.submitted_at = submitted_at
            pull.reviews_status = REVIEWS_COMPLETE
            pull.reviews_status_reason = None
            await self.base._bump_usage(session, pull_reviews=added)
            await self.base._bump_job(session, reviews=added)
