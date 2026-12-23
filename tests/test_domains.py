"""Tests for the deterministic domain inference baseline."""

import pytest
from app.services.domains import (
    KeywordDomainInference,
    RepositoryDomainEvidence,
    _language_domains,
    aggregate_repository_domains,
)
from app.services.profiles import _shared_histories


def test_language_domains_exact_match():
    assert "backend" in _language_domains("Python")
    assert "frontend" in _language_domains("JavaScript")
    assert "mobile" in _language_domains("Swift")
    assert _language_domains("NeverLanguageHere") == set()


def test_language_domains_case_insensitive():
    assert "backend" in _language_domains("python")
    assert "mobile" in _language_domains("SWIFT")


def test_infer_backend_from_python():
    inf = KeywordDomainInference()
    domains = inf.infer_repository_domains(
        languages=["Python"], topics=[], name="demo", description=None
    )
    assert "backend" in domains


def test_infer_frontend_from_topics():
    inf = KeywordDomainInference()
    domains = inf.infer_repository_domains(
        languages=[], topics=["frontend", "react"], name="app", description=None
    )
    assert "frontend" in domains


def test_infer_ml_from_keywords_in_description():
    inf = KeywordDomainInference()
    domains = inf.infer_repository_domains(
        languages=[], topics=[], name="research",
        description="A pytorch model for nlp tasks with deep-learning."
    )
    assert "ml" in domains


def test_infer_devops_from_topics_and_name():
    inf = KeywordDomainInference()
    domains = inf.infer_repository_domains(
        languages=[], topics=["kubernetes", "terraform", "deployment"],
        name="infra", description=None
    )
    assert "devops" in domains


def test_infer_multiple_domains():
    inf = KeywordDomainInference()
    domains = inf.infer_repository_domains(
        languages=["Python", "Go"],
        topics=["api", "docker"],
        name="pipeline",
        description="A data pipeline service with database integration."
    )
    assert "backend" in domains
    assert "data" in domains


def test_max_domains_cap():
    inf = KeywordDomainInference()
    domains = inf.infer_repository_domains(
        languages=["Python", "JavaScript", "Go", "Rust"],
        topics=[
            "api", "docker", "security", "machine-learning",
            "frontend", "mobile", "game", "testing", "compiler",
        ],
        name="mega",
        description="A full-stack security testing game platform with "
                    "kernel embedded systems."
    )
    assert len(domains) <= 3


def test_aggregate_repository_domains():
    repos = [
        ("owner/a", ["backend"]),
        ("owner/b", ["backend", "devops"]),
        ("owner/c", ["data"]),
    ]
    agg = aggregate_repository_domains(repos)
    assert agg["backend"].repository_count == 2
    assert agg["devops"].repository_count == 1
    assert "owner/a" in agg["backend"].repository_names
    assert "owner/b" in agg["backend"].repository_names


def test_aggregate_empty():
    assert aggregate_repository_domains([]) == {}


# ---------------------------------------------------------------------------
# Developer-level inference (v0.4 domain signals)
# ---------------------------------------------------------------------------

INFERENCE = KeywordDomainInference()


def evidence(
    full_name,
    *,
    languages=None,
    primary_language=None,
    topics=None,
    description=None,
    event_count=0,
    **work,
):
    """One repository. Events in these tests are the developer's own pushes."""
    return RepositoryDomainEvidence(
        full_name=full_name,
        name=full_name.split("/")[-1],
        description=description,
        primary_language=primary_language,
        languages=languages or {},
        topics=topics or [],
        event_count=event_count,
        **{"contributed": event_count > 0, **work},
    )


def _by_domain(results):
    return {result.domain: result for result in results}


def test_strong_backend_evidence_is_high_confidence():
    repos = [
        evidence(
            "dev/auth-api",
            languages={"Python": 4000},
            topics=["api", "backend"],
            description="REST authentication microservice",
            event_count=120,
        ),
        evidence(
            "dev/billing",
            languages={"Go": 2000},
            topics=["microservice"],
            description="Billing microservice API",
            event_count=60,
        ),
    ]
    results = _by_domain(INFERENCE.infer_developer_domains(repositories=repos))

    backend = results["backend"]
    assert backend.confidence == "high"
    assert backend.repository_count == 2
    assert 0 < backend.score <= 1.0
    assert len(backend.evidence) >= 2
    assert any("language" in line for line in backend.evidence)
    assert any("activity" in line for line in backend.evidence)


