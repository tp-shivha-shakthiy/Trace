"""M2.9 Applied ML assessment rules (pure, no database).

Commit messages in the control cases are real subject lines of public
repositories (named in each case); dates, authors and SHAs are made up.
"""

import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from app.services.assessment.records import (
    CommitRec,
    DepRec,
    FileRec,
    Inputs,
    ManifestRec,
    RepoRec,
)
from app.services.ml_assessment import (
    CATEGORIES,
    LIMITATIONS,
    MESSAGE_RULE,
    assess,
    classify_path,
    message_terms,
)

T0 = datetime(2026, 6, 1, tzinfo=UTC)
ME = 7


def _sha(n) -> str:
    return f"{n:040x}"


def records(
    changes,
    deps=("torch",),
    *,
    repo="me/project",
    manifest="requirements.txt",
    scope="requirements",
    author=ME,
):
    """(inputs, messages) from ``[(message, path or (status, path, old)), ...]``.

    ``deps=None`` means that the repository has no manifest.
    """
    inputs = Inputs(ME, [RepoRec(1, repo)], [], [], [], [], [], [])
    messages = {}
    for n, (message, *files) in enumerate(changes, start=1):
        inputs.commits.append(
            CommitRec(1, _sha(n), T0 + timedelta(days=n), (_sha(n + 900),), author)
        )
        messages[(1, _sha(n))] = message
        for change in files:
            status, path, old = (
                change if isinstance(change, tuple) else ("modified", change, None)
            )
            inputs.files.append(
                FileRec(1, _sha(n), path, status, 9, 1, False, previous_path=old)
            )
    if deps is not None:
        kind = "pyproject" if manifest.endswith(".toml") else "requirements"
        inputs.manifests.append(ManifestRec(1, 1, manifest, kind, "parsed", _sha(1)))
        inputs.dependencies.extend(DepRec(1, 1, "pypi", d, scope) for d in deps)
    return inputs, messages


def strengths(result) -> dict[str, str]:
    """The categories that are not ``insufficient``."""
    return {
        s["key"]: s["strength"]
        for s in result["signals"]
        if s["key"] in CATEGORIES and s["strength"] != "insufficient"
    }


TRAINING_WORK = [
    ("Add LSTM with early stopping", "train_lstm.py"),
    ("Tune learning rate and dropout", "train_cnn.py", "trainer.py"),
]


# ------------------------------------------------------------ positive cases


def test_agreeing_path_library_and_messages_are_moderate():
    result = assess(*records(TRAINING_WORK))
    assert strengths(result) == {"training": "moderate"}
    training = next(s for s in result["signals"] if s["key"] == "training")
    assert training["metrics"] == {
        "distinct_paths": 3,
        "distinct_commits": 2,
        "described_commits": 2,
        "repositories": 1,
    }
    item = next(e for e in result["evidence"] if e["path"] == "train_lstm.py")
    assert item["rules"] == ["training:name", MESSAGE_RULE]
    assert item["explanations"][-1] == (
        "Your commit message says: early stopping, lstm."
    )


def test_every_category_can_be_credited():
    changes = [
        (
            "Train the CNN backbone with early stopping",
            "train.py",
            "evaluate.py",
            "predict.py",
            "models/encoder.py",
            "data/loader.py",
        )
    ]
    assert strengths(assess(*records(changes))) == dict.fromkeys(CATEGORIES, "limited")


def test_real_control_yolov5():
    """ultralytics/yolov5: real subjects, ML files and a declared torch."""
    changes = [
        ("W&B DDP fix (#2574)", "train.py", "utils/loss.py"),
        ("Fix2 `select_device()` for Multi-GPU (#6461)", "utils/dataloaders.py"),
        ("multi-gpu ckpt filesize bug fix #253", "train.py"),
    ]
    assert strengths(assess(*records(changes))) == {
        "modelling": "limited",
        "training": "limited",
        "data_preparation": "limited",
    }


# ------------------------------------------------------------ false positives


