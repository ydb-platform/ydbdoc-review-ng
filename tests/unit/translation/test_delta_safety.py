import json

import pytest

from tests.unit.test_pair_classification import AFTER, BEFORE, fixture, response
from ydbdoc_review_ng.domain import RepoPath
from ydbdoc_review_ng.models.types import ModelCallResult
from ydbdoc_review_ng.pair_classification import classify_pairs
from ydbdoc_review_ng.translation.gates import check_publication_gates
from ydbdoc_review_ng.translation.partial import PartialUpdateError, translate_partial


def block_edit(request, containing, transform):
    evidence = json.loads(request.prompt.split("Evidence: ", 1)[1])
    block = next(block for block in evidence["target_blocks"] if containing in block["text"])
    return {"block_id": block["block_id"], "new": transform(block["text"])}


def translate(before, after, target, invoke):
    return translate_partial(
        before,
        after,
        target,
        source_locale="ru",
        target_path=RepoPath("en/page.md"),
        model="model",
        invoke=invoke,
    )


def test_code_only_fix_cannot_be_skipped_by_classifier():
    old = b"# H\n\n```yql\nSELECT 1;\n-- );\n```\n"
    new = old.replace(b"-- );", b"-- )")
    files, pair = fixture(old, new, old, old)
    decisions = classify_pairs(
        files, (pair,), BEFORE, AFTER, "model", lambda req: response("no_translation")
    )
    assert decisions[0].action == "ru_to_en"


def test_code_only_fix_is_copied_without_model():
    old = b"# H\n\n```yql\nSELECT 1;\n-- );\n```\n"
    new = old.replace(b"-- );", b"-- )")
    target = old.replace(b"# H", b"# Existing heading")
    actual = translate(old, new, target, lambda req: pytest.fail("code is not translated"))
    assert actual == target.replace(b"-- );", b"-- )")


def test_model_cannot_rewrite_code_when_translating_prose():
    old = b"# H\n\nOld.\n\n```yql\nSELECT 1;\n```\n"
    new = old.replace(b"Old.", b"New.")

    def corrupt(req):
        return ModelCallResult(
            json.dumps(
                {
                    "replacements": [
                        block_edit(req, "YDBDOC_OPAQUE_", lambda old: "```yql\nSELECT 999;\n```\n")
                    ]
                }
            ),
            None,
            (),
        )

    with pytest.raises(PartialUpdateError):
        translate(old, new, old, corrupt)


def test_lost_existing_html_anchor_blocks_publication():
    failures = check_publication_gates(
        b'# H\n<a id="ru-i-ru"></a>\n',
        source_locale="ru",
        target_path="en/page.md",
        previous_target=b'# H\n<a id="en-and-en"></a>\n',
    )
    assert any(f.code == "removed_target_anchor" for f in failures)


def test_prose_delta_keeps_existing_code_and_html_bytes():
    old = b'# H\n\nOld.\n\n```yql\nSELECT 1;\n```\n<a id="ru-i-ru"></a>\n'
    new = old.replace(b"Old.", b"New.")
    target = old.replace(b"ru-i-ru", b"en-and-en")

    def update(req):
        evidence = json.loads(req.prompt.split("Evidence: ", 1)[1])
        assert "SELECT 1;" not in evidence["current_target"]
        assert "<a id=" not in evidence["current_target"]
        return ModelCallResult(
            json.dumps(
                {"replacements": [block_edit(req, "Old.", lambda old: old.replace("Old.", "New."))]}
            ),
            None,
            (),
        )

    assert translate(old, new, target, update) == target.replace(b"Old.", b"New.")


def test_unilateral_runtime_does_not_retranslate_whole_article(monkeypatch):
    from dataclasses import replace

    from tests.unit.test_pair_runtime import runtime
    from ydbdoc_review_ng.translation import partial

    content, prep = runtime([("a.md", "ru_to_en", "fix")])
    prep = replace(
        prep,
        inventory=replace(
            prep.inventory, files=tuple(f for f in prep.inventory.files if "/ru/" in f.path.value)
        ),
    )
    plans = content.select_source(prep)
    monkeypatch.setattr(partial, "translate_partial", lambda *a, **k: b"# Title\n\nFixed.\n")
    _, result = content._translate_document(plans.documents[0])
    assert result.translated_markdown == "# Title\n\nFixed.\n"