def test_strong_frontend_evidence_is_high_confidence():
    repos = [
        evidence(
            "dev/dashboard",
            languages={"TypeScript": 5000, "CSS": 1000},
            topics=["react", "frontend"],
            description="customer analytics dashboard",
            event_count=90,
        ),
        evidence(
            "dev/web-app",
            languages={"JavaScript": 3000},
            topics=["ui"],
            description="responsive frontend app",
            event_count=40,
        ),
    ]
    results = _by_domain(INFERENCE.infer_developer_domains(repositories=repos))

    frontend = results["frontend"]
    assert frontend is not None
    assert frontend.confidence == "high"
    assert frontend.repository_count == 2
    assert any("keyword" in line for line in frontend.evidence)


def test_mixed_domain_repositories():
    repos = [
        evidence(
            "dev/api",
            languages={"Python": 5000},
            topics=["backend", "api"],
            description="backend service API",
            event_count=30,
        ),
        evidence(
            "dev/web",
            languages={"TypeScript": 4000},
            topics=["react", "frontend"],
            description="frontend react app",
            event_count=30,
        ),
    ]
    results = _by_domain(INFERENCE.infer_developer_domains(repositories=repos))

    assert "backend" in results
    assert "frontend" in results


def test_sparse_repository_metadata_stays_low_confidence():
    results = _by_domain(
        INFERENCE.infer_developer_domains(
            repositories=[
                evidence(
                    "dev/lonely",
                    languages={"Python": 1500},
                    topics=[],
                    description=None,
                    event_count=0,
                )
            ]
        )
    )

    backend = results.get("backend")
    assert backend is not None
    assert backend.confidence == "low"
    assert backend.score == 0
    assert backend.repository_count == 1


def test_no_evidence_produces_no_domains():
    results = INFERENCE.infer_developer_domains(
        repositories=[
            evidence(
                "dev/scratch",
                languages={},
                primary_language=None,
                topics=[],
                description=None,
                event_count=8,
            )
        ]
    )
    assert results == []


def test_multiple_independent_signals_raise_confidence():
    plain = _by_domain(
        INFERENCE.infer_developer_domains(
            repositories=[evidence("dev/usertools", languages={"Python": 1000})]
        )
    )
    described = _by_domain(
        INFERENCE.infer_developer_domains(
            repositories=[
                evidence(
                    "dev/api",
                    languages={"Python": 1000},
                    topics=["api", "backend"],
                    description=None,
                    event_count=15,
                )
            ]
        )
    )

    assert plain["backend"].confidence == "low"
    assert described["backend"].confidence == "medium"
    assert described["backend"].score >= plain["backend"].score


def test_weak_single_signal_never_high_confidence():
    results = _by_domain(
        INFERENCE.infer_developer_domains(
            repositories=[
                evidence(
                    "dev/research",
                    languages={},
                    primary_language=None,
                    topics=["machine-learning"],
                    description=None,
                    event_count=0,
                )
            ]
        )
    )

    ml = results["ml"]
    assert ml.confidence == "low"
    assert ml.score == 0
    assert ml.repository_count == 1


def test_inference_is_deterministic():
    repos = [
        evidence(
            "dev/api",
            languages={"Python": 4000},
            topics=["api", "backend"],
            description="REST service",
            event_count=50,
        ),
        evidence(
            "dev/web",
            languages={"TypeScript": 2000},
            topics=["react"],
            description="dashboard",
            event_count=10,
        ),
    ]
    first = INFERENCE.infer_developer_domains(repositories=repos)
    second = INFERENCE.infer_developer_domains(repositories=repos)
    assert first == second


