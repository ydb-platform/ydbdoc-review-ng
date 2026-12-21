"""Whole-PR critic/arbiter with context-fitting file-pair chunks."""

from __future__ import annotations

import json
import os
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import replace
from typing import Literal, Protocol

import yaml

from ydbdoc_review_ng.domain import RepoPath
from ydbdoc_review_ng.models import AttemptError, ModelCallResult, ModelRequest
from ydbdoc_review_ng.parser.markdown import build_markdown_plan
from ydbdoc_review_ng.plan import ProtectedKind, SourcePlan, fields_of
from ydbdoc_review_ng.quality.critic import (
    build_pr_arbiter_request,
    build_pr_critic_request,
    parse_pr_arbiter_response,
)
from ydbdoc_review_ng.quality.delta_scope import (
    PairDeltaScope,
    apply_delta_finding_filter,
    delta_touched_guard,
    format_delta_brief,
    target_delta_lines,
)
from ydbdoc_review_ng.quality.tool_critic import (
    run_tool_critic_chunk,
    toc_target_only_guard,
)
from ydbdoc_review_ng.quality.tool_loop import LoopFailureReason
from ydbdoc_review_ng.quality.types import CriticResult, Finding, Verdict
from ydbdoc_review_ng.terminology import bilingual_glossary_context
from ydbdoc_review_ng.toc_delta import (
    TocDeltaError,
    source_only_toc_references,
    target_only_toc_references,
)
from ydbdoc_review_ng.translation import (
    ProtectedMismatch,
    TranslationRequest,
    build_translation_request,
    verify_document_candidate,
)
from ydbdoc_review_ng.translation.code_comments import CommentTranslationError, translate_comments
from ydbdoc_review_ng.translation.contract import field_request_text
from ydbdoc_review_ng.translation.gates import check_publication_gates
from ydbdoc_review_ng.translation.protected_delta import fences

_VERDICT_RANK = {Verdict.GREEN: 0, Verdict.YELLOW: 1, Verdict.RED: 2}
_UnreviewedReason = Literal[
    "context", "provider", "critic_contract", "arbiter_contract", "missing", "budget", "comments"
]
# One pair per call: packing only on the 1M context window produced a single
# mega-request (full glossary + all MD/TOC + presentation + reasoning=high)
# that died at the ~270s provider silent wall (runs 37009373894 / 37027975808).
_MAX_PAIRS_PER_REVIEW_CHUNK = 1


class ModelExecutor(Protocol):
    def invoke(self, request: ModelRequest, /) -> ModelCallResult: ...


class QualityInputError(ValueError):
    def __init__(self, reason: str = "inconsistent_candidate") -> None:
        self.reason = reason
        super().__init__(f"quality_input:{reason}")


class QualityExecutionError(RuntimeError):
    def __init__(self, stage: str, /) -> None:
        self.stage = stage
        super().__init__(f"quality_execution:{stage}")


def _locale_peer(path: str) -> str | None:
    if path.startswith("ru/"):
        return "en/" + path[3:]
    if path.startswith("en/"):
        return "ru/" + path[3:]
    if "/ru/" in path:
        return path.replace("/ru/", "/en/", 1)
    if "/en/" in path:
        return path.replace("/en/", "/ru/", 1)
    return None


def _review_pairs(
    source_files: Mapping[str, bytes],
    translated_files: Mapping[str, bytes | None],
) -> tuple[tuple[str, str], ...]:
    pairs: list[tuple[str, str]] = []
    for target_path in sorted(translated_files):
        source_path = _locale_peer(target_path)
        if source_path is not None and source_path in source_files:
            pairs.append((source_path, target_path))
    return tuple(pairs)


def _request_fits(
    executor: ModelExecutor,
    request: ModelRequest,
    override: Callable[[ModelRequest], bool] | None,
) -> bool:
    if override is not None:
        return override(request)
    prepare = getattr(executor, "prepare_request", None)
    if prepare is None:
        return True
    try:
        prepare(request)
    except ValueError:
        return False
    return True


