"""M2.1 Backend/API assessment: the deterministic rules, without a database.

Path classification, commit exclusion (parent metadata, authorship), change
exclusion, nearest-manifest scope, the three technology levels, strength
thresholds, repository-aware de-duplication, pull-request corroboration,
reviews, insufficient evidence, determinism and the sync-state matrix.
"""

from __future__ import annotations

import random
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from app.services.backend_assessment import (
    LEVEL_AUTHORED_MANIFEST,
    LEVEL_CORROBORATED,
    LEVEL_OBSERVED,
    CommitRec,
    DepRec,
    FileRec,
    Inputs,
    ManifestRec,
    PullRec,
    RepoRec,
    ReviewRec,
    ScopeResolver,
    assess,
    classify_path,
    commit_exclusion,
    file_evidence_id,
    file_exclusion,
    match_technology,
    pull_evidence_id,
    sync_state,
)
from app.services.jobs import INTERRUPTED_MESSAGE

DEV = 1
T0 = datetime(2026, 6, 1, tzinfo=UTC)


def sha(n: int | str) -> str:
    import hashlib

    return hashlib.sha1(str(n).encode()).hexdigest()


def commit(repo: int, n: int, *, parents=None, author=DEV, days=0) -> CommitRec:
    return CommitRec(
        repository_id=repo,
        sha=sha(n),
        committed_at=T0 + timedelta(days=days or n),
        parent_shas=(sha(f"p{n}"),) if parents is None else parents,
        author_github_id=author,
    )


def file(repo: int, n: int, path: str, status="modified", **kw) -> FileRec:
    return FileRec(
        repository_id=repo,
        sha=sha(n),
        path=path,
        status=status,
        additions=kw.pop("additions", 3),
        deletions=kw.pop("deletions", 1),
        **kw,
    )


def manifest(mid: int, repo: int, path: str, mtype: str) -> ManifestRec:
    return ManifestRec(mid, repo, path, mtype, "parsed", sha(f"head{repo}"))


def dep(mid: int, repo: int, name: str, eco="pypi") -> DepRec:
    return DepRec(mid, repo, eco, name)


def repos(*ids: int) -> list[RepoRec]:
    return [RepoRec(i, f"me/r{i}") for i in ids]


def signal(result: dict, key: str) -> dict:
    return next(s for s in result["signals"] if s["key"] == key)


def tech(result: dict, key: str) -> dict:
    return next(t for t in result["technologies"] if t["key"] == key)


def fastapi_repo(repo: int, first: int, paths: list[str]) -> Inputs:
    """One repo: root requirements.txt with fastapi, one commit per path."""
    commits = [commit(repo, first + i) for i in range(len(paths))]
    files = [file(repo, first + i, p) for i, p in enumerate(paths)]
    return Inputs(
        developer_github_id=DEV,
        repositories=repos(repo),
        commits=commits,
        files=files,
        manifests=[manifest(repo * 10, repo, "requirements.txt", "requirements")],
        dependencies=[dep(repo * 10, repo, "fastapi")],
    )


def merge_inputs(*parts: Inputs) -> Inputs:
    out = Inputs(developer_github_id=DEV)
    for p in parts:
        out.repositories += p.repositories
        out.commits += p.commits
        out.files += p.files
        out.manifests += p.manifests
        out.dependencies += p.dependencies
        out.pulls += p.pulls
        out.reviews += p.reviews
    return out


# --------------------------------------------------------------- classification


@pytest.mark.parametrize(
    ("path", "categories"),
    [
        ("app/api/routes_me.py", {"api"}),
        ("app/routers/users.py", {"api"}),
        ("myproj/urls.py", {"api"}),
        ("src/main/java/x/UserController.java", {"api"}),
        ("src/users/users.controller.ts", {"api"}),
        ("api/openapi.yaml", {"api"}),
        ("proto/service.proto", {"api"}),
        ("app/models.py", {"persistence"}),
        ("migrations/versions/0001_init.py", {"persistence"}),
        ("db/schema.sql", {"persistence"}),
        ("prisma/schema.prisma", {"persistence"}),
        ("src/main/java/x/UserRepository.java", {"persistence"}),
        ("tests/test_api.py", {"testing"}),
        ("app/api/test_routes.py", {"testing"}),  # a test is testing only
        ("pkg/server/handler_test.go", {"testing"}),
        ("src/test/java/x/UserTest.java", {"testing"}),
        ("README.md", set()),
        ("app/services/thing.py", set()),
        ("frontend/src/api/client.ts", set()),  # frontend directory
        ("src/components/Api.tsx", set()),  # .tsx is not backend code
    ],
)
def test_classify_path(path, categories):
    assert set(classify_path(path).categories) == categories


