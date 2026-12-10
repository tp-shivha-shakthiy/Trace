"""M1.5.4: manifest ingestion against PostgreSQL and a fake GitHub.

Head check, tree matching, blob fetching by SHA, parse statuses, history on
change and deletion, the 20-manifest cap, truncated trees, slices, parser
upgrades and ownership. Isolated test database and
``tests.deep_fakes.FakeGitHub`` only.
"""

from __future__ import annotations

from collections import Counter
from datetime import timedelta

import pytest
from app.models import ManifestDependency, Repository, RepositoryManifest, SyncJob
from app.services.deep import manifests as manifests_module
from sqlalchemy import delete, insert, select, text
from sqlalchemy.exc import IntegrityError
from tests.deep_fakes import LOGIN, NOW, FakeGitHub, blob_sha, make_repo_payload
from tests.test_deep_commits import (
    REPO,
    _assert_counters_match,
    _coverage,
    _fake,
    _job,
    _owner,
    _repo_id,
    _run,
    _spread,
    _state,
)

BLOBS = f"/repos/{REPO}/git/blobs/"
TREES = f"/repos/{REPO}/git/trees/"

PACKAGE_JSON = """{
  "name": "web",
  "scripts": {"build": "SECRET-SCRIPT-TEXT"},
  "dependencies": {"react": "^18.2.0"},
  "devDependencies": {"vitest": "^1.0.0"}
}"""
REQUIREMENTS = (
    "fastapi>=0.115\nSQLAlchemy==2.0.36  # pinned\n-e ./libs/core\n"
    "https://ci:tok3n@wheels.example.com/x-1.0.whl\n"
)
DOCKERFILE = "FROM python:3.13-slim\nRUN echo SECRET-RUN-LINE\n"
WORKFLOW = (
    "on: push\njobs:\n  t:\n    runs-on: ubuntu-latest\n"
    "    steps:\n      - uses: actions/checkout@v4\n"
)
FILES = {
    "package.json": PACKAGE_JSON,
    "api/requirements.txt": REQUIREMENTS,
    "Dockerfile": DOCKERFILE,
    ".github/workflows/ci.yml": WORKFLOW,
    "android/build.gradle": "plugins { id 'com.android.application' }\n",
    "node_modules/react/package.json": '{"dependencies": {"x": "1"}}',
    "src/main.py": "print('not a manifest')\n",
}


def _manifest_fake(files: dict[str, str] | None = None, **options) -> FakeGitHub:
    fake = _fake(_spread(2, timedelta(days=5)), **options)
    fake.files_by_repo = {REPO: dict(FILES if files is None else files)}
    return fake


def _blob_requests(fake: FakeGitHub) -> Counter:
    return Counter(p.removeprefix(BLOBS) for p in fake.requests if p.startswith(BLOBS))


def _tree_requests(fake: FakeGitHub) -> int:
    return sum(p.startswith(TREES) for p in fake.requests)


async def _manifests(session_factory, owner_id: int, *, current: bool | None = True):
    async with session_factory() as session:
        query = select(RepositoryManifest).where(
            RepositoryManifest.owner_id == owner_id
        )
        if current is not None:
            query = query.where(RepositoryManifest.is_current.is_(current))
        rows = await session.scalars(query.order_by(RepositoryManifest.id))
        return list(rows)


async def _dependencies(session_factory, manifest_id: int) -> set[tuple]:
    async with session_factory() as session:
        rows = await session.scalars(
            select(ManifestDependency).where(
                ManifestDependency.manifest_id == manifest_id
            )
        )
        return {(d.ecosystem, d.name, d.version_spec, d.scope) for d in rows}


def _by_path(rows) -> dict[str, RepositoryManifest]:
    return {r.path: r for r in rows}


async def _next_run(fake, session_factory, owner, hours: int, **kwargs):
    return await _run(
        fake,
        session_factory,
        await _job(session_factory, owner),
        now=NOW + timedelta(hours=hours),
        **kwargs,
    )