def _pack_pair_chunks(
    pairs: Sequence[tuple[str, str]],
    *,
    build_request: Callable[[Sequence[tuple[str, str]]], ModelRequest],
    fits: Callable[[ModelRequest], bool],
    max_pairs_per_chunk: int = _MAX_PAIRS_PER_REVIEW_CHUNK,
) -> tuple[tuple[tuple[str, str], ...], ...]:
    """Greedy whole-pair packing with a hard per-chunk pair cap.

    Oversized single pairs are omitted (unreviewed). The pair cap exists because
    context-window packing alone still builds one mega critic call under the 1M
    window, and an oversized reasoning budget can exceed the provider idle wall.
    """
    if not pairs:
        return ()
    if max_pairs_per_chunk < 1:
        raise ValueError("max_pairs_per_chunk must be >= 1")
    if len(pairs) <= max_pairs_per_chunk and fits(build_request(pairs)):
        return (tuple(pairs),)
    chunks: list[tuple[tuple[str, str], ...]] = []
    current: list[tuple[str, str]] = []
    for pair in pairs:
        trial = (*current, pair)
        if len(trial) <= max_pairs_per_chunk and fits(build_request(trial)):
            current.append(pair)
            continue
        if current:
            chunks.append(tuple(current))
            current = []
        if fits(build_request((pair,))):
            current = [pair]
    if current:
        chunks.append(tuple(current))
    return tuple(chunks)


def _subset_sources(
    source_files: Mapping[str, bytes], pairs: Sequence[tuple[str, str]]
) -> dict[str, bytes]:
    return {source: source_files[source] for source, _target in pairs}


def _subset_targets(
    translated_files: Mapping[str, bytes | None], pairs: Sequence[tuple[str, str]]
) -> dict[str, bytes | None]:
    return {target: translated_files[target] for _source, target in pairs}


def _subset_toc_snapshots(
    toc_snapshots: Mapping[str, Mapping[str, str | None]] | None,
    pairs: Sequence[tuple[str, str]],
) -> Mapping[str, Mapping[str, str | None]] | None:
    if toc_snapshots is None:
        return None
    sources = {source for source, _target in pairs}
    return {path: snapshot for path, snapshot in toc_snapshots.items() if path in sources}


def _compose_after_patch(*guards: Callable[[bytes], None] | None):
    active = tuple(guard for guard in guards if guard is not None)
    if not active:
        return None
    if len(active) == 1:
        return active[0]

    def after_patch(candidate: bytes) -> None:
        for guard in active:
            guard(candidate)

    return after_patch


def _critic_operator_context(
    base: str | None,
    pairs: Sequence[tuple[str, str]],
    translated_files: Mapping[str, bytes | None],
    toc_snapshots: Mapping[str, Mapping[str, str | None]] | None,
) -> str | None:
    if toc_snapshots is None:
        return base
    contracts: list[str] = []
    for source_path, target_path in pairs:
        snapshot = toc_snapshots.get(source_path)
        target = translated_files.get(target_path)
        source_after = None if snapshot is None else snapshot.get("after")
        if target is None or source_after is None:
            continue
        try:
            protected = sorted(
                target_only_toc_references(source_after.encode("utf-8"), target)
            )
        except (TocDeltaError, UnicodeEncodeError):
            continue
        if not protected:
            continue
        contracts.append(
            f"TOC target {target_path} has mandatory preserved target-only "
            f"references: {json.dumps(protected)}. Critic must keep every listed "
            "href/include exactly once. Arbiter must NOT report those hrefs as "
            "extra/wrong/missing-from-source."
        )
    if not contracts:
        return base
    protection = "Runtime-computed TOC preservation contract:\n" + "\n".join(contracts)
    return protection if base is None else f"{base}\n\n{protection}"


