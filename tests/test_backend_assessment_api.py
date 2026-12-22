"""M2.1 Backend/API assessment API: GET /api/v1/me/assessments/backend.

Against PostgreSQL: authentication, owner isolation, the assessment and
sync states, stream-specific caveats, evidence that traces back to stored
rows, and one shape check over records written by the real deep ingestion
(``tests.deep_fakes``).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.models import (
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
from app.schemas import BackendAssessmentResponse
from app.services import sessions
from app.services.backend_assessment import build_backend_assessment
from sqlalchemy import select
from tests.conftest import async_test_client
from tests.deep_fakes import NOW, make_commit, make_pull, make_repo_payload, sha_for
from tests.test_deep_commits import REPO, _fake, _job, _owner, _run

URL = "/api/v1/me/assessments/backend"
T0 = datetime(2026, 11, 1, tzinfo=UTC)


def _sha(*parts) -> str:
    return sha_for("m21", *parts)


async def _developer(session_factory, username: str, github_id: int):
    async with session_factory() as session, session.begin():
        dev = Developer(
            github_id=github_id,
            username=username,
            followers=0,
            following=0,
            public_repos=0,
        )
        session.add(dev)
        await session.flush()
        token = await sessions.create_session(session, dev, max_age_days=30)
        return dev.id, token


async def _seed_backend(
    session_factory,
    owner_id: int,
    github_id: int,
    *,
    name: str = "api-service",
    paths: tuple[str, ...] = ("app/api/users.py", "app/api/items.py", "app/models.py"),
    files_status: str = "complete",
    pulls_listing_complete: bool = True,
) -> dict:
    """One repository with authored backend commits, manifests and a PR."""
    async with session_factory() as session, session.begin():
        repo = Repository(
            developer_id=owner_id,
            owner_id=owner_id,
            github_id=github_id * 100 + len(name),
            name=name,
            full_name=f"dev{github_id}/{name}",
            html_url=f"https://github.com/dev{github_id}/{name}",
        )
        session.add(repo)
        await session.flush()
        session.add(
            RepositorySyncState(
                owner_id=owner_id,
                repository_id=repo.id,
                selection_status="selected",
                commits_status="ok",
                commits_resolved_from=T0 - timedelta(days=365),
                commits_resolved_to=T0 + timedelta(days=20),
                pulls_status="ok",
                pulls_listing_complete=pulls_listing_complete,
                manifests_status="ok",
            )
        )
        shas = []
        for i, path in enumerate(paths):
            sha = _sha(owner_id, name, i)
            shas.append(sha)
            c = Commit(
                owner_id=owner_id,
                repository_id=repo.id,
                developer_id=owner_id,
                sha=sha,
                html_url=f"https://github.com/{repo.full_name}/commit/{sha}",
                author_github_id=github_id,
                author_login=f"dev{github_id}",
                committed_at=T0 + timedelta(days=i),
                message=f"change {i}",
                message_truncated=False,
                parent_shas=[_sha(owner_id, name, "parent", i)],
                detail_status="fetched",
                additions=3,
                deletions=1,
                files_status=files_status,
                files_stored=0 if files_status == "pending" else 1,
                last_seen_at=T0,
            )
            session.add(c)
            await session.flush()
            if files_status != "pending":
                session.add(
                    CommitFile(
                        owner_id=owner_id,
                        repository_id=repo.id,
                        commit_id=c.id,
                        path=path,
                        status="modified",
                        additions=3,
                        deletions=1,
                        patch_available=True,
                        is_binary=False,
                    )
                )
        manifest = RepositoryManifest(
            owner_id=owner_id,
            repository_id=repo.id,
            path="requirements.txt",
            manifest_type="requirements",
            blob_sha=_sha(owner_id, name, "blob"),
            commit_sha=_sha(owner_id, name, "head"),
            size_bytes=20,
            parse_status="parsed",
            parser_version="1",
            is_current=True,
        )
        session.add(manifest)
        await session.flush()
        for dep_name in ("fastapi", "sqlalchemy"):
            session.add(
                ManifestDependency(
                    owner_id=owner_id,
                    repository_id=repo.id,
                    manifest_id=manifest.id,
                    ecosystem="pypi",
                    name=dep_name,
                    scope="requirements",
                )
            )
        pull = PullRequest(
            owner_id=owner_id,
            repository_id=repo.id,
            github_id=github_id * 1000 + 1,
            number=1,
            title="Add user endpoints",
            author_github_id=github_id,
            author_login=f"dev{github_id}",
            developer_authored=True,
            state="closed",
            gh_created_at=T0,
            gh_updated_at=T0 + timedelta(days=5),
            merged_at=T0 + timedelta(days=5),
            head_sha=shas[0],
            body=None,
            body_status="empty",
            reviews_status="complete",
            last_seen_at=T0,
        )
        other = PullRequest(
            owner_id=owner_id,
            repository_id=repo.id,
            github_id=github_id * 1000 + 2,
            number=2,
            title="Someone else's change",
            author_github_id=777,
            author_login="someone",
            developer_authored=False,
            state="open",
            gh_created_at=T0,
            gh_updated_at=T0,
            head_sha=_sha("someone", name),
            body=None,
            body_status="not_stored_other_author",
            reviews_status="pending",
            last_seen_at=T0,
        )
        session.add_all([pull, other])
        await session.flush()
        session.add(
            PullRequestHead(
                owner_id=owner_id,
                repository_id=repo.id,
                pull_request_id=pull.id,
                head_sha=shas[0],
            )
        )
        session.add(
            PullRequestReview(
                owner_id=owner_id,
                repository_id=repo.id,
                pull_request_id=other.id,
                github_id=github_id * 1000 + 50,
                reviewer_github_id=github_id,
                reviewer_login=f"dev{github_id}",
                state="APPROVED",
                submitted_at=T0 + timedelta(days=1),
            )
        )
        return {"repository_id": repo.id, "full_name": repo.full_name, "shas": shas}


async def _deep_job(session_factory, owner_id: int, username: str, **values):
    async with session_factory() as session, session.begin():
        job = SyncJob(
            kind="deep",
            developer_username=username,
            developer_id=owner_id,
            owner_id=owner_id,
            use_token=True,
            budget_postponements=0,
            **values,
        )
        session.add(job)


async def _get(app, token: str | None):
    async with async_test_client(app) as client:
        cookies = {sessions.SESSION_COOKIE: token} if token else {}
        return await client.get(URL, cookies=cookies)


def _signal(body: dict, key: str) -> dict:
    return next(s for s in body["signals"] if s["key"] == key)


# ----------------------------------------------------------------- auth / states


async def test_requires_a_session(app):
    response = await _get(app, None)
    assert response.status_code == 401


async def test_no_deep_data_is_not_available(app, session_factory):
    _, token = await _developer(session_factory, "alice", 11)
    body = (await _get(app, token)).json()
    assert body["assessment_status"] == "not_available"
    assert body["sync"]["state"] == "none"
    assert body["provisional"] is True
    assert body["evidence"] == [] and body["coverage"] == []
    assert all(
        s["strength"] in (None, "insufficient") for s in body["signals"]
    )


async def test_assessed_signals_trace_to_stored_rows(app, session_factory):
    owner, token = await _developer(session_factory, "bob", 22)
    seeded = await _seed_backend(session_factory, owner, 22)
    await _deep_job(
        session_factory, owner, "bob", status="succeeded", deep_incomplete=False
    )
    response = await _get(app, token)
    assert response.status_code == 200
    body = response.json()
    assert body["assessment_status"] == "assessed"
    assert body["sync"]["state"] == "succeeded"
    assert body["provisional"] is False

    api = _signal(body, "api")
    assert api["strength"] == "limited"  # 2 API paths < 3
    assert _signal(body, "persistence")["strength"] == "limited"
    assert api["corroboration_ids"] == [f"pr:{seeded['repository_id']}:1"]

    evidence = {e["id"]: e for e in body["evidence"]}
    for s in body["signals"]:
        assert set(s["evidence_ids"]) <= set(evidence)
    async with session_factory() as session:
        stored = set(
            await session.scalars(
                select(Commit.sha).where(Commit.owner_id == owner)
            )
        )
    for e in evidence.values():
        assert e["repository"] == seeded["full_name"]
        if e["type"] == "commit_file":
            assert e["sha"] in stored and e["relation"] == "authored"
            assert e["url"].endswith(e["sha"])
    review = next(e for e in evidence.values() if e["type"] == "review")
    assert review["relation"] == "reviewed"
    fastapi = next(t for t in body["technologies"] if t["key"] == "fastapi")
    assert fastapi["level"] == "observed_dependency"
    assert body["ownership"][0]["authored_paths"] == {
        "api": 2,
        "persistence": 1,
        "testing": 0,
    }
    BackendAssessmentResponse.model_validate(body)


async def test_insufficient_evidence(app, session_factory):
    owner, token = await _developer(session_factory, "carol", 33)
    await _seed_backend(session_factory, owner, 33, paths=("README.md", "docs/a.md"))
    body = (await _get(app, token)).json()
    assert body["assessment_status"] == "insufficient_evidence"
    for key in ("api", "persistence", "testing"):
        assert _signal(body, key)["strength"] == "insufficient"


async def test_unclassified_files_are_returned_without_counting(app, session_factory):
    owner, token = await _developer(session_factory, "una", 77)
    seeded = await _seed_backend(
        session_factory, owner, 77, paths=("backend/main.py", "backend/services/a.py")
    )
    other, other_token = await _developer(session_factory, "ugo", 78)
    await _seed_backend(session_factory, other, 78, paths=("app/api/x.py",))
    body = (await _get(app, token)).json()
    BackendAssessmentResponse.model_validate(body)
    assert body["assessment_status"] == "insufficient_evidence"
    assert body["ownership"] == []
    assert [(u["path"], u["reason"]) for u in body["unclassified"]] == [
        ("backend/main.py", "entry_point_not_classified"),
        ("backend/services/a.py", "backend_directory_not_classified"),
    ]
    first = body["unclassified"][0]
    assert first["repository"] == seeded["full_name"]
    assert first["last_sha"] == seeded["shas"][0]
    assert first["url"].endswith(seeded["shas"][0])
    assert body["unclassified_total"] == 2
    # Another owner never sees them.
    other_body = (await _get(app, other_token)).json()
    assert other_body["unclassified"] == [] and other_body["unclassified_total"] == 0


async def test_owners_never_see_each_others_records(app, session_factory):
    alice, alice_token = await _developer(session_factory, "alice", 11)
    bob, bob_token = await _developer(session_factory, "bob", 22)
    await _seed_backend(session_factory, bob, 22)
    # Only bob has deep records: nothing of his partition may reach alice.
    alice_body = (await _get(app, alice_token)).json()
    assert alice_body["assessment_status"] == "not_available"
    assert alice_body["evidence"] == []
    bob_body = (await _get(app, bob_token)).json()
    assert bob_body["assessment_status"] == "assessed"
    await _seed_backend(session_factory, alice, 11, name="alice-api")
    alice_body = (await _get(app, alice_token)).json()
    assert {e["repository"] for e in alice_body["evidence"]} == {"dev11/alice-api"}
    assert {c["repository"] for c in alice_body["coverage"]} == {"dev11/alice-api"}
    assert alice_body["developer"] == "alice"


async def test_provisional_until_a_complete_successful_sync(app, session_factory):
    owner, token = await _developer(session_factory, "dave", 44)
    await _seed_backend(session_factory, owner, 44)
    await _deep_job(
        session_factory, owner, "dave", status="succeeded", deep_incomplete=True
    )
    body = (await _get(app, token)).json()
    assert body["sync"]["state"] == "succeeded"
    assert body["sync"]["deep_incomplete"] is True
    assert body["provisional"] is True
    assert body["assessment_status"] == "assessed"  # still assessed, provisional


async def test_failed_job_keeps_retained_data_provisional(app, session_factory):
    from app.services.jobs import INTERRUPTED_MESSAGE

    owner, token = await _developer(session_factory, "erin", 55)
    await _seed_backend(session_factory, owner, 55)
    await _deep_job(
        session_factory,
        owner,
        "erin",
        status="failed",
        error_message=INTERRUPTED_MESSAGE,
    )
    body = (await _get(app, token)).json()
    assert body["sync"]["state"] == "interrupted"
    assert body["provisional"] is True
    assert body["assessment_status"] == "assessed"
    assert INTERRUPTED_MESSAGE not in str(body)


async def test_caveats_are_stream_specific(app, session_factory):
    owner, token = await _developer(session_factory, "frank", 66)
    await _seed_backend(
        session_factory,
        owner,
        66,
        files_status="pending",
        pulls_listing_complete=False,
    )
    body = (await _get(app, token)).json()
    api_streams = {c["stream"] for c in _signal(body, "api")["caveats"]}
    pr_streams = {c["stream"] for c in _signal(body, "pull_requests")["caveats"]}
    assert "changed_files" in api_streams
    assert "pulls" not in api_streams and "reviews" not in api_streams
    assert {"pulls", "reviews"} <= pr_streams
    assert "changed_files" not in pr_streams
    coverage = body["coverage"][0]
    assert coverage["changed_files"]["commits_by_files_status"]["pending"] == 3
    assert coverage["pulls"]["listing_complete"] is False
    # Files pending: no file evidence, so nothing to assess yet.
    assert body["assessment_status"] == "insufficient_evidence"


async def test_same_request_gives_the_same_response(app, session_factory):
    owner, token = await _developer(session_factory, "gina", 77)
    await _seed_backend(session_factory, owner, 77)
    first = (await _get(app, token)).json()
    second = (await _get(app, token)).json()
    assert first == second


# ------------------------------------------------ shape check (real ingestion)


async def test_assesses_records_written_by_deep_ingestion(session_factory):
    owner = await _owner(session_factory)
    commits = [make_commit(REPO, i, NOW - timedelta(days=i)) for i in range(1, 4)]
    fake = _fake(
        commits,
        default_files=3,
        pulls={REPO: [make_pull(REPO, 1, NOW - timedelta(days=1))]},
        files_by_repo={REPO: {"requirements.txt": "fastapi==0.110\n"}},
    )
    fake.repos = [make_repo_payload(0, NOW - timedelta(hours=1))]
    await _run(fake, session_factory, await _job(session_factory, owner))
    async with session_factory() as session:
        developer = await session.get(Developer, owner)
        stored = list(await session.scalars(select(Commit.parent_shas)))
        result = await build_backend_assessment(
            session, developer, history_days=365
        )
    assert stored and all(len(p) == 1 for p in stored)
    body = BackendAssessmentResponse.model_validate(result).model_dump(mode="json")
    # The fake's files (f0.py, f1.py, ...) follow no backend convention.
    assert body["assessment_status"] == "insufficient_evidence"
    assert body["sync"]["state"] == "running"
    fastapi = next(t for t in body["technologies"] if t["key"] == "fastapi")
    assert fastapi["level"] == "observed_dependency"
    assert body["coverage"][0]["repository"] == REPO
    assert body["coverage"][0]["commits"]["retained"] == 3


# --------------------------------------------------------- M2.3: coverage state


async def _unsynced_repo(session_factory, owner_id: int, name: str, selection):
    async with session_factory() as session, session.begin():
        repo = Repository(
            developer_id=owner_id,
            owner_id=owner_id,
            github_id=owner_id * 1000 + sum(map(ord, name)),
            name=name,
            full_name=f"owner{owner_id}/{name}",
            html_url=f"https://github.com/owner{owner_id}/{name}",
        )
        session.add(repo)
        await session.flush()
        session.add(
            RepositorySyncState(
                owner_id=owner_id, repository_id=repo.id, selection_status=selection
            )
        )


async def test_unsynced_repositories_are_reported_without_counting_as_coverage(
    app, session_factory
):
    owner_id, token = await _developer(session_factory, "carol", 31)
    await _seed_backend(session_factory, owner_id, 31)
    await _unsynced_repo(session_factory, owner_id, "capped", "excluded_limit")
    await _unsynced_repo(session_factory, owner_id, "queued", "selected")
    body = (await _get(app, token)).json()
    states = {c["repository"]: c["coverage_state"] for c in body["coverage"]}
    assert states == {
        "dev31/api-service": "synced",
        f"owner{owner_id}/capped": "excluded_by_cap",
        f"owner{owner_id}/queued": "not_synced",
    }
    capped = next(
        c for c in body["coverage"] if c["coverage_state"] == "excluded_by_cap"
    )
    assert capped["selection_status"] == "excluded_limit"
    issues = [
        c["issue"]
        for s in body["signals"]
        for c in s["caveats"]
        if c["repository"] == f"owner{owner_id}/capped"
    ]
    assert issues and all("repository-selection cap" in i for i in issues)
    assert all("None" not in c["issue"] for s in body["signals"] for c in s["caveats"])
    assert body["rules_version"] == "m2.6-backend-5"


async def test_only_unsynced_repositories_is_not_available(app, session_factory):
    owner_id, token = await _developer(session_factory, "dave", 41)
    await _unsynced_repo(session_factory, owner_id, "capped", "excluded_limit")
    body = (await _get(app, token)).json()
    assert body["assessment_status"] == "not_available"
    assert [c["coverage_state"] for c in body["coverage"]] == ["excluded_by_cap"]


async def test_the_rules_run_outside_the_event_loop_thread(
    app, session_factory, monkeypatch
):
    """The health check must be answered while an assessment is computed."""
    import threading

    from app.services import backend_assessment as module

    owner, token = await _developer(session_factory, "threaded", 99)
    await _seed_backend(session_factory, owner, 99)
    real, threads = module.assess, []

    def recording(inputs):
        threads.append(threading.get_ident())
        return real(inputs)

    monkeypatch.setattr(module, "assess", recording)
    assert (await _get(app, token)).status_code == 200
    assert len(threads) == 1 and threads[0] != threading.get_ident()
