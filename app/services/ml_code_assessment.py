"""M2.10 Applied ML evidence assessment with code signals (experimental).

Used instead of ``ml_assessment`` only while ``CODE_SIGNALS_ENABLED`` is true.
It adds a second kind of evidence to the first:

* **metadata**: the rules of ``ml_assessment``, unchanged, with their ratings;
* **code**: what the scanner found in the lines the developer added to a file
  (``commit_file_signals``). It gives ``limited`` and never more.

A category's strength is the higher of the two, so code evidence can only add.
Finding no code signal never counts against a file: the scanner misses real
work, and most stored commits may never have been scanned.

Codes are joined per file, over the developer's own counted commits and their
own renames. They say what the added lines appear to use, not that the code
ran, works or is original, and not what the file contains today.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import cache
from itertools import groupby
from typing import Any, NamedTuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    HEAD_MOVED,
    Commit,
    CommitFile,
    CommitFileSignals,
    Developer,
    RepositorySyncState,
)
from app.services import ml_assessment as ml
from app.services.assessment.attribution import (
    SharedCommits,
    commit_exclusion,
    file_exclusion,
)
from app.services.assessment.engine import (
    Candidate,
    CategoryWork,
    Entry,
    Gated,
    PathClass,
    SignalText,
    assess_domain,
)
from app.services.assessment.loader import Records, assessment_response, load_records
from app.services.assessment.records import CommitRec, FileRec, Inputs, _md5
from app.services.deep.code_signals import (
    EXTRACTOR_VERSION,
    STATUS_BUDGET,
    STATUS_EXTRACTED,
    STATUS_FAILED,
    STATUS_INCOMPLETE,
    STATUS_NO_PATCH,
    STATUS_OVERSIZED,
    eligible,
)
from app.services.ml_assessment import (
    DATA,
    EVALUATION,
    INFERENCE,
    MODELLING,
    STRENGTH_INSUFFICIENT,
    STRENGTH_LIMITED,
    STRENGTH_MODERATE,
    TRAINING,
    Messages,
)

RULES_VERSION = "m2.10-ml-1"
STREAM = "code_signals"

BASIS_CODE = "code"
BASIS_METADATA = "metadata"

# What a file looked like when its repository was last compared.
STATE_UNKNOWN = "unknown"
STATE_RENAMED = "renamed_by_you"

LEARNING_CAP = 100
EMPTY_BLOB_SHA = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"

FileKey = tuple[int, str, str]  # repository, commit SHA, path


class SignalRec(NamedTuple):
    """One stored scan of one commit's change to one file."""

    extractor_version: int
    status: str
    codes: tuple[str, ...]
    blob_sha: str | None
    head_state: str | None


class HeadCheck(NamedTuple):
    """The default-branch commit that ``head_state`` was compared with."""

    sha: str
    checked_at: datetime


@dataclass(frozen=True)
class Signals:
    files: Mapping[FileKey, SignalRec] = field(default_factory=dict)
    # Only repositories whose comparison still holds.
    checks: Mapping[int, HeadCheck] = field(default_factory=dict)


# --------------------------------------------------------- codes -> categories


def _imports(names: str) -> frozenset[str]:
    return frozenset(f"i:{name}" for name in names.split())


# Libraries that define and train networks.
DEEP_LEARNING = _imports(
    "torch tensorflow keras jax flax lightning pytorch_lightning mlx paddle fastai "
    "tf_keras torch_geometric"
)
BOOSTING = _imports("xgboost lightgbm catboost")
ESTIMATORS = (
    BOOSTING
    | _imports("statsmodels")
    | frozenset(
        f"i:sklearn.{module}"
        for module in (
            "linear_model ensemble svm tree neighbors naive_bayes neural_network "
            "cluster discriminant_analysis gaussian_process pipeline mixture"
        ).split()
    )
)
HUGGING_FACE = _imports("transformers diffusers peft trl unsloth")
PRETRAINED = _imports(
    "onnxruntime openvino ultralytics whisper faster_whisper mlx_whisper whisperx "
    "vllm llama_cpp easyocr insightface mediapipe spacy sentence_transformers "
    "fastembed paddleocr deepface face_recognition tflite_runtime"
)
KERAS = _imports("tensorflow keras tf_keras")
REINFORCEMENT = _imports("stable_baselines3 sb3_contrib")
NUMPY = _imports("numpy")
PICKLES = _imports("joblib pickle")
# Imported by all kinds of software: no sign of ML by themselves.
GENERAL_IMPORTS = NUMPY | PICKLES


