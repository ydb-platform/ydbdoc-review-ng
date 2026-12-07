"""Strict whole-PR critic and independent arbiter boundaries."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from enum import Enum
from importlib import resources
from typing import cast

from ydbdoc_review_ng.domain import ModelRole
from ydbdoc_review_ng.models import ModelRequest
from ydbdoc_review_ng.models.types import FrozenJson
from ydbdoc_review_ng.quality.types import CriticResult, Finding, Verdict


class CriticResponseErrorReason(str, Enum):
    MALFORMED_JSON = "malformed_json"
    ROOT_NOT_OBJECT = "root_not_object"
    DUPLICATE_KEY = "duplicate_key"
    UNEXPECTED_FIELD = "unexpected_field"
    INVALID_VERDICT = "invalid_verdict"
    INVALID_FINDING = "invalid_finding"
    INVALID_FILES = "invalid_files"
    INCONSISTENT_RESULT = "inconsistent_result"


class CriticResponseError(ValueError):
    def __init__(self, reason: CriticResponseErrorReason, /) -> None:
        self.reason = reason
        super().__init__(f"critic_response:{reason.value}")


class _ObjectPairs(list[tuple[object, object]]):
    pass


_CRITIC_CHECKLIST = (
    "Before finish, check completeness, terminology, technical literals and "
    "inline-code, damaged sentences, TOC correctness, and the supplied pair. "
    "Use tools only; end with finish after mandatory re-reads."
)
_ARBITER_CHECKLIST = (
    "Before answering, check completeness, terminology, technical literals and "
    "inline-code, damaged sentences, TOC correctness, and every supplied file."
)
# Live full-file probes against DeepSeek showed that larger review budgets let
# synchronous calls run past the provider's silent-connection wall. Arbiter still
# returns findings JSON; critic tool turns only emit tool_calls.
_ARBITER_MAX_OUTPUT_TOKENS = 12_288
_CRITIC_TOOL_MAX_OUTPUT_TOKENS = 4_096


def _has_duplicate(value: object) -> bool:
    if type(value) is _ObjectPairs:
        pairs = value
        keys = [key for key, _item in pairs]
        return len(keys) != len(set(keys)) or any(_has_duplicate(item) for _key, item in pairs)
    if type(value) is list:
        return any(_has_duplicate(item) for item in cast(list[object], value))
    return False


def _object(
    value: object, expected: frozenset[str], optional: frozenset[str] = frozenset()
) -> dict[str, object]:
    if type(value) is not _ObjectPairs:
        raise CriticResponseError(CriticResponseErrorReason.INVALID_FINDING)
    pairs = value
    if any(type(key) is not str for key, _item in pairs):
        raise CriticResponseError(CriticResponseErrorReason.UNEXPECTED_FIELD)
    result = {cast(str, key): item for key, item in pairs}
    if set(result) - expected - optional or not expected.issubset(result):
        raise CriticResponseError(CriticResponseErrorReason.UNEXPECTED_FIELD)
    return result


def _review_user_prompt(
    *,
    source_files: Mapping[str, bytes],
    translated_files: Mapping[str, bytes | None],
    glossary_files: Mapping[str, bytes],
    toc_snapshots: Mapping[str, Mapping[str, str | None]] | None,
    binary_manifest: Mapping[str, Mapping[str, str]] | None,
    operator_context: str | None,
    checklist: str,
    presentation_reference_files: Mapping[str, bytes] | None = None,
) -> str:
    values: tuple[tuple[str, Mapping[str, object]], ...] = (
        ("source-pr-files", source_files),
        ("translation-pr-files", translated_files),
        ("project-glossary", glossary_files),
        ("source-toc-snapshots", {} if toc_snapshots is None else toc_snapshots),
        ("binary-manifest", {} if binary_manifest is None else binary_manifest),
        (
            "presentation-reference-files",
            {} if presentation_reference_files is None else presentation_reference_files,
        ),
    )
    blocks: list[str] = []
    for tag, files in values:
        rendered = {
            path: content.decode("utf-8") if isinstance(content, bytes) else content
            for path, content in files.items()
        }
        blocks.append(
            f"<{tag}>\n{json.dumps(rendered, ensure_ascii=False)}\n</{tag}>"
        )
    if operator_context is not None:
        blocks.append(f"<operator-context>\n{operator_context}</operator-context>")
    blocks.append(checklist)
    return "\n\n".join(blocks)


def build_pr_critic_request(
    *,
    model: str,
    source_files: Mapping[str, bytes],
    translated_files: Mapping[str, bytes | None],
    glossary_files: Mapping[str, bytes],
    operator_context: str | None = None,
    toc_snapshots: Mapping[str, Mapping[str, str | None]] | None = None,
    binary_manifest: Mapping[str, Mapping[str, str]] | None = None,
    presentation_reference_files: Mapping[str, bytes] | None = None,
) -> ModelRequest:
    """Build the initial critic tool-turn request (packing / prompt witness)."""
    from ydbdoc_review_ng.quality.tool_critic import (
        build_critic_tool_request,
        initial_critic_messages,
    )

    template = (
        resources.files("ydbdoc_review_ng.quality")
        .joinpath("prompts/critic.txt")
        .read_text(encoding="utf-8")
    )
    prompt = _review_user_prompt(
        source_files=source_files,
        translated_files=translated_files,
        glossary_files=glossary_files,
        toc_snapshots=toc_snapshots,
        binary_manifest=binary_manifest,
        operator_context=operator_context,
        checklist=_CRITIC_CHECKLIST,
        presentation_reference_files=presentation_reference_files,
    )
    messages = initial_critic_messages(developer_prompt=template, user_prompt=prompt)
    return build_critic_tool_request(
        model=model,
        messages=messages,
        max_output_tokens=_CRITIC_TOOL_MAX_OUTPUT_TOKENS,
        prompt=prompt,
        developer_prompt=template,
    )


def parse_pr_critic_response(
    raw: str | bytes,
    *,
    target_paths: tuple[str, ...],
) -> dict[str, bytes]:
    if type(raw) not in {str, bytes}:
        raise TypeError("raw must be exact str or bytes")
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        value = json.loads(text, object_pairs_hook=_ObjectPairs)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise CriticResponseError(CriticResponseErrorReason.MALFORMED_JSON) from None
    if type(value) is not _ObjectPairs:
        raise CriticResponseError(CriticResponseErrorReason.ROOT_NOT_OBJECT)
    if _has_duplicate(value):
        raise CriticResponseError(CriticResponseErrorReason.DUPLICATE_KEY)
    document = _object(value, frozenset({"files"}))
    if type(document["files"]) is not _ObjectPairs:
        raise CriticResponseError(CriticResponseErrorReason.INVALID_FILES)
    files = _object(document["files"], frozenset(target_paths))
    if any(type(content) is not str for content in files.values()):
        raise CriticResponseError(CriticResponseErrorReason.INVALID_FILES)
    try:
        return {path: cast(str, content).encode("utf-8") for path, content in files.items()}
    except UnicodeEncodeError:
        raise CriticResponseError(CriticResponseErrorReason.INVALID_FILES) from None


def build_pr_arbiter_request(
    *,
    model: str,
    source_files: Mapping[str, bytes],
    translated_files: Mapping[str, bytes | None],
    glossary_files: Mapping[str, bytes],
    operator_context: str | None = None,
    toc_snapshots: Mapping[str, Mapping[str, str | None]] | None = None,
    binary_manifest: Mapping[str, Mapping[str, str]] | None = None,
    presentation_reference_files: Mapping[str, bytes] | None = None,
) -> ModelRequest:
    template = (
        resources.files("ydbdoc_review_ng.quality")
        .joinpath("prompts/arbiter.txt")
        .read_text(encoding="utf-8")
    )
    prompt = _review_user_prompt(
        source_files=source_files,
        translated_files=translated_files,
        glossary_files=glossary_files,
        toc_snapshots=toc_snapshots,
        binary_manifest=binary_manifest,
        operator_context=operator_context,
        presentation_reference_files=presentation_reference_files,
        checklist=_ARBITER_CHECKLIST,
    )
    # §4.1/§4.2: resource-only scope still needs reportable finding paths.
    allowed_paths = list(translated_files)
    if binary_manifest:
        for path in binary_manifest:
            if path not in allowed_paths:
                allowed_paths.append(path)
    schema = {
        "type": "object",
        "properties": {
            "verdict": {"type": "string", "enum": ["GREEN", "YELLOW", "RED"]},
            "findings": {
                "type": "array",
                "items": _finding_schema({"type": "string", "enum": allowed_paths}),
            },
        },
        "required": ["verdict", "findings"],
        "additionalProperties": False,
    }
    return ModelRequest(
        ModelRole.ARBITER,
        model,
        prompt,
        cast(FrozenJson, schema),
        developer_prompt=template,
        max_output_tokens=_ARBITER_MAX_OUTPUT_TOKENS,
    )


def parse_pr_arbiter_response(
    raw: str | bytes,
    *,
    target_files: Mapping[str, bytes | None],
) -> CriticResult:
    if type(raw) not in {str, bytes}:
        raise TypeError("raw must be exact str or bytes")
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        text.encode("utf-8")
        value = json.loads(text, object_pairs_hook=_ObjectPairs)
    except (json.JSONDecodeError, UnicodeError):
        raise CriticResponseError(CriticResponseErrorReason.MALFORMED_JSON) from None
    try:
        target_texts = {
            path: content.decode("utf-8") if content is not None else None
            for path, content in target_files.items()
        }
    except UnicodeDecodeError:
        raise CriticResponseError(CriticResponseErrorReason.INVALID_FILES) from None
    if type(value) is not _ObjectPairs:
        raise CriticResponseError(CriticResponseErrorReason.ROOT_NOT_OBJECT)
    if _has_duplicate(value):
        raise CriticResponseError(CriticResponseErrorReason.DUPLICATE_KEY)
    document = _object(value, frozenset({"verdict", "findings"}))
    raw_verdict = document["verdict"]
    if type(raw_verdict) is not str or raw_verdict not in {"GREEN", "YELLOW", "RED"}:
        raise CriticResponseError(CriticResponseErrorReason.INVALID_VERDICT)
    raw_findings = document["findings"]
    findings, dropped_bad_locations = _parse_findings(raw_findings, target_texts)
    if dropped_bad_locations:
        # An ungrounded warning is an incomplete review, not proof of correctness.
        raise CriticResponseError(CriticResponseErrorReason.INVALID_FINDING)
    if (raw_verdict == "GREEN") != (type(raw_findings) is list and not raw_findings):
        raise CriticResponseError(CriticResponseErrorReason.INCONSISTENT_RESULT)
    findings = _drop_noop_arbiter_findings(findings)
    if not findings:
        # Bad snippets / no-op / “не требуется” noise must not force RED.
        # Empty actionable set → GREEN even if the model said YELLOW/RED.
        verdict = Verdict.GREEN
    else:
        verdict = Verdict(raw_verdict)
        if verdict is Verdict.GREEN:
            # Model claimed GREEN but left findings after filter — inconsistent
            # raw was already checked; remaining findings keep worst usable gate.
            verdict = Verdict.YELLOW
    return CriticResult(verdict, findings)


_NOOP_REPLACE = re.compile(
    r"(?:Заменить|Replace)\s+`([^`]+)`\s+(?:на|with|to)\s+`([^`]+)`",
    re.IGNORECASE,
)
_NO_ACTION = re.compile(
    r"(не\s+требуется|ошибк[иа]\s+нет|это\s+не\s+ошибка|уже\s+корректно|"
    r"перевод\s+верен|no\s+change\s+required|not\s+an\s+error|"
    r"already\s+correct|no\s+action\s+needed)",
    re.IGNORECASE,
)
_UNRESOLVED_LOCATION_REASON = (
    "Арбитр не привязал замечание к единственному фрагменту итогового файла."
)


def _drop_noop_arbiter_findings(findings: tuple[Finding, ...]) -> tuple[Finding, ...]:
    """Drop duplicate / non-actionable / self-replacing arbiter noise."""

    kept: list[Finding] = []
    seen: set[tuple[str | None, str | None, str]] = set()
    for item in findings:
        if item.reason == _UNRESOLVED_LOCATION_REASON:
            continue
        if _NO_ACTION.search(item.expected_correction) or _NO_ACTION.search(item.reason):
            continue
        key = (item.target_path, item.searchable_snippet, item.reason)
        if key in seen:
            continue
        seen.add(key)
        match = _NOOP_REPLACE.search(item.expected_correction)
        if match is not None and match.group(1) == match.group(2):
            continue
        # “replace A with A” without backticks, or “channel 0” → “channel 0”.
        quoted = re.findall(r"[«\"']([^«\"']+)[»\"']", item.expected_correction)
        if len(quoted) >= 2 and quoted[0].strip() == quoted[-1].strip():
            continue
        kept.append(item)
    return tuple(kept)


def _finding_schema(target_path_schema: dict[str, object]) -> dict[str, object]:
    finding_properties: dict[str, object] = {
        "reason": {"type": "string", "minLength": 1},
        "expected_correction": {"type": "string", "minLength": 1},
        "searchable_snippet": {"type": ["string", "null"], "minLength": 1},
        "target_path": target_path_schema,
    }
    return {
        "type": "object",
        "properties": finding_properties,
        "required": list(finding_properties),
        "additionalProperties": False,
    }


def _parse_findings(
    raw_findings: object,
    target_texts: Mapping[str, str | None],
) -> tuple[tuple[Finding, ...], bool]:
    if type(raw_findings) is not list:
        raise CriticResponseError(CriticResponseErrorReason.INVALID_FINDING)
    findings: list[Finding] = []
    has_unresolved_location = False
    required = frozenset(
        {"reason", "expected_correction", "searchable_snippet", "target_path"}
    )
    for raw_finding in raw_findings:
        item = _object(raw_finding, required)
        if any(
            type(item[name]) is not str or not cast(str, item[name]).strip()
            for name in ("reason", "expected_correction")
        ):
            raise CriticResponseError(CriticResponseErrorReason.INVALID_FINDING)
        try:
            for field_value in item.values():
                if isinstance(field_value, str):
                    field_value.encode("utf-8")
        except UnicodeEncodeError:
            raise CriticResponseError(CriticResponseErrorReason.INVALID_FINDING) from None
        finding_path = item["target_path"]
        if type(finding_path) is not str or finding_path not in target_texts:
            raise CriticResponseError(CriticResponseErrorReason.INVALID_FINDING)
        target_text = target_texts[finding_path]
        snippet = item["searchable_snippet"]
        if target_text is None:
            if snippet is not None:
                raise CriticResponseError(CriticResponseErrorReason.INVALID_FINDING)
            target_line = None
        elif type(snippet) is not str or not snippet:
            # Invalid citation: drop (do not convert into a product RED).
            has_unresolved_location = True
            continue
        else:
            first = target_text.find(snippet)
            if first < 0 or target_text.find(snippet, first + 1) >= 0:
                has_unresolved_location = True
                continue
            target_line = target_text.count("\n", 0, first) + 1
        findings.append(
            Finding(
                False,
                cast(str, item["reason"]),
                cast(str, item["expected_correction"]),
                snippet,
                finding_path,
                target_line,
            )
        )
    return tuple(findings), has_unresolved_location


# Kept for import stability / older call sites; bad citations are dropped now.
def _unresolved_arbiter_location(target_path: str) -> Finding:
    return Finding(
        False,
        _UNRESOLVED_LOCATION_REASON,
        "Повторите проверку файла.",
        None,
        target_path,
        None,
    )