@pytest.mark.parametrize("deps", [("scikit-learn",), ("torch",), None])
def test_railway_scheduling_is_not_model_training(deps):
    changes = [
        ("Add train schedule import", "train.py", "train_schedule.py"),
        ("Fix platform for late trains", "train_station.py", "train_schedule.py"),
        ("Predict delays from the timetable", "predict_delay.py"),
        ("Improve model of the network", "models/station.py", "network.py"),
    ]
    result = assess(*records(changes, deps))
    assert strengths(result) == {}
    assert result["has_implementation_evidence"] is False
    assert "not_described_as_ml" in result["excluded_by_reason"]


def test_web_service_with_torch_and_data_directories():
    changes = [
        ("Load users from CSV", "data/loader.py", "data/users.py"),
        ("Add dataset endpoint", "datasets/api.py", "models/user.py"),
        # Even an ML word does not make generic paths ML files by themselves.
        ("Return classifier labels in the API", "data/labels.py", "models/label.py"),
    ]
    result = assess(*records(changes, ("fastapi", "torch")))
    assert strengths(result) == {}
    assert result["excluded_by_reason"]["ambiguous_path"] == 2


def test_database_models_are_not_ml_models():
    changes = [("Add classifier training pipeline", "train.py", "models/user.py")]
    result = assess(*records(changes, ("torch", "sqlalchemy")))
    assert strengths(result) == {"training": "limited"}
    assert result["excluded_by_reason"] == {"ambiguous_path": 1}


def test_real_control_ml_as_a_product_name():
    """HumanSignal/label-studio-ml-backend: "ML backend" is a web server."""
    changes = [
        ("Add ML backend SDK code from label-studio", "label_studio_ml/model.py"),
        ("Include model version control in simplest ML backend", "examples/model.py"),
        ("Add LLM interactive ML backend example", "examples/llm/model.py"),
    ]
    for deps in (None, ("torch",)):
        assert strengths(assess(*records(changes, deps))) == {}


def test_real_control_paperless_ngx():
    """paperless-ngx/paperless-ngx: Django with scikit-learn and torch."""
    changes = [
        ("Feature: OCR Templates (#14507)", "src/documents/models.py"),
        (
            "Enhancement: AI LLM chunk size and context window config",
            "src/ai/models.py",
        ),
        ("Chore: Lazy imports of the heavy AI modules (#12275)", "src/ai/models.py"),
    ]
    deps = ("django", "scikit-learn", "torch", "sentence-transformers")
    assert strengths(assess(*records(changes, deps))) == {}


@pytest.mark.parametrize(
    "message",
    [
        "Bump torch and optimizer libraries",
        "chore(deps): bump xgboost from 2 to 3",
        "Follow the LSTM tutorial",
        "Homework 3: logistic regression",
        "Fix type inference",
        "Convert epoch timestamps",
        "Improve accuracy of the data model tests",
        "Added DL train scripts",
        "Fix ML backend compatibility",
        "Launch full training pipeline",
    ],
)
def test_messages_that_do_not_describe_ml_work(message):
    terms = message_terms(message)
    assert not (terms.training or terms.model)


def test_only_the_subject_line_is_read():
    assert not any(message_terms("Fix typo\n\nAlso tune the learning rate"))


# ------------------------------------------------------------ missing manifests


def test_without_a_manifest_the_highest_level_is_limited():
    """karpathy/nanoGPT and minGPT have none."""
    result = assess(*records(TRAINING_WORK, None))
    assert strengths(result) == {"training": "limited"}


def test_a_manifest_with_only_build_requirements_declares_nothing():
    """recommenders: setup.py holds the dependencies, pyproject.toml does not."""
    result = assess(
        *records(
            TRAINING_WORK,
            ("setuptools", "wheel"),
            manifest="pyproject.toml",
            scope="build",
        )
    )
    assert strengths(result) == {"training": "limited"}


@pytest.mark.parametrize("deps", [("numpy", "pandas"), ("openai",), ("onnxruntime",)])
def test_a_manifest_without_a_fitting_library_gives_nothing(deps):
    result = assess(*records(TRAINING_WORK, deps))
    assert strengths(result) == {}
    assert result["excluded_by_reason"] == {"no_ml_dependency": 3}


# ------------------------------------------------------------ pretrained models