def classify(codes: Iterable[str]) -> dict[str, frozenset[str]]:
    """One file's codes -> its categories, each with the codes that show it.

    The rules of the M2.10 feasibility study, frozen before they were evaluated.
    Do not adjust them to the results: see docs/m2_10_code_signals.md.
    """
    present = frozenset(codes)
    found: dict[str, set[str]] = defaultdict(set)

    def rule(category: str, *needed: Iterable[str]) -> None:
        """The category holds if at least one code of every group is present."""
        groups = [present.intersection(group) for group in needed]
        if all(groups):
            found[category].update(*groups)

    rule(MODELLING, DEEP_LEARNING, ["layer"], ["cls_module", "sequential"])
    rule(MODELLING, DEEP_LEARNING, ["cls_module"], ["def_forward"])
    for category in (MODELLING, TRAINING):  # a network written from scratch
        rule(category, NUMPY, ["def_forward"], ["def_backward"])

    rule(TRAINING, DEEP_LEARNING, ["backward", "autograd", "opt_step"])
    rule(TRAINING, ESTIMATORS | DEEP_LEARNING, ["fit", "search_cv"])
    rule(TRAINING, ["train_call"], BOOSTING | {"yolo"})
    rule(TRAINING, ["train_call"], ["trainer"], HUGGING_FACE | DEEP_LEARNING)
    rule(TRAINING, ["learn_call"], REINFORCEMENT)
    rule(TRAINING, ["weight_update"], NUMPY | {"def_backward"})

    rule(EVALUATION, ["metric_call"])
    rule(EVALUATION, KERAS, ["evaluate_call"])
    rule(EVALUATION, ["val_call"], ["yolo"])
    rule(EVALUATION, DEEP_LEARNING, ["score_calc"], ["no_grad", "def_eval"])
    rule(EVALUATION, DEEP_LEARNING, ["def_eval"], ["no_grad"])

    rule(DATA, DEEP_LEARNING, ["cls_dataset", "dataloader", "tf_data"])
    rule(DATA, ["split", "sk_prep"])
    rule(DATA, ESTIMATORS, ["vectorizer"], ["fit"])
    rule(DATA, ["load_dataset"], ["map_call"])
    if TRAINING in found:
        rule(DATA, ["load_dataset"])
    else:  # code that trains a model also runs it
        rule(INFERENCE, ["ort_session", "hf_pipeline", "pretrained_obj"])
        rule(INFERENCE, ["transcribe"], PRETRAINED)
        rule(
            INFERENCE,
            HUGGING_FACE,
            ["from_pretrained"],
            ["generate", "no_grad", "predict"],
        )
        if "val_call" not in present:
            rule(INFERENCE, ["i:ultralytics"], ["yolo"])
        if EVALUATION not in found and not present & {
            "def_eval",
            "dataloader",
            "split",
            "cls_module",
        }:
            rule(
                INFERENCE,
                DEEP_LEARNING | BOOSTING | PICKLES,
                ["load_weights"],
                ["predict", "no_grad", "generate"],
            )
    return {category: frozenset(used) for category, used in found.items()}


# Calls that hardly any other software makes. ``predict``, ``fit``, ``map`` or
# ``generate`` are common elsewhere, so they are not reported on their own.
SPECIFIC_CALLS = {
    MODELLING: frozenset({"layer"}),
    TRAINING: frozenset({"backward", "opt_step", "autograd", "search_cv"}),
    EVALUATION: frozenset({"metric_call"}),
    DATA: frozenset({"dataloader", "split", "sk_prep", "vectorizer", "tf_data"}),
    INFERENCE: frozenset({"from_pretrained", "ort_session", "yolo", "pretrained_obj"}),
}