def test_all_scores_are_bounded_and_nonnegative():
    repos = [
        evidence(
            "dev/a",
            languages={"Python": 1, "Go": 1, "JavaScript": 1, "Rust": 1},
            topics=["api", "docker", "frontend", "game", "mobile",
                    "security", "machine-learning", "testing", "compiler"],
            description="everything",
            event_count=200,
        ),
        evidence("dev/b", languages={"R": 5000}, topics=["data"], event_count=40),
    ]
    results = INFERENCE.infer_developer_domains(repositories=repos)
    assert results
    for result in results:
        # "data" is only the R language of dev/b and a topic there: shown too.
        assert 0 <= result.score <= 1.0
        assert result.confidence in {"high", "medium", "low"}
        assert result.repository_count >= 1
        assert result.evidence


# ---------------------------------------------------------------------------
# TRACE Intelligence V1 Tests
# ---------------------------------------------------------------------------


def test_known_language_produces_expected_evidence():
    intel = INFERENCE.infer_developer_intelligence(
        repositories=[
            evidence(
                "org/backend-service",
                languages={"Python": 3000},
                topics=[],
                description=None,
            )
        ]
    )
    by_name = {d.name: d for d in intel.domains}
    assert "Backend" in by_name
    backend = by_name["Backend"]
    assert backend.repository_count == 1
    repo = backend.repositories[0]
    assert repo.name == "backend-service"
    sig_types = {e.type: e.value for e in repo.evidence}
    assert sig_types.get("language") == "Python"


def test_known_topic_produces_expected_evidence():
    intel = INFERENCE.infer_developer_intelligence(
        repositories=[
            evidence(
                "org/cloud-infra",
                languages={},
                topics=["terraform", "kubernetes"],
                description=None,
            )
        ]
    )
    by_name = {d.name: d for d in intel.domains}
    assert "DevOps" in by_name
    devops = by_name["DevOps"]
    repo = devops.repositories[0]
    topics = [e.value for e in repo.evidence if e.type == "topic"]
    assert "terraform" in topics or "kubernetes" in topics


def test_name_and_description_keyword_signals():
    intel = INFERENCE.infer_developer_intelligence(
        repositories=[
            evidence(
                "org/api-gateway",
                languages={},
                topics=[],
                description="High throughput microservice with postgresql support",
            )
        ]
    )
    by_name = {d.name: d for d in intel.domains}
    assert "Backend" in by_name
    backend = by_name["Backend"]
    repo = backend.repositories[0]
    kw_values = [e.value for e in repo.evidence if e.type == "keyword"]
    assert any(k in kw_values for k in ["api", "microservice", "postgresql"])


def test_unknown_repository_produces_no_false_domain():
    intel = INFERENCE.infer_developer_intelligence(
        repositories=[
            evidence(
                "org/unknown-thing",
                languages={"NonExistentLang123": 1000},
                topics=["unrelatedtopic99"],
                description="Random description without domain terms",
            )
        ]
    )
    assert len(intel.domains) == 0


def test_duplicate_signals_are_deduplicated():
    # "fastapi" in name, description, and topics
    intel = INFERENCE.infer_developer_intelligence(
        repositories=[
            evidence(
                "org/fastapi-project",
                languages={},
                topics=["fastapi"],
                description="A fastapi backend project",
            )
        ]
    )
    by_name = {d.name: d for d in intel.domains}
    backend = by_name.get("Backend")
    assert backend is not None
    repo = backend.repositories[0]
    # "fastapi" should be captured as topic, and not duplicated into keyword
    fastapi_signals = [e for e in repo.evidence if e.value.lower() == "fastapi"]
    assert len(fastapi_signals) == 1
    assert fastapi_signals[0].type == "topic"


def test_scoring_and_thresholds_are_deterministic():
    repos = [
        evidence(
            "dev/auth",
            languages={"Python": 5000},
            topics=["api", "backend", "fastapi"],
            description="FastAPI authentication service",
            event_count=80,
        ),
        evidence(
            "dev/gateway",
            languages={"Go": 3000},
            topics=["api", "microservice"],
            description="API gateway service",
            event_count=40,
        ),
    ]
    res1 = INFERENCE.infer_developer_intelligence(repositories=repos)
    res2 = INFERENCE.infer_developer_intelligence(repositories=repos)
    assert res1 == res2

    by_name = {d.name: d for d in res1.domains}
    backend = by_name["Backend"]
    assert backend.strength == "strong"
    assert backend.score >= 0.70
    assert backend.repository_count == 2


