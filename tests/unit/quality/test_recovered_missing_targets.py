"""Recovered null targets must receive an independent arbiter verdict."""

import json

import pytest

from tests.unit.quality.test_pr_review import FifoModels, prompt_map
from ydbdoc_review_ng.domain import ModelRole
from ydbdoc_review_ng.models import AttemptError, ModelCallResult
from ydbdoc_review_ng.quality import Verdict, review_pr

A = "docs/en/a.md"
B = "docs/en/b.md"
RECOVERED = "# Recovered A\n"
EXISTING = "# Existing B\n"
GREEN = json.dumps({"verdict": "GREEN", "findings": []})


def run_review(models, initial_a, published, validate=lambda files: None):
    return review_pr(
        models,
        critic_model="critic",
        arbiter_model="arbiter",
        source_files={"docs/ru/a.md": b"# Source A\n", "docs/ru/b.md": b"# Source B\n"},
        translated_files={A: initial_a, B: EXISTING.encode()},
        glossary_files={},
        validate_files=validate,
        on_successful_critic_chunk=lambda files: published.append(files),
    )


def arbiter_paths(models):
    return set().union(
        *[
            set(prompt_map(call, "translation-pr-files"))
            for call in models.calls
            if call.role is ModelRole.ARBITER
        ]
    )


@pytest.mark.parametrize("missing_initially", [False, True])
@pytest.mark.parametrize("arbiter_verdict", ["GREEN", "RED"])
def test_recovered_target_receives_independent_arbiter_verdict(missing_initially, arbiter_verdict):
    finding = {
        "target_path": A,
        "searchable_snippet": "Recovered A",
        "reason": "Recovery still changes the meaning.",
        "expected_correction": "Restore the source meaning.",
    }
    models = FifoModels(
        [
            json.dumps({"files": {A: RECOVERED}}),
            json.dumps({"files": {B: EXISTING}}),
            json.dumps(
                {
                    "verdict": arbiter_verdict,
                    "findings": [finding] if arbiter_verdict == "RED" else [],
                }
            ),
            GREEN,
        ]
    )
    published = []

    files, final = run_review(models, None if missing_initially else b"# Draft A\n", published)

    assert any(item.get(A) == RECOVERED.encode() for item in published)
    assert files == {A: RECOVERED.encode(), B: EXISTING.encode()}
    assert arbiter_paths(models) == {A, B}
    assert final.verdict is Verdict(arbiter_verdict)
    assert not models.responses
    if arbiter_verdict == "RED":
        assert len(final.findings) == 1
        assert final.findings[0].reason == finding["reason"]
    else:
        assert final.findings == ()


@pytest.mark.parametrize("failure", ["transport", "validation"])
def test_failed_recovery_keeps_missing_target_and_skips_arbiter_for_it(failure):
    correction = json.dumps({"files": {A: RECOVERED}})
    response = (
        ModelCallResult(None, AttemptError.TRANSPORT, ()) if failure == "transport" else correction
    )
    models = FifoModels([response, response, json.dumps({"files": {B: EXISTING}}), GREEN])
    published = []

    def validate(files):
        if failure == "validation" and A in files:
            raise ValueError("invalid recovered target")

    files, final = run_review(models, None, published, validate)

    assert files == {B: EXISTING.encode()}
    assert not any(A in item for item in published)
    assert arbiter_paths(models) == {B}
    assert final.verdict is Verdict.RED
    assert {item.target_path for item in final.findings} == {A}
    assert "отсутствует" in final.findings[0].reason
    assert not models.responses
