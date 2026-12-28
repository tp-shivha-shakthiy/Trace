"""M2.9 Applied ML evidence assessment (deterministic rules).

Reads the same deep-sync records as the backend assessment, of the signed-in
developer's own partition, plus the messages of their commits. Nothing is
written and nothing new is synced.

A path, a directory name and a declared library are all things a railway
timetable or a web service can have too, so none of them is evidence here, not
even together. A file is credited only when all of these agree:

* its path follows a convention of ML code (``train_*.py``, ``losses/``);
* its nearest Python manifest declares a library that fits that work, or no
  manifest says anything about dependencies (then at most ``limited``);
* the developer described ML work ("epochs", "classifier") in the message of a
  commit that changed this very file;
* the developer's stored commits did not remove it later.

A message is the developer's own statement. TRACE stores no file contents, so
it cannot check one, nor tell original work from a retyped tutorial. For that
reason ``strong`` is never given: a second project makes the statement no more
verifiable. Notebooks are listed, not credited, and deployment is not assessed.
"""

from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any, NamedTuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Commit, Developer
from app.services import backend_assessment as backend
from app.services.assessment.engine import (
    LEVEL_AUTHORED_MANIFEST,
    LEVEL_OBSERVED,
    Candidate,
    CategoryWork,
    Domain,
    Entry,
    Gated,
    PathClass,
    PullCounts,
    SignalText,
    assess_domain,
)
from app.services.assessment.loader import assessment_response, load_records
from app.services.assessment.records import Inputs, ReviewRec, file_evidence_id
from app.services.assessment.scope import Scope, Technology, TechnologyIndex

RULES_VERSION = "m2.9-ml-2"

STRENGTH_MODERATE = "moderate"
STRENGTH_LIMITED = "limited"
STRENGTH_INSUFFICIENT = "insufficient"
MODERATE_MIN_PATHS = 3
MODERATE_MIN_COMMITS = 2

MODELLING = "modelling"
TRAINING = "training"
EVALUATION = "evaluation"
DATA = "data_preparation"
INFERENCE = "inference"
CATEGORIES = (MODELLING, TRAINING, EVALUATION, DATA, INFERENCE)

# (repository, SHA) -> the commit's message.
Messages = Mapping[tuple[int, str], str]


# ------------------------------------------------------------ path rules

# Checked in this order; the first match decides (train_evaluator.py trains).
NAME_RES = {
    TRAINING: re.compile(
        r"(^|[_-])(train|trainer|training|finetune|finetuning|pretrain)([_-]|$)"
    ),
    EVALUATION: re.compile(
        r"(^|[_-])(eval|evaluate|evaluation|evaluator|cross_validation|ablation)"
        r"([_-]|$)"
    ),
    INFERENCE: re.compile(
        r"^(predict|predictor|infer|inference)([_-]|$)|[_-](inference|predictor)$"
    ),
}
# Names and directories that other kinds of software use as much as ML does.
GENERIC_NAME_RES = {
    MODELLING: re.compile(
        r"^(models?|networks?|nets?|layers|loss|losses|attention)$|_(model|net|loss)$"
    ),
    DATA: re.compile(
        r"(^|_)(dataset|datasets|dataloaders?|data_loaders?|preprocess|preprocessing"
        r"|feature_selection|feature_engineering|augmentations?)(_|$)"
    ),
}
GENERIC_DIRS = {
    MODELLING: frozenset({"models", "layers", "losses", "networks", "nets"}),
    EVALUATION: frozenset({"metrics"}),
    DATA: frozenset({"data", "datasets"}),
}
# Categories whose names can show that a project is an ML project at all.
ANCHOR_CATEGORIES = frozenset(NAME_RES)
SKIPPED_DIRS = frozenset({"test", "tests", "docs"})