def test_minimum_evidence_rule_rejects_single_weak_keyword():
    # Only repo name contains "data", with no language, topics, or second keyword
    intel = INFERENCE.infer_developer_intelligence(
        repositories=[
            evidence(
                "dev/my-data",
                languages={},
                topics=[],
                description=None,
                event_count=0,
            )
        ]
    )
    by_name = {d.name: d for d in intel.domains}
    assert "Data" not in by_name


def test_minimum_evidence_rule_accepts_topics_and_languages():
    # Topic data alone should pass
    topic_intel = INFERENCE.infer_developer_intelligence(
        repositories=[
            evidence(
                "dev/experiment",
                languages={},
                topics=["data"],
                description=None,
            )
        ]
    )
    assert "Data" in {d.name for d in topic_intel.domains}

    # Language alone should pass
    lang_intel = INFERENCE.infer_developer_intelligence(
        repositories=[
            evidence(
                "dev/queries",
                languages={"SQL": 1000},
                topics=[],
                description=None,
            )
        ]
    )
    assert "Data" in {d.name for d in lang_intel.domains}


def test_developer_aggregation_multiple_repositories():
    repos = [
        evidence("org/api", languages={"Python": 2000}, topics=["api"]),
        evidence("org/worker", languages={"Python": 2000}, topics=["backend"]),
    ]
    intel = INFERENCE.infer_developer_intelligence(repositories=repos)
    by_name = {d.name: d for d in intel.domains}
    backend = by_name["Backend"]
    assert backend.repository_count == 2
    repo_names = {r.name for r in backend.repositories}
    assert repo_names == {"api", "worker"}


def test_repositories_can_contribute_to_multiple_domains():
    repos = [
        evidence(
            "org/fullstack-app",
            languages={"Python": 2000, "TypeScript": 2000},
            topics=["react", "fastapi"],
            description="React frontend with FastAPI backend",
        )
    ]
    intel = INFERENCE.infer_developer_intelligence(repositories=repos)
    by_name = {d.name: d for d in intel.domains}
    assert "Backend" in by_name
    assert "Frontend" in by_name


def test_weak_evidence_does_not_create_strong_classification():
    repos = [
        evidence(
            "org/tiny",
            languages={},
            topics=["vue"],
            description=None,
            event_count=1,
        )
    ]
    intel = INFERENCE.infer_developer_intelligence(repositories=repos)
    by_name = {d.name: d for d in intel.domains}
    frontend = by_name["Frontend"]
    assert frontend.strength == "emerging"
    assert frontend.strength != "strong"


def test_evidence_is_traceable_to_repositories():
    repos = [
        evidence(
            "org/trace-app",
            languages={"Python": 4000},
            topics=["fastapi"],
            description="REST backend service",
        )
    ]
    intel = INFERENCE.infer_developer_intelligence(repositories=repos)
    backend = next(d for d in intel.domains if d.name == "Backend")
    repo = backend.repositories[0]
    assert repo.name == "trace-app"
    assert repo.full_name == "org/trace-app"
    types = {e.type for e in repo.evidence}
    assert "language" in types
    assert "topic" in types


def test_same_named_repositories_are_grouped_by_full_name():
    """Regression: evidence was grouped by short ``name``, so ``alice/api`` and
    ``bob/api`` collapsed into one repository and one owner's signals were
    silently overwritten by the other's."""
    repos = [
        evidence("alice/api", languages={"Python": 3000}, topics=["fastapi"]),
        evidence("bob/api", languages={"Go": 3000}, topics=["graphql"]),
    ]
    intel = INFERENCE.infer_developer_intelligence(repositories=repos)
    backend = next(d for d in intel.domains if d.name == "Backend")

    assert backend.repository_count == 2
    by_full_name = {r.full_name: r for r in backend.repositories}
    assert set(by_full_name) == {"alice/api", "bob/api"}
    # The short name is preserved for display on both entries.
    assert {r.name for r in backend.repositories} == {"api"}
    # Each repository keeps its own evidence rather than the other owner's.
    alice_values = {(e.type, e.value) for e in by_full_name["alice/api"].evidence}
    bob_values = {(e.type, e.value) for e in by_full_name["bob/api"].evidence}
    assert ("language", "Python") in alice_values
    assert ("topic", "fastapi") in alice_values
    assert ("language", "Go") in bob_values
    assert ("topic", "graphql") in bob_values
    assert ("language", "Go") not in alice_values
    assert ("language", "Python") not in bob_values
    # Serialized form carries the identity too.
    serialized = backend.to_dict()["repositories"]
    assert {r["full_name"] for r in serialized} == {"alice/api", "bob/api"}