# --- first ingestion ------------------------------------------------------------


async def test_manifests_are_parsed_and_stored_without_their_contents(
    session_factory,
):
    owner = await _owner(session_factory)
    fake = _manifest_fake()
    job = await _job(session_factory, owner)

    await _run(fake, session_factory, job)

    rows = _by_path(await _manifests(session_factory, owner))
    assert sorted(rows) == [
        ".github/workflows/ci.yml",
        "Dockerfile",
        "android/build.gradle",
        "api/requirements.txt",
        "package.json",
    ]  # node_modules excluded, main.py not a manifest
    package = rows["package.json"]
    assert (package.manifest_type, package.parse_status) == ("npm", "parsed")
    assert package.blob_sha == blob_sha(PACKAGE_JSON)
    assert package.size_bytes == len(PACKAGE_JSON.encode())
    assert len(package.commit_sha) == 40 and package.parser_version == "1"
    assert await _dependencies(session_factory, package.id) == {
        ("npm", "react", "^18.2.0", "dependencies"),
        ("npm", "vitest", "^1.0.0", "devDependencies"),
    }
    assert await _dependencies(session_factory, rows["api/requirements.txt"].id) == {
        ("pypi", "fastapi", ">=0.115", "requirements"),
        ("pypi", "sqlalchemy", "==2.0.36", "requirements"),
        ("pypi", "./libs/core", None, "requirements:unparsed-editable"),
        (
            "pypi",
            "https://wheels.example.com/x-1.0.whl",
            None,
            "requirements:unparsed-url",
        ),
    }
    assert await _dependencies(session_factory, rows["Dockerfile"].id) == {
        ("docker", "python", "3.13-slim", "base_image")
    }
    gradle = rows["android/build.gradle"]
    assert gradle.parse_status == "presence_only"
    assert await _dependencies(session_factory, gradle.id) == set()
    # Presence-only manifests are never downloaded.
    assert blob_sha(FILES["android/build.gradle"]) not in _blob_requests(fake)
    assert len(_blob_requests(fake)) == 4

    async with session_factory() as session:
        dumped = " ".join(
            await session.scalars(
                text(
                    "SELECT row_to_json(m)::text FROM repository_manifests m "
                    "UNION ALL SELECT row_to_json(d)::text FROM manifest_dependencies d"
                )
            )
        )
        stored = await session.get(SyncJob, job)
    assert "SECRET" not in dumped and "print(" not in dumped
    assert "tok3n" not in dumped
    assert stored.manifests_ingested == 5
    state = await _state(session_factory, owner)
    assert state.manifests_status == "ok"
    assert state.manifests_coverage_reason is None
    assert state.last_pass_complete is True
    coverage = await _coverage(session_factory, owner)
    assert coverage["manifests"]["current"] == 5
    assert coverage["manifests"]["not_parsed"] == 0
    await _assert_counters_match(session_factory, owner)


# --- idempotency, change and deletion ------------------------------------------------


async def test_an_unchanged_head_costs_one_request(session_factory):
    owner = await _owner(session_factory)
    fake = _manifest_fake()
    await _run(fake, session_factory, await _job(session_factory, owner))
    before = [(m.id, m.blob_sha) for m in await _manifests(session_factory, owner)]
    fake.requests.clear()

    await _next_run(fake, session_factory, owner, 1)

    assert _tree_requests(fake) == 0 and _blob_requests(fake) == Counter()
    assert [(m.id, m.blob_sha) for m in await _manifests(session_factory, owner)] == (
        before
    )
    await _assert_counters_match(session_factory, owner)


async def test_a_changed_head_fetches_only_changed_blobs(session_factory):
    owner = await _owner(session_factory)
    fake = _manifest_fake()
    await _run(fake, session_factory, await _job(session_factory, owner))
    fake.heads[REPO] = "e" * 40  # a new push; the files are unchanged
    fake.requests.clear()

    await _next_run(fake, session_factory, owner, 1)

    assert _tree_requests(fake) == 1 and _blob_requests(fake) == Counter()
    assert (await _state(session_factory, owner)).manifests_head_sha == "e" * 40
    assert len(await _manifests(session_factory, owner, current=None)) == 5