RULE_EXPLANATIONS = {
    **{f"{c}:name": f"File name often used for {c} code." for c in NAME_RES},
    **{
        f"{c}:generic_name": (
            f"File name often used for {c.replace('_', ' ')} code, "
            "and by other software."
        )
        for c in GENERIC_NAME_RES
    },
    **{
        f"{c}:directory": (
            f"Directory often used for {c.replace('_', ' ')} code, "
            "and by other software."
        )
        for c in GENERIC_DIRS
    },
}
MESSAGE_RULE = "message:ml_terms"


def path_family(path: str) -> str | None:
    return "python" if path.endswith((".py", ".ipynb")) else None


def classify_path(path: str) -> PathClass:
    """At most one category, from the path alone."""
    family = path_family(path)
    nothing = PathClass(family, frozenset(), ())
    *directories, name = path.split("/")
    parents = {d.lower() for d in directories}
    if parents & backend.EXCLUDED_DIRS or name.endswith(backend.GENERATED_SUFFIXES):
        return replace(nothing, excluded_reason="vendored_or_generated")
    stem = name.removesuffix(".py").lower()
    if (
        not name.endswith(".py")
        or stem in ("__init__", "conftest")
        or stem.startswith("test_")
        or stem.endswith("_test")
        or parents & SKIPPED_DIRS
    ):
        return nothing
    for category, pattern in NAME_RES.items():
        if pattern.search(stem):
            return PathClass(family, frozenset({category}), (f"{category}:name",))
    found = [
        (category, "generic_name")
        for category, pattern in GENERIC_NAME_RES.items()
        if pattern.search(stem)
    ] or [
        (category, "directory")
        for category, names in GENERIC_DIRS.items()
        if directories and directories[-1].lower() in names
    ]
    if not found:
        return nothing
    category, rule = found[0]
    only = frozenset({category})
    return PathClass(
        family, only, (f"{category}:{rule}",), None, generic_categories=only
    )


# ---------------------------------------------------------- technologies

KIND_TRAINING = "ml_training_library"
# Loads pretrained models, and can also fine-tune them: which one a project
# does is not in its manifest.
KIND_PRETRAINED = "pretrained_model_library"
KIND_RUNTIME = "inference_runtime"


def _t(key: str, label: str, kind: str, *names: str) -> Technology:
    return Technology(
        key, label, kind, frozenset({"pypi", "conda"}), frozenset(names or (key,))
    )


TECHNOLOGIES = (
    _t("pytorch", "PyTorch", KIND_TRAINING, "torch", "pytorch"),
    _t("lightning", "Lightning", KIND_TRAINING, "lightning", "pytorch-lightning"),
    _t("tensorflow", "TensorFlow", KIND_TRAINING, "tensorflow", "tensorflow-cpu"),
    _t("keras", "Keras", KIND_TRAINING),
    _t("jax", "JAX", KIND_TRAINING, "jax", "flax"),
    _t("scikit-learn", "scikit-learn", KIND_TRAINING),
    _t("xgboost", "XGBoost", KIND_TRAINING),
    _t("lightgbm", "LightGBM", KIND_TRAINING),
    _t("catboost", "CatBoost", KIND_TRAINING),
    _t("transformers", "Hugging Face Transformers", KIND_PRETRAINED),
    _t("diffusers", "Hugging Face Diffusers", KIND_PRETRAINED),
    _t("sentence-transformers", "Sentence Transformers", KIND_PRETRAINED),
    _t("timm", "timm", KIND_PRETRAINED),
    _t("onnxruntime", "ONNX Runtime", KIND_RUNTIME, "onnxruntime", "onnxruntime-gpu"),
    _t("openvino", "OpenVINO", KIND_RUNTIME),
)
match_technology = TechnologyIndex(TECHNOLOGIES).match


# ------------------------------------------------------- commit messages

