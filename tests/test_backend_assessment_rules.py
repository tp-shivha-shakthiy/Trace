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
    # fastapi is declared by services/api only; the worker's route files
    # (a specific convention, counted without a dependency) are outside its
    # scope, so they stay limited.
    paths = ["services/worker/routes/a.py", "services/worker/routes/b.py"]
    paths += ["services/worker/routes/c.py"]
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
    # Specific conventions without a supporting dependency stay limited.
    routes = ["app/routes/a.py", "app/routes/b.py", "app/routes/c.py"]
    no_dep = fastapi_repo(1, 1, routes)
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


# ===================================================== M2.3 corrections
# H1: a commit contributes a path only when it is the first to touch it.


def _repo_with(repo: int, changes: list[tuple[int, str]], first_dep="fastapi"):
    """One repository: (commit number, path) changes, fastapi at the root."""
    numbers = sorted({n for n, _ in changes})
    return Inputs(
        developer_github_id=DEV,
        repositories=repos(repo),
        commits=[commit(repo, n) for n in numbers],
        files=[file(repo, n, p) for n, p in changes],
        manifests=[manifest(repo * 10, repo, "requirements.txt", "requirements")],
        dependencies=[dep(repo * 10, repo, first_dep)],
    )


A, B, C = "app/routes/a.py", "app/routes/b.py", "app/routes/c.py"


def test_one_commit_touching_three_paths_is_limited():
    inputs = _repo_with(1, [(1, A), (1, B), (1, C)])
    assert signal(assess(inputs), "api")["strength"] == "limited"


def test_scaffold_commit_plus_an_edit_of_one_of_its_paths_is_limited():
    # The audit's case: one commit adds three files, a second edits one.
    inputs = _repo_with(1, [(1, A), (1, B), (1, C), (2, A)])
    assert signal(assess(inputs), "api")["strength"] == "limited"


def test_two_commits_touching_only_the_same_path_are_limited():
    inputs = _repo_with(1, [(1, A), (2, A)])
    assert signal(assess(inputs), "api")["strength"] == "limited"


def test_two_commits_contributing_different_paths_are_moderate():
    inputs = _repo_with(1, [(1, A), (1, B), (2, C)])
    api = signal(assess(inputs), "api")
    assert api["strength"] == "moderate"
    assert api["metrics"]["distinct_commits"] == 2


def test_contribution_order_follows_commit_time_not_input_order():
    # Commit 2 is later than commit 1: it does not contribute A.
    inputs = _repo_with(1, [(2, A), (1, A), (1, B), (1, C)])
    assert signal(assess(inputs), "api")["strength"] == "limited"


def test_same_contribution_pattern_in_two_repositories_is_strong():
    one = _repo_with(1, [(1, A), (1, B), (2, C)])
    two = _repo_with(2, [(101, A), (101, B), (102, C)])
    assert signal(assess(merge_inputs(one, two)), "api")["strength"] == "strong"


def test_scaffold_pattern_in_two_repositories_is_only_limited():
    one = _repo_with(1, [(1, A), (1, B), (1, C), (2, A)])
    two = _repo_with(2, [(101, A), (101, B), (101, C), (102, A)])
    assert signal(assess(merge_inputs(one, two)), "api")["strength"] == "limited"


def test_fork_duplicates_do_not_make_strong():
    original = _repo_with(1, [(1, A), (1, B), (2, C)])
    fork = _repo_with(2, [(1, A), (1, B), (2, C)])  # the same SHAs
    api = signal(assess(merge_inputs(original, fork)), "api")
    assert api["strength"] == "moderate"
    assert api["metrics"]["independent_moderate_repositories"] == 1


# H2: generic conventions need a matching dependency in the nearest scope.


def _single(path: str, deps: list[tuple[str, str]], manifest_path="requirements.txt"):
    mtype = {"requirements.txt": "requirements", "package.json": "npm"}[manifest_path]
    return Inputs(
        developer_github_id=DEV,
        repositories=repos(1),
        commits=[commit(1, 1)],
        files=[file(1, 1, path)],
        manifests=[manifest(1, 1, manifest_path, mtype)],
        dependencies=[dep(1, 1, name, eco) for name, eco in deps],
    )


def test_ml_models_are_not_persistence():
    result = assess(_single("src/models/resnet.py", [("torch", "pypi")]))
    assert signal(result, "persistence")["strength"] == "insufficient"
    reasons = {e["reason"] for e in result["excluded"]}
    assert "generic_path_without_dependency" in reasons


def test_models_py_without_an_orm_is_not_persistence():
    result = assess(_single("app/models.py", [("pydantic", "pypi")]))
    assert signal(result, "persistence")["strength"] == "insufficient"


def test_api_client_library_is_not_backend_api():
    result = assess(_single("ghclient/api/repos.py", [("requests", "pypi")]))
    assert signal(result, "api")["strength"] == "insufficient"


def test_handlers_directory_without_a_web_framework_does_not_count():
    result = assess(_single("bot/handlers/start.py", [("python-telegram-bot", "pypi")]))
    assert signal(result, "api")["strength"] == "insufficient"


def test_graphql_files_in_a_frontend_app_are_not_backend_api():
    inputs = _single("src/queries/user.graphql", [("react", "npm")], "package.json")
    assert signal(assess(inputs), "api")["strength"] == "insufficient"


def test_proto_files_without_a_web_framework_do_not_count():
    result = assess(_single("proto/events.proto", [("protobuf", "pypi")]))
    assert signal(result, "api")["strength"] == "insufficient"


def test_analytics_sql_is_not_persistence():
    result = assess(_single("reports/monthly.sql", [("pandas", "pypi")]))
    assert signal(result, "persistence")["strength"] == "insufficient"


def test_generic_paths_with_no_manifest_at_all_do_not_count():
    inputs = Inputs(
        developer_github_id=DEV,
        repositories=repos(1),
        commits=[commit(1, 1)],
        files=[file(1, 1, "app/api/x.py"), file(1, 1, "db/schema.sql")],
    )
    result = assess(inputs)
    assert signal(result, "api")["strength"] == "insufficient"
    assert signal(result, "persistence")["strength"] == "insufficient"


