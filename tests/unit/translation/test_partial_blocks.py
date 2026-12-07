import json

import pytest

from ydbdoc_review_ng.translation.partial import PartialUpdateError, apply_block_replacements


def response(edits):
    return json.dumps({"replacements": edits})


def test_repeated_paragraph_is_selected_by_id_not_content():
    target = b"Heading.\n\nSame.\n\nSame.\n\nTail.\n"
    result = apply_block_replacements(
        target, response([{"block_id": "block_0003", "new": "Changed.\n\n"}])
    )
    assert result == b"Heading.\n\nSame.\n\nChanged.\n\nTail.\n"


def test_crlf_unicode_and_blank_separators_outside_selected_block_are_byte_exact():
    target = "Начало.\r\n \t\r\nOld.\n\nКонец.\r\n".encode()
    result = apply_block_replacements(
        target, response([{"block_id": "block_0002", "new": "New.\n\n"}])
    )
    assert result == target.replace(b"Old.", b"New.")


@pytest.mark.parametrize(
    "edits",
    [
        [{"block_id": "unknown", "new": "x"}],
        [{"block_id": "block_0001", "new": "x"}, {"block_id": "block_0001", "new": "y"}],
        [{"block_id": 1, "new": "x"}],
        [{"block_id": "block_0001", "new": 1}],
        [{"block_id": "block_0001", "new": "x", "old": "A"}],
        [{"old": "A", "new": "x"}],
    ],
)
def test_block_contract_rejects_unknown_duplicate_or_malformed_ids(edits):
    with pytest.raises(PartialUpdateError):
        apply_block_replacements(b"A\n\nB\n", response(edits))


@pytest.mark.parametrize("target", [b"A\n", b" \n\nA\n\nB\n \n"])
def test_all_content_blocks_cannot_be_replaced_even_with_whitespace_gaps(target):
    ids = ["block_0001"] if target == b"A\n" else ["block_0001", "block_0002"]
    with pytest.raises(PartialUpdateError, match="whole_document_rewrite"):
        apply_block_replacements(target, response([{"block_id": key, "new": "x"} for key in ids]))


def test_block_contract_rejects_duplicate_json_fields_and_keeps_empty_noop():
    target = b"A\n\nB\n"
    with pytest.raises(PartialUpdateError):
        apply_block_replacements(target, '{"replacements":[],"replacements":[]}')
    assert apply_block_replacements(target, response([])) == target


@pytest.mark.parametrize("keep_required_code", [True, False])
def test_paragraph_block_can_insert_new_section_with_required_protected_code(keep_required_code):
    from ydbdoc_review_ng.domain import RepoPath
    from ydbdoc_review_ng.models.types import ModelCallResult
    from ydbdoc_review_ng.translation.partial import translate_partial

    before = b"# Original\n\nExisting prose.\n"
    after = before + b"\n## New Section\n\nNew prose.\n\n```sql\nSELECT 7;\n```\n"
    target = b"# Translation\n\nExisting English.\n"
    calls = []

    def invoke(request):
        calls.append(request)
        evidence = json.loads(request.prompt.split("Evidence: ", 1)[1])
        assert "SELECT 7;" not in request.prompt
        assert len(evidence["required_new_code"]) == 1
        block = evidence["target_blocks"][1]
        inserted = "\n## New Section\n\nNew prose.\n\n"
        if keep_required_code:
            inserted += evidence["required_new_code"][0] + "\n"
        schema = request.schema["properties"]["replacements"]["items"]
        assert set(schema["required"]) == {"block_id", "new"}
        assert "old" not in schema["properties"]
        return ModelCallResult(
            response([{"block_id": block["block_id"], "new": block["text"] + inserted}]),
            None,
            (),
        )

    def translate():
        return translate_partial(
            before,
            after,
            target,
            source_locale="ru",
            target_path=RepoPath("en/page.md"),
            model="offline",
            invoke=invoke,
        )

    if keep_required_code:
        assert translate() == target + after[len(before) :]
        assert len(calls) == 1
    else:
        with pytest.raises(PartialUpdateError, match="protected_delta_token_mismatch"):
            translate()
        assert len(calls) == 2