async def test_a_changed_manifest_keeps_its_previous_version_as_history(
    session_factory,
):
    owner = await _owner(session_factory)
    fake = _manifest_fake()
    await _run(fake, session_factory, await _job(session_factory, owner))
    old = _by_path(await _manifests(session_factory, owner))["package.json"]

    changed = PACKAGE_JSON.replace("^18.2.0", "^19.0.0")
    fake.files_by_repo[REPO]["package.json"] = changed
    fake.heads[REPO] = "e" * 40
    fake.requests.clear()
    await _next_run(fake, session_factory, owner, 1)

    assert _blob_requests(fake) == Counter({blob_sha(changed): 1})
    history = [
        m
        for m in await _manifests(session_factory, owner, current=None)
        if m.path == "package.json"
    ]
    assert [(m.id, m.is_current) for m in history] == [
        (old.id, False),
        (history[1].id, True),
    ]
    assert history[1].commit_sha == "e" * 40
    # The earlier evidence is kept with its own dependencies.
    assert ("npm", "react", "^18.2.0", "dependencies") in await _dependencies(
        session_factory, old.id
    )
    assert ("npm", "react", "^19.0.0", "dependencies") in await _dependencies(
        session_factory, history[1].id
    )

    # Reverting to the first version makes the stored row current again.
    fake.files_by_repo[REPO]["package.json"] = PACKAGE_JSON
    fake.heads[REPO] = "f" * 40
    fake.requests.clear()
    await _next_run(fake, session_factory, owner, 2)
    assert _blob_requests(fake) == Counter()
    current = _by_path(await _manifests(session_factory, owner))["package.json"]
    assert current.id == old.id
    await _assert_counters_match(session_factory, owner)


async def test_a_deleted_manifest_is_kept_but_no_longer_current(session_factory):
    owner = await _owner(session_factory)
    fake = _manifest_fake()
    await _run(fake, session_factory, await _job(session_factory, owner))

    del fake.files_by_repo[REPO]["Dockerfile"]
    fake.heads[REPO] = "e" * 40
    await _next_run(fake, session_factory, owner, 1)

    assert "Dockerfile" not in _by_path(await _manifests(session_factory, owner))
    (kept,) = [
        m
        for m in await _manifests(session_factory, owner, current=False)
        if m.path == "Dockerfile"
    ]
    assert await _dependencies(session_factory, kept.id) == {
        ("docker", "python", "3.13-slim", "base_image")
    }
    assert (await _state(session_factory, owner)).last_pass_complete is True


# --- malformed, too large, unavailable -----------------------------------------------


async def test_malformed_and_too_large_manifests_are_recorded_not_parsed(
    session_factory,
):
    owner = await _owner(session_factory)
    huge = '{"dependencies": {}, "pad": "' + "x" * (256 * 1024) + '"}'
    fake = _manifest_fake(
        {
            "package.json": "{ not json",
            "pom.xml": '<!DOCTYPE x [<!ENTITY e "e">]><project/>',
            "web/package.json": huge,
            "requirements.txt": "flask\n",
        }
    )

    await _run(fake, session_factory, await _job(session_factory, owner))

    rows = _by_path(await _manifests(session_factory, owner))
    assert (rows["package.json"].parse_status, rows["package.json"].parse_error) == (
        "invalid",
        "json",
    )
    assert (rows["pom.xml"].parse_status, rows["pom.xml"].parse_error) == (
        "invalid",
        "xml_doctype",
    )
    assert rows["web/package.json"].parse_status == "too_large"
    assert blob_sha(huge) not in _blob_requests(fake)  # never downloaded
    assert rows["requirements.txt"].parse_status == "parsed"
    for path in ("package.json", "pom.xml", "web/package.json"):
        assert await _dependencies(session_factory, rows[path].id) == set()
    assert (await _state(session_factory, owner)).last_pass_complete is False
    assert (await _coverage(session_factory, owner))["manifests"]["not_parsed"] == 3

    # Recorded outcomes are final for their blob: nothing is fetched again.
    fake.heads[REPO] = "e" * 40
    fake.requests.clear()
    await _next_run(fake, session_factory, owner, 1)
    assert _blob_requests(fake) == Counter()
    await _assert_counters_match(session_factory, owner)