@pytest.mark.parametrize(
    ("path", "deps", "key"),
    [
        ("app/api/users.py", [("fastapi", "pypi")], "api"),
        ("app/handlers/users.py", [("flask", "pypi")], "api"),
        ("app/models.py", [("sqlalchemy", "pypi")], "persistence"),
        ("app/models/user.py", [("psycopg", "pypi")], "persistence"),
        ("db/schema.sql", [("alembic", "pypi")], "persistence"),
        ("proto/users.proto", [("fastapi", "pypi")], "api"),
    ],
)
def test_generic_paths_count_with_a_matching_dependency(path, deps, key):
    assert signal(assess(_single(path, deps)), key)["strength"] == "limited"


def test_graphql_counts_with_a_node_graphql_server_in_scope():
    inputs = _single(
        "src/schema/user.graphql", [("@apollo/server", "npm")], "package.json"
    )
    assert signal(assess(inputs), "api")["strength"] == "limited"


@pytest.mark.parametrize(
    ("path", "key"),
    [
        ("myproj/urls.py", "api"),
        ("src/main/java/x/UserController.java", "api"),
        ("migrations/versions/0001_init.py", "persistence"),
        ("alembic/env.py", "persistence"),
        ("prisma/schema.prisma", "persistence"),
        ("api/openapi.yaml", "api"),
    ],
)
def test_specific_conventions_count_without_a_dependency(path, key):
    result = assess(_single(path, [("requests", "pypi")]))
    assert signal(result, key)["strength"] == "limited"


# M1: fork duplicates counted once in metrics and ownership; records kept.


def test_fork_metrics_and_ownership_count_each_commit_once():
    original = _repo_with(1, [(1, A), (1, B), (2, C)])
    fork = _repo_with(2, [(1, A), (1, B), (2, C)])
    fork.repositories = [RepoRec(2, "me/r2", is_fork=True)]
    result = assess(merge_inputs(fork, original))
    api = signal(result, "api")
    assert api["metrics"]["distinct_paths"] == 3
    assert api["metrics"]["distinct_commits"] == 2
    assert api["metrics"]["repositories"] == 1
    assert api["evidence_total"] == 6  # every record kept, per repository
    rows = {r["repository"]: r for r in result["ownership"]}
    assert rows["me/r1"]["authored_commits"] == 2
    assert rows["me/r1"]["authored_paths"]["api"] == 3
    assert rows["me/r2"]["authored_commits"] == 0
    assert rows["me/r2"]["shared_commits_counted_elsewhere"] == 2
    assert rows["me/r2"]["shared_sha_repositories"] == ["me/r1"]
    assert signal(result, "ownership")["metrics"]["repositories"] == 1


def test_a_forks_own_commits_still_count_in_the_fork():
    original = _repo_with(1, [(1, A)])
    fork = _repo_with(2, [(1, A), (50, B)])
    fork.repositories = [RepoRec(2, "me/r2", is_fork=True)]
    result = assess(merge_inputs(original, fork))
    rows = {r["repository"]: r for r in result["ownership"]}
    assert rows["me/r2"]["authored_commits"] == 1
    assert rows["me/r2"]["shared_commits_counted_elsewhere"] == 1


# M2 / M3: technology attribution and the frameworks signal.


def test_editing_a_manifest_does_not_claim_every_dependency():
    inputs = fastapi_repo(1, 1, ["requirements.txt"])
    inputs.dependencies += [dep(10, 1, "sqlalchemy"), dep(10, 1, "pytest")]
    result = assess(inputs)
    for key in ("fastapi", "sqlalchemy", "pytest"):
        t = tech(result, key)
        assert t["level"] == LEVEL_AUTHORED_MANIFEST
        assert t["level_explanation"].startswith("In a manifest you edited")
        assert "does not show that you added or changed this dependency" in (
            t["level_explanation"]
        )
    assert "in a manifest you edited" in signal(result, "frameworks")["summary"]


def test_frameworks_signal_has_no_aggregate_level():
    inputs = fastapi_repo(1, 1, ["tests/conftest.py"])
    inputs.dependencies.append(dep(10, 1, "pytest"))
    result = assess(inputs)
    fw = signal(result, "frameworks")
    assert fw["level"] is None and fw["strength"] is None
    assert fw["metrics"]["corroborated"] == 1
    assert fw["metrics"]["observed_only"] == 1
    # Individual classifications are unchanged.
    assert tech(result, "pytest")["level"] == LEVEL_CORROBORATED
    assert tech(result, "fastapi")["level"] == LEVEL_OBSERVED


def test_insufficient_summary_does_not_imply_missing_ability():
    s = signal(assess(fastapi_repo(1, 1, ["README.md"])), "api")
    assert s["strength"] == "insufficient"
    assert "not evidence that you lack this ability" in s["summary"]


def test_rules_version_was_bumped_for_pull_request_linking():
    from app.services.backend_assessment import RULES_VERSION

    assert RULES_VERSION == "m2.6-backend-5"


# M4: repository coverage state from repository_sync_state.

from app.services.backend_assessment import (  # noqa: E402
    stream_coverage,
    stream_issues,
)

_EARLY = {  # repository_commit_coverage's answer for an unresolved range
    "as_of": None,
    "pass_complete": None,
    "window_complete": None,
    "history_complete": None,
    "reasons": {"pending": [], "excluded": [], "unavailable": [], "not_attempted": []},
    "history": {},
}


def _state(**values):
    base = {
        "selection_status": "selected",
        "commits_status": "ok",
        "commits_resolved_to": T0,
        "pulls_status": "ok",
        "pulls_listing_complete": True,
        "pulls_cursor_updated_at": T0,
        "manifests_status": "ok",
        "manifests_coverage_reason": None,
    }
    base.update(values)
    return SimpleNamespace(**base)


def _block(state, cov=None):
    return stream_coverage(RepoRec(9, "me/r9"), cov or _EARLY, [], [], [], state)


_UNRESOLVED = {
    "commits_status": "never",
    "commits_resolved_to": None,
    "pulls_status": "never",
    "pulls_listing_complete": None,
    "manifests_status": "never",
}