@pytest.mark.parametrize(
    "path",
    [
        "node_modules/express/lib/router/index.js",
        "vendor/github.com/x/api/handler.go",
        "package-lock.json",
        "poetry.lock",
        "app/api/service_pb2.py",
    ],
)
def test_vendored_and_generated_paths_are_excluded(path):
    assert classify_path(path).excluded_reason == "vendored_or_generated"
    assert not classify_path(path).categories


# ------------------------------------------------------------ commit exclusion


def test_merge_commits_come_from_parent_shas_only():
    normal = commit(1, 1)
    merge = replace(normal, parent_shas=(sha("a"), sha("b")))
    assert commit_exclusion(normal, DEV) is None
    assert commit_exclusion(merge, DEV)[0] == "merge_commit"


@pytest.mark.parametrize(
    ("parents", "reason"),
    [
        (None, "parent_metadata_missing"),
        ((), "parent_metadata_uncertain"),  # root commit or incomplete: unknown
        (("not-a-sha",), "parent_metadata_malformed"),
        ((sha("a").upper(),), "parent_metadata_malformed"),
        ((sha("a"), sha("a")), "parent_metadata_malformed"),
    ],
)
def test_uncertain_parent_metadata_is_excluded_not_treated_as_normal(
    parents, reason
):
    c = replace(commit(1, 1), parent_shas=parents)
    assert commit_exclusion(c, DEV)[0] == reason


def test_authorship_must_match_the_developer():
    assert commit_exclusion(commit(1, 1, author=99), DEV)[0] == "author_mismatch"
    assert commit_exclusion(commit(1, 1, author=None), DEV)[0] == "author_unverified"
    assert commit_exclusion(commit(1, 1), None)[0] == "author_unverified"


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"status": "removed"}, "removed_file"),
        ({"status": "renamed", "additions": 0, "deletions": 0}, "rename_only"),
        ({"status": "added", "is_binary": True}, "binary_file"),
        ({"status": "renamed", "additions": 2, "deletions": 0}, None),
        ({"status": "added"}, None),
    ],
)
def test_change_exclusions(kwargs, reason):
    assert file_exclusion(file(1, 1, "app/api/x.py", **kwargs)) == reason


def test_excluded_commits_and_changes_are_reported_not_counted():
    inputs = fastapi_repo(1, 1, ["app/api/a.py"])
    merge = replace(commit(1, 2), parent_shas=(sha("x"), sha("y")))
    root = replace(commit(1, 3), parent_shas=())
    inputs.commits += [merge, root, commit(1, 4)]
    inputs.files += [
        file(1, 2, "app/api/b.py"),
        file(1, 3, "app/api/c.py"),
        file(1, 4, "app/api/d.py", status="removed"),
    ]
    result = assess(inputs)
    api = signal(result, "api")
    assert api["metrics"]["distinct_paths"] == 1
    assert result["excluded_by_reason"] == {
        "merge_commit": 1,
        "parent_metadata_uncertain": 1,
        "removed_file": 1,
    }
    reasons = {e["id"]: e["reason"] for e in result["excluded"]}
    assert reasons[f"commit:1:{sha(3)}"] == "parent_metadata_uncertain"


# ----------------------------------------------------------- manifest scope


def test_nearest_manifest_of_the_same_family_wins():
    resolver = ScopeResolver(
        [
            manifest(1, 1, "pyproject.toml", "pyproject"),
            manifest(2, 1, "services/api/requirements.txt", "requirements"),
            manifest(3, 1, "services/api/requirements-dev.txt", "requirements"),
            manifest(4, 1, "web/package.json", "npm"),
            manifest(5, 1, "services/api/Dockerfile", "dockerfile"),
        ]
    )
    nested = resolver.resolve(1, "services/api/app/routes.py", "python")
    assert nested.directory == ("services", "api")
    assert nested.manifest_ids == (2, 3)  # same directory: both, not inherited
    other = resolver.resolve(1, "services/worker/models.py", "python")
    assert other.directory == () and other.manifest_ids == (1,)
    # A Node file never takes a Python manifest's scope.
    assert resolver.resolve(1, "services/api/x.ts", "node") is None
    assert resolver.resolve(1, "web/src/api/x.ts", "node").manifest_ids == (4,)
    # Neutral files take the nearest package manifest of any family.
    neutral = resolver.resolve(1, "services/api/db/schema.sql", "neutral")
    assert neutral.manifest_ids == (2, 3)
    # Other repositories' manifests never apply.
    assert resolver.resolve(2, "services/api/app/routes.py", "python") is None


