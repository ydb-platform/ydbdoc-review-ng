"""Run one tool-using critic chunk against a ModelExecutor."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from typing import Any

from ydbdoc_review_ng.domain import ModelRole
from ydbdoc_review_ng.models import ModelCallResult, ModelRequest, ModelToolCall
from ydbdoc_review_ng.models.types import AttemptError
from ydbdoc_review_ng.quality.delta_scope import PatchOutsideDelta
from ydbdoc_review_ng.quality.tool_loop import (
    CRITIC_TOOLS,
    CriticToolLoop,
    LoopFailureReason,
    ProtocolError,
    ToolCall,
    ToolLoopResult,
)
from ydbdoc_review_ng.quality.workspace import CriticWorkspace, ToolError, ToolErrorReason
from ydbdoc_review_ng.trace import write_trace

# Live BlobDepot (#54924): default 12 exhausted before finish on ~200-line pages
# while DeepSeek kept returning tool_calls (HTTP 200). Raise the floor so a
# surgical session can complete; operators may still override via env.
_DEFAULT_MAX_TOOL_TURNS = 32
_PROTOCOL_RETRY_HINTS = {
    "apply_patch must be alone in a turn": (
        "patch_not_alone", "Call apply_patch alone, then read the touched lines.",
    ),
    "finish must be alone": (
        "finish_not_alone", "The finish tool call must be alone in its turn.",
    ),
    "only read allowed while pending_reread": (
        "pending_reread", "Read the touched draft lines before any other tool call.",
    ),
    "missing tool_calls": (
        "missing_tool_calls", "Respond only with tool calls. Use finish to end the review.",
    ),
    "bad json args": (
        "bad_tool_arguments", "Provide a valid JSON object that matches the tool schema.",
    ),
    "args not object": (
        "bad_tool_arguments", "Provide a JSON object as the tool arguments.",
    ),
}


def _max_tool_turns(environment: Mapping[str, str] | None) -> int:
    raw = "" if environment is None else environment.get("YDBDOC_CRITIC_MAX_TOOL_TURNS", "")
    raw = raw.strip() if raw else ""
    if not raw:
        return _DEFAULT_MAX_TOOL_TURNS
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULT_MAX_TOOL_TURNS
    return value if value >= 1 else _DEFAULT_MAX_TOOL_TURNS


def _workspace_for_chunk(
    *,
    source_path: str,
    target_path: str,
    source_bytes: bytes,
    draft_bytes: bytes | None,
    glossary_files: Mapping[str, bytes],
    presentation_reference: bytes | None,
    toc_snapshots: Mapping[str, Mapping[str, str | None]] | None,
    validate_patch: Callable[[bytes], None] | None,
) -> CriticWorkspace:
    read_only: dict[str, bytes] = {source_path: source_bytes}
    for path, content in glossary_files.items():
        read_only[path] = content
    if presentation_reference is not None:
        read_only[f"presentation-reference/{target_path}"] = presentation_reference
    if toc_snapshots:
        for path, snapshot in toc_snapshots.items():
            before = snapshot.get("before")
            after = snapshot.get("after")
            if before is not None:
                read_only[f"toc-snapshot/{path}/before"] = before.encode("utf-8")
            if after is not None:
                read_only[f"toc-snapshot/{path}/after"] = after.encode("utf-8")
    return CriticWorkspace(
        writable_path=target_path,
        writable_bytes=b"" if draft_bytes is None else draft_bytes,
        read_only=read_only,
        validate_patch=validate_patch,
    )


def build_critic_tool_request(
    *,
    model: str,
    messages: list[dict[str, Any]],
    max_output_tokens: int = 4096,
    tool_choice: str | None = "auto",
    prompt: str = "critic-tool-turn",
    developer_prompt: str | None = None,
) -> ModelRequest:
    return ModelRequest(
        ModelRole.CRITIC,
        model,
        prompt,
        None,
        developer_prompt=developer_prompt,
        max_output_tokens=max_output_tokens,
        tools=CRITIC_TOOLS,
        messages=messages,
        tool_choice=tool_choice,
    )


def initial_critic_messages(
    *,
    developer_prompt: str,
    user_prompt: str,
) -> list[dict[str, Any]]:
    return [
        {"role": "developer", "content": developer_prompt},
        {"role": "user", "content": user_prompt},
    ]


def _to_tool_calls(result: ModelCallResult) -> list[ToolCall]:
    if result.failure is not None:
        raise ProtocolError(LoopFailureReason.TOOL_ERROR, result.failure.value)
    if not result.tool_calls:
        raise ProtocolError(LoopFailureReason.PROTOCOL, "missing tool_calls")
    return [
        ToolCall(call.id, call.name, call.arguments)
        for call in result.tool_calls
    ]


def run_tool_critic_chunk(
    invoke: Callable[[ModelRequest], ModelCallResult],
    *,
    model: str,
    source_path: str,
    target_path: str,
    source_bytes: bytes,
    draft_bytes: bytes | None,
    glossary_files: Mapping[str, bytes],
    developer_prompt: str,
    user_prompt: str,
    validate_files: Callable[[Mapping[str, bytes]], None],
    presentation_reference: bytes | None = None,
    toc_snapshots: Mapping[str, Mapping[str, str | None]] | None = None,
    after_patch: Callable[[bytes], None] | None = None,
    environment: Mapping[str, str] | None = None,
    before_model_call: Callable[[], None] | None = None,
) -> ToolLoopResult:
    """Run up to two full tool sessions; publish workspace bytes on success."""

    max_turns = _max_tool_turns(environment)

    def validate_patch(candidate: bytes) -> None:
        if after_patch is None:
            return
        try:
            after_patch(candidate)
        except PatchOutsideDelta:
            write_trace(
                "critic", "apply_patch", "fail", code="patch_outside_delta", stage="tool_turn"
            )
            raise
        except ToolError as error:
            raise ProtocolError(
                LoopFailureReason.TOOL_ERROR, error.detail or error.reason.value
            ) from error

    def workspace_factory() -> CriticWorkspace:
        return _workspace_for_chunk(
            source_path=source_path,
            target_path=target_path,
            source_bytes=source_bytes,
            draft_bytes=draft_bytes,
            glossary_files=glossary_files,
            presentation_reference=presentation_reference,
            toc_snapshots=toc_snapshots,
            validate_patch=validate_patch if after_patch is not None else None,
        )

    initial = initial_critic_messages(
        developer_prompt=developer_prompt, user_prompt=user_prompt
    )

    def complete(
        messages: list[dict[str, object]], tools: list[dict[str, object]]
    ) -> Any:
        del tools
        if before_model_call is not None:
            before_model_call()
        request = build_critic_tool_request(
            model=model,
            messages=messages,
            prompt=user_prompt,
            developer_prompt=developer_prompt,
        )
        result = invoke(request)
        # Attach tool_calls onto a tiny namespace object for CriticToolLoop.
        class _Turn:
            def __init__(self, calls: list[ToolCall]) -> None:
                self.tool_calls = calls

        return _Turn(_to_tool_calls(result))

    last_failure = LoopFailureReason.NO_FINISH
    last_detail = ""
    retry_hint = ""
    for _attempt in range(2):
        workspace = workspace_factory()
        loop = CriticToolLoop(workspace, max_tool_turns=max_turns)
        messages: list[dict[str, object]] = list(initial)
        if _attempt and last_detail == AttemptError.NON_FINAL.value:
            messages.insert(
                1,
                {
                    "role": "developer",
                    "content": (
                        "The previous session did not produce a complete tool response. "
                        "The workspace has restarted from the original draft; previous "
                        "session edits are not retained. Use smaller sequential apply_patch "
                        "calls within the tool's changed-span limits and the per-turn output budget. "
                        "Read touched lines after each patch. Finish only after the required "
                        "article is complete; final validation still applies."
                    ),
                },
            )
        elif retry_hint:
            messages[0] = {
                "role": "developer",
                "content": (
                    f"{developer_prompt}\n\n"
                    "A tool call in the previous session was rejected. "
                    "The workspace has restarted from the original draft. " + retry_hint
                ),
            }
        stage = "model_response"
        try:
            while not loop.finished:
                stage = "model_response"
                turn = complete(messages, CRITIC_TOOLS)
                tool_calls = list(turn.tool_calls)
                messages.append(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": call.id,
                                "type": "function",
                                "function": {
                                    "name": call.name,
                                    "arguments": call.arguments,
                                },
                            }
                            for call in tool_calls
                        ],
                    }
                )
                stage = "tool_turn"
                results = loop.handle_turn(tool_calls)
                for item in results:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": item.tool_call_id,
                            "content": item.content,
                        }
                    )
            stage = "file_validation"
            reviewed = {target_path: workspace.writable_bytes()}
            validate_files(reviewed)
            return ToolLoopResult(ok=True, reviewed_bytes=workspace.writable_bytes())
        except ProtocolError as error:
            last_failure = error.reason
            last_detail = error.detail
            code, retry_hint = _PROTOCOL_RETRY_HINTS.get(error.detail, (error.reason.value, ""))
            write_trace(
                "critic", "tool_session", "fail",
                attempt=_attempt + 1, code=code, stage=stage,
            )
            continue
        except (ToolError, ValueError, TypeError, UnicodeError) as error:
            # Do not catch RuntimeError: PersistenceError and other infra failures
            # must abort the job, not convert into an unreviewed RED retry.
            last_failure = LoopFailureReason.TOOL_ERROR
            last_detail = str(error)
            code = error.reason.value if isinstance(error, ToolError) else last_failure.value
            write_trace(
                "critic", "tool_session", "fail",
                attempt=_attempt + 1, code=code, stage=stage, error_type=type(error).__name__,
            )
            continue
    return ToolLoopResult(
        ok=False,
        reviewed_bytes=None,
        failure_reason=last_failure,
        detail=last_detail,
    )


def toc_target_only_guard(
    *,
    source_after: bytes,
    protected_refs: frozenset[str],
) -> Callable[[bytes], None]:
    """Reject patches that drop target-only TOC refs (REQUIREMENTS §3.6)."""

    def _check(candidate: bytes) -> None:
        from ydbdoc_review_ng.toc_delta import (
            TocDeltaError,
            target_only_toc_references,
        )

        try:
            remaining = set(target_only_toc_references(source_after, candidate))
        except (TocDeltaError, UnicodeDecodeError) as error:
            raise ToolError(ToolErrorReason.INVALID_PATCH, "toc parse") from error
        missing = protected_refs - remaining
        if missing:
            raise ToolError(
                ToolErrorReason.INVALID_PATCH,
                f"toc target-only removed: {sorted(missing)}",
            )

    return _check


def model_tool_call_result(*calls: ModelToolCall) -> ModelCallResult:
    return ModelCallResult(None, None, (), calls)


def env_max_tool_turns() -> int:
    return _max_tool_turns(os.environ)