CODE_LABELS = {
    "autograd": "automatic differentiation",
    "backward": ".backward()",
    "cls_dataset": "a dataset class",
    "cls_module": "a model class",
    "dataloader": "DataLoader",
    "def_backward": "a backward function",
    "def_eval": "an evaluation function",
    "def_forward": "a forward function",
    "evaluate_call": ".evaluate()",
    "fit": ".fit()",
    "from_pretrained": ".from_pretrained()",
    "generate": ".generate()",
    "hf_pipeline": "a pretrained pipeline",
    "layer": "network layers",
    "learn_call": ".learn()",
    "load_dataset": "load_dataset()",
    "load_weights": "loading a saved model",
    "map_call": ".map()",
    "metric_call": "a model metric",
    "no_grad": "inference without gradients",
    "opt_step": "an optimizer step",
    "ort_session": "an inference session",
    "predict": ".predict()",
    "pretrained_obj": "a pretrained model object",
    "score_calc": "a score calculation",
    "search_cv": "a hyperparameter search",
    "sequential": "Sequential",
    "sk_prep": "an encoder, scaler or imputer",
    "split": "a data split",
    "tf_data": "image or sequence preparation",
    "train_call": ".train()",
    "trainer": "a Trainer",
    "transcribe": ".transcribe()",
    "val_call": ".val()",
    "vectorizer": "a text vectorizer",
    "weight_update": "a weight update",
    "yolo": "YOLO",
}


def _described(codes: Iterable[str]) -> str:
    """Codes in words: imports first."""
    ordered = sorted(codes, key=lambda c: (not c.startswith("i:"), c))
    return ", ".join(
        f"import of {c[2:]}" if c.startswith("i:") else CODE_LABELS[c] for c in ordered
    )


# ------------------------------------------------------------- files over time


@dataclass(eq=False)
class FileHistory:
    """The developer's stored changes to one file, followed through renames."""

    repository_id: int
    # The newest name the developer's commits gave it.
    path: str
    rows: list[FileRec] = field(default_factory=list)
    codes: set[str] = field(default_factory=set)
    # Removed, or overwritten by another file, by a stored commit.
    removed: bool = False
    # Contents after the newest stored change; None when not known.
    blob_sha: str | None = None
    # At least one counted change has no usable scan.
    partly_scanned: bool = False


def _oldest_first(commits: Iterable[CommitRec]) -> list[CommitRec]:
    """By date; commits of the same second (a rebase) with parents first."""
    result: list[CommitRec] = []
    by_date = sorted(commits, key=lambda c: (c.committed_at, c.sha))
    for _, together in groupby(by_date, key=lambda c: c.committed_at):
        same = {c.sha: c for c in together}
        entered: set[str] = set()
        done: set[str] = set()
        stack = list(reversed(same.values()))
        while stack:
            c = stack[-1]
            if c.sha not in entered:
                entered.add(c.sha)
                stack += [
                    same[p]
                    for p in c.parent_shas or ()
                    if p in same and p not in entered
                ]
                continue
            stack.pop()
            if c.sha not in done:
                done.add(c.sha)
                result.append(c)
    return result


def _usable(signal: SignalRec | None) -> bool:
    return (
        signal is not None
        and signal.status == STATUS_EXTRACTED
        and signal.extractor_version == EXTRACTOR_VERSION
    )


class _Files:
    """Every stored change of a Python file, grouped by the file it changed."""

    def __init__(self, inputs: Inputs, signals: Signals) -> None:
        self.signals = signals
        self.counted_commits = {
            (c.repository_id, c.sha)
            for c in inputs.commits
            if commit_exclusion(c, inputs.developer_github_id) is None
        }
        self.histories: list[FileHistory] = []
        self.of: dict[FileKey, FileHistory] = {}
        # The developer's own work, and the codes each such change added.
        self.counted: set[FileKey] = set()
        self.codes: dict[FileKey, frozenset[str]] = {}
        changes: dict[tuple[int, str], list[FileRec]] = defaultdict(list)
        for f in inputs.files:
            if f.path.endswith(".py") or (f.previous_path or "").endswith(".py"):
                changes[(f.repository_id, f.sha)].append(f)
        commits: dict[int, list[CommitRec]] = defaultdict(list)
        for c in inputs.commits:
            if (c.repository_id, c.sha) in changes:
                commits[c.repository_id].append(c)
        for repository_id, own in commits.items():
            current: dict[str, FileHistory] = {}
            for c in _oldest_first(own):
                self._apply(current, changes[(repository_id, c.sha)])

    def _apply(self, current: dict[str, FileHistory], files: list[FileRec]) -> None:
        """One commit's changes. Its renames happen at once (a swap of names)."""
        moved = [
            (f.path, current.pop(f.previous_path))
            for f in files
            if f.status == "renamed" and f.previous_path in current
        ]
        for path, history in moved:
            if path in current:
                current[path].removed = True
            history.path = path
            current[path] = history
        for f in files:
            if f.status == "removed":
                if f.path in current:
                    current.pop(f.path).removed = True
                continue
            history = current.get(f.path)
            if history is None:
                history = current[f.path] = FileHistory(f.repository_id, f.path)
                self.histories.append(history)
            self._add(history, f)

    def _add(self, history: FileHistory, f: FileRec) -> None:
        key = (f.repository_id, f.sha, f.path)
        self.of[key] = history
        history.rows.append(f)
        signal = self.signals.files.get(key)
        history.blob_sha = signal.blob_sha if signal is not None else None
        if not self._counts(f):
            return
        self.counted.add(key)
        if _usable(signal):
            if signal.codes:
                self.codes[key] = frozenset(signal.codes)
                history.codes.update(signal.codes)
        else:
            history.partly_scanned = True

    def _counts(self, f: FileRec) -> bool:
        """Whether this change is the developer's own work in a Python file."""
        return (
            (f.repository_id, f.sha) in self.counted_commits
            and file_exclusion(f) is None
            and eligible(f.path)
        )