# Words with one common meaning in software. Deliberately absent: train, model,
# data, dataset, loss, accuracy, test, transformer, checkpoint, the names of
# general libraries (a version bump names those), and "ML" and "DL", which name a
# field or a product ("ML backend SDK" is a web server), not work.
_TRAINING_TERMS = (
    r"epochs|learning[ -]rate|optimi[sz]ers?|fine[ -]?tun(?:e|ed|ing)"
    r"|pre-?train(?:ed|ing)?|back-?prop(?:agation)?|cross[ -]entropy"
    r"|(?:training|validation|val) loss|loss function|over-?fit(?:ting)?"
    r"|hyper-?param(?:eter)?s?|early stopping|weight decay|batch size"
    r"|grad(?:ient)? (?:clipping|descent|accumulation|checkpointing)"
    r"|mixed precision|dropout|(?:per|each|every|training) epoch"
    r"|(?:multi-?)?gpus?|cuda|ddp|wandb|w&b|tensorboard"
)
_MODEL_TERMS = (
    r"neural net(?:work)?s?|(?:bi-?)?lstm|gru|cnn|rnn"
    r"|resnet\d*|u-?net|bert|gpt-?\d*|backbone|vision transformer|vocab(?:_| )size"
    r"|(?:self|cross|multi-?head)[ -]attention"
    r"|onnx|torchscript"
    r"|classifiers?|logits|softmax|random forest|logistic regression|xgboost"
    r"|k-?means|pca|imagenet|mnist|cifar-?\d*|confusion matrix|f1(?:[ -]score)?"
    r"|roc|auc|cross[ -]validation|(?<!type )inference"
)
TRAINING_TERMS_RE = re.compile(rf"\b(?:{_TRAINING_TERMS})\b", re.IGNORECASE)
MODEL_TERMS_RE = re.compile(rf"\b(?:{_MODEL_TERMS})\b", re.IGNORECASE)
# These messages describe something other than writing ML code.
NOT_ML_WORK_RE = re.compile(
    r"^\W*(?:\w+(?:\([^)]*\))?!?: *)?(?:bump|upgrade|pin)\b"
    r"|\b(?:tutorials?|coursework|homework)\b",
    re.IGNORECASE,
)
LEARNING_RE = re.compile(
    r"(?:^|[-_ /.])(?:tutorials?|courses?|coursework|homeworks?|assignments?"
    r"|exercises?|bootcamp|hands-?on)(?:$|[-_ /.\d])",
    re.IGNORECASE,
)


class MessageTerms(NamedTuple):
    training: tuple[str, ...]
    model: tuple[str, ...]


def message_terms(message: str) -> MessageTerms:
    """The ML terms in a commit message's subject line."""
    subject = message.strip().partition("\n")[0]
    if NOT_ML_WORK_RE.search(subject):
        return MessageTerms((), ())
    return MessageTerms(
        *(
            tuple(sorted({m.lower() for m in pattern.findall(subject)}))
            for pattern in (TRAINING_TERMS_RE, MODEL_TERMS_RE)
        )
    )


# --------------------------------------------------------------- crediting

REASONS = {
    "removed_later": (
        "Your stored commits removed or renamed this file later, so it is not "
        "part of the project's current ML work."
    ),
    "learning_material": (
        "The repository or directory is named as a course, tutorial or exercise. "
        "TRACE cannot tell your own work there from the material."
    ),
    "no_ml_dependency": (
        "Its nearest manifest declares dependencies, but no ML library that "
        "fits this kind of work."
    ),
    "not_described_as_ml": (
        "Only the path (and any declared library) suggests ML work: no message "
        "of your commits to this file describes any. Names like train_*.py and "
        "data/ are used by other software too."
    ),
    "ambiguous_path": (
        "The name is used by other software too, and the same project has no "
        "credited training, evaluation or inference file, or declares a database "
        "library."
    ),
}


# What a manifest needs to be built or run, which says nothing about what its
# code uses (a pyproject.toml beside a setup.py lists only these).
NOT_DEPENDENCIES = frozenset({"build", "requires-python", "engines"})


