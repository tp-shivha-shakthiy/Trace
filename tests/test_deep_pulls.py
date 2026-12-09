"""M1.5.3: pull requests and reviews against PostgreSQL and a fake GitHub.

Listing newest-updated first to the stream's cursor, the description rule
(developer's own pull requests only), head-SHA snapshots, review metadata,
the per-run budget, idempotent re-runs, slices and rate-limit pauses, and
ownership constraints. Isolated test database and
``tests.deep_fakes.FakeGitHub`` only.
"""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from app.models import (
    PullRequest,
    PullRequestHead,
    PullRequestReview,
    Repository,
    SyncJob,
)
from sqlalchemy import delete, insert, select, text
from sqlalchemy.exc import IntegrityError
from tests.deep_fakes import (
    GITHUB_ID,
    LOGIN,
    NOW,
    FakeGitHub,
    make_pull,
    make_repo_payload,
    make_review,
)
from tests.test_deep_commits import (
    REPO,
    _assert_counters_match,
    _coverage,
    _fake,
    _job,
    _owner,
    _repo_id,
    _run,
    _settings,
    _spread,
    _state,
)

PULLS = f"/repos/{REPO}/pulls"


def _pulls_fake(pulls: list[dict], **options) -> FakeGitHub:
    fake = _fake(_spread(2, timedelta(days=5)), **options)
    fake.pulls = {REPO: pulls}
    return fake


def _requests(fake: FakeGitHub, *, reviews: bool = False) -> list[str]:
    return [
        p
        for p in fake.requests
        if p.startswith(PULLS) and p.endswith("/reviews") == reviews
    ]


async def _pulls(session_factory, owner_id: int) -> dict[int, PullRequest]:
    async with session_factory() as session:
        rows = await session.scalars(
            select(PullRequest).where(PullRequest.owner_id == owner_id)
        )
        return {r.number: r for r in rows}


async def _heads(session_factory, owner_id: int) -> list[tuple[int, str]]:
    async with session_factory() as session:
        rows = await session.execute(
            select(PullRequest.number, PullRequestHead.head_sha)
            .join(PullRequest, PullRequest.id == PullRequestHead.pull_request_id)
            .where(PullRequestHead.owner_id == owner_id)
            .order_by(PullRequest.number, PullRequestHead.id)
        )
        return [tuple(r) for r in rows]


async def _reviews(session_factory, owner_id: int) -> list[PullRequestReview]:
    async with session_factory() as session:
        return list(
            await session.scalars(
                select(PullRequestReview)
                .where(PullRequestReview.owner_id == owner_id)
                .order_by(PullRequestReview.github_id)
            )
        )


# --- metadata, descriptions and snapshots -------------------------------------


async def test_pull_request_metadata_is_stored(session_factory):
    owner = await _owner(session_factory)
    fake = _pulls_fake(
        [
            make_pull(REPO, 1, NOW - timedelta(days=3)),
            make_pull(REPO, 2, NOW - timedelta(days=2), state="closed", merged=True),
            make_pull(REPO, 3, NOW - timedelta(days=1), state="closed"),
        ]
    )
    job = await _job(session_factory, owner)

    await _run(fake, session_factory, job)

    pulls = await _pulls(session_factory, owner)
    assert sorted(pulls) == [1, 2, 3]
    opened, merged, closed = pulls[1], pulls[2], pulls[3]
    assert (opened.github_id, opened.title) == (900_001, f"PR 1 in {REPO}")
    assert (opened.author_github_id, opened.author_login) == (GITHUB_ID, LOGIN)
    assert (opened.state, opened.merged_at, opened.closed_at) == ("open", None, None)
    assert opened.gh_created_at == NOW - timedelta(days=5)
    assert opened.gh_updated_at == NOW - timedelta(days=3)
    assert (opened.base_ref, opened.head_ref) == ("main", "feature-1")
    assert len(opened.head_sha) == 40
    assert merged.state == "closed"
    assert merged.merged_at == merged.closed_at == NOW - timedelta(days=2)
    assert closed.state == "closed" and closed.merged_at is None
    assert closed.closed_at is not None
    assert await _heads(session_factory, owner) == [
        (n, pulls[n].head_sha) for n in (1, 2, 3)
    ]
    async with session_factory() as session:
        stored = await session.get(SyncJob, job)
    assert stored.pulls_ingested == 3
    await _assert_counters_match(session_factory, owner)