# --------------------------------------------------------------- crediting

UNIMPORTED = "ml_call_without_import"
UNIMPORTED_DETAIL = (
    "The lines you added use {codes}, but none of your scanned changes to this "
    "file imports an ML library, so TRACE cannot tell whose function it is. It "
    "is not counted."
)
LEARNING_DETAIL = (
    "Learning material. Not evidence of independent or production engineering "
    "experience."
)


@dataclass
class _Found:
    """What the code of one file shows: category -> the codes that show it."""

    credited: dict[str, frozenset[str]] = field(default_factory=dict)
    # Matched, or clearly ML, but without the import that would settle it.
    unimported: dict[str, frozenset[str]] = field(default_factory=dict)


def judge(codes: Iterable[str]) -> _Found:
    """The categories of a file's codes, credited only with an ML import."""
    present = frozenset(codes)
    has_import = any(c.startswith("i:") and c not in GENERAL_IMPORTS for c in present)
    found = _Found()
    for category, used in classify(present).items():
        # A rule that names its library has the import among its codes.
        imported = has_import or any(c.startswith("i:") for c in used)
        (found.credited if imported else found.unimported)[category] = used
    if not has_import:
        for category, calls in SPECIFIC_CALLS.items():
            if category not in found.credited and present & calls:
                found.unimported.setdefault(category, present & calls)
    return found