@pytest.mark.parametrize(
    ("state", "expected", "text"),
    [
        (_state(selection_status="excluded_limit", **_UNRESOLVED),
         "excluded_by_cap", "repository-selection cap"),
        (_state(selection_status=None, **_UNRESOLVED),
         "not_inventoried", "Not yet part of a deep-sync inventory"),
        (None, "not_inventoried", "Not yet part of a deep-sync inventory"),
        (_state(selection_status="ineligible_window", **_UNRESOLVED),
         "outside_window", "no push within the sync window"),
        (_state(**_UNRESOLVED), "not_synced", "no pass has covered"),
    ],
)
def test_unsynced_repositories_get_one_accurate_caveat(state, expected, text):
    block = _block(state)
    assert block["coverage_state"] == expected
    issues = stream_issues(block)
    assert len(issues) == 1 and text in issues[0]["issue"]
    assert all("None" not in i["issue"] for i in issues)
    if state is not None:
        assert block["selection_status"] == state.selection_status


def test_partial_stream_coverage_reports_each_stream():
    cov = {**_EARLY, "as_of": T0, "window_complete": True, "status": "ok"}
    block = _block(
        _state(pulls_listing_complete=False, manifests_coverage_reason="manifest_cap"),
        cov,
    )
    assert block["coverage_state"] == "synced"
    streams = {i["stream"] for i in stream_issues(block)}
    assert streams == {"pulls", "manifests"}


def test_complete_coverage_has_no_caveats():
    cov = {**_EARLY, "as_of": T0, "window_complete": True, "status": "ok"}
    block = _block(_state(), cov)
    assert block["coverage_state"] == "synced"
    assert stream_issues(block) == []


def test_never_synced_pull_stream_does_not_read_as_none():
    cov = {**_EARLY, "as_of": T0, "window_complete": True, "status": "ok"}
    issues = stream_issues(_block(_state(pulls_status="never"), cov))
    assert [i["issue"] for i in issues] == [
        "Pull-request stream status: not synced yet."
    ]


# M2.3 follow-up: test scope, class-name conventions, Spring usage.


def _client_library(repo: int, first: int) -> Inputs:
    """An API *client* package: api.py, its tests, requests and pytest."""
    paths = [
        "ghclient/api.py",
        "tests/test_repos.py",
        "tests/test_users.py",
        "tests/test_auth.py",
    ]
    return Inputs(
        developer_github_id=DEV,
        repositories=repos(repo),
        commits=[commit(repo, first + i) for i in range(len(paths))],
        files=[file(repo, first + i, p) for i, p in enumerate(paths)],
        manifests=[manifest(repo * 10, repo, "pyproject.toml", "pyproject")],
        dependencies=[dep(repo * 10, repo, "requests"), dep(repo * 10, repo, "pytest")],
    )


def test_unsupported_convention_match_does_not_make_tests_backend_testing():
    result = assess(merge_inputs(_client_library(1, 1), _client_library(2, 100)))
    # api.py still matches its convention, unsupported (limited)...
    assert signal(result, "api")["strength"] == "limited"
    # ...but it no longer turns the package's tests into backend testing.
    assert signal(result, "testing")["strength"] == "insufficient"
    assert signal(result, "testing")["evidence_ids"] == []


def test_supported_backend_code_still_makes_its_tests_backend_testing():
    paths = [
        "app/routes/users.py",
        "tests/test_a.py",
        "tests/test_b.py",
        "tests/test_c.py",
    ]
    inputs = fastapi_repo(1, 1, paths)
    inputs.dependencies.append(dep(10, 1, "pytest"))
    assert signal(assess(inputs), "testing")["strength"] == "moderate"
    # A backend dependency in scope is enough on its own, as before.
    only_tests = fastapi_repo(1, 1, paths[1:])
    assert signal(assess(only_tests), "testing")["strength"] == "limited"


@pytest.mark.parametrize(
    "path",
    [
        "src/main/java/com/acme/billing/Audit.java",
        "src/main/java/com/acme/domain/Commit.java",
        "src/main/kotlin/com/acme/Unit.kt",
        "app/Http/Latest.php",
        "src/Billing/Contest.cs",
    ],
)
def test_words_ending_in_test_or_it_are_not_test_files(path):
    assert "testing" not in classify_path(path).categories


def test_entity_under_entity_directory_is_persistence_not_testing():
    path = "src/main/java/com/acme/entity/Deposit.java"
    assert set(classify_path(path).categories) == {"persistence"}


def test_identity_class_is_not_a_persistence_entity():
    path = "src/main/java/com/acme/auth/Identity.java"
    assert classify_path(path).categories == set()


@pytest.mark.parametrize(
    ("path", "categories"),
    [
        ("lib/UserTest.java", {"testing"}),
        ("lib/UserTests.kt", {"testing"}),
        ("lib/UserIT.java", {"testing"}),
        ("app/UserTest.php", {"testing"}),
        ("src/Billing/UserTests.cs", {"testing"}),
        ("lib/UserEntity.java", {"persistence"}),
        ("lib/UserDao.kt", {"persistence"}),
        ("lib/UserDAO.java", {"persistence"}),
        ("src/Data/UserRepository.cs", {"persistence"}),
    ],
)
def test_class_name_conventions_still_match(path, categories):
    assert set(classify_path(path).categories) == categories


def test_spring_controller_and_repository_corroborate_usage():
    controller = "src/main/java/com/acme/web/UserController.java"
    repository = "src/main/java/com/acme/data/UserRepository.java"
    inputs = Inputs(
        developer_github_id=DEV,
        repositories=repos(1),
        commits=[commit(1, 1), commit(1, 2)],
        files=[file(1, 1, controller), file(1, 2, repository)],
        manifests=[manifest(10, 1, "pom.xml", "maven")],
        dependencies=[
            dep(10, 1, f"org.springframework.boot:{starter}", "maven")
            for starter in ("spring-boot-starter-web", "spring-boot-starter-data-jpa")
        ],
    )
    result = assess(inputs)
    web = tech(result, "spring-web")
    jpa = tech(result, "spring-data-jpa")
    assert web["level"] == LEVEL_CORROBORATED
    assert jpa["level"] == LEVEL_CORROBORATED
    web_ids = web["repositories"][0]["usage_ids"]
    jpa_ids = jpa["repositories"][0]["usage_ids"]
    assert web_ids == [file_evidence_id(1, sha(1), controller)]
    assert jpa_ids == [file_evidence_id(1, sha(2), repository)]