def test_new_page_restores_code_from_source_not_model_text():
    from types import SimpleNamespace

    from tests.unit.test_runtime_content_translation import content_with, document_for

    source = b"# Original\n\n```yql\nSELECT 7;\n```\n"

    def invoke(request):
        body = request.prompt.split("=== SOURCE ===\n", 1)[1].split("=== END SOURCE ===", 1)[0]
        assert "SELECT 7;" not in body
        return ModelCallResult(body.replace("# Original", "# Translated"), None, ())

    _, result = content_with(SimpleNamespace(invoke=invoke))._translate_document(
        document_for(source, target=None)
    )
    assert result.translated_markdown == "# Translated\n\n```yql\nSELECT 7;\n```\n"


def test_arbiter_green_cannot_hide_missing_critic_review():
    from types import SimpleNamespace

    from ydbdoc_review_ng.domain import ModelRole
    from ydbdoc_review_ng.quality.repair import review_pr

    def invoke(request):
        if request.role is ModelRole.ARBITER:
            return ModelCallResult('{"verdict":"GREEN","findings":[]}', None, ())
        return ModelCallResult("not a completed review", None, ())

    _, result = review_pr(
        SimpleNamespace(invoke=invoke),
        critic_model="m",
        arbiter_model="m",
        source_files={"ru/a.md": b"New."},
        translated_files={"en/a.md": b"Old."},
        glossary_files={},
        validate_files=lambda files: None,
    )
    assert result.verdict.value == "RED"


def test_repeated_code_already_synchronized_is_not_deleted():
    from ydbdoc_review_ng.translation.protected_delta import synchronize_code

    before = b"# First\n```yql\nSELECT 1;\n```\n# Second\n```yql\nSELECT 1;\n```\n"
    after = before.replace(b"SELECT 1;", b"SELECT 2;", 1)
    actual, missing = synchronize_code(before, after, after)
    assert actual == after
    assert missing == ()


@pytest.mark.parametrize("changed_literal", [False, True])
def test_inserted_yql_example_with_translated_comments(changed_literal):
    from ydbdoc_review_ng.translation.protected_delta import ProtectedDelta

    before = b"# Syntax\n"
    block = (
        "```yql\n"
        'PRAGMA pq.Consumer = "consumer--test";\n'
        "SELECT Id FROM input_topic; -- или внешний топик\n"
        "```\n"
    ).encode()
    existing_block = block.replace("или внешний топик".encode(), b"or an external topic")
    if changed_literal:
        existing_block = existing_block.replace(b"consumer--test", b"consumer--different")
    target = b"# Syntax\n\n### Reading with a Consumer {#example-consumer}\n\n" + existing_block
    after = before + "\n### Чтение с указанием читателя {#example-consumer}\n\n".encode() + block

    protected = ProtectedDelta(before, after, target)

    if changed_literal:
        assert protected.missing == (block,)
    else:
        assert protected.missing == ()
        assert protected.restore(protected.masked_target) == target


def test_changed_absent_historical_signature_need_not_be_added():
    old = b"# Dict\n```yql\nDictKetType(DictType)->type\n```\n"
    new = old.replace(b"DictKetType", b"DictKeyType")
    target = b"# DictKeyType\nReturns the dictionary key type.\n"
    result = translate(
        old, new, target, lambda req: ModelCallResult('{"replacements":[]}', None, ())
    )
    assert result == target


@pytest.mark.parametrize("corruption", ["code", "anchor", "none"])
def test_critic_cannot_publish_corrupted_source_code_or_existing_anchor(corruption):
    from tests.support.scripted_models import ScriptedModels
    from ydbdoc_review_ng.quality.repair import review_pr

    draft = b'# H\n<a id="stable"></a>\n```sql\nSELECT 2;\n```\n'
    broken = draft
    if corruption == "code":
        broken = draft.replace(b"SELECT 2;", b"SELECT 999;")
    elif corruption == "anchor":
        broken = draft.replace(b'<a id="stable"></a>', b"")
    payload = json.dumps({"files": {"en/a.md": broken.decode()}})
    models = ScriptedModels(
        [payload, payload, '{"verdict":"GREEN","findings":[]}']
        if corruption != "none"
        else [payload, '{"verdict":"GREEN","findings":[]}']
    )
    published = []
    corrected, result = review_pr(
        models,
        critic_model="m",
        arbiter_model="m",
        source_files={"ru/a.md": draft},
        translated_files={"en/a.md": draft},
        glossary_files={},
        validate_files=lambda files: None,
        on_successful_critic_chunk=published.append,
    )
    assert result.verdict.value == ("GREEN" if corruption == "none" else "RED")
    assert corrected["en/a.md"] == draft
    assert published == ([{"en/a.md": draft}] if corruption == "none" else [])