class _Credit:
    """Metadata credits as ``ml_assessment`` gives them, and code credits."""

    def __init__(self, inputs: Inputs, messages: Messages, signals: Signals) -> None:
        self.metadata = ml._Credit(inputs, messages)
        # Paths recur in many commits. Kept for this assessment only.
        self.classify_path = cache(ml.classify_path)
        self.files = _Files(inputs, signals)
        self.repo_names = self.metadata.repo_names
        self.found: dict[FileHistory, _Found] = {}
        self.learning: dict[FileHistory, _Found] = {}
        for history in self.files.histories:
            if history.removed or not history.codes or not eligible(history.path):
                continue
            found = judge(history.codes)
            if self._is_learning(history):
                self.learning[history] = found
            else:
                self.found[history] = found
        self.identity = _identities(self.files.histories)
        # The credits, by file change and category.
        self.metadata_entries: set[tuple[FileKey, str]] = set()
        self.code_entries: dict[tuple[FileKey, str], frozenset[str]] = {}

    def _is_learning(self, history: FileHistory) -> bool:
        name = self.repo_names.get(history.repository_id, "").rpartition("/")[2]
        paths = {history.path, *(f.path for f in history.rows)}
        return bool(ml.LEARNING_RE.search(name)) or any(
            ml.LEARNING_RE.search(path.rpartition("/")[0]) for path in paths
        )

    def history(self, f: FileRec) -> FileHistory | None:
        return self.files.of.get((f.repository_id, f.sha, f.path))

    def counted_path(self, f: FileRec) -> str:
        """A file the developer renamed counts once, under its newest name."""
        history = self.history(f)
        return history.path if history is not None else f.path

    def classify_file(self, f: FileRec) -> PathClass:
        """The path's class, and the categories that this change's code shows."""
        base = self.classify_path(f.path)
        codes = self.files.codes.get(_key(f))
        if base.excluded_reason is not None or codes is None:
            return base
        found = self.found.get(self.files.of[_key(f)])
        if found is None:
            return base
        shown = {
            category
            for by_category in (found.credited, found.unimported)
            for category, used in by_category.items()
            if used & codes
        }
        return replace(base, categories=base.categories | shown) if shown else base

    def __call__(
        self,
        candidates: list[Candidate],
        scope_kinds: Callable[..., set[str]],
    ) -> tuple[list[Entry], list[Gated]]:
        by_path = [
            c._replace(path_class=path_class)
            for c in candidates
            if (path_class := self.classify_path(c.file.path)).categories
        ]
        entries, metadata_gated = self.metadata(by_path, scope_kinds)
        self.metadata_entries = {(_key(e.file), e.category) for e in entries}
        # (file, category) that count: no reason why they do not is listed.
        by_name = {(self.history(e.file), e.category) for e in entries}
        by_code: set[tuple[FileHistory | None, str]] = set()
        gated: list[Gated] = []
        for candidate in candidates:
            f, c, _, _ = candidate
            codes = self.files.codes.get(_key(f))
            if codes is None:
                continue
            history = self.files.of[_key(f)]
            found = self.found.get(history)
            if found is None:
                continue
            for category, used in found.credited.items():
                if not used & codes:
                    continue
                self.code_entries[(_key(f), category)] = used & codes
                by_code.add((history, category))
                if (_key(f), category) not in self.metadata_entries:
                    entries.append(Entry(category, f, c, supported=False))
            for category, used in found.unimported.items():
                if used & codes and (history, category) not in by_name:
                    detail = UNIMPORTED_DETAIL.format(codes=_described(used & codes))
                    gated.append(Gated(category, f, c, UNIMPORTED, detail))
        reported = {(_key(g.file), g.category) for g in gated}
        gated += [
            g
            for g in metadata_gated
            if (self.history(g.file), g.category) not in by_code
            and (_key(g.file), g.category) not in reported
        ]
        return entries, gated


def _key(f: FileRec) -> FileKey:
    return f.repository_id, f.sha, f.path


def _identities(histories: Iterable[FileHistory]) -> dict[FileHistory, object]:
    """What a file counts as in totals: identical contents count once.

    Two files are identical when GitHub gave the newest stored change of both
    the same hash. Evidence and ownership still list each of them.
    """
    return {
        h: h.blob_sha if h.blob_sha not in (None, EMPTY_BLOB_SHA) else h
        for h in histories
        if not h.removed
    }


# ------------------------------------------------------------ rating, words

NOT_SKILL = ml.NOT_SKILL
CANNOT_INFER = [
    "What the code does: only names of known ML imports, calls and constructs in "
    "the lines you added are stored, never the code. TRACE cannot tell whether it "
    "ran or works.",
    *ml.CANNOT_INFER[1:],
]
CODE_WHY = (
    "Limited: the lines you added to at least one file import an ML library and "
    "use it in a way that fits this work. Code evidence alone never gives more "
    "than limited."
)
STRENGTH_WHY = {
    STRENGTH_INSUFFICIENT: (
        "Neither the lines you added in scanned changes, nor a file's name, "
        "library and commit message together, show this work. Files that matched "
        "only partly are listed as excluded."
    ),
    STRENGTH_LIMITED: ml.STRENGTH_WHY[STRENGTH_LIMITED],
    STRENGTH_MODERATE: ml.STRENGTH_WHY[STRENGTH_MODERATE]
    + " This rating comes from metadata; code evidence neither raises nor lowers it.",
}