class _Credit:
    """Which candidates count, for one developer's records."""

    def __init__(self, inputs: Inputs, messages: Messages) -> None:
        self.repo_names = {r.id: r.full_name for r in inputs.repositories}
        self.terms = {key: message_terms(text) for key, text in messages.items()}
        # Manifest -> kinds of what it declares; absent when it declares nothing.
        self.kinds: dict[int, set[str]] = defaultdict(set)
        self.database: set[int] = set()
        for d in inputs.dependencies:
            if d.scope in NOT_DEPENDENCIES:
                continue
            tech = match_technology(d.ecosystem, d.name)
            self.kinds[d.manifest_id] |= {tech.kind} if tech else set()
            other = backend.match_technology(d.ecosystem, d.name)
            if other is not None and other.kind == backend.KIND_ORM:
                self.database.add(d.manifest_id)
        self.removed = _removed_paths(inputs)
        # Evidence id -> the words of the commit message that it was credited for.
        self.credited_terms: dict[str, tuple[str, ...]] = {}

    def __call__(
        self, candidates: list[Candidate], _scope_kinds: object
    ) -> tuple[list[Entry], list[Gated]]:
        by_path: dict[tuple[int, str], list[Candidate]] = defaultdict(list)
        for candidate in candidates:
            by_path[(candidate.file.repository_id, candidate.file.path)].append(
                candidate
            )
        reasons = {key: self.reason(found) for key, found in by_path.items()}
        # Projects with a credited file whose name is specific to ML.
        anchored = {
            _project(found[0])
            for key, found in by_path.items()
            if reasons[key] is None and not found[0].path_class.generic_categories
        }
        entries: list[Entry] = []
        gated: list[Gated] = []
        for key, found in by_path.items():
            first = found[0]
            (category,) = first.path_class.categories
            reason = reasons[key]
            if (
                reason is None
                and first.path_class.generic_categories
                and (
                    _project(first) not in anchored
                    or self.database.intersection(_manifests(first.scope))
                )
            ):
                reason = "ambiguous_path"
            for candidate in found:
                f, c, _, scope = candidate
                if reason is not None:
                    gated.append(Gated(category, f, c, reason, REASONS[reason]))
                    continue
                described = self.described(candidate)
                if described:
                    evidence_id = file_evidence_id(f.repository_id, f.sha, f.path)
                    self.credited_terms[evidence_id] = described
                supported = bool(described) and self.declared(scope) is not None
                entries.append(Entry(category, f, c, supported))
        return entries, gated

    def reason(self, found: list[Candidate]) -> str | None:
        """Why a path is not credited whatever else its project holds."""
        f, _, pclass, scope = found[0]
        (category,) = pclass.categories
        if (f.repository_id, f.path) in self.removed:
            return "removed_later"
        name = self.repo_names.get(f.repository_id, "").rpartition("/")[2]
        if LEARNING_RE.search(name) or LEARNING_RE.search(f.path.rpartition("/")[0]):
            return "learning_material"
        declared = self.declared(scope)
        if declared is not None and not (
            declared & {KIND_TRAINING, KIND_PRETRAINED}
            or (category == INFERENCE and KIND_RUNTIME in declared)
        ):
            return "no_ml_dependency"
        if not any(self.described(candidate) for candidate in found):
            return "not_described_as_ml"
        return None

    def declared(self, scope: Scope | None) -> set[str] | None:
        """Kinds of ML library declared; None when nothing at all is declared."""
        known = [self.kinds[m] for m in _manifests(scope) if m in self.kinds]
        return set().union(*known) if known else None

    def described(self, candidate: Candidate) -> tuple[str, ...]:
        """The words of this commit's message that describe work of this kind."""
        f, _, pclass, scope = candidate
        terms = self.terms.get((f.repository_id, f.sha))
        if terms is None:
            return ()
        declared = self.declared(scope)
        if (
            INFERENCE not in pclass.categories
            and declared is not None
            and KIND_TRAINING not in declared
        ):
            # Only a pretrained-model library: using such a model is not
            # training one, so the message has to say that it was trained.
            return terms.training
        return tuple(sorted({*terms.training, *terms.model}))


def _manifests(scope: Scope | None) -> tuple[int, ...]:
    return scope.manifest_ids if scope is not None else ()