def _glossary_locale(path: str) -> str | None:
    if path.startswith("ru/") or "/docs/ru/" in path or "/ru/" in path:
        return "ru"
    if path.startswith("en/") or "/docs/en/" in path or "/en/" in path:
        return "en"
    return None


def _relevant_glossary_files(
    glossary_files: Mapping[str, bytes],
    source_files: Mapping[str, bytes],
) -> dict[str, bytes]:
    """Pass only relevant paired glossary sections (REQUIREMENTS §4.1).

    Runtime historically dumped both full glossary.md files (~225KB). That alone
    dominated the critic wire body and is not what the prompt promises.
    """
    if not glossary_files:
        return {}
    by_locale: dict[str, bytes] = {}
    for path, content in glossary_files.items():
        locale = _glossary_locale(path)
        if locale is not None:
            by_locale[locale] = content
    if "ru" not in by_locale or "en" not in by_locale or not source_files:
        return dict(glossary_files)
    source_text = "\n".join(
        content.decode("utf-8") for content in source_files.values()
    )
    first = next(iter(source_files))
    source_locale = _glossary_locale(first) or "ru"
    if source_locale == "ru":
        relevant = bilingual_glossary_context(source_text, by_locale["ru"], by_locale["en"])
    else:
        relevant = bilingual_glossary_context(source_text, by_locale["en"], by_locale["ru"])
    if not relevant:
        return {}
    return {"relevant-paired-sections": relevant.encode("utf-8")}


def _worst_verdict(results: Sequence[CriticResult]) -> Verdict:
    worst = Verdict.GREEN
    for result in results:
        if _VERDICT_RANK[result.verdict] > _VERDICT_RANK[worst]:
            worst = result.verdict
    return worst


def _filter_source_only_toc_arbiter_findings(
    result: CriticResult,
    *,
    chunk_pairs: Sequence[tuple[str, str]],
    toc_snapshots: Mapping[str, Mapping[str, str | None]] | None,
    target_files: Mapping[str, bytes | None],
) -> CriticResult:
    """Drop arbiter noise that demands mirroring source-only TOC entries into EN."""

    if toc_snapshots is None or not result.findings:
        return result
    omitted_tokens: set[str] = set()
    for source_path, target_path in chunk_pairs:
        snapshot = toc_snapshots.get(source_path)
        target = target_files.get(target_path)
        source_after = None if snapshot is None else snapshot.get("after")
        if target is None or source_after is None:
            continue
        try:
            omitted = source_only_toc_references(source_after.encode("utf-8"), target)
        except (TocDeltaError, UnicodeEncodeError):
            continue
        for identity in omitted:
            # href:selfheal.md → selfheal.md / selfheal
            value = identity.split(":", 1)[-1]
            omitted_tokens.add(value)
            omitted_tokens.add(value.rsplit("/", 1)[-1])
            if value.endswith(".md"):
                omitted_tokens.add(value[: -len(".md")])
    if not omitted_tokens:
        return result

    kept: list[Finding] = []
    for item in result.findings:
        blob = f"{item.reason}\n{item.expected_correction}"
        if any(token and token in blob for token in omitted_tokens):
            continue
        kept.append(item)
    if len(kept) == len(result.findings):
        return result
    verdict = Verdict.GREEN if not kept else result.verdict
    if verdict is Verdict.GREEN and kept:
        verdict = Verdict.YELLOW
    return CriticResult(verdict, tuple(kept), result.corrected_markdown)