class _Words:
    """Rates and describes each category from its credits."""

    def __init__(self, credit: _Credit) -> None:
        self.credit = credit

    def by_metadata(self, entries: list[Entry]) -> list[Entry]:
        credited = self.credit.metadata_entries
        return [e for e in entries if (_key(e.file), e.category) in credited]

    def by_code(self, entries: list[Entry]) -> list[Entry]:
        credited = self.credit.code_entries
        return [e for e in entries if (_key(e.file), e.category) in credited]

    def files(self, entries: list[Entry]) -> set[object]:
        """The distinct files; identical ones once."""
        identity, history = self.credit.identity, self.credit.history
        return {
            identity.get(h, h) if (h := history(e.file)) is not None else _key(e.file)
            for e in entries
        }

    def category_signal(self, work: CategoryWork) -> SignalText:
        metadata = work._replace(
            entries=self.by_metadata(work.entries),
            counted=self.by_metadata(work.counted),
        )
        code = self.by_code(work.entries)
        # Exactly what ml_assessment gives; code can only lift "insufficient".
        strength = ml._rate(metadata)
        why = STRENGTH_WHY[strength]
        if strength == STRENGTH_INSUFFICIENT and code:
            strength, why = STRENGTH_LIMITED, CODE_WHY
        files = self.files(work.counted)
        paths = {
            (e.file.repository_id, self.credit.counted_path(e.file))
            for e in work.counted
        }
        commits = {e.file.sha for e in work.counted}
        repositories = {e.file.repository_id for e in work.counted}
        code_files = self.files(self.by_code(work.counted))
        metadata_files = self.files(metadata.counted)
        activity = ml.ACTIVITIES[work.category]
        return SignalText(
            title=f"Evidence suggesting {activity}",
            strength=strength,
            summary=(
                f"{len(files)} file(s) that suggest {activity}, changed in "
                f"{len(commits)} of your commits across {len(repositories)} "
                f"repository(ies): {len(code_files)} by the lines you added, "
                f"{len(metadata_files)} by name and commit message. Identical files "
                "and commits shared by forks count once. Whether the code works was "
                "not checked."
                if work.entries
                else f"No stored evidence suggests {activity}. That is not evidence "
                "that you have not done it: changes that were not scanned, and work "
                "the rules do not know, are missed."
            ),
            why=why + NOT_SKILL,
            metrics={
                "distinct_paths": len(paths),
                # Identical contents count once.
                "distinct_files": len(files),
                "code_files": len(code_files),
                "metadata_files": len(metadata_files),
                "distinct_commits": len(commits),
                "described_commits": len(
                    {e.file.sha for e in metadata.counted if e.supported}
                ),
                "repositories": len(repositories),
            },
            streams=("commits", "changed_files", "manifests", STREAM),
            cannot_infer=CANNOT_INFER,
        )


def _ownership_signal(repositories: int, any_work: bool) -> SignalText:
    return SignalText(
        title="Contribution ownership and attribution",
        summary=(
            f"Files that suggest ML work in {repositories} repository(ies), from "
            "your own commits only. A commit found in several repositories counts "
            "once."
            if any_work
            else "No stored evidence suggests ML work."
        ),
        why=(
            "Only commits GitHub attributes to your account are looked at. They "
            "show what you contributed, not who wrote the file as it is today."
        ),
        metrics={"repositories": repositories},
        streams=("commits", "changed_files", STREAM),
        cannot_infer=["Your share of a repository, or who designed it."],
    )


# ------------------------------------------------------------------ assess

# How a counted change of a Python file was scanned, in display order.
SCAN_STATUSES = (
    STATUS_EXTRACTED,
    STATUS_NO_PATCH,
    STATUS_INCOMPLETE,
    STATUS_OVERSIZED,
    STATUS_BUDGET,
    STATUS_FAILED,
)
OUTDATED = "outdated_version"
NOT_SCANNED = "not_scanned"


def _scan_coverage(
    inputs: Inputs, files: _Files, repo_names: Mapping[int, str]
) -> list[dict[str, Any]]:
    """Per repository: how many of the developer's Python changes were scanned."""
    counts: dict[int, dict[str, int]] = {}
    for f in inputs.files:
        if _key(f) not in files.counted:
            continue
        signal = files.signals.files.get(_key(f))
        if signal is None:
            status = NOT_SCANNED
        elif signal.extractor_version != EXTRACTOR_VERSION:
            status = OUTDATED
        else:
            status = signal.status
        by_status = counts.setdefault(
            f.repository_id, dict.fromkeys((*SCAN_STATUSES, OUTDATED, NOT_SCANNED), 0)
        )
        by_status[status] += 1
    rows = []
    for repository_id, by_status in counts.items():
        check = files.signals.checks.get(repository_id)
        rows.append(
            {
                "repository": repo_names.get(
                    repository_id, f"repository {repository_id}"
                ),
                "python_changes": sum(by_status.values()),
                "changes_by_status": by_status,
                "compared_with_sha": check.sha if check else None,
                "compared_at": check.checked_at if check else None,
            }
        )
    return sorted(rows, key=lambda r: r["repository"])