async def test_a_blob_github_did_not_provide_is_retried_next_run(session_factory):
    owner = await _owner(session_factory)
    fake = _manifest_fake({"requirements.txt": REQUIREMENTS})
    fake.fail = {BLOBS + blob_sha(REQUIREMENTS): [502, 502, 502]}

    await _run(fake, session_factory, await _job(session_factory, owner))

    (row,) = await _manifests(session_factory, owner)
    assert (row.parse_status, row.parse_error) == ("error", "server_error")
    assert (await _state(session_factory, owner)).last_pass_complete is False

    await _next_run(fake, session_factory, owner, 1)  # same head: retried

    (row,) = await _manifests(session_factory, owner)
    assert row.parse_status == "parsed"
    assert len(await _dependencies(session_factory, row.id)) == 4
    assert (await _state(session_factory, owner)).last_pass_complete is True
    await _assert_counters_match(session_factory, owner)


async def test_an_empty_or_unreadable_repository_records_the_reason(
    session_factory,
):
    owner = await _owner(session_factory)
    fake = _fake([])  # no commits: GitHub answers 409 for the head
    await _run(fake, session_factory, await _job(session_factory, owner))
    state = await _state(session_factory, owner)
    assert state.manifests_status == "empty"
    assert await _manifests(session_factory, owner, current=None) == []


# --- partial coverage -------------------------------------------------------------


async def test_more_than_twenty_manifests_are_capped_shallowest_first(
    session_factory,
):
    owner = await _owner(session_factory)
    files = {f"svc{i:02d}/requirements.txt": f"pkg{i}\n" for i in range(24)}
    files["requirements.txt"] = "root\n"
    fake = _manifest_fake(files)

    await _run(fake, session_factory, await _job(session_factory, owner))

    paths = sorted(m.path for m in await _manifests(session_factory, owner))
    assert len(paths) == 20 and "requirements.txt" in paths
    assert "svc23/requirements.txt" not in paths
    state = await _state(session_factory, owner)
    assert state.manifests_coverage_reason == "manifest_cap"
    assert state.last_pass_complete is False


async def test_a_truncated_tree_never_marks_manifests_deleted(session_factory):
    owner = await _owner(session_factory)
    fake = _manifest_fake()
    await _run(fake, session_factory, await _job(session_factory, owner))

    fake.files_by_repo[REPO] = {"package.json": PACKAGE_JSON}  # partial listing
    fake.truncated_trees = {REPO}
    fake.heads[REPO] = "e" * 40
    await _next_run(fake, session_factory, owner, 1)

    assert len(await _manifests(session_factory, owner)) == 5  # still current
    state = await _state(session_factory, owner)
    assert state.manifests_coverage_reason == "tree_truncated"
    assert state.last_pass_complete is False


# --- checkpoints and parser upgrades --------------------------------------------------