def test_pretrained_library_counts_for_inference():
    changes = [
        ("Run inference in batches", "predict.py", "inference.py"),
        ("Return classifier logits", "infer_batch.py"),
    ]
    assert strengths(assess(*records(changes, ("transformers",)))) == {
        "inference": "moderate"
    }
    assert strengths(assess(*records(changes, ("onnxruntime",)))) == {
        "inference": "moderate"
    }


def test_pretrained_library_counts_for_training_only_when_trained():
    used = [("Use BERT classifier", "train.py", "trainer.py", "evaluate.py")]
    tuned = [("Fine-tune BERT", "train.py"), ("Train for more epochs", "trainer.py")]
    assert strengths(assess(*records(used, ("transformers",)))) == {}
    assert strengths(assess(*records(tuned, ("transformers",)))) == {
        "training": "limited"
    }


# ------------------------------------------------------------ deleted files


def test_files_removed_later_do_not_count():
    changes = [*TRAINING_WORK, ("CleanUp", ("removed", "train_lstm.py", None))]
    result = assess(*records(changes))
    assert strengths(result) == {"training": "limited"}
    assert result["excluded_by_reason"]["removed_later"] == 1


def test_a_renamed_file_counts_under_its_new_name_only():
    changes = [
        ("Add LSTM", "train_lstm.py"),
        ("Tune LSTM", ("renamed", "train_rnn.py", "train_lstm.py")),
    ]
    result = assess(*records(changes))
    training = next(s for s in result["signals"] if s["key"] == "training")
    assert training["metrics"]["distinct_paths"] == 1
    assert result["excluded_by_reason"] == {"removed_later": 1}


def test_a_file_added_back_counts():
    changes = [
        ("Add LSTM", "train.py"),
        ("CleanUp", ("removed", "train.py", None)),
        ("Restore LSTM", ("added", "train.py", None)),
    ]
    assert strengths(assess(*records(changes))) == {"training": "limited"}


# ------------------------------------------------------------ tutorials, copies


@pytest.mark.parametrize(
    ("repo", "prefix"),
    [
        ("me/pytorch-tutorial", ""),
        ("me/ml-course", ""),
        ("me/project", "homework3/"),
        ("me/handson-ml", ""),
    ],
)
def test_named_learning_material_is_not_credited(repo, prefix):
    changes = [(m, *(prefix + f for f in files)) for m, *files in TRAINING_WORK]
    result = assess(*records(changes, repo=repo))
    assert strengths(result) == {}
    assert result["excluded_by_reason"] == {"learning_material": 3}


def test_a_bulk_import_is_at_most_limited():
    changes = [("Add LSTM and CNN training", "train_a.py", "train_b.py", "trainer.py")]
    assert strengths(assess(*records(changes))) == {"training": "limited"}


def test_editing_an_import_again_adds_nothing():
    files = ("train_a.py", "train_b.py", "trainer.py")
    changes = [("Initial commit", *files), ("Tune epochs", *files), ("Add GRU", *files)]
    assert strengths(assess(*records(changes))) == {"training": "limited"}


def test_a_copied_repository_adds_nothing():
    inputs, messages = records(TRAINING_WORK[:1])
    alone = assess(inputs, messages)
    inputs.repositories.append(RepoRec(2, "me/project-copy"))
    for rows in (inputs.commits, inputs.files):
        rows.extend([_moved(r) for r in list(rows)])
    messages |= {(2, sha): text for (_, sha), text in messages.items()}
    copied = assess(inputs, messages)
    assert strengths(copied) == strengths(alone)
    for before, after in zip(alone["signals"], copied["signals"], strict=True):
        if before["key"] in CATEGORIES:
            assert after["metrics"] == before["metrics"]


def _moved(record):
    return replace(record, repository_id=2)


def test_other_peoples_commits_are_not_credited():
    result = assess(*records(TRAINING_WORK, author=8))
    assert strengths(result) == {}
    assert result["excluded_by_reason"] == {"author_mismatch": 2}


# ------------------------------------------------------------ known limits


