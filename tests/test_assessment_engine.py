"""The shared assessment engine, run with a domain that is not backend work.

"Course material" exists only here. It has its own categories, technologies,
crediting and words, and rates nothing, so anything backend-specific left in
``app.services.assessment`` shows up in its results.
"""

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.services import assessment
from app.services.assessment.engine import (
    Domain,
    Entry,
    Gated,
    PathClass,
    SignalText,
    assess_domain,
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
from app.services.assessment.scope import Technology, TechnologyIndex
from app.services.backend_assessment import assess

T0 = datetime(2026, 6, 1, tzinfo=UTC)

JUPYTER = Technology(
    key="jupyter",
    label="Jupyter",
    kind="notebooks",
    ecosystems=frozenset({"pypi"}),
    names=frozenset({"jupyter"}),
    usage=re.compile(r"(^|/)jupyter_config\.py$"),
    usage_explanation="jupyter_config.py",
)


def _family(path):
    return "python" if path.endswith((".ipynb", ".py")) else None


def _classify(path):
    if path.startswith("old/"):
        return PathClass(None, frozenset(), (), "retired")
    for category in ("lesson", "exercise"):
        if path.startswith(f"{category}s/"):
            rules = (f"{category}:directory",)
            return PathClass("python", frozenset({category}), rules)
    return PathClass(_family(path), frozenset(), ())


def _credit(candidates, scope_kinds):
    entries, gated = [], []
    for f, c, pclass, scope in candidates:
        (category,) = pclass.categories
        supported = "notebooks" in scope_kinds(scope)
        if category == "exercise" and not supported:
            gated.append(Gated(category, f, c, "no_notebooks", "Needs notebooks."))
        else:
            entries.append(Entry(category, f, c, supported))
    return entries, gated


def _text(title, metrics):
    words = (title, f"{title} summary", f"{title} why")
    return SignalText(*words, metrics, streams=("commits",), cannot_infer=[])


COURSES = Domain(
    categories=("lesson", "exercise"),
    path_family=_family,
    classify_path=_classify,
    match_technology=TechnologyIndex([JUPYTER]).match,
    credit=_credit,
    unclassified=lambda path, pclass, scope, kinds: (
        ("loose_notebook", "notebook") if path.endswith(".ipynb") else None
    ),
    unclassified_details={"loose_notebook": "A notebook outside a course."},
    rule_explanations={
        "lesson:directory": "Lesson.",
        "exercise:directory": "Exercise.",
    },
    category_signal=lambda work: _text(work.category, {"files": len(work.counted)}),
    technology_signal=lambda technologies, metrics: _text("Tools", metrics),
    pull_signal=lambda counts: _text("Pulls", counts._asdict()),
    ownership_signal=lambda repositories, any_work: _text(
        "Own work", {"repositories": repositories}
    ),
    pull_explanation=lambda categories: f"Contains {categories}.",
    review_explanation=lambda review: f"Reviewed: {review.state}.",
)


def _sha(n: int) -> str:
    return f"{n:040x}"


def _inputs() -> Inputs:
    """A course, its fork, and a second course without notebooks."""
    changes = [
        # repository, commit, path
        (1, 1, "lessons/intro.ipynb"),
        (1, 2, "exercises/one.ipynb"),
        (1, 2, "requirements.txt"),
        (1, 3, "jupyter_config.py"),
        (1, 3, "drafts/idea.ipynb"),
        (1, 4, "old/lesson.ipynb"),
        # What the backend rules look for is nothing special here.
        (1, 4, "backend/main.py"),
        (1, 4, "app/api/users.py"),
        (1, 4, "app/models.py"),
        (1, 4, "tests/test_users.py"),
        (2, 1, "lessons/intro.ipynb"),
        (3, 5, "exercises/two.ipynb"),
    ]
    commits = {(repo, n) for repo, n, _ in changes}
    return Inputs(
        developer_github_id=7,
        repositories=[
            RepoRec(1, "o/course"),
            RepoRec(2, "o/course-fork", is_fork=True),
            RepoRec(3, "o/notes"),
        ],
        commits=[
            CommitRec(repo, _sha(n), T0 + timedelta(days=n), (_sha(n + 99),), 7)
            for repo, n in sorted(commits)
        ],
        files=[FileRec(r, _sha(n), path, "modified", 1, 0) for r, n, path in changes],
        manifests=[
            ManifestRec(1, 1, "requirements.txt", "requirements", "parsed", _sha(90)),
            ManifestRec(3, 3, "requirements.txt", "requirements", "parsed", _sha(91)),
        ],
        dependencies=[
            DepRec(1, 1, "pypi", "jupyter"),
            DepRec(1, 1, "pypi", "fastapi"),
            DepRec(1, 1, "pypi", "sqlalchemy"),
        ],
        pulls=[
            PullRec(1, 1, "Exercise", True, "closed", T0, T0, (_sha(2),)),
            PullRec(1, 2, "Other", True, "open", T0, None, (_sha(4),)),
        ],
        reviews=[ReviewRec(1, 3, 30, "APPROVED", T0)],
    )


def test_the_engine_applies_only_the_domains_rules():
    result = assess_domain(_inputs(), COURSES)
    signals = {s["key"]: s for s in result["signals"]}
    assert list(signals) == [
        "frameworks", "lesson", "exercise", "pull_requests", "ownership"
    ]
    assert {s["strength"] for s in signals.values()} == {None}  # it rates nothing
    # The fork's copy of a commit is evidence, but is counted once.
    assert signals["lesson"]["evidence_total"] == 2
    assert signals["lesson"]["metrics"] == {"files": 1}
    assert signals["exercise"]["metrics"] == {"files": 1}
    assert result["has_implementation_evidence"] is True

    (jupyter,) = result["technologies"]
    assert (jupyter["key"], jupyter["level"]) == ("jupyter", "corroborated_usage")
    assert result["excluded_by_reason"] == {"no_notebooks": 1}
    assert [(u["path"], u["file_kind"]) for u in result["unclassified"]] == [
        ("drafts/idea.ipynb", "notebook")
    ]
    assert signals["pull_requests"]["metrics"] == {
        "linked": 1, "merged_linked": 1, "unlinked": 1, "reviewed": 1
    }
    assert signals["exercise"]["corroboration_ids"] == ["pr:1:1"]
    assert [
        (r["repository"], r["authored_paths"], r["authored_commits"])
        for r in result["ownership"]
    ] == [
        ("o/course", {"lesson": 1, "exercise": 1}, 2),
        ("o/course-fork", {"lesson": 0, "exercise": 0}, 0),
    ]


def test_no_backend_wording_or_category_reaches_another_domain():
    text = json.dumps(assess_domain(_inputs(), COURSES), default=str).lower()
    for word in ("backend", "persistence", "fastapi", "sqlalchemy", '"api"'):
        assert word not in text, word


def test_domains_do_not_affect_each_other():
    inputs = _inputs()
    before = assess(inputs)
    assess_domain(inputs, COURSES)
    assert assess(inputs) == before
    assert {t["key"] for t in before["technologies"]} == {"fastapi", "sqlalchemy"}


def test_shared_modules_do_not_depend_on_a_domain():
    for module in Path(assessment.__file__).parent.glob("*.py"):
        source = module.read_text(encoding="utf-8").lower()
        assert "backend" not in source, module.name
