"""P1B: critic/arbiter production contracts vs REQUIREMENTS §4."""

from __future__ import annotations

import json
from typing import cast
from unittest.mock import MagicMock

from tests.support.scripted_models import ScriptedModels
from tests.support.tool_critic_scripts import finish_only, tool_result
from ydbdoc_review_ng.domain import ModelRole
from ydbdoc_review_ng.models import AttemptError, ModelCallResult, ModelRequest
from ydbdoc_review_ng.quality.delta_scope import PairDeltaScope
from ydbdoc_review_ng.quality.repair import review_pr
from ydbdoc_review_ng.quality.types import Verdict
from ydbdoc_review_ng.runtime import RecordedModels


class _Scripted(ScriptedModels):
    pass


def test_recorded_models_exposes_prepare_request_for_chunk_fits() -> None:
    """REQUIREMENTS §4: production packing must use real wire prepare_request (#2)."""
    models = RecordedModels(
        {"YANDEX_API_KEY": "secret", "YANDEX_FOLDER_ID": "folder"},
        cast(object, MagicMock()),
        cast(object, MagicMock()),
    )
    models.bind_job("job-1")
    request = ModelRequest(
        ModelRole.CRITIC,
        "deepseek-v4-flash",
        "x" * 100,
        {
            "type": "object",
            "properties": {"files": {"type": "object", "properties": {}, "required": []}},
            "required": ["files"],
            "additionalProperties": False,
        },
        None,
    )
    budget = models.prepare_request(request)
    assert budget.body  # wire body exists; ValueError would mean does-not-fit


def test_published_draft_reaches_arbiter_without_tool_critic() -> None:
    target = "docs/en/a.md"
    translated = {target: b"# Published translation\n"}
    models = _Scripted([json.dumps({"verdict": "GREEN", "findings": []})])

    corrected, final = review_pr(
        models,
        critic_model="critic",
        arbiter_model="arbiter",
        source_files={"docs/ru/a.md": "# Перевод\n".encode()},
        translated_files=translated,
        glossary_files={},
        validate_files=lambda files: None,
        use_tool_critic=False,
    )

    assert corrected == translated
    assert final.verdict is Verdict.GREEN
    assert [call.role for call in models.calls] == [ModelRole.ARBITER]
    assert "# Published translation" in models.calls[0].prompt


def test_critic_failure_retries_once_then_marks_unreviewed_red() -> None:
    """REQUIREMENTS §4.1: critic unavailable after retry → RED, not arbiter on raw dump."""
    source = {"docs/ru/a.md": b"# A\n"}
    translated = {"docs/en/a.md": b"# Draft\n"}
    models = _Scripted(
        [
            ModelCallResult(None, AttemptError.TRANSPORT, ()),
            ModelCallResult(None, AttemptError.TRANSPORT, ()),
            json.dumps({"verdict": "GREEN", "findings": []}),
        ]
    )

    corrected, final = review_pr(
        models,
        critic_model="critic",
        arbiter_model="arbiter",
        source_files=source,
        translated_files=translated,
        glossary_files={},
        validate_files=lambda files: None,
    )

    assert [call.role for call in models.calls] == [ModelRole.CRITIC, ModelRole.CRITIC]
    assert corrected == translated
    assert final.verdict is Verdict.RED
    assert final.findings
    assert final.findings[0].target_path == "docs/en/a.md"


def test_zero_text_pairs_still_invoke_critic_and_arbiter() -> None:
    """REQUIREMENTS §4.1: empty files object still calls critic + arbiter (#15)."""
    models = _Scripted(
        [
            json.dumps({"files": {}}),
            json.dumps({"verdict": "GREEN", "findings": []}),
        ]
    )

    corrected, final = review_pr(
        models,
        critic_model="critic",
        arbiter_model="arbiter",
        source_files={},
        translated_files={},
        glossary_files={},
        validate_files=lambda files: None,
    )

    assert [call.role for call in models.calls] == [ModelRole.CRITIC, ModelRole.ARBITER]
    assert corrected == {}
    assert final.verdict is Verdict.GREEN


def test_critic_non_final_marks_chunk_unreviewed_red() -> None:
    """REQUIREMENTS §4: critic NON_FINAL → unreviewed → RED, not arbiter GREEN."""
    source = {"docs/ru/a.md": b"# A\n"}
    translated = {"docs/en/a.md": b"# Draft\n"}
    models = _Scripted(
        [
            ModelCallResult(None, AttemptError.NON_FINAL, ()),
            ModelCallResult(None, AttemptError.NON_FINAL, ()),
        ]
    )

    corrected, final = review_pr(
        models,
        critic_model="critic",
        arbiter_model="arbiter",
        source_files=source,
        translated_files=translated,
        glossary_files={},
        validate_files=lambda files: None,
    )

    assert [call.role for call in models.calls] == [ModelRole.CRITIC, ModelRole.CRITIC]
    assert corrected == translated
    assert final.verdict is Verdict.RED
    assert final.findings
    assert final.findings[0].target_path == "docs/en/a.md"