def test_spring_conventions_need_the_class_name_suffix():
    inputs = Inputs(
        developer_github_id=DEV,
        repositories=repos(1),
        commits=[commit(1, 1)],
        files=[file(1, 1, "src/main/java/com/acme/web/controller.java")],
        manifests=[manifest(10, 1, "pom.xml", "maven")],
        dependencies=[
            dep(10, 1, "org.springframework.boot:spring-boot-starter-web", "maven")
        ],
    )
    assert tech(assess(inputs), "spring-web")["level"] == LEVEL_OBSERVED


# M2.5: unclassified candidates (reported, never counted).


def project(files, manifests, *, commits=None, repo=1) -> Inputs:
    """files: (commit number, path); manifests: (path, type, eco, names)."""
    numbers = sorted({n for n, *_ in files})
    return Inputs(
        developer_github_id=DEV,
        repositories=repos(repo),
        commits=commits or [commit(repo, n) for n in numbers],
        files=[file(repo, n, path, *rest) for n, path, *rest in files],
        manifests=[
            manifest(repo * 10 + i, repo, path, mtype)
            for i, (path, mtype, _eco, _names) in enumerate(manifests)
        ],
        dependencies=[
            dep(repo * 10 + i, repo, name, eco)
            for i, (_path, _mtype, eco, names) in enumerate(manifests)
            for name in names
        ],
    )


def npm(path: str, *names: str):
    return (path, "npm", "npm", names)


def pip(path: str, *names: str):
    return (path, "requirements", "pypi", names)


def reasons(result: dict) -> dict[str, str]:
    return {u["path"]: u["reason"] for u in result["unclassified"]}


def assert_nothing_counted(result: dict) -> None:
    assert result["has_implementation_evidence"] is False
    assert result["ownership"] == []
    for key in ("api", "persistence", "testing"):
        s = signal(result, key)
        assert s["strength"] == "insufficient"
        assert s["evidence_ids"] == []
        assert set(s["metrics"].values()) == {0}


def test_express_server_entry_point_is_reported_not_counted():
    result = assess(
        project(
            [(1, "backend/server.js"), (2, "backend/server.js")],
            [
                npm("package.json", "express", "react"),
                npm("backend/package.json", "express"),
            ],
        )
    )
    assert_nothing_counted(result)
    (item,) = result["unclassified"]
    assert item["reason"] == "entry_point_not_classified"
    assert item["file_kind"] == "application"
    assert item["detail"].startswith("May be backend work")
    assert item["authored_commits"] == 2
    assert item["last_sha"] == sha(2) and item["url"].endswith(sha(2))
    assert result["unclassified_total"] == 1
    assert result["unclassified_by_reason"] == {"entry_point_not_classified": 1}


@pytest.mark.parametrize("path", ["backend/main.py", "main.py", "app/main.py"])
def test_fastapi_main_is_reported_not_counted(path):
    result = assess(project([(1, path)], [pip("requirements.txt", "fastapi")]))
    assert_nothing_counted(result)
    assert reasons(result) == {path: "entry_point_not_classified"}


@pytest.mark.parametrize("names", [(), ("torch",), ("pytest",), ("sqlalchemy",)])
def test_main_py_without_a_web_framework_is_not_an_entry_point(names):
    result = assess(project([(1, "main.py")], [pip("requirements.txt", *names)]))
    assert result["unclassified"] == []


@pytest.mark.parametrize(
    ("deps", "reason"),
    [
        (("express",), "backend_directory_not_classified"),
        (("react", "vitest"), "backend_directory_without_dependency"),
    ],
)
def test_backend_directory_reason_depends_on_the_dependency(deps, reason):
    path = "backend/adaptive/engine.js"
    result = assess(project([(1, path)], [npm("package.json", *deps)]))
    assert_nothing_counted(result)
    assert reasons(result) == {path: reason}


def test_another_languages_dependency_does_not_support_backend_javascript():
    result = assess(
        project(
            [(1, "backend/adaptive/engine.js")],
            [npm("package.json", "react"), pip("backend/requirements.txt", "fastapi")],
        )
    )
    (item,) = result["unclassified"]
    assert item["reason"] == "backend_directory_without_dependency"
    assert item["detail"].startswith("Uncertain")
    assert "frontend imports" in item["detail"]


def test_node_route_file_dropped_for_its_dependency_is_reported():
    path = "backend/routes/users.js"
    result = assess(project([(1, path)], [npm("package.json", "react")]))
    assert_nothing_counted(result)
    assert reasons(result) == {path: "backend_directory_without_dependency"}


@pytest.mark.parametrize(
    ("path", "listed"),
    [
        ("index.js", True),
        ("server/index.js", True),
        ("src/index.js", False),
        ("src/app.ts", False),
        ("src/server.ts", True),
    ],
)
def test_ambiguous_node_entry_names_need_a_server_location(path, listed):
    result = assess(project([(1, path)], [npm("package.json", "express", "react")]))
    assert (path in reasons(result)) is listed


def test_backend_directory_tests():
    path = "backend/engine/__tests__/engine.test.js"
    without = assess(project([(1, path)], [npm("package.json", "vitest")]))
    assert_nothing_counted(without)
    assert reasons(without) == {path: "test_without_backend_scope"}
    assert without["unclassified"][0]["file_kind"] == "test"
    # With a backend dependency it is evidence, so it is not a candidate too.
    counted = assess(project([(1, path)], [npm("package.json", "vitest", "express")]))
    assert signal(counted, "testing")["strength"] == "limited"
    assert counted["unclassified"] == []
    # Tests elsewhere say nothing about a backend.
    torch = [pip("requirements.txt", "torch")]
    elsewhere = assess(project([(1, "tests/test_model.py")], torch))
    assert elsewhere["unclassified"] == []