def _project(candidate: Candidate) -> tuple[int, tuple[str, ...]]:
    scope = candidate.scope
    return candidate.file.repository_id, scope.directory if scope else ()


def _removed_paths(inputs: Inputs) -> set[tuple[int, str]]:
    """Paths whose newest stored change removed them or renamed them away.

    Merge commits count here: they can bring in someone else's removal. A
    removal in a commit that is not stored stays unknown.
    """
    dates = {(c.repository_id, c.sha): c.committed_at for c in inputs.commits}
    newest: dict[tuple[int, str], tuple[datetime, str, bool]] = {}
    for f in inputs.files:
        at = dates.get((f.repository_id, f.sha))
        if at is None:
            continue
        changes = [(f.path, f.status != "removed")]
        if f.status == "renamed" and f.previous_path:
            changes.append((f.previous_path, False))
        for path, present in changes:
            key = (f.repository_id, path)
            change = (at, f.sha, present)
            if key not in newest or change > newest[key]:
                newest[key] = change
    return {key for key, (_, _, present) in newest.items() if not present}


# ------------------------------------------------------------ rating, words

NOT_SKILL = (
    " Strength describes how well the stored records support the signal, not "
    "skill or seniority."
)
CANNOT_INFER = [
    "What the code does: file contents are not stored, so TRACE relies on your "
    "commit messages for it.",
    "Whether the work is original, follows a tutorial or was generated.",
    "Model quality, results, or whether a model was ever trained or deployed.",
]
# What a signal's metadata suggests; it is never verified against the code.
ACTIVITIES = {
    MODELLING: "model definition",
    TRAINING: "model training",
    EVALUATION: "model evaluation",
    DATA: "data preparation for ML",
    INFERENCE: "model inference",
}


def _rate(work: CategoryWork) -> str:
    """``moderate`` needs enough described, dependency-supported work in one place.

    Only commits counted in their canonical repository are looked at, so a copy
    of a repository adds nothing.
    """
    if not work.entries:
        return STRENGTH_INSUFFICIENT
    described: dict[int, set[str]] = defaultdict(set)
    paths: dict[int, set[str]] = defaultdict(set)
    first_touch: dict[tuple[int, str], tuple[datetime, str]] = {}
    for _, f, c, supported in work.counted:
        key = (f.repository_id, f.path)
        touch = (c.committed_at, f.sha)
        first_touch[key] = min(first_touch.get(key, touch), touch)
        if supported:
            paths[f.repository_id].add(f.path)
            described[f.repository_id].add(f.sha)
    for repository_id, found in paths.items():
        introduced_by = {first_touch[(repository_id, p)][1] for p in found}
        if (
            len(found) >= MODERATE_MIN_PATHS
            and len(introduced_by) >= MODERATE_MIN_COMMITS
            and len(described[repository_id]) >= MODERATE_MIN_COMMITS
        ):
            return STRENGTH_MODERATE
    return STRENGTH_LIMITED


STRENGTH_WHY = {
    STRENGTH_INSUFFICIENT: (
        "No file of yours has all of: a path used for this work, a fitting "
        "library in its manifest, and a commit message describing ML work. "
        "Files whose path matched but that lack the rest are listed as excluded."
    ),
    STRENGTH_LIMITED: (
        "Limited: at least one file whose path and commit message agree, but "
        f"not, in one repository, {MODERATE_MIN_PATHS}+ such files under a "
        f"manifest declaring a fitting library, introduced by "
        f"{MODERATE_MIN_COMMITS}+ commits and described in "
        f"{MODERATE_MIN_COMMITS}+."
    ),
    STRENGTH_MODERATE: (
        f"Moderate: in one repository, {MODERATE_MIN_PATHS}+ files whose path, "
        "declared library and commit message agree, introduced by "
        f"{MODERATE_MIN_COMMITS}+ commits and described in "
        f"{MODERATE_MIN_COMMITS}+. This is the highest level given: TRACE cannot "
        "verify a message against the code."
    ),
}