def test_unequal_code_replacement_is_not_mistaken_for_new_examples():
    from ydbdoc_review_ng.translation.protected_delta import ProtectedDelta

    old = b"```sql\nSELECT 1;\n```\n"
    new = b"```sql\nSELECT 2;\n```\n\n```sql\nSELECT 3;\n```\n"
    with pytest.raises(ValueError, match="ambiguous_code_block_replacement"):
        ProtectedDelta(old, new, b"# Existing English\n")


def test_source_typo_does_not_authorize_adding_historical_prose():
    old = b"# H\n\nA typo here.\n"
    new = old.replace(b"typo", b"correction")

    def add_old_prose(req):
        return ModelCallResult(
            json.dumps(
                {
                    "replacements": [
                        block_edit(req, "# H", lambda old: old + "A correction here.\n\n")
                    ]
                }
            ),
            None,
            (),
        )

    with pytest.raises(PartialUpdateError, match="unrelated_prose_insertion"):
        translate(old, new, b"# H\n\nExisting unrelated prose.\n", add_old_prose)


def test_adding_repeated_code_fails_closed_when_placement_is_ambiguous():
    from ydbdoc_review_ng.translation.protected_delta import synchronize_code

    before = b"# First\n```sql\nSELECT 1;\n```\n# Second\n"
    after = before + b"```sql\nSELECT 1;\n```\n"
    with pytest.raises(ValueError, match="ambiguous"):
        synchronize_code(before, after, before)


def test_source_delta_keeps_late_changes_after_insertions():
    from ydbdoc_review_ng.quality.delta_scope import build_pair_delta_scope

    before = b"Introduction.\n" + b"Unchanged.\n" * 40 + b"Late old value.\n"
    after = before.replace(b"Introduction.\n", b"Introduction.\nNew paragraph.\n").replace(
        b"Late old value.", b"Late new value."
    )
    scope = build_pair_delta_scope(
        before, after, after, source_path="ru/a.md", target_path="en/a.md"
    )
    assert any("Late old value." in old and "Late new value." in new for old, new in scope.items)


def test_critic_patch_cannot_smuggle_unrelated_edits_in_a_touched_range():
    from ydbdoc_review_ng.quality.delta_scope import delta_touched_guard
    from ydbdoc_review_ng.quality.workspace import ToolError

    original = b"Changed line.\nUnrelated line.\n"
    with pytest.raises(ToolError):
        delta_touched_guard(original, (1,))(b"Fixed changed line.\nRewritten unrelated line.\n")


@pytest.mark.parametrize("candidate", [b"First.\nSecond.\n", b"First.\r\nSecond."])
def test_critic_cannot_rewrite_line_endings_outside_delta(candidate):
    from ydbdoc_review_ng.quality.delta_scope import delta_touched_guard
    from ydbdoc_review_ng.quality.workspace import ToolError

    with pytest.raises(ToolError):
        delta_touched_guard(b"First.\r\nSecond.\r\n", ())(candidate)


def test_arbiter_warning_with_bad_location_cannot_become_green():
    from ydbdoc_review_ng.quality.critic import CriticResponseError, parse_pr_arbiter_response

    raw = json.dumps(
        {
            "verdict": "RED",
            "findings": [
                {
                    "target_path": "en/a.md",
                    "searchable_snippet": "Missing text",
                    "reason": "Meaning is wrong.",
                    "expected_correction": "Restore the source meaning.",
                }
            ],
        }
    )
    with pytest.raises(CriticResponseError):
        parse_pr_arbiter_response(raw, target_files={"en/a.md": b"Actual text.\n"})


def test_model_gets_masked_before_after_and_actionable_scope_retry():
    old = b"# H\n\nOld.\n\n```sql\nSELECT 1;\n```\n"
    new = old.replace(b"Old.", b"New.").replace(b"SELECT 1;", b"SELECT 2;")
    calls = []

    def invoke(request):
        evidence = json.loads(request.prompt.split("Evidence: ", 1)[1])
        assert "Old." in evidence["source_before"]
        assert "New." in evidence["source_current"]
        assert "SELECT 1;" not in request.prompt
        assert "SELECT 2;" not in request.prompt
        calls.append(request)
        if len(calls) == 1:
            return ModelCallResult(
                json.dumps(
                    {
                        "replacements": [
                            block_edit(
                                request,
                                "Old.",
                                lambda old: old.replace("Old.", "New.\n\nHistorical prose."),
                            )
                        ]
                    }
                ),
                None,
                (),
            )
        assert "added unrelated paragraphs" in request.prompt
        return ModelCallResult(
            json.dumps(
                {
                    "replacements": [
                        block_edit(request, "Old.", lambda old: old.replace("Old.", "New."))
                    ]
                }
            ),
            None,
            (),
        )

    assert translate(old, new, old, invoke) == new
    assert len(calls) == 2
