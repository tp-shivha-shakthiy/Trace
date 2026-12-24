"""Domain intelligence from stored rows: what counts as the developer's work.

The rules themselves are covered in ``test_domains``. These tests check, against
PostgreSQL, that a profile gives them the right contributions: own non-merge
commits, the files those changed, copies, forks and events, per owner.
"""

from datetime import UTC, datetime

from app.models import Commit, CommitFile, Developer, GithubEvent, Repository
from app.services import profiles
from sqlalchemy import select

T0 = datetime(2026, 11, 1, tzinfo=UTC)


async def _developer(session, username="mona", github_id=1):
    dev = Developer(
        github_id=github_id,
        username=username,
        is_demo=True,
        followers=0,
        following=0,
        public_repos=0,
    )
    session.add(dev)
    await session.flush()
    return dev.id


async def _repo(session, dev_id, name, *, commits=(), event=None, **values):
    """``commits`` holds (hex sha prefix, author id, parent count, changed paths)."""
    repo = Repository(
        developer_id=dev_id,
        owner_id=dev_id,
        github_id=dev_id * 1000 + sum(map(ord, name)),
        name=name,
        full_name=f"mona/{name}",
        **{
            "languages": {"Python": 9000},
            "topics": ["fastapi", "backend"],
            "is_fork": False,
            **values,
        },
    )
    session.add(repo)
    await session.flush()
    if event:
        session.add(
            GithubEvent(
                developer_id=dev_id,
                owner_id=dev_id,
                repository_id=repo.id,
                provider="github",
                event_type=event,
                github_event_id=f"{name}-{event}",
                resource_id="1",
                occurred_at=T0,
                payload={},
            )
        )
    for key, author, parents, paths in commits:
        sha = key.ljust(40, "0")
        commit = Commit(
            owner_id=dev_id,
            repository_id=repo.id,
            developer_id=author,
            sha=sha,
            html_url=f"https://github.com/mona/{name}/commit/{sha}",
            committed_at=T0,
            message="change",
            message_truncated=False,
            parent_shas=[str(i) * 40 for i in range(parents)],
            detail_status="fetched",
            files_status="complete",
            files_stored=len(paths),
            last_seen_at=T0,
        )
        session.add(commit)
        await session.flush()
        for path, status in paths:
            session.add(
                CommitFile(
                    owner_id=dev_id,
                    repository_id=repo.id,
                    commit_id=commit.id,
                    path=path,
                    status=status,
                    patch_available=True,
                    is_binary=False,
                )
            )
    return repo.id


async def _domains(session_factory):
    async with session_factory() as session:
        profile = await profiles.get_developer_profile(session, "mona")
    return {d["name"]: d for d in profile["intelligence"]["domains"]}


def _changed(*paths, status="modified"):
    return [(path, status) for path in paths]


async def test_own_work_counts_own_non_merge_commits_and_their_files(session_factory):
    async with session_factory() as session, session.begin():
        dev = await _developer(session)
        other = await _developer(session, "other", 2)
        repo = await _repo(
            session,
            dev,
            "api",
            commits=[
                ("a1", dev, 1, _changed("src/main.py", "Dockerfile", "README.md")),
                ("a2", dev, 1, _changed("src/main.py", "src/.env", "web/App.TSX")),
                ("a3", dev, 1, _changed("old.go", status="removed")),
                ("a4", dev, 2, _changed("merged.rs")),
                ("a5", other, 1, _changed("theirs.java")),
            ],
        )
    async with session_factory() as session:
        developer = await session.scalar(select(Developer).where(Developer.id == dev))
        work = await profiles._own_work(session, developer, dev)
        assert await profiles._own_work(session, developer, None) == {}
    assert work == {
        repo: {
            "own_commits": 3,
            "own_code_files": 3,  # main.py once, Dockerfile and App.TSX
            "changed_languages": frozenset({"Python", "Dockerfile", "TypeScript"}),
            "history_id": None,
        }
    }


async def test_only_pushes_and_pull_requests_are_contributions(session_factory):
    async with session_factory() as session, session.begin():
        dev = await _developer(session)
        for event in ("commit", "pull_request", "issue", "repo_watched"):
            await _repo(session, dev, f"r-{event}", event=event)
        await _repo(session, dev, "r-idle")
    backend = (await _domains(session_factory))["Backend"]
    names = [r["name"] for r in backend["repositories"]]
    assert names == ["r-commit", "r-pull_request"]


async def test_forks_and_copies_in_a_stored_profile(session_factory):
    def own(dev, key, *paths):
        return (key, dev, 1, _changed(*paths))

    async with session_factory() as session, session.begin():
        dev = await _developer(session)
        copied = [own(dev, "c1", "a.py", "b.py"), own(dev, "c2", "c.py")]
        await _repo(session, dev, "original", commits=copied)
        await _repo(session, dev, "second", commits=copied)
        await _repo(session, dev, "untouched", is_fork=True, event="commit")
        await _repo(
            session, dev, "small-fix", is_fork=True, commits=[own(dev, "f1", "a.py")]
        )
        await _repo(
            session,
            dev,
            "real-work",
            is_fork=True,
            commits=[own(dev, "d1", "a.py", "b.py"), own(dev, "d2", "c.py")],
        )
    backend = (await _domains(session_factory))["Backend"]
    assert backend["strength"] != "inferred"
    names = {r["name"] for r in backend["repositories"]}
    assert len(names) == backend["repository_count"] == 2
    assert "real-work" in names
    assert len(names & {"original", "second"}) == 1


async def test_a_stored_profile_without_own_work_is_only_inferred(session_factory):
    async with session_factory() as session, session.begin():
        dev = await _developer(session)
        other = await _developer(session, "other", 2)
        theirs = [("e1", other, 1, _changed("a.py"))]
        await _repo(session, dev, "theirs", commits=theirs)
    domains = await _domains(session_factory)
    assert {(d["strength"], d["score"]) for d in domains.values()} == {("inferred", 0)}