# ---------------------------------------------------------------------------
# M2.7: demonstrated by the developer's own work, or only inferred
# ---------------------------------------------------------------------------


def _domains(*repos):
    intel = INFERENCE.infer_developer_intelligence(repositories=repos)
    return {d.name: d for d in intel.domains}


def _strengths(*repos):
    return {name: d.strength for name, d in _domains(*repos).items()}


def _project(full_name, **kw):
    """An API project the developer works on: demonstrates Backend."""
    values = {
        "languages": {"Python": 5000},
        "topics": ["fastapi", "backend"],
        "event_count": 50,
    }
    return evidence(full_name, **{**values, **kw})


@pytest.mark.parametrize(
    "language", ["Python", "Go", "Java", "SQL", "R", "Jupyter Notebook", "Scala"]
)
def test_a_general_purpose_language_alone_demonstrates_nothing(language):
    repos = [
        evidence(f"dev/r{i}", languages={language: 9000}, event_count=100)
        for i in range(6)
    ]
    domains = _domains(*repos)
    assert domains
    assert {d.strength for d in domains.values()} == {"inferred"}
    assert {d.score for d in domains.values()} == {0}
    legacy = INFERENCE.infer_developer_domains(repositories=repos)
    assert {(r.confidence, r.score) for r in legacy} == {("low", 0)}


def test_one_keyword_does_not_unlock_a_whole_language():
    # "pipeline" in a description: a hint, so Python adds no more than it does.
    repo = evidence(
        "dev/video-model",
        languages={"Python": 9000},
        description="Reproducible video pipeline",
        contributed=True,
    )
    domains = _domains(repo)
    assert domains["Data"].strength == "emerging"
    assert domains["Data"].score == 0.13  # (0.20 + 0.20) / 3
    assert domains["Backend"].strength == "inferred"


def test_a_language_written_for_a_domain_supports_it():
    repos = [
        evidence(
            f"dev/s{i}", languages={"JavaScript": 8000, "CSS": 2000}, event_count=9
        )
        for i in range(3)
    ]
    assert _strengths(*repos) == {"Frontend": "strong"}
    # JavaScript by itself may as well be a server.
    repos = [
        evidence(f"dev/j{i}", languages={"JavaScript": 8000}, event_count=9)
        for i in range(3)
    ]
    assert _strengths(*repos) == {"Frontend": "inferred"}


def test_metadata_without_a_recorded_contribution_is_only_inferred():
    repos = [_project(f"dev/api{i}", event_count=0) for i in range(4)]
    backend = _domains(*repos)["Backend"]
    assert (backend.strength, backend.score) == ("inferred", 0)
    assert backend.repository_count == 4  # still explained, by repository


def test_an_evidence_backed_domain_keeps_its_strength():
    backend = _domains(_project("dev/a"), _project("dev/b"))["Backend"]
    assert (backend.strength, backend.repository_count) == ("strong", 2)


def test_inferred_repositories_do_not_support_a_demonstrated_domain():
    alone = _domains(_project("dev/a"))["Backend"]
    others = [
        _project("dev/b", event_count=0),
        evidence("dev/c", languages={"Python": 9000}, event_count=99),
    ]
    backend = _domains(_project("dev/a"), *others)["Backend"]
    assert backend == alone
    assert [r.full_name for r in backend.repositories] == ["dev/a"]


FORK = {"is_fork": True, "description": "A fast backend API framework"}


def test_an_untouched_fork_demonstrates_nothing():
    forks = [_project(f"dev/fork{i}", event_count=0, **FORK) for i in range(4)]
    assert _strengths(*forks)["Backend"] == "inferred"
    before = _domains(_project("dev/a"))["Backend"]
    assert _domains(_project("dev/a"), *forks)["Backend"] == before


