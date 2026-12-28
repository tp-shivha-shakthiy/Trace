"""Both assessments still answer exactly as they did before M2.10."""

import json

import pytest
from tests import assessment_baseline

RESPONSES = assessment_baseline.responses()


@pytest.mark.parametrize("name", sorted(RESPONSES))
def test_response_is_identical_to_the_baseline(name):
    path = assessment_baseline.BASELINES / f"{name}.json"
    assert RESPONSES[name] == path.read_text(encoding="utf-8")


def test_the_baseline_records_reach_most_rules():
    """A baseline that credits or excludes nothing would protect nothing."""
    backend = json.loads(RESPONSES["backend_portfolio"])
    ml = json.loads(RESPONSES["ml_portfolio"])
    strengths = {
        body["rules_version"]: {s["strength"] for s in body["signals"]}
        for body in (backend, ml)
    }
    assert strengths[ml["rules_version"]] >= {"moderate", "limited"}
    assert len(strengths[backend["rules_version"]] - {None}) >= 2
    assert set(backend["excluded_by_reason"]) >= {
        "author_mismatch",
        "author_unverified",
        "binary_file",
        "merge_commit",
        "parent_metadata_uncertain",
        "removed_file",
        "rename_only",
    }
    assert set(ml["excluded_by_reason"]) >= {
        "learning_material",
        "no_ml_dependency",
        "not_described_as_ml",
        "parent_metadata_uncertain",
        "removed_later",
    }
    for body in (backend, ml):
        assert body["unclassified"] and body["technologies"] and body["evidence"]
        assert any(e["shared_sha_repositories"] for e in body["evidence"])