@pytest.mark.parametrize(
    "path",
    [
        "backend/node_modules/x/index.js",
        "backend/dist/server.js",
        "backend/app.min.js",
        "backend/package-lock.json",
        "backend/README.md",
        "backend/Dockerfile",
        "backend/logo.png",
        "backend/vitest.config.js",
        "backend/types.d.ts",
        "backend/public/server.js",
        "frontend/src/server.js",
        "src/services/users.js",
    ],
)
def test_generated_configuration_and_irrelevant_files_are_not_candidates(path):
    result = assess(project([(1, path)], [npm("package.json", "express")]))
    assert result["unclassified"] == []


@pytest.mark.parametrize("path", ["backend/__init__.py", "backend/setup.py"])
def test_python_packaging_files_are_not_candidates(path):
    result = assess(project([(1, path)], [pip("requirements.txt", "fastapi")]))
    assert result["unclassified"] == []


@pytest.mark.parametrize(
    "bad",
    [
        commit(1, 1, author=2),
        commit(1, 1, author=None),
        commit(1, 1, parents=(sha("a"), sha("b"))),
        commit(1, 1, parents=()),
    ],
    ids=["collaborator", "unlinked", "merge", "uncertain"],
)
def test_only_the_developers_own_commits_make_candidates(bad):
    manifests = [pip("requirements.txt", "fastapi")]
    alone = project([(1, "backend/main.py")], manifests, commits=[bad])
    assert assess(alone)["unclassified"] == []
    # Nor do they add to the count of a file the developer also changed.
    both = project(
        [(1, "backend/main.py"), (2, "backend/main.py")],
        manifests,
        commits=[bad, commit(1, 2)],
    )
    (item,) = assess(both)["unclassified"]
    assert item["authored_commits"] == 1 and item["last_sha"] == sha(2)


@pytest.mark.parametrize("status", ["removed", "renamed"])
def test_removed_and_rename_only_changes_are_not_candidates(status):
    inputs = project([(1, "backend/main.py")], [pip("requirements.txt", "fastapi")])
    inputs.files = [
        file(1, 1, "backend/main.py", status, additions=0, deletions=0)
    ]
    assert assess(inputs)["unclassified"] == []


def test_a_path_is_never_both_a_candidate_and_reported_elsewhere():
    inputs = project(
        [
            (1, "backend/api/users.py"),
            (2, "backend/models.py"),
            (3, "backend/services/mail.py"),
        ],
        [pip("requirements.txt", "fastapi")],
    )
    result = assess(inputs)
    assert signal(result, "api")["strength"] == "limited"
    assert [x["path"] for x in result["excluded"]] == ["backend/models.py"]
    assert reasons(result) == {
        "backend/services/mail.py": "backend_directory_not_classified"
    }


def test_technology_usage_evidence_is_not_a_candidate():
    path = "server/app.module.ts"
    result = assess(project([(1, path)], [npm("package.json", "@nestjs/core")]))
    assert tech(result, "nestjs")["level"] == LEVEL_CORROBORATED
    assert result["unclassified"] == []


def test_commits_shared_with_a_fork_are_reported_once():
    manifests = [pip("requirements.txt", "fastapi")]
    original = project([(1, "backend/main.py")], manifests, repo=1)
    fork = project([(1, "backend/main.py")], manifests, repo=2)
    fork.repositories = [replace(fork.repositories[0], is_fork=True)]
    (item,) = assess(merge_inputs(fork, original))["unclassified"]
    assert item["repository"] == "me/r1"


def test_candidates_never_change_the_rest_of_the_assessment():
    base = fastapi_repo(
        1, 1, ["app/api/a.py", "app/api/b.py", "requirements.txt", "tests/test_a.py"]
    )
    extra = fastapi_repo(1, 1, [f.path for f in base.files])
    # Entry points and a service on the commits that are already counted.
    extra.files += [
        file(1, n, path)
        for n in (1, 2)
        for path in ("app/main.py", "backend/main.py", "backend/services/a.py")
    ]
    before, after = assess(base), assess(extra)
    assert before["unclassified_total"] == 0 and after["unclassified_total"] == 3
    keys = {k for k in before if not k.startswith("unclassified")}
    assert {k: before[k] for k in keys} == {k: after[k] for k in keys}
    assert signal(after, "api")["strength"] == "limited"


def test_candidates_are_capped_ordered_and_deterministic():
    from app.services.backend_assessment import UNCLASSIFIED_CAP

    paths = [f"backend/services/s{i}.py" for i in range(UNCLASSIFIED_CAP + 5)]
    inputs = fastapi_repo(1, 1, ["backend/main.py", *paths])
    result = assess(inputs)
    assert len(result["unclassified"]) == UNCLASSIFIED_CAP
    assert result["unclassified_total"] == UNCLASSIFIED_CAP + 6
    # The oldest change, but the best-supported reason comes first.
    assert result["unclassified"][0]["path"] == "backend/main.py"
    files = random.Random(1).sample(inputs.files, len(inputs.files))
    shuffled = replace(inputs, files=files)
    assert assess(shuffled)["unclassified"] == result["unclassified"]


# M2.6: the technology index must answer exactly like a scan of the catalogue.


def scan_catalogue(technologies, ecosystem: str, name: str):
    """The reference lookup: the first catalogue entry that matches."""
    lowered = name.lower()
    for t in technologies:
        if ecosystem in t.ecosystems and (
            lowered in t.names
            or any(lowered == p or lowered.startswith(p + "/") for p in t.prefixes)
        ):
            return t
    return None


def test_technology_index_matches_a_catalogue_scan():
    from app.services.backend_assessment import TECHNOLOGIES, match_technology

    ecosystems = {e for t in TECHNOLOGIES for e in t.ecosystems} | {"unknown"}
    known = {n for t in TECHNOLOGIES for n in (*t.names, *t.prefixes)}
    names = {"", "/", "//", "left-pad", "@scope/unknown"}
    for n in known:
        names |= {n, n.upper(), f"{n}/", f"{n}/v2/x", f"{n}x", f"x/{n}", f"/{n}"}
    for ecosystem in ecosystems:
        for name in names:
            expected = scan_catalogue(TECHNOLOGIES, ecosystem, name)
            assert match_technology(ecosystem, name) is expected, (ecosystem, name)


