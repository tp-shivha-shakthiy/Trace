"""Records whose backend and ML assessments must not change by accident.

``tests/baselines/*.json`` holds the response bodies both assessments gave for
these records at main 7d6c70c, before any code-signal work (M2.10). They are
evidence of that behaviour: do not regenerate them to make a test pass. When a
rule is changed on purpose, run ``python tests/assessment_baseline.py`` and
review the difference.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from hashlib import sha1
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.schemas import BackendAssessmentResponse, MlAssessmentResponse
from app.services import backend_assessment, ml_assessment
from app.services.assessment.loader import Records, assessment_response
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

BASELINES = Path(__file__).resolve().parent / "baselines"
T0 = datetime(2026, 6, 1, tzinfo=UTC)
ME, OTHER = 7, 8


def _sha(key: object) -> str:
    return sha1(str(key).encode()).hexdigest()  # noqa: S324 - made-up ids


def portfolio() -> tuple[Inputs, dict[tuple[int, str], str]]:
    """One developer's made-up repositories, covering most rules once."""
    inputs = Inputs(ME)
    messages: dict[tuple[int, str], str] = {}

    def repo(rid: int, name: str, **flags: bool) -> None:
        url = f"https://github.com/{name}"
        inputs.repositories.append(RepoRec(rid, name, url, **flags))

    def commit(rid, key, message, *files, parents=None, author=ME, day=None) -> None:
        """``files``: a path, or (status, path, further FileRec fields)."""
        sha = _sha(key)
        at = T0 + timedelta(days=len(inputs.commits) if day is None else day)
        parents = (_sha(f"parent of {key}"),) if parents is None else parents
        url = f"https://github.com/r{rid}/commit/{sha}"
        inputs.commits.append(CommitRec(rid, sha, at, parents, author, url))
        messages[(rid, sha)] = message
        for change in files:
            status, path, extra = (
                ("modified", change, {}) if isinstance(change, str) else change
            )
            fields = {"additions": 9, "deletions": 1, "is_binary": False, **extra}
            inputs.files.append(FileRec(rid, sha, path, status, **fields))

    def manifest(mid, rid, path, kind, ecosystem, *names) -> None:
        inputs.manifests.append(ManifestRec(mid, rid, path, kind, "parsed", _sha(rid)))
        inputs.dependencies.extend(DepRec(mid, rid, ecosystem, n) for n in names)

    # A web service with a front end, and every reason not to count a change.
    repo(1, "me/service")
    manifest(
        10, 1, "requirements.txt", "requirements", "pypi",
        "fastapi", "sqlalchemy", "alembic", "pytest",
    )  # fmt: skip
    manifest(11, 1, "web/package.json", "npm", "npm", "react", "vite")
    commit(1, "a1", "Start the service", "app/api/root.py", parents=())
    commit(
        1, "a2", "Add users", "app/api/users.py", "app/models.py", "requirements.txt"
    )
    commit(1, "a3", "Add migration", "migrations/versions/0001_users.py")
    commit(1, "a4", "Test users", "tests/test_users.py", "web/src/App.tsx")
    commit(1, "a5", "Orders", "app/routers/orders.py", "backend/worker.py", "server.py")
    commit(
        1, "a6", "Move things",
        ("renamed", "app/api/people.py", {"previous_path": "app/api/users.py"}),
        ("renamed", "app/api/same.py",
         {"previous_path": "app/api/old.py", "additions": 0, "deletions": 0}),
        ("removed", "app/api/legacy.py", {}),
        ("added", "app/api/blob.py", {"is_binary": True}),
        "node_modules/x/index.js",
    )  # fmt: skip
    commit(1, "a7", "Merge", "app/api/users.py", parents=(_sha("a6"), _sha("b9")))
    commit(1, "a8", "Someone else's", "app/api/admin.py", author=OTHER)
    commit(1, "a9", "Unknown author", "app/api/admin.py", author=None)

    # Trained models: described, undescribed, removed and generic paths.
    repo(2, "me/segmentation")
    manifest(20, 2, "requirements.txt", "requirements", "pypi", "torch", "scikit-learn")
    commit(2, "b1", "Add LSTM with early stopping", "train_lstm.py", "models/lstm.py")
    commit(2, "b2", "Tune learning rate and dropout", "train_cnn.py", "trainer.py")
    commit(2, "b3", "Report F1 score", "evaluate.py", "data/loader.py")
    commit(2, "b4", "Clean up", "predict.py", "notebooks/eda.ipynb")
    commit(2, "b5", "Add inference with softmax", "infer_old.py")
    commit(2, "b6", "Drop it", ("removed", "infer_old.py", {}))
    commit(2, "b7", "bump torch", "train_lstm.py", "requirements.txt")
    commit(2, "b8", "Train the CNN backbone", "train_first.py", parents=())

    # A pretrained model behind a web API, without a training library.
    repo(3, "me/captioner")
    manifest(30, 3, "pyproject.toml", "pyproject", "pypi", "transformers", "flask")
    commit(3, "c1", "Add BERT classifier", "inference.py", "train.py")
    commit(3, "c2", "Fine-tune with a lower learning rate", "finetune.py")

    # Learning material, no manifest, no ML library, and a private repository.
    repo(4, "me/pytorch-tutorial")
    commit(4, "d1", "Train MNIST classifier for 5 epochs", "train.py")
    repo(5, "me/no-manifest")
    commit(5, "e1", "Add cross-validation and logits", "evaluate.py", "api/views.py")
    repo(6, "me/railway", is_private=True)
    manifest(60, 6, "package.json", "npm", "npm", "express", "prisma")
    commit(6, "f1", "Train timetable over epochs", "train_times.py", "routes/trains.js")

    # A fork that shares a commit with the service, and one of its own.
    repo(7, "me/service-fork", is_fork=True)
    manifest(70, 7, "requirements.txt", "requirements", "pypi", "fastapi")
    commit(7, "a2", "Add users", "app/api/users.py", "app/models.py", day=1)
    commit(7, "g1", "Fork only", "app/api/extra.py")
    repo(8, "me/segmentation-fork", is_fork=True)
    manifest(80, 8, "requirements.txt", "requirements", "pypi", "torch")
    commit(8, "b2", "Tune learning rate and dropout", "train_cnn.py", "trainer.py")

    def pull(rid, number, *heads, mine=True, merged=True) -> None:
        at = T0 + timedelta(days=number)
        inputs.pulls.append(
            PullRec(
                rid, number, f"Pull {number}", mine, "closed" if merged else "open",
                at, at if merged else None, tuple(_sha(h) for h in heads),
                "me" if mine else "someone",
            )
        )  # fmt: skip

    pull(1, 1, "a3")
    pull(1, 2, "nothing stored", merged=False)
    pull(2, 3, "b2")
    pull(1, 4, "a8", mine=False)
    inputs.reviews.append(
        ReviewRec(1, 4, 900, "APPROVED", T0 + timedelta(days=5), "Pull 4", "someone")
    )
    return inputs, messages