async def test_descriptions_are_stored_only_for_the_developers_own(
    session_factory,
):
    owner = await _owner(session_factory)
    fake = _pulls_fake(
        [
            make_pull(REPO, 1, NOW - timedelta(days=4), body="Mine."),
            make_pull(
                REPO,
                2,
                NOW - timedelta(days=3),
                author_id=4242,
                login="someone",
                body="Someone else's words.",
            ),
            make_pull(REPO, 3, NOW - timedelta(days=2), body=""),
            make_pull(REPO, 4, NOW - timedelta(days=1), body="é" * 40_000),
        ]
    )

    await _run(fake, session_factory, await _job(session_factory, owner))

    pulls = await _pulls(session_factory, owner)
    assert (pulls[1].body, pulls[1].body_status) == ("Mine.", "stored")
    other = pulls[2]
    assert (other.body, other.body_status) == (None, "not_stored_other_author")
    assert other.developer_authored is False and other.author_login == "someone"
    assert (pulls[3].body, pulls[3].body_status) == (None, "empty")
    assert pulls[4].body_status == "truncated"
    assert len(pulls[4].body.encode()) == 65_536
    async with session_factory() as session:
        dumped = await session.scalar(
            text("SELECT string_agg(row_to_json(p)::text, ' ') FROM pull_requests p")
        )
    assert "Someone else" not in dumped and ".diff" not in dumped
    await _assert_counters_match(session_factory, owner)


async def test_body_owner_rule_is_enforced_by_the_database(session_factory):
    owner = await _owner(session_factory)
    fake = _pulls_fake([make_pull(REPO, 1, NOW - timedelta(days=1))])
    await _run(fake, session_factory, await _job(session_factory, owner))
    (pull,) = (await _pulls(session_factory, owner)).values()

    for values in (
        {"developer_authored": False},  # body kept for another author
        {"body": None},  # stored without its text
        {"body_status": "not_stored_other_author"},
    ):
        with pytest.raises(IntegrityError, match="ck_pull_requests_body_owner"):
            async with session_factory() as session, session.begin():
                await session.execute(
                    PullRequest.__table__.update()
                    .where(PullRequest.id == pull.id)
                    .values(**values)
                )


# --- pagination, reviews and idempotency -------------------------------------


async def test_every_page_is_listed_and_every_review_page_fetched(session_factory):
    owner = await _owner(session_factory)
    pulls = [make_pull(REPO, n, NOW - timedelta(hours=n)) for n in range(1, 251)]
    fake = _pulls_fake(pulls)
    fake.reviews = {
        (REPO, 1): [
            make_review(
                i, "APPROVED" if i % 2 else "COMMENTED", NOW - timedelta(hours=i)
            )
            for i in range(1, 151)
        ]
        + [make_review(151, "PENDING", None)],
        (REPO, 2): [make_review(152, "CHANGES_REQUESTED", NOW)],
    }
    job = await _job(session_factory, owner)

    await _run(fake, session_factory, job)

    assert len(await _pulls(session_factory, owner)) == 250
    assert len(_requests(fake)) == 3  # 100 + 100 + 50
    assert len(_requests(fake, reviews=True)) == 251  # PR 1 has two pages
    reviews = await _reviews(session_factory, owner)
    assert len(reviews) == 152
    first = reviews[0]
    assert (first.reviewer_github_id, first.reviewer_login, first.state) == (
        5001,
        "reviewer1",
        "APPROVED",
    )
    assert first.submitted_at == NOW - timedelta(hours=1)
    pending = next(r for r in reviews if r.github_id == 151)
    assert (pending.state, pending.submitted_at) == ("PENDING", None)
    async with session_factory() as session:
        dumped = await session.scalar(
            text(
                "SELECT string_agg(row_to_json(r)::text, ' ') "
                "FROM pull_request_reviews r"
            )
        )
        stored = await session.get(SyncJob, job)
    assert "never stored" not in dumped
    assert (stored.pulls_ingested, stored.pull_reviews_stored) == (250, 152)
    state = await _state(session_factory, owner)
    assert state.last_pass_complete is True
    assert state.pulls_cursor_updated_at == NOW - timedelta(hours=1)
    coverage = await _coverage(session_factory, owner)
    assert coverage["pulls"]["retained"] == 250
    assert coverage["pulls"]["reviews_pending"] == 0
    await _assert_counters_match(session_factory, owner)


