"""M2.10 ML rules with code signals: pure rules, no database."""

import json
import random
from dataclasses import replace
from datetime import timedelta

import pytest
from app.schemas import MlCodeAssessmentResponse
from app.services import ml_assessment as ml
from app.services import ml_code_assessment as code
from app.services.assessment.records import RepoRec
from app.services.deep.code_signals import (
    CODES,
    EXTRACTOR_VERSION,
    PatchedFile,
    extract_commit,
)
from app.services.ml_code_assessment import (
    CODE_LABELS,
    UNIMPORTED,
    HeadCheck,
    SignalRec,
    Signals,
    assess,
    classify,
    judge,
)
from tests import assessment_baseline
from tests.test_ml_assessment_rules import T0, TRAINING_WORK, _sha, records, strengths

TRAIN = ("backward", "i:torch", "opt_step")
VAGUE = "Update"  # describes nothing, so no metadata credit
CHECK = {1: HeadCheck("c" * 40, T0)}


def scanned(changes, *, checks=None, repo="me/project", deps=("torch",), **over):
    """(inputs, messages, signals) from ``[[(path or change, codes, extra)], ...]``.

    One inner list per commit. ``codes`` is a tuple of codes, a status that has
    none, or ``None`` for a file that was never scanned.
    """
    inputs, messages = records(
        [(VAGUE, *(change for change, *_ in commit)) for commit in changes],
        deps,
        repo=repo,
        **over,
    )
    files = {}
    for n, commit in enumerate(changes, start=1):
        for change, codes, *extra in commit:
            if codes is None:
                continue
            path = change if isinstance(change, str) else change[1]
            status, found = (
                (codes, ()) if isinstance(codes, str) else ("extracted", codes)
            )
            signal = SignalRec(EXTRACTOR_VERSION, status, found, None, None)
            files[(1, _sha(n), path)] = signal._replace(**(extra[0] if extra else {}))
    return inputs, messages, Signals(files, checks or {})


def signal(result, key="training"):
    return next(s for s in result["signals"] if s["key"] == key)


def evidence(result, path):
    return [e for e in result["evidence"] if e["path"] == path]


def changed(result):
    """Paths of the file changes that are evidence (not declared libraries)."""
    return {e["path"] for e in result["evidence"] if e["type"] == "commit_file"}


def listed(result, reason):
    return [e["path"] for e in result["excluded"] if e["reason"] == reason]


# ------------------------------------------------------------------ the rules


@pytest.mark.parametrize(
    ("codes", "categories"),
    [
        ("i:torch layer cls_module", {"modelling"}),
        ("i:torch cls_module def_forward", {"modelling"}),
        ("i:torch layer", set()),
        ("i:numpy def_forward def_backward", {"modelling", "training"}),
        ("i:torch backward", {"training"}),
        ("i:sklearn.svm fit", {"training"}),
        ("i:sklearn.preprocessing fit", set()),
        ("i:xgboost train_call", {"training"}),
        ("i:transformers trainer train_call", {"training"}),
        ("i:ultralytics yolo train_call", {"training"}),
        ("i:stable_baselines3 learn_call", {"training"}),
        ("i:sklearn.metrics metric_call", {"evaluation"}),
        ("i:keras evaluate_call", {"evaluation"}),
        ("i:torch evaluate_call", set()),
        ("i:torch def_eval no_grad", {"evaluation"}),
        ("i:torch dataloader", {"data_preparation"}),
        ("i:sklearn.model_selection split", {"data_preparation"}),
        ("i:datasets load_dataset", set()),
        ("i:datasets load_dataset map_call", {"data_preparation"}),
        ("i:transformers from_pretrained generate", {"inference"}),
        ("i:transformers from_pretrained", set()),
        ("i:onnxruntime ort_session", {"inference"}),
        ("i:joblib load_weights predict", {"inference"}),
        # Code that trains or evaluates also runs the model.
        ("i:torch load_weights no_grad backward", {"training"}),
        ("i:torch load_weights no_grad split", {"data_preparation"}),
        ("i:torch", set()),
        ("", set()),
    ],
)
def test_codes_give_categories(codes, categories):
    assert set(classify(codes.split())) == categories