def _file_state(credit: _Credit, f: FileKey) -> dict[str, Any]:
    """The file when last compared, never "now"."""
    signal = credit.files.signals.files[f]
    check = credit.files.signals.checks.get(f[0])
    if check is None or signal.head_state is None:
        return {"state": STATE_UNKNOWN, "as_of_sha": None, "checked_at": None}
    state = signal.head_state
    if credit.files.of[f].path != f[2] and state != HEAD_MOVED:
        # The comparison looks for the old name, which says nothing any more.
        state = STATE_RENAMED
    return {"state": state, "as_of_sha": check.sha, "checked_at": check.checked_at}


def _learning_evidence(inputs: Inputs, credit: _Credit) -> list[dict[str, Any]]:
    """Code in learning material: listed, and never rated or counted."""
    if not credit.learning:
        return []
    repos = {r.id: r for r in inputs.repositories}

    def name(repository_id: int) -> str:
        return credit.repo_names.get(repository_id, f"repository {repository_id}")

    shared = SharedCommits(inputs.commits, repos, name)
    commits = {(c.repository_id, c.sha): c for c in inputs.commits}
    rows = []
    for history, found in credit.learning.items():
        used = frozenset().union(*found.credited.values())
        changes = [
            commits[(f.repository_id, f.sha)]
            for f in history.rows
            if used & credit.files.codes.get(_key(f), frozenset())
            and shared.counts_in(f.sha, f.repository_id)
        ]
        if not changes:
            continue
        last = max(changes, key=lambda c: (c.committed_at, c.sha))
        repository = name(history.repository_id)
        rows.append(
            {
                "id": f"learning:{history.repository_id}:{_md5(history.path)}",
                "repository": repository,
                "path": history.path,
                "categories": [c for c in ml.CATEGORIES if c in found.credited],
                "detail": LEARNING_DETAIL,
                "authored_commits": len({c.sha for c in changes}),
                "last_sha": last.sha,
                "last_changed_at": last.committed_at,
                "url": last.html_url
                or f"https://github.com/{repository}/commit/{last.sha}",
            }
        )
    return sorted(rows, key=lambda r: (-r["last_changed_at"].timestamp(), r["id"]))


def assess(inputs: Inputs, messages: Messages, signals: Signals) -> dict[str, Any]:
    """The ML assessment of one developer's records (pure, deterministic)."""
    credit = _Credit(inputs, messages, signals)
    words = _Words(credit)
    domain = replace(
        ml._domain(credit.metadata),
        credit=credit,
        classify_path=credit.classify_path,
        classify_file=credit.classify_file,
        counted_path=credit.counted_path,
        category_signal=words.category_signal,
        ownership_signal=_ownership_signal,
    )
    result = assess_domain(inputs, domain)
    for item in result["evidence"]:
        _explain(item, credit)
    learning = _learning_evidence(inputs, credit)
    return {
        **result,
        "learning_evidence": learning[:LEARNING_CAP],
        "learning_evidence_total": len(learning),
        "code_scan": _scan_coverage(inputs, credit.files, credit.repo_names),
    }


def _explain(item: dict[str, Any], credit: _Credit) -> None:
    """Say on which basis a file change counts, and what its code shows."""
    item.update(basis=[], file_state=None, partly_scanned=None)
    if item["type"] != "commit_file":
        return
    key = (item["repository_id"], item["sha"], item["path"])
    if any((key, category) in credit.metadata_entries for category in ml.CATEGORIES):
        item["basis"].append(BASIS_METADATA)
        terms = credit.metadata.credited_terms.get(item["id"])
        if terms:
            item["rules"].append(ml.MESSAGE_RULE)
            item["explanations"].append(
                f"Your commit message says: {', '.join(terms)}."
            )
    for category in ml.CATEGORIES:
        used = credit.code_entries.get((key, category))
        if used is None:
            continue
        item["rules"].append(f"code:{category}")
        item["explanations"].append(
            f"The lines you added contain {_described(used)}. With your other "
            f"scanned changes to this file, that suggests {ml.ACTIVITIES[category]}."
        )
        if BASIS_CODE not in item["basis"]:
            item["basis"].append(BASIS_CODE)
            item["file_state"] = _file_state(credit, key)
            item["partly_scanned"] = credit.files.of[key].partly_scanned