async def test_repeated_runs_store_and_fetch_nothing_again(session_factory):
    owner = await _owner(session_factory)
    fake = _pulls_fake(
        [make_pull(REPO, n, NOW - timedelta(days=n)) for n in range(1, 6)]
    )
    fake.reviews = {(REPO, 1): [make_review(1, "APPROVED", NOW)]}
    await _run(fake, session_factory, await _job(session_factory, owner))
    before = {
        n: (p.id, p.gh_updated_at)
        for n, p in (await _pulls(session_factory, owner)).items()
    }
    fake.requests.clear()

    job = await _job(session_factory, owner)
    await _run(fake, session_factory, job, now=NOW + timedelta(hours=1))

    after = {
        n: (p.id, p.gh_updated_at)
        for n, p in (await _pulls(session_factory, owner)).items()
    }
    assert after == before
    assert len(_requests(fake)) == 1  # stops at the cursor on page 1
    assert _requests(fake, reviews=True) == []
    assert len(await _reviews(session_factory, owner)) == 1
    async with session_factory() as session:
        stored = await session.get(SyncJob, job)
    assert stored.pulls_ingested in (None, 0)
    assert (await _state(session_factory, owner)).last_pass_complete is True
    await _assert_counters_match(session_factory, owner)


async def test_a_changed_pull_request_is_refreshed_and_keeps_its_old_head(
    session_factory,
):
    owner = await _owner(session_factory)
    fake = _pulls_fake(
        [
            make_pull(REPO, 1, NOW - timedelta(days=3)),
            make_pull(REPO, 2, NOW - timedelta(days=2)),
        ]
    )
    fake.reviews = {(REPO, 1): [make_review(1, "APPROVED", NOW - timedelta(days=3))]}
    await _run(fake, session_factory, await _job(session_factory, owner))
    old_head = (await _pulls(session_factory, owner))[1].head_sha

    later = NOW + timedelta(days=1)
    fake.pulls[REPO][0] = make_pull(
        REPO, 1, later - timedelta(hours=1), state="closed", merged=True, head=2
    )
    fake.reviews[(REPO, 1)] = [
        make_review(1, "DISMISSED", NOW - timedelta(days=3)),
        make_review(2, "APPROVED", later - timedelta(hours=2)),
    ]
    fake.requests.clear()
    await _run(fake, session_factory, await _job(session_factory, owner), now=later)

    pulls = await _pulls(session_factory, owner)
    assert pulls[1].state == "closed" and pulls[1].merged_at is not None
    assert pulls[1].head_sha != old_head
    heads = await _heads(session_factory, owner)
    assert heads[:2] == [(1, old_head), (1, pulls[1].head_sha)]  # both kept
    assert len(heads) == 3
    assert [r.state for r in await _reviews(session_factory, owner)] == [
        "DISMISSED",
        "APPROVED",
    ]
    # Only the changed pull request's reviews were fetched again.
    assert _requests(fake, reviews=True) == [f"{PULLS}/1/reviews"]
    await _assert_counters_match(session_factory, owner)


async def test_pull_requests_outside_the_window_are_not_listed_further(
    session_factory,
):
    owner = await _owner(session_factory)
    pulls = [make_pull(REPO, n, NOW - timedelta(days=n * 3)) for n in range(1, 151)]
    fake = _pulls_fake(pulls)

    await _run(fake, session_factory, await _job(session_factory, owner))

    stored = await _pulls(session_factory, owner)
    assert sorted(stored) == list(range(1, 122))  # updated within 365 days
    assert len(_requests(fake)) == 2


# --- budget, slices and pauses ------------------------------------------------