def test_dependencies_support_only_files_in_their_own_scope():
    # fastapi is declared by services/api only; the worker's API-like files
    # are outside its scope, so they stay limited.
    paths = ["services/worker/api/a.py", "services/worker/api/b.py"]
    paths += ["services/worker/api/c.py"]
    inputs = Inputs(
        developer_github_id=DEV,
        repositories=repos(1),
        commits=[commit(1, i) for i in range(1, 4)],
        files=[file(1, i + 1, p) for i, p in enumerate(paths)],
        manifests=[
            manifest(1, 1, "services/api/requirements.txt", "requirements"),
            manifest(2, 1, "services/worker/requirements.txt", "requirements"),
        ],
        dependencies=[dep(1, 1, "fastapi"), dep(2, 1, "requests")],
    )
    api = signal(assess(inputs), "api")
    assert api["strength"] == "limited"
    assert api["metrics"]["dependency_supported_paths"] == 0


# ------------------------------------------------------------ technologies


def test_dependency_alone_is_observed_and_generic_code_does_not_raise_it():
    inputs = fastapi_repo(1, 1, ["app/api/a.py", "app/services/b.py"])
    t = tech(assess(inputs), "fastapi")
    assert t["level"] == LEVEL_OBSERVED
    assert t["repositories"][0]["usage_ids"] == []


def test_authored_manifest_change_is_its_own_level():
    inputs = fastapi_repo(1, 1, ["requirements.txt"])
    result = assess(inputs)
    t = tech(result, "fastapi")
    assert t["level"] == LEVEL_AUTHORED_MANIFEST
    fid = file_evidence_id(1, sha(1), "requirements.txt")
    assert t["repositories"][0]["manifest_change_ids"] == [fid]
    item = next(e for e in result["evidence"] if e["id"] == fid)
    assert item["rules"] == ["manifest:authored_change"]
    # A manifest edit is not implementation evidence.
    assert signal(result, "api")["strength"] == "insufficient"


def test_technology_specific_convention_corroborates_usage():
    inputs = fastapi_repo(1, 1, ["migrations/versions/0001_init.py"])
    inputs.dependencies.append(dep(10, 1, "alembic"))
    result = assess(inputs)
    assert tech(result, "alembic")["level"] == LEVEL_CORROBORATED
    assert tech(result, "fastapi")["level"] == LEVEL_OBSERVED


def test_convention_outside_the_manifest_scope_does_not_corroborate():
    inputs = Inputs(
        developer_github_id=DEV,
        repositories=repos(1),
        commits=[commit(1, 1)],
        files=[file(1, 1, "worker/conftest.py")],
        manifests=[
            manifest(1, 1, "api/requirements.txt", "requirements"),
            manifest(2, 1, "worker/requirements.txt", "requirements"),
        ],
        dependencies=[dep(1, 1, "pytest"), dep(2, 1, "requests")],
    )
    assert tech(assess(inputs), "pytest")["level"] == LEVEL_OBSERVED


def test_technology_matching_by_ecosystem_and_prefix():
    assert match_technology("go", "github.com/labstack/echo/v4").key == "echo"
    assert match_technology("pypi", "fastapi").key == "fastapi"
    assert match_technology("npm", "fastapi") is None
    assert match_technology("go", "github.com/gin-gonic/ginx") is None


def test_same_dependency_in_two_manifests_is_one_technology_occurrence():
    inputs = fastapi_repo(1, 1, ["app/api/a.py"])
    inputs.manifests.append(manifest(11, 1, "pyproject.toml", "pyproject"))
    inputs.dependencies.append(dep(11, 1, "fastapi"))
    t = tech(assess(inputs), "fastapi")
    assert len(t["repositories"]) == 1
    assert len(t["repositories"][0]["dependency_ids"]) == 2


# ---------------------------------------------------------------- strength


def test_one_qualifying_file_is_limited():
    assert signal(assess(fastapi_repo(1, 1, ["app/api/a.py"])), "api")[
        "strength"
    ] == "limited"