async def _load_signals(session: AsyncSession, developer: Developer) -> Signals:
    """The developer's stored signals, and which comparisons still hold.

    One statement, so that states and the commit they were compared with come
    from the same moment even while a sync is saving both.
    """
    state = RepositorySyncState
    rows = await session.execute(
        select(
            CommitFile.repository_id,
            Commit.sha,
            CommitFile.path,
            CommitFileSignals.extractor_version,
            CommitFileSignals.status,
            CommitFileSignals.codes,
            CommitFileSignals.blob_sha,
            CommitFileSignals.head_state,
            state.signals_head_sha,
            state.manifests_head_sha,
            state.signals_checked_at,
        )
        .join(CommitFile, CommitFile.id == CommitFileSignals.commit_file_id)
        .join(
            Commit,
            (Commit.id == CommitFile.commit_id)
            & (Commit.owner_id == CommitFile.owner_id),
        )
        .outerjoin(
            state,
            (state.owner_id == CommitFileSignals.owner_id)
            & (state.repository_id == CommitFileSignals.repository_id),
        )
        .where(
            CommitFileSignals.owner_id == developer.id,
            Commit.developer_id == developer.id,
        )
    )
    files: dict[FileKey, SignalRec] = {}
    checks: dict[int, HeadCheck] = {}
    for rid, sha, path, version, status, codes, blob, head, compared, seen, at in rows:
        files[(rid, sha, path)] = SignalRec(version, status, tuple(codes), blob, head)
        if at is not None and compared is not None and compared == seen:
            checks[rid] = HeadCheck(compared, at)
    return Signals(files, checks)


def _scan_caveats(coverage: list[dict[str, Any]]) -> list[dict[str, str]]:
    caveats = []
    for row in coverage:
        missing = row["python_changes"] - row["changes_by_status"][STATUS_EXTRACTED]
        if missing:
            caveats.append(
                {
                    "stream": STREAM,
                    "repository": row["repository"],
                    "issue": (
                        f"{missing} of your {row['python_changes']} Python file "
                        "change(s) have no usable code scan. That does not count "
                        "against you."
                    ),
                }
            )
    return caveats


def response(records: Records, result: dict[str, Any]) -> dict[str, Any]:
    caveats = [*records.caveats, *_scan_caveats(result["code_scan"])]
    return assessment_response(
        replace(records, caveats=caveats),
        result,
        rules_version=RULES_VERSION,
        limitations=LIMITATIONS,
    )


async def build_ml_code_assessment(
    session: AsyncSession, developer: Developer, *, history_days: int
) -> dict[str, Any]:
    """The Applied ML assessment of the signed-in developer, with code signals."""
    records = await load_records(session, developer, history_days=history_days)
    messages = await ml._load_messages(session, developer)
    signals = await _load_signals(session, developer)
    # Pure CPU work on plain records (no session), as in the other assessments.
    result = await asyncio.to_thread(assess, records.inputs, messages, signals)
    return response(records, result)


LIMITATIONS = [
    "Experimental: this describes stored records, not verified ML work. Do not use "
    "it to compare, rank or summarise developers.",
    "Only repositories you own and that GitHub showed to TRACE's sign-in "
    "(public repositories) are covered, and only default-branch commits GitHub "
    "attributes to your account within the sync window.",
    "Code and patches are never stored. Code evidence is a list of known ML "
    "imports, calls and constructs found in the lines you added to Python files.",
    "Only commits synced while code scanning was on have been scanned. Large, "
    "incomplete or skipped changes have not, and are never scanned again. A change "
    "without a scan, or without a finding, does not count against you.",
    "Code evidence says what you contributed, not who wrote the file as it is "
    "today, or that the code ran, works or is original. A squashed commit can "
    "include other people's work.",
    "Code evidence alone is at most limited. In one evaluation of public "
    "repositories, labelled by one person, it was seldom wrong but missed over a "
    "third of the work. Developers who do not own the repository were too few to "
    "judge.",
    "A higher rating can only come from file names, declared libraries and commit "
    "messages. A message can be wrong, and TRACE cannot check it.",
    "Learning material is listed separately and never rated. It is recognised by "
    "the name of its repository or directory only, so a retyped tutorial with "
    "another name looks like original work.",
    "Work in a repository's first commit is not counted: TRACE cannot tell a "
    "first commit from an incomplete record. Imports added there are missed too.",
    "Notebooks are listed but not read or counted. Deployment, and calls to "
    "hosted model APIs, are not assessed.",
    "Strength describes how well the records support a signal. It is not a "
    "skill or seniority rating.",
]