def _unreviewed_finding(target_path: str, reason: _UnreviewedReason) -> Finding:
    explanations = {
        "comments": (
            "Не удалось безопасно перевести комментарии в примерах кода.",
            "Повторите перевод комментариев. Код оставлен без изменений.",
        ),
        "context": (
            "Файл не удалось проверить в доступном контексте модели.",
            "Уменьшите файл или продолжите проверку отдельно.",
        ),
        "provider": (
            "Файл не удалось проверить из-за сбоя модели или провайдера.",
            "Повторите проверку файла.",
        ),
        "budget": (
            "Критик исчерпал лимит tool-ходов, не завершив проверку файла.",
            "Повторите проверку или увеличьте YDBDOC_CRITIC_MAX_TOOL_TURNS.",
        ),
        "critic_contract": (
            "Проверка файла остановилась на этапе критика.",
            "Повторите проверку файла.",
        ),
        "arbiter_contract": (
            "Ответ арбитра не соответствует формату проверки.",
            "Повторите проверку файла.",
        ),
        "missing": (
            "Обязательный итоговый файл отсутствует.",
            "Добавьте перевод этого файла и повторите проверку.",
        ),
    }
    public_reason, correction = explanations[reason]
    return Finding(
        False,
        public_reason,
        correction,
        None,
        target_path,
        None,
    )