def test_events_in_a_fork_do_not_prove_own_work():
    # A push may only have brought the fork up to date.
    assert _strengths(_project("dev/fork", **FORK))["Backend"] == "inferred"


@pytest.mark.parametrize(
    ("files", "commits", "expected"),
    [(3, 2, "moderate"), (2, 2, "inferred"), (3, 1, "inferred"), (0, 9, "inferred")],
)
def test_a_fork_counts_once_it_holds_original_work(files, commits, expected):
    fork = _project(
        "dev/fork",
        contributed=True,
        own_commits=commits,
        own_code_files=files,
        changed_languages=frozenset({"Python"}),
        **FORK,
    )
    assert _strengths(fork)["Backend"] == expected


def test_an_upstream_description_does_not_describe_the_developers_work():
    # A fork of a Flask application in which the developer changed the UI.
    work = {
        "languages": {"Python": 6000, "JavaScript": 3000, "CSS": 1000},
        "own_commits": 14,
        "own_code_files": 38,
        "changed_languages": frozenset({"JavaScript", "CSS"}),
        "contributed": True,
    }
    text = {"topics": [], "description": "React UI with a Flask backend"}
    strengths = _strengths(_project("dev/fork", is_fork=True, **text, **work))
    assert strengths == {"Frontend": "emerging", "Backend": "inferred"}


def test_too_little_demonstrated_evidence_leaves_the_domain_inferred():
    # One keyword is below the minimum, and must not hide what is inferred.
    repos = [
        evidence("dev/net", description="A PyTorch model", contributed=True),
        evidence("dev/study", languages={"Jupyter Notebook": 9000}, event_count=5),
    ]
    ml = _domains(*repos)["ML"]
    assert (ml.strength, ml.score, ml.repository_count) == ("inferred", 0, 2)


def test_only_languages_the_developer_changed_count():
    # A shared project: others wrote the Python backend, the developer the UI.
    repo = evidence(
        "dev/shared",
        languages={"Python": 6000, "JavaScript": 3000, "CSS": 1000},
        event_count=50,
        own_commits=20,
        own_code_files=30,
        changed_languages=frozenset({"JavaScript", "CSS"}),
    )
    assert _strengths(repo) == {"Frontend": "emerging"}


def test_changing_no_code_file_demonstrates_nothing():
    repo = _project(
        "dev/api", own_commits=5, own_code_files=0, changed_languages=frozenset()
    )
    assert _strengths(repo)["Backend"] == "inferred"


def test_copies_of_one_project_count_once():
    alone = _domains(_project("dev/a", history_id="h"))["Backend"]
    copies = [
        _project("dev/a", history_id="h"),
        _project("dev/a-copy", history_id="h"),
        _project("dev/a-again", history_id="h", topics=["api"]),
    ]
    for ordered in (copies, copies[::-1]):
        backend = _domains(*ordered)["Backend"]
        assert backend == alone
    separate = _domains(copies[0], _project("dev/b"))["Backend"]
    assert (separate.strength, separate.repository_count) == ("strong", 2)
    legacy = INFERENCE.infer_developer_domains(repositories=copies)
    assert {r.repository_count for r in legacy if r.domain == "backend"} == {1}


def test_inferred_domains_are_listed_last():
    domains = INFERENCE.infer_developer_intelligence(
        repositories=[
            evidence("dev/a", topics=["vue"], event_count=1),
            *[evidence(f"dev/p{i}", languages={"Python": 9}) for i in range(5)],
        ]
    ).domains
    assert [d.strength for d in domains] == ["emerging", "inferred", "inferred"]


def test_copies_are_found_from_shared_commits():
    shas = {n: {f"{n}{i}" for i in range(10)} for n in "ab"}
    # 2 holds all of 1 and more; 4 shares one commit with 3.
    commits = {1: 10, 2: 40, 3: 10, 4: 10}
    shared = {1: shas["a"], 2: shas["a"], 3: {"b0"}, 4: {"b0"}}
    groups = _shared_histories(commits, shared)
    assert groups[1] == groups[2]
    assert len({groups[2], groups[3], groups[4]}) == 3