def test_each_category_names_only_codes_that_are_present():
    rng = random.Random(3)
    for _ in range(3000):
        codes = set(rng.sample(sorted(CODES), rng.randint(0, 14)))
        for used in classify(codes).values():
            assert used and used <= codes


def test_every_code_a_rule_uses_can_be_described():
    used = {c for codes in classify(CODES).values() for c in codes}
    used |= {c for calls in code.SPECIFIC_CALLS.values() for c in calls}
    assert {c for c in used if not c.startswith("i:")} <= set(CODE_LABELS)
    assert set(CODE_LABELS) <= CODES


# ------------------------------------------------- ratings: only ever added to


def test_code_alone_is_limited_however_much_there_is():
    changes = [[(f"src/m{n}_{k}.py", TRAIN) for k in range(5)] for n in range(8)]
    result = assess(*scanned(changes))
    assert strengths(result) == {"training": "limited"}
    assert "never gives more than limited" in signal(result)["why"]
    assert signal(result)["metrics"]["code_files"] == 40


def test_a_moderate_metadata_rating_is_kept():
    inputs, messages = records(TRAINING_WORK)
    before = ml.assess(inputs, messages)
    files = {
        (f.repository_id, f.sha, f.path): SignalRec(
            EXTRACTOR_VERSION, "extracted", TRAIN, None, None
        )
        for f in inputs.files
    }
    after = assess(inputs, messages, Signals(files))
    assert strengths(before) == strengths(after) == {"training": "moderate"}
    # Both reasons on one item, which counts once.
    (item,) = evidence(after, "train_lstm.py")
    assert item["basis"] == ["metadata", "code"]
    assert item["rules"] == ["training:name", ml.MESSAGE_RULE, "code:training"]
    metrics = signal(after)["metrics"]
    assert (metrics["distinct_files"], metrics["code_files"]) == (3, 3)
    assert metrics["metadata_files"] == 3
    assert metrics["distinct_commits"] == 2


def test_strength_is_the_metadata_rating_or_limited_for_any_mix():
    """The cap, over random work: code adds ``limited`` and changes nothing else."""
    rng = random.Random(11)
    order = {"insufficient": 0, "limited": 1, "moderate": 2}
    paths = ["train.py", "trainer.py", "train_a.py", "evaluate.py", "a.py", "b/c.py"]
    seen = set()
    for _ in range(300):
        work = [
            (rng.choice(["Add LSTM epochs", VAGUE]), *rng.sample(paths, 3))
            for _ in range(rng.randint(1, 5))
        ]
        inputs, messages = records(work, rng.choice([("torch",), ("flask",), None]))
        files = {
            (1, f.sha, f.path): SignalRec(
                EXTRACTOR_VERSION,
                "extracted",
                tuple(rng.sample(sorted(CODES), rng.randint(0, 12))),
                rng.choice([None, "a" * 40]),
                None,
            )
            for f in inputs.files
            if rng.random() < 0.6
        }
        metadata = ml.assess(inputs, messages)
        both = assess(inputs, messages, Signals(files))
        for category in ml.CATEGORIES:
            by_code = any(f"code:{category}" in e["rules"] for e in both["evidence"])
            before = signal(metadata, category)["strength"]
            after = signal(both, category)["strength"]
            assert order[after] == max(order[before], int(by_code))
            seen.add((before, by_code))
    assert len(seen) == 6


def test_finding_nothing_does_not_remove_a_metadata_credit():
    inputs, messages = records(TRAINING_WORK)
    files = {
        (f.repository_id, f.sha, f.path): SignalRec(
            EXTRACTOR_VERSION, "extracted", (), None, None
        )
        for f in inputs.files
    }
    result = assess(inputs, messages, Signals(files))
    assert strengths(result) == {"training": "moderate"}
    assert {tuple(e["basis"]) for e in evidence(result, "trainer.py")} == {
        ("metadata",)
    }