def _category_signal(work: CategoryWork) -> SignalText:
    strength = _rate(work)
    paths = {(e.file.repository_id, e.file.path) for e in work.counted}
    commits = {e.file.sha for e in work.counted}
    repositories = {e.file.repository_id for e in work.counted}
    activity = ACTIVITIES[work.category]
    return SignalText(
        title=f"Metadata suggesting {activity}",
        strength=strength,
        summary=(
            f"{len(paths)} file(s) whose names and commit messages suggest "
            f"{activity}, changed in {len(commits)} of your commits across "
            f"{len(repositories)} repository(ies) (commits shared by forks counted "
            "once). The code itself was not checked."
            if work.entries
            else f"No stored metadata suggests {activity}. That is not evidence that "
            "you have not done it: this check missed most labelled contributions in "
            "its evaluation."
        ),
        why=STRENGTH_WHY[strength] + NOT_SKILL,
        metrics={
            "distinct_paths": len(paths),
            "distinct_commits": len(commits),
            "described_commits": len({e.file.sha for e in work.counted if e.supported}),
            "repositories": len(repositories),
        },
        streams=("commits", "changed_files", "manifests"),
        cannot_infer=CANNOT_INFER,
    )


def _technology_signal(
    technologies: list[dict[str, Any]], metrics: dict[str, int]
) -> SignalText:
    parts = []
    for level, label in (
        (LEVEL_AUTHORED_MANIFEST, "in a manifest you edited"),
        (LEVEL_OBSERVED, "observed only"),
    ):
        names = [t["label"] for t in technologies if t["level"] == level]
        if names:
            parts.append(f"{label}: {', '.join(names)}")
    return SignalText(
        title="ML libraries",
        summary="; ".join(parts) + "."
        if parts
        else "No recognised ML libraries in the current manifests.",
        why=(
            "Libraries come from your repositories' current manifests. A declared "
            "library never counts as ML work by itself."
        ),
        metrics=metrics,
        streams=("manifests", "changed_files", "commits"),
        cannot_infer=[
            "Whether you used a declared library, or for training or inference."
        ],
    )


def _pull_signal(counts: PullCounts) -> SignalText:
    return SignalText(
        title="Pull requests and reviews",
        summary=(
            f"{counts.linked} authored pull request(s) contain credited ML "
            f"commits ({counts.merged_linked} merged), {counts.unlinked} with ML "
            f"relevance unknown, {counts.reviewed} review(s) you submitted."
        ),
        why=(
            "A pull request is linked only when TRACE can trace one of your "
            "credited commits to it. It never raises a strength."
        ),
        metrics={
            "authored_linked": counts.linked,
            "authored_merged_linked": counts.merged_linked,
            "authored_relevance_unknown": counts.unlinked,
            "reviews_submitted": counts.reviewed,
        },
        streams=("pulls", "reviews", "commits"),
        cannot_infer=["Which files a pull request changed, or what a review said."],
    )


def _pull_explanation(categories: list[str]) -> str:
    if categories:
        return (
            "You authored this pull request; it contains at least one of your "
            f"credited {', '.join(categories)} commits."
        )
    return (
        "You authored this pull request. ML relevance unknown: none of the "
        "commits TRACE can trace to it is credited."
    )


def _review_explanation(review: ReviewRec) -> str:
    return (
        f"You reviewed ({review.state}) a pull request by "
        f"{review.pull_author_login or 'another author'}. ML relevance unknown."
    )


def _ownership_signal(repositories: int, any_work: bool) -> SignalText:
    return SignalText(
        title="Contribution ownership and attribution",
        summary=(
            f"Files whose metadata suggests ML work in {repositories} "
            "repository(ies), from your own commits only. A commit found in several "
            "repositories counts once."
            if any_work
            else "No stored metadata suggests ML work."
        ),
        why="Only commits GitHub attributes to your account are looked at.",
        metrics={"repositories": repositories},
        streams=("commits", "changed_files"),
        cannot_infer=["Your share of a repository, or who designed it."],
    )