def test_moderate_needs_three_paths_two_commits_and_a_supporting_dependency():
    paths = ["app/api/a.py", "app/api/b.py", "app/api/c.py"]
    assert signal(assess(fastapi_repo(1, 1, paths)), "api")["strength"] == "moderate"
    no_dep = fastapi_repo(1, 1, paths)
    no_dep.dependencies = [dep(10, 1, "requests")]
    assert signal(assess(no_dep), "api")["strength"] == "limited"
    one_commit = fastapi_repo(1, 1, paths)
    one_commit.files = [file(1, 1, p) for p in paths]
    assert signal(assess(one_commit), "api")["strength"] == "limited"


def test_repeated_changes_to_one_path_count_once():
    inputs = fastapi_repo(1, 1, ["app/api/a.py"] * 5)
    api = signal(assess(inputs), "api")
    assert api["metrics"]["distinct_paths"] == 1
    assert api["metrics"]["distinct_commits"] == 5
    assert api["strength"] == "limited"


def test_strong_needs_two_independent_repositories():
    paths = ["app/api/a.py", "app/api/b.py", "app/api/c.py"]
    two = merge_inputs(fastapi_repo(1, 1, paths), fastapi_repo(2, 100, paths))
    assert signal(assess(two), "api")["strength"] == "strong"


def test_fork_with_the_same_commits_keeps_both_items_but_counts_once():
    paths = ["app/api/a.py", "app/api/b.py", "app/api/c.py"]
    original = fastapi_repo(1, 1, paths)
    fork = fastapi_repo(2, 1, paths)  # same SHAs in another repository
    result = assess(merge_inputs(original, fork))
    api = signal(result, "api")
    assert api["strength"] == "moderate"
    assert api["metrics"]["independent_moderate_repositories"] == 1
    ids = set(api["evidence_ids"])
    assert file_evidence_id(1, sha(1), paths[0]) in ids
    assert file_evidence_id(2, sha(1), paths[0]) in ids
    fork_id = file_evidence_id(2, sha(1), paths[0])
    item = next(e for e in result["evidence"] if e["id"] == fork_id)
    assert item["repository"] == "me/r2"
    assert item["shared_sha_repositories"] == ["me/r1"]


def test_merged_pull_request_corroborates_but_never_raises_strength():
    paths = ["app/api/a.py", "app/api/b.py", "app/api/c.py"]
    for n_paths, expected in ((1, "limited"), (3, "moderate")):
        inputs = fastapi_repo(1, 1, paths[:n_paths])
        inputs.pulls.append(
            PullRec(
                repository_id=1,
                number=7,
                title="Add endpoints",
                developer_authored=True,
                state="closed",
                created_at=T0,
                merged_at=T0 + timedelta(days=9),
                head_shas=(sha(1),),
            )
        )
        result = assess(inputs)
        api = signal(result, "api")
        assert api["strength"] == expected
        assert api["corroboration_ids"] == [pull_evidence_id(1, 7)]
        pr = next(e for e in result["evidence"] if e["id"] == pull_evidence_id(1, 7))
        assert pr["relation"] == "authored" and pr["state"] == "merged"


def test_unlinked_pull_requests_and_reviews_are_listed_without_strength():
    inputs = fastapi_repo(1, 1, ["app/api/a.py"])
    inputs.pulls.append(
        PullRec(1, 8, "Squashed", True, "closed", T0, T0, head_shas=(sha("x"),))
    )
    inputs.reviews += [
        ReviewRec(1, 9, 501, "APPROVED", T0, "Their PR", "someone", False),
        ReviewRec(1, 10, 502, "PENDING", None, "Draft", "someone", False),
        ReviewRec(1, 8, 503, "COMMENTED", T0, "Own PR", "me", True),
    ]
    result = assess(inputs)
    prs = signal(result, "pull_requests")
    assert prs["metrics"] == {
        "authored_linked": 0,
        "authored_merged_linked": 0,
        "authored_relevance_unknown": 1,
        "reviews_submitted": 1,
    }
    review = next(e for e in result["evidence"] if e["type"] == "review")
    assert review["relation"] == "reviewed"
    assert review["rules"] == ["review:relevance_unknown"]
    assert signal(result, "api")["corroboration_ids"] == []
    assert signal(result, "api")["strength"] == "limited"


# ---------------------------------------------------- scope-gated categories