def test_technology_index_keeps_catalogue_order_between_names_and_prefixes():
    from app.services.backend_assessment import KIND_WEB, TechnologyIndex, _t

    by_prefix = _t("p", "P", KIND_WEB, ["go"], [], prefixes=("a/b",))
    by_name = _t("n", "N", KIND_WEB, ["go"], ["a/b/c"])
    for catalogue in ((by_prefix, by_name), (by_name, by_prefix)):
        index = TechnologyIndex(catalogue)
        for name in ("a/b", "a/b/c", "a/b/c/d", "a/bc", "a"):
            assert index.match("go", name) is scan_catalogue(catalogue, "go", name)


def test_assessment_is_identical_with_and_without_the_index():
    from app.services.assessment.engine import assess_domain
    from app.services.backend_assessment import BACKEND, TECHNOLOGIES

    inputs = merge_inputs(
        fastapi_repo(1, 1, ["app/api/a.py", "app/api/b.py", "tests/test_a.py"]),
        project(
            [(1, "server/app.module.ts"), (2, "backend/server.js")],
            [npm("package.json", "@nestjs/core", "express", "jest", "left-pad")],
            repo=2,
        ),
    )
    scanned = []

    def scan(ecosystem, name):
        scanned.append(name)
        return scan_catalogue(TECHNOLOGIES, ecosystem, name)

    assert BACKEND.match_technology is match_technology
    by_scan = assess_domain(inputs, replace(BACKEND, match_technology=scan))
    assert by_scan == assess(inputs)
    # The engine did ask the scan, so the two results are independent.
    assert {"@nestjs/core", "left-pad"} <= set(scanned)


def test_lookups_leave_nothing_behind():
    """No user data is cached: unknown names do not grow the index."""
    from app.services import backend_assessment as module

    index = module._TECHNOLOGY_INDEX
    before = (dict(index._names), dict(index._prefixes))
    for i in range(50):
        module.match_technology("npm", f"private-package-{i}")
    assert (index._names, index._prefixes) == before


# M2.6: pull requests are linked by the commits their merge brought in.

API = "app/api/a.py"


def history(*rows, files=None, pulls=()) -> Inputs:
    """rows: (name, parents, day). Each name's file defaults to a README."""
    inputs = fastapi_repo(1, 1, [])
    inputs.commits = [
        commit(1, name, parents=tuple(sha(p) for p in parents), days=day)
        for name, parents, day in rows
    ]
    inputs.files = [
        file(1, name, (files or {}).get(name, "README.md"))
        for name, _parents, _day in rows
    ]
    inputs.pulls = list(pulls)
    return inputs


def pull(number: int, head: str, merged: float | None, **kw) -> PullRec:
    merged_at = None if merged is None else T0 + timedelta(days=merged)
    state = "open" if merged is None else "closed"
    values = {"head_shas": (sha(head),), **kw}
    return PullRec(1, number, f"PR {number}", True, state, T0, merged_at, **values)


def linked(result: dict) -> dict[int, list[str]]:
    return {
        e["number"]: [r.split("linked_")[1] for r in e["rules"] if "linked_" in r]
        for e in result["evidence"]
        if e["type"] == "pull_request"
    }


# root - base ------------- merge
#          \- early - head -/
BRANCH = (("root", ["gone"], 1), ("base", ["root"], 2), ("early", ["base"], 3),
          ("head", ["early"], 4))
MERGED = (*BRANCH, ("merge", ["base", "head"], 5))


def test_an_earlier_commit_links_a_merged_pull_request():
    result = assess(history(*MERGED, files={"early": API}, pulls=[pull(1, "head", 5)]))
    assert linked(result) == {1: ["api"]}
    api = signal(result, "api")
    assert api["corroboration_ids"] == [pull_evidence_id(1, 1)]
    assert api["strength"] == "limited"
    metrics = signal(result, "pull_requests")["metrics"]
    assert metrics["authored_linked"] == metrics["authored_merged_linked"] == 1
    assert metrics["authored_relevance_unknown"] == 0


def test_commits_already_in_the_base_do_not_link():
    files = {"root": API, "base": "app/api/b.py"}
    result = assess(history(*MERGED, files=files, pulls=[pull(1, "head", 5)]))
    assert signal(result, "api")["strength"] == "limited"
    assert linked(result) == {1: []}


@pytest.mark.parametrize("author", [2, None])
def test_a_collaborators_commit_in_your_pull_request_does_not_link(author):
    inputs = history(*MERGED, files={"early": API}, pulls=[pull(1, "head", 5)])
    inputs.commits = [
        replace(c, author_github_id=author) if c.sha == sha("early") else c
        for c in inputs.commits
    ]
    result = assess(inputs)
    assert linked(result) == {1: []}
    assert signal(result, "api")["strength"] == "insufficient"


def test_a_collaborators_pull_request_never_links():
    theirs = replace(pull(1, "head", 5), developer_authored=False)
    result = assess(history(*MERGED, files={"early": API}, pulls=[theirs]))
    assert linked(result) == {}
    assert signal(result, "api")["corroboration_ids"] == []


def test_an_unstored_collaborator_commit_hides_what_lies_behind_it():
    # head -> (not stored) -> early: only what is reached is considered.
    rows = [r if r[0] != "head" else ("head", ["theirs"], 4) for r in MERGED]
    result = assess(history(*rows, files={"early": API}, pulls=[pull(1, "head", 5)]))
    assert linked(result) == {1: []}


def test_squash_and_rebase_merges_do_not_link_earlier_commits():
    squash = (*BRANCH[:2], ("squashed", ["base"], 5))
    rebase = (*BRANCH[:2], ("early2", ["base"], 5), ("head2", ["early2"], 5.0001))
    for rows, api_commit in ((squash, "squashed"), (rebase, "early2")):
        result = assess(
            history(*rows, files={api_commit: API}, pulls=[pull(1, "head", 5)])
        )
        assert linked(result) == {1: []}
        assert signal(result, "api")["strength"] == "limited"