def test_critic_protocol_failure_names_critic() -> None:
    source = {"docs/ru/a.md": b"# A\n"}
    translated = {"docs/en/a.md": b"# Draft\n"}
    models = _Scripted(["No tool calls.", "Still no tool calls."])

    corrected, final = review_pr(
        models,
        critic_model="critic",
        arbiter_model="arbiter",
        source_files=source,
        translated_files=translated,
        glossary_files={},
        validate_files=lambda files: None,
    )

    assert corrected == translated
    assert [call.role for call in models.calls] == [ModelRole.CRITIC, ModelRole.CRITIC]
    assert final.verdict is Verdict.RED
    assert len(final.findings) == 1
    assert final.findings[0].reason == "Проверка файла остановилась на этапе критика."


def test_critic_retry_explains_rejected_turn_and_reaches_arbiter(capsys) -> None:
    target = "docs/en/a.md"
    translated = {target: b"# Draft\n"}
    models = _Scripted(
        [
            tool_result(
                ("read", {"path": target, "start_line": 1, "end_line": 1}),
                ("finish", {}),
            ),
            finish_only(),
            json.dumps({"verdict": "GREEN", "findings": []}),
        ]
    )

    corrected, final = review_pr(
        models,
        critic_model="critic",
        arbiter_model="arbiter",
        source_files={"docs/ru/a.md": b"# A\n"},
        translated_files=translated,
        glossary_files={},
        validate_files=lambda files: None,
    )

    assert corrected == translated
    assert final.verdict is Verdict.GREEN
    assert [call.role for call in models.calls] == [
        ModelRole.CRITIC, ModelRole.CRITIC, ModelRole.ARBITER,
    ]
    retry = models.calls[1].messages
    assert retry is not None
    assert "finish tool call must be alone" in retry[0]["content"]
    assert '"code":"finish_not_alone"' in capsys.readouterr().err


def test_out_of_delta_patch_is_rolled_back_and_critic_continues_to_arbiter(capsys) -> None:
    source = "docs/ru/a.md"
    target = "docs/en/a.md"
    draft = b"# Existing heading\nDraft translation\n"
    models = _Scripted(
        [
            tool_result((
                "apply_patch",
                {"path": target, "patch": "@@ -1 +1 @@\n-# Existing heading\n+# New heading\n"},
            )),
            tool_result(("read", {"path": target, "start_line": 1, "end_line": 1})),
            tool_result((
                "apply_patch",
                {"path": target, "patch": "@@ -2 +2 @@\n-Draft translation\n+Correct translation\n"},
            )),
            tool_result(("read", {"path": target, "start_line": 2, "end_line": 2})),
            finish_only(),
            json.dumps({"verdict": "GREEN", "findings": []}),
        ]
    )

    corrected, final = review_pr(
        models,
        critic_model="critic",
        arbiter_model="arbiter",
        source_files={source: draft},
        translated_files={target: draft},
        glossary_files={},
        validate_files=lambda files: None,
        delta_scopes={target: PairDeltaScope("prose", source, target, (), (2,), True)},
    )

    assert corrected == {target: b"# Existing heading\nCorrect translation\n"}
    assert final.verdict is Verdict.GREEN
    assert [call.role for call in models.calls] == [ModelRole.CRITIC] * 5 + [ModelRole.ARBITER]
    after_rejection = models.calls[1].messages
    assert after_rejection is not None
    assert "patch outside PR delta" in after_rejection[-1]["content"]
    after_read = models.calls[2].messages
    assert after_read is not None
    assert after_read[-1]["content"] == "1|# Existing heading\n"
    assert '"code":"patch_outside_delta"' in capsys.readouterr().err


def test_arbiter_non_final_produces_unreviewed_red_report() -> None:
    """REQUIREMENTS §4: arbiter NON_FINAL → RED with unreviewed finding, not abort."""
    source = {"docs/ru/a.md": b"# A\n"}
    translated = {"docs/en/a.md": b"# Draft\n"}
    models = _Scripted(
        [
            json.dumps({"files": {"docs/en/a.md": "# Draft\n"}}),
            ModelCallResult(None, AttemptError.NON_FINAL, ()),
        ]
    )

    corrected, final = review_pr(
        models,
        critic_model="critic",
        arbiter_model="arbiter",
        source_files=source,
        translated_files=translated,
        glossary_files={},
        validate_files=lambda files: None,
    )

    assert [call.role for call in models.calls] == [ModelRole.CRITIC, ModelRole.ARBITER]
    assert final.verdict is Verdict.RED
    assert final.findings
    assert final.findings[0].target_path == "docs/en/a.md"