def test_node_files_need_a_node_backend_dependency_in_scope():
    inputs = Inputs(
        developer_github_id=DEV,
        repositories=repos(1),
        commits=[commit(1, 1)],
        files=[file(1, 1, "src/api/client.ts")],
        manifests=[manifest(1, 1, "package.json", "npm")],
        dependencies=[dep(1, 1, "react", "npm")],
    )
    assert signal(assess(inputs), "api")["strength"] == "insufficient"
    inputs.dependencies = [dep(1, 1, "express", "npm")]
    assert signal(assess(inputs), "api")["strength"] == "limited"


def test_tests_count_only_in_a_backend_scope():
    inputs = Inputs(
        developer_github_id=DEV,
        repositories=repos(1),
        commits=[commit(1, 1)],
        files=[file(1, 1, "tests/test_utils.py")],
        manifests=[manifest(1, 1, "requirements.txt", "requirements")],
        dependencies=[dep(1, 1, "pytest")],
    )
    assert signal(assess(inputs), "testing")["strength"] == "insufficient"
    inputs.dependencies.append(dep(1, 1, "sqlalchemy"))
    assert signal(assess(inputs), "testing")["strength"] == "limited"


# ------------------------------------------- insufficient evidence, determinism


def test_no_backend_files_is_insufficient_everywhere():
    inputs = fastapi_repo(1, 1, ["README.md", "docs/guide.md"])
    result = assess(inputs)
    assert result["has_implementation_evidence"] is False
    for key in ("api", "persistence", "testing"):
        s = signal(result, key)
        assert s["strength"] == "insufficient"
        assert s["evidence_ids"] == [] and s["period"] == {"start": None, "end": None}
        assert s["cannot_infer"]
    assert tech(result, "fastapi")["level"] == LEVEL_OBSERVED


def test_every_referenced_id_is_in_the_evidence_list():
    paths = ["app/api/a.py", "app/models.py", "tests/test_a.py", "requirements.txt"]
    inputs = fastapi_repo(1, 1, paths)
    inputs.dependencies += [dep(10, 1, "sqlalchemy"), dep(10, 1, "pytest")]
    result = assess(inputs)
    known = {e["id"] for e in result["evidence"]}
    for s in result["signals"]:
        assert set(s["evidence_ids"]) <= known
        assert set(s["corroboration_ids"]) <= known
    for t in result["technologies"]:
        for o in t["repositories"]:
            assert set(o["dependency_ids"] + o["manifest_change_ids"]) <= known
            assert set(o["usage_ids"]) <= known


def test_output_is_identical_for_shuffled_input():
    paths = ["app/api/a.py", "app/api/b.py", "app/models.py", "tests/test_x.py"]
    base = merge_inputs(fastapi_repo(1, 1, paths), fastapi_repo(2, 1, paths))
    base.dependencies.append(dep(10, 1, "sqlalchemy"))
    expected = assess(base)
    rng = random.Random(7)
    for _ in range(5):
        shuffled = Inputs(
            developer_github_id=DEV,
            repositories=rng.sample(base.repositories, len(base.repositories)),
            commits=rng.sample(base.commits, len(base.commits)),
            files=rng.sample(base.files, len(base.files)),
            manifests=rng.sample(base.manifests, len(base.manifests)),
            dependencies=rng.sample(base.dependencies, len(base.dependencies)),
        )
        assert assess(shuffled) == expected


# ----------------------------------------------------------------- sync state


def _job(**values):
    base = {
        "id": "j1",
        "status": "succeeded",
        "not_before": None,
        "paused_reason": None,
        "error_message": None,
        "deep_incomplete": False,
        "created_at": T0,
        "finished_at": T0,
    }
    base.update(values)
    return SimpleNamespace(**base)


@pytest.mark.parametrize(
    ("job", "state", "provisional"),
    [
        (None, "none", True),
        (_job(status="queued"), "queued", True),
        (
            _job(status="queued", not_before=T0, paused_reason="primary_limit"),
            "paused",
            True,
        ),
        (_job(status="running"), "running", True),
        (_job(deep_incomplete=False), "succeeded", False),
        (_job(deep_incomplete=True), "succeeded", True),
        (_job(deep_incomplete=None), "succeeded", True),
        (_job(status="failed", error_message=INTERRUPTED_MESSAGE), "interrupted", True),
        (_job(status="failed", error_message="boom"), "failed", True),
    ],
)
def test_sync_state_matrix(job, state, provisional):
    out = sync_state(job)
    assert out["state"] == state
    assert out["provisional"] is provisional
    assert "error_message" not in out