class StopAfterBlobs(FakeGitHub):
    """Ends the slice (flips a clock) after N blob requests."""

    def __init__(self, *args, stop_after: int, clock: dict, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.stop_after = stop_after
        self.clock = clock

    def handler(self, request):
        response = super().handler(request)
        if request.url.path.startswith(BLOBS):
            self.stop_after -= 1
            if self.stop_after == 0:
                self.clock["now"] = 1e9
        return response


async def test_a_slice_ending_mid_stream_resumes_with_the_remaining_blobs(
    session_factory,
):
    owner = await _owner(session_factory)
    clock = {"now": 0.0}
    fake = StopAfterBlobs(
        repos=[make_repo_payload(0, NOW - timedelta(hours=1))],
        commits={REPO: _spread(2, timedelta(days=5))},
        stop_after=2,
        clock=clock,
    )
    fake.reset = int((NOW + timedelta(hours=1)).timestamp())
    fake.files_by_repo = {REPO: dict(FILES)}
    job = await _job(session_factory, owner)

    outcome = await _run(
        fake, session_factory, job, slice_seconds=100, monotonic=lambda: clock["now"]
    )

    assert outcome.status == "sliced"
    assert len(await _manifests(session_factory, owner)) == 2
    assert (await _state(session_factory, owner)).manifests_head_sha is None

    clock["now"] = 0.0
    fake.stop_after = -1
    assert (await _run(fake, session_factory, job)).status == "completed"

    assert len(await _manifests(session_factory, owner)) == 5
    assert set(_blob_requests(fake).values()) == {1}  # each blob fetched once
    assert (await _state(session_factory, owner)).last_pass_complete is True
    await _assert_counters_match(session_factory, owner)


async def test_a_new_parser_version_reparses_stored_blobs(session_factory, monkeypatch):
    owner = await _owner(session_factory)
    fake = _manifest_fake({"requirements.txt": REQUIREMENTS})
    await _run(fake, session_factory, await _job(session_factory, owner))
    (row,) = await _manifests(session_factory, owner)
    monkeypatch.setattr(manifests_module, "PARSER_VERSION", "2")
    fake.requests.clear()

    await _next_run(fake, session_factory, owner, 1)  # same head

    (again,) = await _manifests(session_factory, owner, current=None)
    assert (again.id, again.parser_version) == (row.id, "2")  # same row
    assert len(_blob_requests(fake)) == 1
    assert len(await _dependencies(session_factory, row.id)) == 4  # replaced
    await _assert_counters_match(session_factory, owner)


# --- ownership --------------------------------------------------------------------


async def test_dependencies_must_match_their_manifests_partition(session_factory):
    owner = await _owner(session_factory)
    other = await _owner(session_factory, github_id=99, username="hubot")
    fake = _manifest_fake({"requirements.txt": REQUIREMENTS})
    fake.repos.append(make_repo_payload(1, NOW - timedelta(hours=2)))
    await _run(fake, session_factory, await _job(session_factory, owner))
    (manifest,) = await _manifests(session_factory, owner)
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

    for wrong in (
        {"owner_id": owner, "repository_id": second_repo},
        {"owner_id": other, "repository_id": foreign_id},
    ):
        with pytest.raises(IntegrityError, match="fk_manifest_dependencies_manifest"):
            async with session_factory() as session, session.begin():
                await session.execute(
                    insert(ManifestDependency).values(
                        manifest_id=manifest.id,
                        ecosystem="pypi",
                        name="x",
                        scope="requirements",
                        **wrong,
                    )
                )
    # One current row per path.
    with pytest.raises(IntegrityError, match="uq_repository_manifests_current_path"):
        async with session_factory() as session, session.begin():
            await session.execute(
                insert(RepositoryManifest).values(
                    owner_id=owner,
                    repository_id=manifest.repository_id,
                    path=manifest.path,
                    manifest_type="requirements",
                    blob_sha="a" * 40,
                    commit_sha="b" * 40,
                    size_bytes=1,
                    parse_status="parsed",
                    parser_version="1",
                    is_current=True,
                )
            )


async def test_manifest_rows_go_only_with_their_repository(session_factory):
    owner = await _owner(session_factory)
    fake = _manifest_fake()
    await _run(fake, session_factory, await _job(session_factory, owner))
    repository_id = await _repo_id(session_factory, owner)
    async with session_factory() as session, session.begin():
        await session.execute(delete(Repository).where(Repository.id == repository_id))
    assert await _manifests(session_factory, owner, current=None) == []
    async with session_factory() as session:
        assert await session.scalar(select(ManifestDependency.id).limit(1)) is None