def test_single_arbiter_invalid_finding_produces_unreviewed_red_report() -> None:
    """A malformed locator cannot abort the only arbiter chunk without a QA verdict."""
    source = {"docs/ru/a.md": b"# A\n"}
    translated = {"docs/en/a.md": b"# Draft\n"}
    models = _Scripted(
        [
            json.dumps({"files": {"docs/en/a.md": "# Draft\n"}}),
            json.dumps(
                {
                    "verdict": "YELLOW",
                    "findings": [
                        {
                            "target_path": "docs/en/a.md",
                            "target_line": 1,
                            "searchable_snippet": "text absent from the target line",
                            "reason": "Осталась ошибка перевода.",
                            "expected_correction": "Исправить перевод по исходному тексту.",
                        }
                    ],
                }
            ),
        ]
    )

    corrected, final = review_pr(
        models,
        critic_model="critic",
        arbiter_model="arbiter",
        source_files=source,
        translated_files=translated,
        glossary_files={},
        validate_files=lambda files: None,
    )

    assert corrected == translated
    assert [call.role for call in models.calls] == [ModelRole.CRITIC, ModelRole.ARBITER]
    assert final.verdict is Verdict.RED
    assert len(final.findings) == 1
    assert final.findings[0].target_path == "docs/en/a.md"
    assert final.findings[0].target_line is None
    assert final.findings[0].searchable_snippet is None
    assert final.findings[0].reason == "Ответ арбитра не соответствует формату проверки."
    assert "Уменьш" not in final.findings[0].expected_correction


def test_single_arbiter_transport_failure_produces_unreviewed_red_report() -> None:
    """A transport failure cannot abort the only arbiter chunk without a QA verdict."""
    source = {"docs/ru/a.md": b"# A\n"}
    translated = {"docs/en/a.md": b"# Draft\n"}
    models = _Scripted(
        [
            json.dumps({"files": {"docs/en/a.md": "# Draft\n"}}),
            ModelCallResult(None, AttemptError.TRANSPORT, ()),
        ]
    )

    corrected, final = review_pr(
        models,
        critic_model="critic",
        arbiter_model="arbiter",
        source_files=source,
        translated_files=translated,
        glossary_files={},
        validate_files=lambda files: None,
    )

    assert corrected == translated
    assert [call.role for call in models.calls] == [ModelRole.CRITIC, ModelRole.ARBITER]
    assert final.verdict is Verdict.RED
    assert len(final.findings) == 1
    assert final.findings[0].target_path == "docs/en/a.md"
    assert final.findings[0].target_line is None
    assert final.findings[0].searchable_snippet is None
    assert final.findings[0].reason == "Файл не удалось проверить из-за сбоя модели или провайдера."
    assert "Уменьш" not in final.findings[0].expected_correction


def test_zero_text_arbiter_non_final_is_red_not_green() -> None:
    """REQUIREMENTS §4: resource-only NON_FINAL must not invent GREEN (#2)."""
    models = _Scripted(
        [
            json.dumps({"files": {}}),
            ModelCallResult(None, AttemptError.NON_FINAL, ()),
        ]
    )

    corrected, final = review_pr(
        models,
        critic_model="critic",
        arbiter_model="arbiter",
        source_files={},
        translated_files={},
        glossary_files={},
        validate_files=lambda files: None,
    )

    assert [call.role for call in models.calls] == [ModelRole.CRITIC, ModelRole.ARBITER]
    assert corrected == {}
    assert final.verdict is Verdict.RED
    assert final.findings


def test_zero_text_critic_non_final_is_red_not_green() -> None:
    """REQUIREMENTS §4: empty-pair critic NON_FINAL → RED, never arbiter GREEN."""
    models = _Scripted(
        [
            ModelCallResult(None, AttemptError.NON_FINAL, ()),
            ModelCallResult(None, AttemptError.NON_FINAL, ()),
        ]
    )

    corrected, final = review_pr(
        models,
        critic_model="critic",
        arbiter_model="arbiter",
        source_files={},
        translated_files={},
        glossary_files={},
        validate_files=lambda files: None,
    )

    assert [call.role for call in models.calls] == [ModelRole.CRITIC, ModelRole.CRITIC]
    assert final.verdict is Verdict.RED
    assert final.findings