def test_stacked_pull_requests_link_their_own_commits():
    # PR 1 (a) merges into main; PR 2 (b) is stacked on a and merges into it.
    rows = (
        ("base", ["gone"], 1),
        ("a", ["base"], 2),
        ("b1", ["a"], 3),
        ("b2", ["b1"], 4),
        ("into_a", ["a", "b2"], 5),
        ("into_main", ["base", "into_a"], 6),
    )
    pulls = [pull(1, "into_a", 6), pull(2, "b2", 5)]
    # PR 1 contains PR 2's commits once that is merged into it, as on GitHub.
    result = assess(history(*rows, files={"b1": API}, pulls=pulls))
    assert linked(result) == {1: ["api"], 2: ["api"]}
    # PR 2 is not credited with the work of the branch it is stacked on.
    result = assess(history(*rows, files={"a": API}, pulls=pulls))
    assert linked(result) == {1: ["api"], 2: []}


def test_unmerged_pull_requests_link_only_by_their_head():
    rows = (*BRANCH, ("merge", ["base", "head"], 5))
    early = assess(history(*rows, files={"early": API}, pulls=[pull(1, "head", None)]))
    assert linked(early) == {1: []}
    head = assess(history(*rows, files={"head": API}, pulls=[pull(1, "head", None)]))
    assert linked(head) == {1: ["api"]}
    assert signal(head, "api")["corroboration_ids"] == []


def test_rewritten_or_missing_history_does_not_link():
    files = {"early": API}
    # The head was rewritten: its SHA is in no stored commit.
    result = assess(history(*MERGED, files=files, pulls=[pull(1, "old-head", 5)]))
    assert linked(result) == {1: []}
    # The base, or the head itself, is not stored.
    for missing in ("base", "head"):
        rows = [r for r in MERGED if r[0] != missing]
        result = assess(history(*rows, files=files, pulls=[pull(1, "head", 5)]))
        assert linked(result) == {1: []}, missing
    # No head SHA was recorded at all.
    result = assess(history(*MERGED, files=files, pulls=[pull(1, "", 5, head_shas=())]))
    assert linked(result) == {1: []}


def test_a_commit_that_may_be_behind_a_hole_in_the_base_does_not_link():
    # main: shared - (theirs, not stored) - base. The branch starts at shared,
    # which is in the base, but the stored records cannot show it.
    rows = (
        ("shared", ["gone"], 1),
        ("base", ["theirs"], 3),
        ("early", ["shared"], 4),
        ("head", ["early"], 5),
        ("merge", ["base", "head"], 6),
    )
    pulls = [pull(1, "head", 6)]
    assert linked(assess(history(*rows, files={"shared": API}, pulls=pulls))) == {1: []}
    assert linked(assess(history(*rows, files={"early": API}, pulls=pulls))) == {
        1: ["api"]
    }


def test_a_later_merge_of_the_same_head_is_not_the_pull_requests_merge():
    # Squash-merged on day 5; the branch was merged elsewhere on day 6, from a
    # base that lacks "early".
    rows = (*BRANCH, ("elsewhere", ["root", "head"], 6))
    result = assess(history(*rows, files={"early": API}, pulls=[pull(1, "head", 5)]))
    assert linked(result) == {1: []}


SECOND = 1 / 86400  # in days

# One branch merged into main, which has "old", and seconds later into release,
# which does not: only the second pull request brought "old" in.
#
# root - old ---------- into_main
#    \      \- head -<
#     \- release ------ into_release
TWO_TARGETS = (("root", ["gone"], 1), ("old", ["root"], 2), ("release", ["root"], 3),
               ("head", ["old"], 4), ("into_main", ["old", "head"], 5),
               ("into_release", ["release", "head"], 5 + SECOND))


@pytest.mark.parametrize("delay", [0, 1])
def test_one_head_merged_into_two_branches_seconds_apart_is_not_guessed(delay):
    # GitHub may record merged_at a second after the merge commit's date, which
    # makes the other merge the nearest one.
    pulls = [
        pull(1, "head", 5 + delay * SECOND),
        pull(2, "head", 5 + (1 + delay) * SECOND),
    ]
    for ordered in (pulls, pulls[::-1]):
        result = assess(history(*TWO_TARGETS, files={"old": API}, pulls=ordered))
        assert linked(result) == {1: [], 2: []}
        api = signal(result, "api")
        assert api["corroboration_ids"] == []
        assert api["strength"] == "limited"
        metrics = signal(result, "pull_requests")["metrics"]
        assert metrics["authored_linked"] == 0
        assert metrics["authored_relevance_unknown"] == 2


@pytest.mark.parametrize("yours", [True, False])
def test_another_pull_requests_merge_does_not_stand_in_for_a_missing_one(yours):
    # A collaborator merged PR 1, so that merge is not stored. The only merge
    # of the head in reach is PR 2's, whoever opened PR 2.
    rows = [r for r in TWO_TARGETS if r[0] != "into_main"]
    other = replace(pull(2, "head", 5 + SECOND), developer_authored=yours)
    pulls = [pull(1, "head", 5 - 40 * SECOND), other]
    result = assess(history(*rows, files={"old": API}, pulls=pulls))
    assert linked(result) == ({1: [], 2: []} if yours else {1: []})
    assert signal(result, "api")["corroboration_ids"] == []


def test_two_pull_requests_do_not_share_one_merge():
    pulls = [pull(1, "head", 5), pull(2, "head", 5 + 2 * SECOND)]
    result = assess(history(*MERGED, files={"early": API}, pulls=pulls))
    assert linked(result) == {1: [], 2: []}
    # Their head is in both for certain, so it still links both.
    result = assess(history(*MERGED, files={"head": API}, pulls=pulls))
    assert linked(result) == {1: ["api"], 2: ["api"]}