def review_pr(
    executor: ModelExecutor,
    *,
    critic_model: str,
    arbiter_model: str,
    source_files: Mapping[str, bytes],
    translated_files: Mapping[str, bytes | None],
    glossary_files: Mapping[str, bytes],
    validate_files: Callable[[Mapping[str, bytes]], None],
    operator_context: str | None = None,
    before_model_call: Callable[[], None] | None = None,
    on_successful_critic_chunk: Callable[[Mapping[str, bytes]], None] | None = None,
    request_fits: Callable[[ModelRequest], bool] | None = None,
    toc_snapshots: Mapping[str, Mapping[str, str | None]] | None = None,
    binary_manifest: Mapping[str, Mapping[str, str]] | None = None,
    presentation_reference_files: Mapping[str, bytes] | None = None,
    model_exempt_targets: Collection[str] | None = None,
    delta_scopes: Mapping[str, PairDeltaScope] | None = None,
    protect_translation_delta: bool = False,
    comment_model: str | None = None,
    use_tool_critic: bool = True,
) -> tuple[dict[str, bytes], CriticResult]:
    """Correct/judge the PR in context-fitting whole source/target pair chunks."""
    original_validate = validate_files
    if comment_model is not None:
        comment_policy = (
            "A separate deterministic pass translates Russian code comments to English "
            "after the prose critic. The critic must leave all fenced code unchanged, "
            "including comments. The arbiter evaluates the final comment translations; "
            "comment-only language changes are intentional, not code corruption. "
            "Executable code and string literals must remain unchanged."
        )
        operator_context = comment_policy + ("\n\n" + operator_context if operator_context else "")

    def validate_protected_files(files: Mapping[str, bytes]) -> None:
        for path, candidate in files.items():
            draft = translated_files.get(path)
            if draft is None or not path.endswith(".md"):
                continue
            if Counter(f.data for f in fences(candidate)) != Counter(f.data for f in fences(draft)):
                raise QualityInputError("critic_modified_protected_code")
            failures = check_publication_gates(
                candidate, source_locale="ru" if _glossary_locale(path) == "en" else "en",
                target_path=path, previous_target=draft,
            )
            if failures:
                raise QualityInputError(failures[0].code)
        original_validate(files)

    inventory_pairs = _review_pairs(source_files, translated_files)
    exempt = frozenset({} if model_exempt_targets is None else model_exempt_targets)
    pairs = tuple(pair for pair in inventory_pairs if pair[1] not in exempt)
    scopes = {} if delta_scopes is None else dict(delta_scopes)
    presentation_refs = ({} if presentation_reference_files is None else dict(presentation_reference_files))
    bounded_targets: set[str] = set()
    for target, scope in tuple(scopes.items()):
        previous, draft = presentation_refs.get(target), translated_files.get(target)
        if protect_translation_delta and previous is not None and draft is not None and scope.items:
            # Critic can repair the translated delta, but cannot resynchronize
            # untouched historical content. Findings remain unrestricted so a
            # genuinely missing change cannot be filtered into a false GREEN.
            scopes[target] = replace(scope, change_class="source_delta",
                                     touched_lines=target_delta_lines(previous, draft),
                                     restrict_findings=False, pad=0)
            bounded_targets.add(target)
    brief = format_delta_brief(tuple(scopes[target] for _source, target in pairs if target in scopes))
    if brief:
        operator_context = brief if not operator_context else f"{brief}\n\n{operator_context}"
    corrected: dict[str, bytes] = {
        path: content for path, content in translated_files.items() if content is not None
    }
    unreviewed: dict[str, _UnreviewedReason] = {}
    # §4: empty Markdown inventory still reviews resources; NON_FINAL cannot invent GREEN.
    resource_review_reason: _UnreviewedReason | None = None

    def mark_unreviewed(paths: Sequence[str], reason: _UnreviewedReason) -> None:
        for path in paths:
            unreviewed.setdefault(path, reason)

    def build_critic(chunk_pairs: Sequence[tuple[str, str]]) -> ModelRequest:
        chunk_sources = _subset_sources(source_files, chunk_pairs)
        chunk_targets = _subset_targets(translated_files, chunk_pairs)
        chunk_toc_snapshots = _subset_toc_snapshots(toc_snapshots, chunk_pairs)
        chunk_refs = {
            target: presentation_refs[target]
            for _source, target in chunk_pairs
            if target in presentation_refs
        }
        return build_pr_critic_request(
            model=critic_model,
            source_files=chunk_sources,
            translated_files=chunk_targets,
            glossary_files=_relevant_glossary_files(glossary_files, chunk_sources),
            operator_context=_critic_operator_context(
                operator_context,
                chunk_pairs,
                chunk_targets,
                chunk_toc_snapshots,
            ),
            toc_snapshots=chunk_toc_snapshots,
            binary_manifest=binary_manifest,
            presentation_reference_files=chunk_refs,
        )

    def fits(request: ModelRequest) -> bool:
        return _request_fits(executor, request, request_fits)

    for _source, target in inventory_pairs:
        if translated_files.get(target) is None:
            mark_unreviewed((target,), "missing")
    critic_chunks: tuple[tuple[tuple[str, str], ...], ...] = ()
    if use_tool_critic:
        critic_chunks = _pack_pair_chunks(pairs, build_request=build_critic, fits=fits)
        packed_critic = {target for chunk in critic_chunks for _source, target in chunk}
        for _source, target in pairs:
            if target not in packed_critic:
                mark_unreviewed((target,), "context")
        if not inventory_pairs:
            critic_chunks = ((),)

    for chunk_pairs in critic_chunks:
        target_paths = tuple(target for _source, target in chunk_pairs)
        if not chunk_pairs:
            # Zero-text: still invoke the gate; success is finish (or legacy empty files).
            for attempt in (1, 2):
                if before_model_call is not None:
                    before_model_call()
                response = executor.invoke(build_critic(()))
                finished = False
                if response.success:
                    if response.tool_calls and response.tool_calls[0].name == "finish":
                        finished = True
                    elif response.text is not None:
                        try:
                            payload = json.loads(response.text)
                        except json.JSONDecodeError:
                            payload = None
                        finished = type(payload) is dict and payload.get("files") == {}
                if finished:
                    if on_successful_critic_chunk is not None:
                        on_successful_critic_chunk({})
                    break
                if attempt == 2:
                    reason: _UnreviewedReason = (
                        "provider"
                        if response.failure is AttemptError.NON_FINAL
                        or (
                            response.failure is not None
                            and response.failure is not AttemptError.EMPTY_TEXT
                        )
                        else "critic_contract"
                    )
                    resource_review_reason = reason
            continue

        # One pair per chunk by packing cap.
        source_path, target_path = chunk_pairs[0]
        initial = build_critic(chunk_pairs)
        draft = translated_files.get(target_path)
        glossary = _relevant_glossary_files(
            glossary_files, {source_path: source_files[source_path]}
        )
        presentation = presentation_refs.get(target_path)
        chunk_toc = _subset_toc_snapshots(toc_snapshots, chunk_pairs)
        after_patch = None
        protected: frozenset[str] | None = None
        if chunk_toc is not None:
            snapshot = chunk_toc.get(source_path)
            source_after = None if snapshot is None else snapshot.get("after")
            if draft is not None and source_after is not None:
                try:
                    protected = frozenset(
                        target_only_toc_references(source_after.encode("utf-8"), draft)
                    )
                except (TocDeltaError, UnicodeEncodeError):
                    protected = None
                if protected:
                    after_patch = toc_target_only_guard(
                        source_after=source_after.encode("utf-8"),
                        protected_refs=protected,
                    )
        scope = scopes.get(target_path)
        if (
            scope is not None
            and (target_path in bounded_targets or (scope.restrict_findings and scope.touched_lines))
            and draft is not None
        ):
            after_patch = _compose_after_patch(
                after_patch,
                delta_touched_guard(draft, scope.touched_lines, pad=scope.pad),
            )

        result = run_tool_critic_chunk(
            executor.invoke,
            model=critic_model,
            source_path=source_path,
            target_path=target_path,
            source_bytes=source_files[source_path],
            draft_bytes=draft,
            glossary_files=glossary,
            developer_prompt=initial.developer_prompt or "",
            user_prompt=initial.prompt,
            validate_files=validate_protected_files,
            presentation_reference=presentation,
            toc_snapshots=chunk_toc,
            after_patch=after_patch,
            before_model_call=before_model_call,
            environment=os.environ,
        )
        if result.ok and result.reviewed_bytes is not None:
            chunk_corrected = {target_path: result.reviewed_bytes}
            corrected.update(chunk_corrected)
            if on_successful_critic_chunk is not None:
                on_successful_critic_chunk(chunk_corrected)
            # A validated, published recovery must receive an independent arbiter
            # verdict instead of retaining the initial missing-target finding.
            if unreviewed.get(target_path) == "missing":
                del unreviewed[target_path]
            continue

        # TOC §3.6: run_tool_critic_chunk already retried the full session once.
        # After both sessions fail target-only protection, keep Python-delta TOC
        # and still call arbiter on those bytes.
        toc_guard_hit = (
            protected is not None
            and result.failure_reason is LoopFailureReason.TOOL_ERROR
            and "toc target-only" in (result.detail or "")
        )
        if toc_guard_hit and draft is not None:
            corrected[target_path] = draft
            if on_successful_critic_chunk is not None:
                on_successful_critic_chunk({target_path: draft})
            continue

        reason: _UnreviewedReason = "critic_contract"
        if result.failure_reason in {
            LoopFailureReason.NO_FINISH,
            LoopFailureReason.TURN_BUDGET,
        }:
            # Exhausted tool session without finish — not a transport/provider outage.
            reason = "budget"
        if result.detail in {error.value for error in AttemptError}:
            reason = "provider"
        mark_unreviewed(target_paths, reason)
        if not pairs:
            resource_review_reason = reason

    # Narrow, trusted post-pass: only regex-selected comment payloads can change.
    # The critic above retains its exact code-byte guard. Validate and publish
    # these final bytes before asking the independent arbiter to judge them.
    if comment_model is not None:
        for _source, target in pairs:
            if target in unreviewed or not target.endswith(".md") or _glossary_locale(target) != "en":
                continue
            draft = corrected.get(target)
            if draft is None:
                continue
            try:
                final_code = translate_comments(
                    draft, invoke=executor.invoke, model=comment_model, target_path=target,
                    before_model_call=before_model_call,
                )
            except CommentTranslationError:
                mark_unreviewed((target,), "comments")
                continue
            if final_code != draft:
                chunk_corrected = {target: final_code}
                original_validate(chunk_corrected)
                corrected.update(chunk_corrected)
                changed_lines = target_delta_lines(draft, final_code)
                scope = scopes.get(target)
                if scope is not None:
                    scopes[target] = replace(
                        scope, touched_lines=tuple(sorted(set(scope.touched_lines) | set(changed_lines)))
                    )
                operator_context = (operator_context or "") + (
                    f"\nComment post-pass changed {target} lines {changed_lines}. "
                    "These comment translations are also in scope for the final arbiter."
                )
                if on_successful_critic_chunk is not None:
                    on_successful_critic_chunk(chunk_corrected)

    arbiter_targets: dict[str, bytes | None] = {
        path: corrected.get(path, translated_files.get(path)) for path in translated_files
    }

    def build_arbiter(chunk_pairs: Sequence[tuple[str, str]]) -> ModelRequest:
        chunk_sources = _subset_sources(source_files, chunk_pairs)
        arbiter_context = _critic_operator_context(
            operator_context,
            chunk_pairs,
            arbiter_targets,
            toc_snapshots,
        )
        return build_pr_arbiter_request(
            model=arbiter_model,
            source_files=chunk_sources,
            translated_files={target: arbiter_targets[target] for _source, target in chunk_pairs},
            glossary_files=_relevant_glossary_files(glossary_files, chunk_sources),
            operator_context=arbiter_context,
            toc_snapshots=_subset_toc_snapshots(toc_snapshots, chunk_pairs),
            binary_manifest=binary_manifest,
            presentation_reference_files={
                target: presentation_refs[target]
                for _source, target in chunk_pairs
                if target in presentation_refs
            },
        )

    reviewed_pairs = tuple(pair for pair in pairs if pair[1] not in unreviewed)
    arbiter_chunks = _pack_pair_chunks(reviewed_pairs, build_request=build_arbiter, fits=fits)
    packed_arbiter = {target for chunk in arbiter_chunks for _source, target in chunk}
    for _source, target in reviewed_pairs:
        if target not in packed_arbiter:
            mark_unreviewed((target,), "context")

    results: list[CriticResult] = []
    if not inventory_pairs:
        # Zero-text still calls arbiter once, unless critic already marked NON_FINAL.
        arbiter_chunks = () if resource_review_reason is not None else ((),)

    for chunk_pairs in arbiter_chunks:
        arbiter = build_arbiter(chunk_pairs)
        if before_model_call is not None:
            before_model_call()
        response = executor.invoke(arbiter)
        chunk_files = {target: arbiter_targets[target] for _source, target in chunk_pairs}
        if not chunk_pairs and binary_manifest:
            # §4.1: resource-only arbiter findings reference manifest paths.
            chunk_files = {path: None for path in binary_manifest}
        if not response.success or response.text is None:
            # §4: NON_FINAL → unreviewed RED with report, never a bare abort.
            mark_unreviewed(tuple(target for _source, target in chunk_pairs), "provider")
            if not chunk_pairs:
                resource_review_reason = "provider"
            continue
        try:
            parsed = parse_pr_arbiter_response(response.text, target_files=chunk_files)
            parsed = _filter_source_only_toc_arbiter_findings(
                parsed,
                chunk_pairs=chunk_pairs,
                toc_snapshots=toc_snapshots,
                target_files=arbiter_targets,
            )
            verdict, findings = apply_delta_finding_filter(
                parsed.verdict,
                parsed.findings,
                {target: scopes[target] for _source, target in chunk_pairs if target in scopes},
            )
            results.append(CriticResult(verdict, findings))
        except Exception:
            mark_unreviewed(tuple(target for _source, target in chunk_pairs), "arbiter_contract")
            if not chunk_pairs:
                resource_review_reason = "arbiter_contract"

    findings = [finding for result in results for finding in result.findings]
    finding_paths = {finding.target_path for finding in findings}
    # §4.2: missing required target is a hole → RED with null coordinates.
    for path, value in arbiter_targets.items():
        if value is None:
            unreviewed[path] = "missing"
    for path, reason in sorted(unreviewed.items()):
        if path not in finding_paths:
            findings.append(_unreviewed_finding(path, reason))
            finding_paths.add(path)
    if resource_review_reason is not None and not findings:
        # Resource-only / zero-text NON_FINAL still needs a publishable finding (§4/§7).
        marker = next(iter(sorted(binary_manifest or ())), "resource-review")
        findings.append(_unreviewed_finding(marker, resource_review_reason))
    if unreviewed or resource_review_reason is not None:
        verdict = Verdict.RED
    elif results:
        verdict = _worst_verdict(results)
    else:
        verdict = Verdict.GREEN
    if (verdict is Verdict.GREEN) != (not findings):
        verdict = Verdict.RED if findings else Verdict.GREEN
    final_corrected = {
        path: corrected[path] for path in translated_files if path in corrected
    }
    for path, content in translated_files.items():
        if content is not None and path not in final_corrected:
            final_corrected[path] = content
    return final_corrected, CriticResult(verdict, tuple(findings))