def test_without_signals_the_metadata_results_are_the_same():
    inputs, messages = assessment_baseline.portfolio()
    before = ml.assess(inputs, messages)
    after = assess(inputs, messages, Signals())
    for key in ("technologies", "excluded", "excluded_total", "ownership"):
        assert after[key] == before[key]
    assert after["unclassified"] == before["unclassified"]
    assert [e["id"] for e in after["evidence"]] == [e["id"] for e in before["evidence"]]
    for old, new in zip(before["signals"], after["signals"], strict=True):
        assert new["strength"] == old["strength"]
        assert new["evidence_ids"] == old["evidence_ids"]


# ------------------------------------------------------- whose work, which file


def test_codes_are_joined_over_commits_and_only_contributing_ones_are_shown():
    result = assess(
        *scanned(
            [
                [("core.py", ("i:torch",))],
                [("core.py", ("map_call",))],
                [("core.py", ("backward",))],
            ]
        )
    )
    assert strengths(result) == {"training": "limited"}
    assert {e["sha"] for e in evidence(result, "core.py")} == {_sha(1), _sha(3)}
    assert signal(result)["metrics"]["distinct_files"] == 1
    (last, first) = evidence(result, "core.py")
    assert "contain .backward()." in last["explanations"][0]
    assert "contain import of torch." in first["explanations"][0]


def test_first_merge_and_other_peoples_commits_give_nothing():
    for parents, author in (((), 7), ((_sha(1), _sha(2)), 7), ((_sha(1),), 8)):
        inputs, messages, signals = scanned([[("core.py", TRAIN)]])
        inputs.commits[0] = replace(
            inputs.commits[0], parent_shas=parents, author_github_id=author
        )
        result = assess(inputs, messages, signals)
        assert strengths(result) == {} and changed(result) == set()


def test_an_import_in_the_first_commit_is_not_borrowed():
    inputs, messages, signals = scanned(
        [[("core.py", ("i:torch",))], [("core.py", ("backward",))]]
    )
    inputs.commits[0] = replace(inputs.commits[0], parent_shas=())
    result = assess(inputs, messages, signals)
    assert strengths(result) == {}
    assert listed(result, UNIMPORTED) == ["core.py"]


def test_a_renamed_file_counts_once_and_keeps_its_history():
    renamed = ("renamed", "new.py", "old.py")
    result = assess(*scanned([[("old.py", ("i:torch",))], [(renamed, ("backward",))]]))
    assert strengths(result) == {"training": "limited"}
    metrics = signal(result)["metrics"]
    assert (metrics["distinct_paths"], metrics["distinct_files"]) == (1, 1)
    assert metrics["distinct_commits"] == 2
    assert changed(result) == {"old.py", "new.py"}
    assert result["ownership"][0]["authored_paths"]["training"] == 1


def test_a_file_the_developer_removed_or_replaced_is_not_credited():
    removed = [[("core.py", TRAIN)], [(("removed", "core.py", None), None)]]
    assert strengths(assess(*scanned(removed))) == {}
    replaced = [
        [("core.py", TRAIN), ("plain.py", ())],
        [(("renamed", "core.py", "plain.py"), ())],
    ]
    assert strengths(assess(*scanned(replaced))) == {}


def test_two_files_that_swap_names_keep_their_own_codes():
    changes = [
        [("a.py", TRAIN), ("b.py", ("i:sklearn.metrics", "metric_call"))],
        [
            (("renamed", "a.py", "b.py"), ()),
            (("renamed", "b.py", "a.py"), ()),
        ],
        [(("removed", "b.py", None), None)],  # the one that trained
    ]
    assert strengths(assess(*scanned(changes))) == {"evaluation": "limited"}


def test_commits_of_the_same_second_follow_their_parents():
    """A rebase gives many commits one date; the removal came last."""
    for shift in (0, 1):
        inputs, messages, signals = scanned(
            [[(("removed", "core.py", None), None)], [("core.py", TRAIN)]]
        )
        first, second = inputs.commits
        inputs.commits = [
            replace(first, committed_at=T0, parent_shas=(second.sha,)),
            replace(second, committed_at=T0 + timedelta(seconds=shift)),
        ]
        credited = strengths(assess(inputs, messages, signals))
        assert credited == ({"training": "limited"} if shift else {})