def test_two_merges_in_reach_are_ambiguous_without_a_second_pull_request():
    # The second merge's pull request is unknown (or there is none).
    pulls = [pull(1, "head", 5 + SECOND)]
    result = assess(history(*TWO_TARGETS, files={"old": API}, pulls=pulls))
    assert linked(result) == {1: []}
    # So are two recorded heads of one pull request, each merged in reach.
    rows = (*BRANCH, ("m1", ["root", "early"], 5), ("m2", ["base", "head"], 5 + SECOND))
    pr = pull(1, "head", 5 + SECOND, head_shas=(sha("early"), sha("head")))
    result = assess(history(*rows, files={"base": API}, pulls=[pr]))
    assert linked(result) == {1: []}


def test_a_shared_head_links_when_only_one_pull_request_can_own_the_merge():
    files = {"early": API}
    # Open, or merged a day later: neither can be this merge's pull request.
    for other in (pull(2, "head", None), pull(2, "head", 6)):
        result = assess(
            history(*MERGED, files=files, pulls=[pull(1, "head", 5), other])
        )
        assert linked(result) == {1: ["api"], 2: []}
    # The same branch merged into two targets a day apart: each has its own.
    rows = (*TWO_TARGETS[:-1], ("into_release", ["release", "head"], 6))
    pulls = [pull(1, "head", 5), pull(2, "head", 6)]
    result = assess(history(*rows, files={"old": API}, pulls=pulls))
    assert linked(result) == {1: [], 2: ["api"]}


def test_pull_requests_merged_seconds_apart_into_one_branch_keep_their_own_commits():
    rows = (
        ("base", ["gone"], 1),
        ("a1", ["base"], 2),
        ("a2", ["a1"], 3),
        ("b1", ["base"], 2.5),
        ("b2", ["b1"], 3.5),
        ("merge_a", ["base", "a2"], 5),
        ("merge_b", ["merge_a", "b2"], 5 + 2 * SECOND),
    )
    pulls = [pull(1, "a2", 5), pull(2, "b2", 5 + 2 * SECOND)]
    for name, expected in (
        ("a1", {1: ["api"], 2: []}),
        ("b1", {1: [], 2: ["api"]}),
        ("base", {1: [], 2: []}),
    ):
        for ordered in (pulls, pulls[::-1]):
            result = assess(history(*rows, files={name: API}, pulls=ordered))
            assert linked(result) == expected, name
            owners = [pull_evidence_id(1, n) for n, cats in expected.items() if cats]
            assert signal(result, "api")["corroboration_ids"] == owners


def test_a_pull_request_is_listed_and_counted_once():
    files = {"early": API, "head": "app/api/b.py"}
    pr = pull(1, "head", 5, head_shas=(sha("early"), sha("head")))
    result = assess(history(*MERGED, files=files, pulls=[pr]))
    ids = [e["id"] for e in result["evidence"]]
    assert len(ids) == len(set(ids))
    assert signal(result, "api")["corroboration_ids"] == [pull_evidence_id(1, 1)]
    assert signal(result, "pull_requests")["metrics"]["authored_linked"] == 1


def test_pull_request_linking_leaves_everything_else_unchanged():
    files = {"early": API, "head": "app/api/b.py", "base": "app/api/c.py"}
    with_pull = assess(history(*MERGED, files=files, pulls=[pull(1, "head", 5)]))
    without = assess(history(*MERGED, files=files))
    for key in ("ownership", "technologies", "excluded", "unclassified"):
        assert with_pull[key] == without[key]
    for a, b in zip(with_pull["signals"], without["signals"], strict=True):
        if a["key"] != "pull_requests":
            assert {**a, "corroboration_ids": []} == b


def test_commit_graph_survives_cycles_and_long_histories():
    from app.services.backend_assessment import CommitGraph

    loop = [
        commit(1, "x", parents=(sha("y"),), days=1),
        commit(1, "y", parents=(sha("x"),), days=1),
    ]
    assert CommitGraph(loop).pull_commits([pull(1, "x", 1)]) == {}
    n = 3000
    rows = [commit(1, i, parents=(sha(i - 1),), days=i) for i in range(1, n)]
    rows.append(commit(1, "m", parents=(sha(10), sha(n - 1)), days=n))
    brought = CommitGraph(rows).pull_commits([pull(1, n - 1, n)])
    assert brought == {1: {sha(i) for i in range(11, n)}}


# M2.6: which exclusions are listed.


def test_every_exclusion_reason_is_listed_and_merges_come_last():
    from app.services.backend_assessment import EXCLUDED_CAP, EXCLUDED_MIN_PER_REASON

    n = EXCLUDED_CAP + 20
    inputs = fastapi_repo(1, 1, [])
    root = commit(1, "old-root", parents=(), days=-1)
    inputs.commits = [root]
    inputs.files = [file(1, "old-root", API)]
    for i in range(n):
        # The merges are the newest records, the root commit the oldest.
        merge = commit(1, f"m{i}", parents=(sha("a"), sha("b")), days=500 + i)
        inputs.commits += [commit(1, f"r{i}", days=100 + i), merge]
        inputs.files += [
            file(1, f"r{i}", f"app/api/r{i}.py", "removed"),
            file(1, f"m{i}", API),
        ]
    result = assess(inputs)
    listed = [e["reason"] for e in result["excluded"]]
    assert len(listed) == EXCLUDED_CAP
    assert result["excluded_total"] == 2 * n + 1
    assert result["excluded_by_reason"] == {
        "merge_commit": n, "parent_metadata_uncertain": 1, "removed_file": n
    }
    few = EXCLUDED_MIN_PER_REASON
    assert listed[-few:] == ["merge_commit"] * few
    assert listed.count("merge_commit") == few
    assert "parent_metadata_uncertain" in listed
    shuffled = replace(
        inputs, files=random.Random(2).sample(inputs.files, len(inputs.files))
    )
    assert assess(shuffled)["excluded"] == result["excluded"]


def test_all_exclusions_are_listed_when_they_fit():
    inputs = fastapi_repo(1, 1, [])
    inputs.commits = [
        commit(1, "m", parents=(sha("a"), sha("b")), days=9),
        commit(1, "r", days=1),
    ]
    inputs.files = [file(1, "m", API), file(1, "r", "app/api/r.py", "removed")]
    listed = [e["reason"] for e in assess(inputs)["excluded"]]
    assert listed == ["removed_file", "merge_commit"]
