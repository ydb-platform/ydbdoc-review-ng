"""Bounded recovery keeps workspace guards and final validation mandatory."""

from importlib import resources

import pytest

from tests.support.tool_critic_scripts import finish_only, tool_result
from ydbdoc_review_ng.models import ModelCallResult
from ydbdoc_review_ng.models.types import AttemptError
from ydbdoc_review_ng.quality.tool_critic import run_tool_critic_chunk
from ydbdoc_review_ng.quality.workspace import (
    PATCH_ABSOLUTE_BYTE_CAP,
    PATCH_RELATIVE_RATIO,
    SMALL_FILE_BYTE_THRESHOLD,
)

TARGET = "docs/en/a.md"


def patch(text: str) -> ModelCallResult:
    return tool_result(("apply_patch", {"path": TARGET, "patch": text}))


def read(start: int, end: int) -> ModelCallResult:
    return tool_result(("read", {"path": TARGET, "start_line": start, "end_line": end}))


def run(turns, validate):
    calls = []
    script = iter(turns)

    def invoke(request):
        calls.append(request)
        return next(script)

    result = run_tool_critic_chunk(
        invoke,
        model="critic",
        source_path="docs/ru/a.md",
        target_path=TARGET,
        source_bytes=b"source",
        draft_bytes=None,
        glossary_files={},
        developer_prompt=(
            resources.files("ydbdoc_review_ng.quality")
            .joinpath("prompts/critic.txt")
            .read_text(encoding="utf-8")
        ),
        user_prompt="Recover the required article without unrelated changes.",
        validate_files=validate,
    )
    return result, calls


def test_non_final_retry_rebuilds_missing_target_in_small_patches_before_validation():
    validated = []
    result, calls = run(
        [
            patch("@@ -0,0 +1,1 @@\n+Discarded partial draft\n"),
            read(1, 1),
            ModelCallResult(None, AttemptError.NON_FINAL, ()),
            patch("@@ -0,0 +1,1 @@\n+# Complete\n"),
            read(1, 1),
            patch("@@ -1,1 +1,2 @@\n # Complete\n+Required body\n"),
            read(2, 2),
            finish_only(),
        ],
        validated.append,
    )
    assert result.ok
    assert result.reviewed_bytes == b"# Complete\nRequired body\n"
    assert validated == [{TARGET: result.reviewed_bytes}]
    retry_messages = calls[3].messages
    assert len(retry_messages) == 3
    guidance = retry_messages[1]["content"]
    assert "restarted" in guidance
    assert "smaller" in guidance
    assert "Discarded partial draft" not in str(retry_messages)
    assert all(call.max_output_tokens == 4096 for call in calls)
    description = next(
        tool["function"]["description"]
        for tool in calls[0].tools
        if tool["function"]["name"] == "apply_patch"
    )
    assert str(PATCH_ABSOLUTE_BYTE_CAP) in description
    assert f"{PATCH_RELATIVE_RATIO:.0%}" in description
    assert str(SMALL_FILE_BYTE_THRESHOLD) in description


def test_missing_recovery_cannot_bypass_final_validation():
    validated = []

    def reject(files):
        validated.append(files)
        raise ValueError("missing required dependency")

    session = [patch("@@ -0,0 +1,1 @@\n+Incomplete\n"), read(1, 1), finish_only()]
    result, calls = run([*session, *session], reject)
    assert not result.ok
    assert result.reviewed_bytes is None
    assert validated == [{TARGET: b"Incomplete\n"}] * 2
    assert len(calls) == 6
    # Validation failure does not receive provider truncation guidance.
    assert len(calls[3].messages) == 2


@pytest.mark.parametrize("skip_read", [True, False])
def test_recovery_keeps_patch_size_and_covering_read_guards(skip_read):
    validated = []
    if skip_read:
        session = [patch("@@ -0,0 +1,1 @@\n+Partial\n"), finish_only()]
    else:
        session = [
            patch("@@ -0,0 +1,1 @@\n+" + "x" * PATCH_ABSOLUTE_BYTE_CAP + "\n"),
            ModelCallResult(None, AttemptError.NON_FINAL, ()),
        ]
    result, calls = run([*session, *session], validated.append)
    if not skip_read:
        assert "oversized_patch" in str(calls[1].messages)
    assert not result.ok
    assert result.reviewed_bytes is None
    assert validated == []