def _unclassified(
    path: str, _pclass: PathClass, _scope: Scope | None, _kinds: set[str]
) -> tuple[str, str] | None:
    return ("notebook_not_read", "notebook") if path.endswith(".ipynb") else None


def _domain(credit: _Credit) -> Domain:
    return Domain(
        categories=CATEGORIES,
        path_family=path_family,
        classify_path=classify_path,
        match_technology=match_technology,
        credit=credit,
        unclassified=_unclassified,
        unclassified_details={
            "notebook_not_read": (
                "A notebook you changed. TRACE does not store its cells or outputs, "
                "so it cannot say what the notebook does and does not count it."
            )
        },
        rule_explanations=RULE_EXPLANATIONS,
        category_signal=_category_signal,
        technology_signal=_technology_signal,
        pull_signal=_pull_signal,
        ownership_signal=_ownership_signal,
        pull_explanation=_pull_explanation,
        review_explanation=_review_explanation,
    )


# ------------------------------------------------------------------ assess


def assess(inputs: Inputs, messages: Messages) -> dict[str, Any]:
    """The ML assessment of one developer's records (pure, deterministic)."""
    credit = _Credit(inputs, messages)
    result = assess_domain(inputs, _domain(credit))
    for item in result["evidence"]:
        terms = credit.credited_terms.get(item["id"])
        if terms:
            item["rules"].append(MESSAGE_RULE)
            item["explanations"].append(
                f"Your commit message says: {', '.join(terms)}."
            )
    return result


async def _load_messages(session: AsyncSession, developer: Developer) -> Messages:
    rows = await session.execute(
        select(Commit.repository_id, Commit.sha, Commit.message).where(
            Commit.owner_id == developer.id, Commit.developer_id == developer.id
        )
    )
    return {(repository_id, sha): message for repository_id, sha, message in rows}


async def build_ml_assessment(
    session: AsyncSession, developer: Developer, *, history_days: int
) -> dict[str, Any]:
    """The Applied ML assessment of the signed-in developer's own records."""
    records = await load_records(session, developer, history_days=history_days)
    messages = await _load_messages(session, developer)
    # Pure CPU work on plain records (no session), as in the backend assessment.
    result = await asyncio.to_thread(assess, records.inputs, messages)
    return assessment_response(
        records, result, rules_version=RULES_VERSION, limitations=LIMITATIONS
    )


LIMITATIONS = [
    "Experimental: this describes metadata, not verified ML work. Do not use it to "
    "compare, rank or summarise developers.",
    "In one evaluation of 56 public repositories, labelled by one person, it "
    "detected 10 of 102 labelled owner-category contributions (9.8% recall). That "
    "result is about that evaluation, not ML work in general.",
    "Only repositories you own and that GitHub showed to TRACE's sign-in "
    "(public repositories) are covered, and only default-branch commits GitHub "
    "attributes to your account within the sync window.",
    "File contents and patches are never stored. Credit rests on the file's "
    "path, the declared library and the wording of your commit messages; a "
    "message can be wrong, and TRACE cannot check it.",
    "Genuine ML work with messages that name no ML term, or with file names no "
    "rule knows, is missed.",
    "A retyped tutorial or a copy with a new history looks like original work, "
    "unless its repository or directory name says so. For this reason no signal "
    "is rated strong.",
    "Without a manifest that lists dependencies (none, or only setup.py), a "
    "signal is at most limited.",
    "A library such as Transformers can run or fine-tune a model. Only your "
    "commit messages show which.",
    "Files that commits TRACE does not store removed still count.",
    "Work in a repository's first commit is not counted: TRACE cannot tell a "
    "first commit from an incomplete record.",
    "Notebooks are listed but not read or counted. Deployment, and calls to "
    "hosted model APIs, are not assessed.",
    "Strength describes how well the records support a signal. It is not a "
    "skill or seniority rating.",
]