def test_a_long_run_of_commits_in_one_second_is_ordered():
    inputs, _, _ = scanned([[("core.py", ())] for _ in range(3000)])
    chain = [
        replace(c, committed_at=T0, parent_shas=(_sha(n - 1),))
        for n, c in enumerate(inputs.commits, start=1)
    ]
    random.Random(1).shuffle(chain)
    assert [c.sha for c in code._oldest_first(chain)] == [
        _sha(n) for n in range(1, 3001)
    ]


def _copy_to_second_repository(inputs, messages, signals, *, new_history):
    inputs.repositories.append(RepoRec(2, "me/project-copy", is_fork=not new_history))
    files = dict(signals.files)
    for c in list(inputs.commits):
        sha = _sha(int(c.sha, 16) + 5000) if new_history else c.sha
        inputs.commits.append(replace(c, repository_id=2, sha=sha))
        messages[(2, sha)] = VAGUE
    for f in list(inputs.files):
        sha = _sha(int(f.sha, 16) + 5000) if new_history else f.sha
        inputs.files.append(replace(f, repository_id=2, sha=sha))
        files[(2, sha, f.path)] = signals.files[(1, f.sha, f.path)]
    return inputs, messages, Signals(files)


@pytest.mark.parametrize("new_history", [False, True])
def test_copied_repositories_count_once_and_stay_listed(new_history):
    blob = {"blob_sha": "b" * 40}
    result = assess(
        *_copy_to_second_repository(
            *scanned([[("core.py", TRAIN, blob)]]), new_history=new_history
        )
    )
    metrics = signal(result)["metrics"]
    assert metrics["distinct_files"] == metrics["code_files"] == 1
    # Each repository keeps its evidence and its place in the history.
    assert {e["repository"] for e in evidence(result, "core.py")} == {
        "me/project",
        "me/project-copy",
    }
    assert [r["repository"] for r in result["ownership"]] == [
        "me/project",
        "me/project-copy",
    ]


def test_identical_files_count_once_only_while_they_are_identical():
    same, other = {"blob_sha": "b" * 40}, {"blob_sha": "d" * 40}
    changes = [[("a/core.py", TRAIN, same), ("b/core.py", TRAIN, same)]]
    metrics = signal(assess(*scanned(changes)))["metrics"]
    assert (metrics["distinct_paths"], metrics["distinct_files"]) == (2, 1)
    changes.append([("b/core.py", (), other)])
    assert signal(assess(*scanned(changes)))["metrics"]["distinct_files"] == 2
    # Changed again without a scan: what it holds now is unknown.
    changes[-1] = [("b/core.py", None)]
    assert signal(assess(*scanned(changes)))["metrics"]["distinct_files"] == 2


# ---------------------------------------------------------- calls, no import


@pytest.mark.parametrize(
    ("codes", "credited", "reported"),
    [
        (("backward",), set(), {"training"}),
        (("i:numpy", "backward"), set(), {"training"}),
        (("split", "metric_call"), set(), {"data_preparation", "evaluation"}),
        (("weight_update", "def_backward"), set(), {"training"}),
        (("predict", "map_call", "fit", "generate", "encode"), set(), set()),
        (("i:pickle", "yolo"), set(), {"inference"}),
        (("i:sklearn.model_selection", "split"), {"data_preparation"}, set()),
        (("i:numpy", "def_forward", "def_backward"), {"modelling", "training"}, set()),
    ],
)
def test_code_is_credited_only_with_an_import(codes, credited, reported):
    found = judge(codes)
    assert set(found.credited) == credited
    assert set(found.unimported) == reported


def test_calls_without_an_import_are_reported_and_not_counted():
    result = assess(*scanned([[("core.py", ("backward", "predict"))]]))
    assert strengths(result) == {}
    assert result["has_implementation_evidence"] is False
    (item,) = result["excluded"]
    assert item["reason"] == UNIMPORTED
    assert "use .backward()," in item["detail"]


def test_a_metadata_credit_is_not_contradicted_by_a_missing_import():
    inputs, messages = records([("Add LSTM epochs", "train.py")])
    files = {
        (1, _sha(1), "train.py"): SignalRec(1, "extracted", ("backward",), None, None)
    }
    result = assess(inputs, messages, Signals(files))
    assert strengths(result) == {"training": "limited"}
    assert result["excluded"] == []