def _derive_target_translations(
    source: bytes,
    source_plan: SourcePlan,
    translation_request: TranslationRequest,
    target: bytes,
    target_path: RepoPath,
) -> dict[str, str]:
    if translation_request != build_translation_request(source, source_plan):
        raise QualityInputError
    # REQUIREMENTS §2 / §4.1: YAML/Markdown plan diagnostics are soft. Critic UTF-8
    # corrections must still publish; derive maps best-effort or empty.
    try:
        target_plan = build_markdown_plan(source_plan.source_snapshot, target_path, target)
        verify_document_candidate(source, source_plan, target, target_plan)
    except (ProtectedMismatch, TypeError, ValueError, UnicodeError, yaml.YAMLError):
        raise QualityInputError from None
    target_fields = fields_of(target_plan)
    if len(target_fields) != len(translation_request.fields):
        raise QualityInputError
    values: dict[str, str] = {}
    for request_field, target_field in zip(translation_request.fields, target_fields, strict=True):
        source_groups: dict[int, tuple[tuple[ProtectedKind, bytes], ...]] = {}
        for placeholder in request_field.placeholders:
            if placeholder.group is not None:
                source_groups.setdefault(placeholder.group, ())
                source_groups[placeholder.group] += ((placeholder.kind, placeholder.source_bytes),)
        target_groups: dict[int, tuple[tuple[ProtectedKind, bytes], ...]] = {}
        for region in target_field.protected_regions:
            if region.group is not None:
                target_groups.setdefault(region.group, ())
                target_groups[region.group] += (
                    (region.kind, target[region.span.start : region.span.end]),
                )
        group_map: dict[int, int] = {}
        unused_source_groups = set(source_groups)
        for target_group, signature in target_groups.items():
            group_match = next(
                (
                    source_group
                    for source_group in unused_source_groups
                    if source_groups[source_group] == signature
                ),
                None,
            )
            if group_match is not None:
                group_map[target_group] = group_match
                unused_source_groups.remove(group_match)

        unused = list(request_field.placeholders)
        chunks: list[bytes] = []
        cursor = target_field.span.start
        for region in target_field.protected_regions:
            chunks.append(target[cursor : region.span.start])
            region_bytes = target[region.span.start : region.span.end]
            expected_group = group_map.get(region.group) if region.group is not None else None
            if region.group is not None and expected_group is None:
                chunks.append(region_bytes)
                cursor = region.span.end
                continue
            placeholder_match = next(
                (
                    placeholder
                    for placeholder in unused
                    if placeholder.kind is region.kind
                    and placeholder.source_bytes == region_bytes
                    and placeholder.group == expected_group
                ),
                None,
            )
            if placeholder_match is None:
                chunks.append(region_bytes)
                cursor = region.span.end
                continue
            chunks.append(placeholder_match.token.encode("ascii"))
            unused.remove(placeholder_match)
            cursor = region.span.end
        chunks.append(target[cursor : target_field.span.end])
        if unused:
            raise QualityInputError
        try:
            values[request_field.field_id] = field_request_text(
                target, target_plan, target_field, b"".join(chunks)
            )
        except UnicodeDecodeError:
            raise QualityInputError from None
    return values