async def test_budget_stops_the_listing_and_the_next_run_continues(session_factory):
    owner = await _owner(session_factory)
    fake = _pulls_fake(
        [make_pull(REPO, n, NOW - timedelta(days=n)) for n in range(1, 6)]
    )
    settings = _settings(deep_pulls_per_repo_run=2)

    expected = [[1, 2], [1, 2, 3, 4], [1, 2, 3, 4, 5]]
    for hours, numbers in enumerate(expected):
        await _run(
            fake,
            session_factory,
            await _job(session_factory, owner),
            settings=settings,
            now=NOW + timedelta(hours=hours),
        )
        assert sorted(await _pulls(session_factory, owner)) == numbers
        state = await _state(session_factory, owner)
        done = numbers == [1, 2, 3, 4, 5]
        assert state.pulls_listing_complete is done
        assert state.last_pass_complete is done
        assert state.run_pulls_used == (1 if done else 2)
    await _assert_counters_match(session_factory, owner)


class StopAfterReviews(FakeGitHub):
    """Ends the slice (flips a clock) after N review requests."""

    def __init__(self, *args, stop_after: int, clock: dict, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.stop_after = stop_after
        self.clock = clock

    def handler(self, request):
        response = super().handler(request)
        if request.url.path.endswith("/reviews"):
            self.stop_after -= 1
            if self.stop_after == 0:
                self.clock["now"] = 1e9
        return response


async def test_a_slice_ending_mid_reviews_resumes_without_relisting(
    session_factory,
):
    owner = await _owner(session_factory)
    clock = {"now": 0.0}
    fake = StopAfterReviews(
        repos=[make_repo_payload(0, NOW - timedelta(hours=1))],
        commits={REPO: _spread(2, timedelta(days=5))},
        stop_after=2,
        clock=clock,
    )
    fake.reset = int((NOW + timedelta(hours=1)).timestamp())
    fake.pulls = {
        REPO: [make_pull(REPO, n, NOW - timedelta(days=n)) for n in range(1, 6)]
    }
    fake.reviews = {(REPO, n): [make_review(n, "APPROVED", NOW)] for n in range(1, 6)}
    job = await _job(session_factory, owner)

    outcome = await _run(
        fake, session_factory, job, slice_seconds=100, monotonic=lambda: clock["now"]
    )

    assert outcome.status == "sliced"
    pulls = await _pulls(session_factory, owner)
    assert sorted(p.reviews_status for p in pulls.values()) == (
        ["complete"] * 2 + ["pending"] * 3
    )
    state = await _state(session_factory, owner)
    assert state.pulls_listed_job_id == job and state.last_pass_job_id != job

    clock["now"] = 0.0
    fake.stop_after = -1
    outcome = await _run(fake, session_factory, job)  # a new process, same job

    assert outcome.status == "completed"
    assert len(_requests(fake)) == 1  # listed once in the job
    assert len(_requests(fake, reviews=True)) == 5  # each pull request once
    assert len(await _reviews(session_factory, owner)) == 5
    assert (await _state(session_factory, owner)).last_pass_complete is True
    await _assert_counters_match(session_factory, owner)


class RateLimitedPulls(FakeGitHub):
    """The first pull-request listing hits the primary rate limit."""

    limited = False

    def handler(self, request):
        if request.url.path == PULLS and not self.limited:
            self.limited = True
            self.requests.append(request.url.path)
            return httpx.Response(
                403,
                json={"message": "API rate limit exceeded"},
                headers={
                    "x-ratelimit-limit": str(self.limit),
                    "x-ratelimit-remaining": "0",
                    "x-ratelimit-reset": str(self.reset),
                },
            )
        return super().handler(request)


async def test_a_rate_limit_pause_resumes_the_pull_request_stream(session_factory):
    owner = await _owner(session_factory)
    fake = RateLimitedPulls(
        repos=[make_repo_payload(0, NOW - timedelta(hours=1))],
        commits={REPO: _spread(2, timedelta(days=5))},
    )
    fake.reset = int((NOW + timedelta(minutes=10)).timestamp())
    fake.pulls = {REPO: [make_pull(REPO, 1, NOW - timedelta(days=1))]}
    job = await _job(session_factory, owner)

    outcome = await _run(fake, session_factory, job)

    assert outcome.status == "paused"
    assert await _pulls(session_factory, owner) == {}
    assert (await _state(session_factory, owner)).last_pass_job_id != job

    fake.remaining = fake.limit
    outcome = await _run(fake, session_factory, job, now=NOW + timedelta(minutes=11))
    assert outcome.status == "completed"
    assert sorted(await _pulls(session_factory, owner)) == [1]
    assert (await _state(session_factory, owner)).last_pass_complete is True


# --- unavailable data -----------------------------------------------------------


async def test_unavailable_reviews_and_listing_leave_the_pass_incomplete(
    session_factory,
):
    owner = await _owner(session_factory)
    fake = _pulls_fake(
        [
            make_pull(REPO, 1, NOW - timedelta(days=2)),
            make_pull(REPO, 2, NOW - timedelta(days=1)),
        ]
    )
    fake.fail = {f"{PULLS}/2/reviews": [404]}

    await _run(fake, session_factory, await _job(session_factory, owner))

    pulls = await _pulls(session_factory, owner)
    assert (pulls[2].reviews_status, pulls[2].reviews_status_reason) == (
        "unavailable",
        "not_found",
    )
    assert pulls[1].reviews_status == "complete"
    assert (await _state(session_factory, owner)).last_pass_complete is False
    assert (await _coverage(session_factory, owner))["pulls"][
        "reviews_unavailable"
    ] == 1

    # Listing refused: commits are unaffected, the stream records why.
    fake.fail = {PULLS: [403]}
    await _run(
        fake,
        session_factory,
        await _job(session_factory, owner),
        now=NOW + timedelta(hours=1),
    )
    state = await _state(session_factory, owner)
    assert (state.pulls_status, state.commits_status) == ("forbidden", "ok")
    assert state.last_pass_complete is False


# --- ownership ------------------------------------------------------------------


async def test_heads_and_reviews_must_match_their_pull_requests_partition(
    session_factory,
):
    owner = await _owner(session_factory)
    other = await _owner(session_factory, github_id=99, username="hubot")
    fake = _pulls_fake([make_pull(REPO, 1, NOW - timedelta(days=1))])
    fake.repos.append(make_repo_payload(1, NOW - timedelta(hours=2)))
    await _run(fake, session_factory, await _job(session_factory, owner))
    (pull,) = (await _pulls(session_factory, owner)).values()
    second_repo = await _repo_id(session_factory, owner, f"{LOGIN}/deep-1")
    async with session_factory() as session, session.begin():
        foreign = Repository(
            developer_id=other,
            owner_id=other,
            github_id=777,
            name="theirs",
            full_name="hubot/theirs",
        )
        session.add(foreign)
        await session.flush()
        foreign_id = foreign.id

    for model, extra in (
        (PullRequestHead, {"head_sha": "d" * 40}),
        (PullRequestReview, {"github_id": 1, "state": "APPROVED"}),
    ):
        for wrong in (
            {"owner_id": owner, "repository_id": second_repo},
            {"owner_id": other, "repository_id": foreign_id},
        ):
            with pytest.raises(
                IntegrityError, match=f"fk_{model.__tablename__}_pull_request"
            ):
                async with session_factory() as session, session.begin():
                    await session.execute(
                        insert(model).values(pull_request_id=pull.id, **wrong, **extra)
                    )


async def test_pull_request_rows_go_only_with_their_repository(session_factory):
    owner = await _owner(session_factory)
    other = await _owner(session_factory, github_id=99, username="hubot")
    fake = _pulls_fake([make_pull(REPO, 1, NOW - timedelta(days=1))])
    fake.reviews = {(REPO, 1): [make_review(1, "APPROVED", NOW)]}
    await _run(fake, session_factory, await _job(session_factory, owner))
    assert await _pulls(session_factory, other) == {}

    repository_id = await _repo_id(session_factory, owner)
    async with session_factory() as session, session.begin():
        await session.execute(delete(Repository).where(Repository.id == repository_id))
    assert await _pulls(session_factory, owner) == {}
    assert await _heads(session_factory, owner) == []
    assert await _reviews(session_factory, owner) == []