def test_a_credited_file_is_not_also_listed_as_excluded():
    result = assess(*scanned([[("train.py", TRAIN)], [("train.py", ())]]))
    assert strengths(result) == {"training": "limited"}
    assert result["excluded"] == []


# ------------------------------------------------------------ learning material


@pytest.mark.parametrize(
    ("repo", "path"),
    [("me/pytorch-tutorial", "core.py"), ("me/project", "homework/core.py")],
)
def test_learning_material_is_listed_apart(repo, path):
    result = assess(*scanned([[(path, TRAIN)]], repo=repo))
    assert strengths(result) == {} and changed(result) == set()
    assert result["ownership"] == []
    assert result["has_implementation_evidence"] is False
    (item,) = result["learning_evidence"]
    assert (item["path"], item["categories"]) == (path, ["training"])
    assert item["detail"] == code.LEARNING_DETAIL
    assert result["learning_evidence_total"] == 1


# ------------------------------------------------ missing, partial, outdated


@pytest.mark.parametrize(
    "status",
    ["no_patch", "incomplete_patch", "oversized", "budget_skipped", "failed", None],
)
def test_a_change_without_a_scan_is_counted_and_not_held_against_the_file(status):
    result = assess(*scanned([[("core.py", TRAIN)], [("core.py", status)]]))
    assert strengths(result) == {"training": "limited"}
    (item,) = evidence(result, "core.py")
    assert item["partly_scanned"] is True
    (row,) = result["code_scan"]
    assert row["python_changes"] == 2
    counts = {k: n for k, n in row["changes_by_status"].items() if n}
    assert counts == {"extracted": 1, status or "not_scanned": 1}
    (caveat,) = code._scan_caveats(result["code_scan"])
    assert caveat["issue"].startswith("1 of your 2 Python file change(s)")


def test_codes_of_another_extractor_version_are_not_used():
    old = {"extractor_version": EXTRACTOR_VERSION + 1}
    result = assess(
        *scanned([[("core.py", ("i:torch",), old)], [("core.py", ("backward",))]])
    )
    assert strengths(result) == {}
    assert result["code_scan"][0]["changes_by_status"]["outdated_version"] == 1


@pytest.mark.parametrize("state", ["same", "changed", "moved", "not_present"])
def test_the_state_of_the_file_is_dated_and_changes_no_rating(state):
    changes = [[("core.py", TRAIN, {"head_state": state})]]
    result = assess(*scanned(changes, checks=CHECK))
    assert strengths(result) == {"training": "limited"}
    (item,) = evidence(result, "core.py")
    assert item["file_state"] == {
        "state": state,
        "as_of_sha": "c" * 40,
        "checked_at": T0,
    }
    # Without a comparison that holds, nothing is said about it.
    (item,) = evidence(assess(*scanned(changes)), "core.py")
    assert item["file_state"]["state"] == "unknown"


def test_a_file_the_developer_renamed_is_not_called_missing():
    changes = [
        [("old.py", TRAIN, {"head_state": "not_present"})],
        [(("renamed", "new.py", "old.py"), ())],
    ]
    (item,) = evidence(assess(*scanned(changes, checks=CHECK)), "old.py")
    assert item["file_state"]["state"] == "renamed_by_you"


# ------------------------------------------------------------- the response


def test_the_response_has_its_own_model_and_no_source_text():
    source = "import torch\nzq_private_name = 1\nloss.backward()"
    patch = "@@\n" + "\n".join("+" + line for line in source.split("\n"))
    found = extract_commit([PatchedFile("core.py", patch, 3)])["core.py"]
    inputs, messages, signals = scanned([[("core.py", found.codes)]])
    messages[(1, _sha(1))] = "zq_private_message"
    records_ = assessment_baseline._records(inputs)
    body = code.response(records_, assess(inputs, messages, signals))
    text = MlCodeAssessmentResponse.model_validate(body).model_dump_json()
    assert json.loads(text)["rules_version"] == code.RULES_VERSION
    assert "zq_private" not in text
    assert "import of torch" in text