def test_known_limit_a_retyped_tutorial_looks_original():
    """Not detectable from metadata, which is why nothing is rated strong."""
    inputs, messages = records(TRAINING_WORK, repo="me/image-models")
    assert strengths(assess(inputs, messages)) == {"training": "moderate"}
    inputs.repositories.append(RepoRec(2, "me/text-models"))
    other, other_messages = records(TRAINING_WORK)
    shas = {_sha(n): _sha(n + 50) for n in (1, 2)}
    for name in ("commits", "files"):
        getattr(inputs, name).extend(
            replace(r, repository_id=2, sha=shas[r.sha]) for r in getattr(other, name)
        )
    inputs.manifests.append(replace(other.manifests[0], id=2, repository_id=2))
    inputs.dependencies.append(DepRec(2, 2, "pypi", "torch"))
    messages |= {(2, shas[sha]): text for (_, sha), text in other_messages.items()}
    assert strengths(assess(inputs, messages)) == {"training": "moderate"}
    assert any("tutorial" in text for text in LIMITATIONS)


def test_known_limit_an_ml_word_beside_a_misleading_name():
    """One commit mixing real ML work with a timetable file credits both."""
    changes = [("Add delay classifier", "train_timetable.py")]
    result = assess(*records(changes, ("scikit-learn",)))
    assert strengths(result) == {"training": "limited"}


# ------------------------------------------------------------ notebooks, paths


def test_notebooks_are_listed_and_never_credited():
    changes = [("Train LSTM for more epochs", "train.ipynb", "notebooks/eda.ipynb")]
    result = assess(*records(changes))
    assert strengths(result) == {}
    assert result["has_implementation_evidence"] is False
    assert result["unclassified_by_reason"] == {"notebook_not_read": 2}


def test_deployment_and_model_files_are_not_evidence():
    changes = [("Deploy LSTM on GPU", "Dockerfile", "model.pt", "serve.yaml")]
    assert strengths(assess(*records(changes))) == {}


@pytest.mark.parametrize(
    ("path", "category"),
    [
        ("src/train_xgboost.py", "training"),
        ("scripts/evaluate.py", "evaluation"),
        ("inference.py", "inference"),
        ("losses/build_loss.py", "modelling"),
        ("src/preprocessing.py", "data_preparation"),
        ("trainers_schedule.py", None),
        ("tests/test_train.py", None),
        ("docs/train.py", None),
        ("models/__init__.py", None),
        ("models/net.pt", None),
        ("app/constraint.py", None),
        ("venv/lib/train.py", None),
    ],
)
def test_path_conventions(path, category):
    expected = {category} if category else set()
    assert classify_path(path).categories == expected


def test_result_does_not_depend_on_input_order():
    inputs, messages = records(TRAINING_WORK)
    before = assess(inputs, messages)
    inputs.commits.reverse()
    inputs.files.reverse()
    assert assess(inputs, dict(reversed(messages.items()))) == before


def test_no_backend_wording_in_the_result():
    text = str(assess(*records(TRAINING_WORK))).lower()
    assert "backend" not in text
    assert "persistence" not in text


def test_the_wording_claims_metadata_not_verified_work():
    result = assess(*records(TRAINING_WORK))
    signals = {s["key"]: s for s in result["signals"]}
    training = signals["training"]
    assert training["title"] == "Metadata suggesting model training"
    assert "names and commit messages suggest model training" in training["summary"]
    assert "The code itself was not checked." in training["summary"]
    assert "not evidence that you have not done it" in signals["inference"]["summary"]
    assert LIMITATIONS[0].startswith("Experimental")


def test_only_the_owner_route_uses_the_experimental_assessment():
    """Keeps it out of comparisons, rankings and aggregate summaries."""
    app_dir = Path(__file__).resolve().parents[1] / "app"
    users = {
        path.relative_to(app_dir).as_posix()
        for path in app_dir.rglob("*.py")
        if re.search(
            r"ml_(code_)?assessment|Ml(Code)?Assessment",
            path.read_text(encoding="utf-8"),
        )
    }
    assert users == {
        "api/routes_me.py",
        "schemas.py",
        "services/ml_assessment.py",
        "services/ml_code_assessment.py",
    }