def _records(inputs: Inputs) -> Records:
    streams = ("commits", "changed_files", "pulls", "reviews", "manifests")
    sync = {
        "state": "succeeded",
        "job_id": "job",
        "created_at": T0,
        "finished_at": T0,
        "deep_incomplete": False,
        "paused_reason": None,
        "provisional": False,
    }
    coverage = [
        {
            "repository": r.full_name,
            "selection_status": "selected",
            "coverage_state": "synced",
            **{stream: {"status": "ok"} for stream in streams},
        }
        for r in inputs.repositories
    ]
    caveats = [{"stream": "pulls", "repository": "me/service", "issue": "capped"}]
    return Records("me", 365, inputs, sync, coverage, caveats)


def responses() -> dict[str, str]:
    """Baseline name -> the body its endpoint would send for these records."""
    empty = Inputs(ME)
    found = {}
    for suffix, (inputs, messages) in {
        "portfolio": portfolio(),
        "empty": (empty, {}),
    }.items():
        for name, module, model, args in (
            ("backend", backend_assessment, BackendAssessmentResponse, (inputs,)),
            ("ml", ml_assessment, MlAssessmentResponse, (inputs, messages)),
        ):
            body = assessment_response(
                _records(inputs),
                module.assess(*args),
                rules_version=module.RULES_VERSION,
                limitations=module.LIMITATIONS,
            )
            text = model.model_validate(body).model_dump_json(indent=1)
            found[f"{name}_{suffix}"] = text + "\n"
    return found


if __name__ == "__main__":
    for name, text in responses().items():
        (BASELINES / f"{name}.json").write_text(text, encoding="utf-8", newline="\n")
