"""Yandex model clients with bounded, synchronously audited execution."""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import socket
import ssl
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Protocol, cast

from ydbdoc_review_ng.domain import ModelRole
from ydbdoc_review_ng.models.context import (
    ContextBudget,
    calculate_context_budget,
    serialize_json,
)
from ydbdoc_review_ng.models.types import (
    AttemptError,
    AttemptRecorder,
    AttemptResult,
    AttemptStatus,
    CostCalculator,
    ExecutionConfig,
    HttpRequest,
    HttpResponse,
    HttpTransport,
    ModelCallResult,
    ModelRequest,
    ModelToolCall,
    ModelUsage,
    TransportFailure,
    YandexCredentials,
    mutable_json,
)
from ydbdoc_review_ng.trace import write_trace

NATIVE_ENDPOINT = "https://llm.api.cloud.yandex.net/foundationModels/v1/completion"
OPENAI_ENDPOINT = "https://ai.api.cloud.yandex.net/v1/chat/completions"


class _ReadableResponse(Protocol):
    def read(self) -> bytes: ...


def _read_response(response: _ReadableResponse, /) -> bytes:
    try:
        return response.read()
    except http.client.IncompleteRead as error:
        raise TransportFailure(
            error,
            retryable=False,
            raw_response=bytes(error.partial),
        ) from None


class UrllibTransport:
    """Small standard-library transport; tests inject a callable instead."""

    def __call__(self, request: HttpRequest, /) -> HttpResponse:
        wire_request = urllib.request.Request(
            request.url,
            data=request.body,
            headers=dict(request.headers),
            method="POST",
        )
        try:
            with urllib.request.urlopen(wire_request, timeout=request.timeout_seconds) as response:
                return HttpResponse(response.status, _read_response(response))
        except urllib.error.HTTPError as error:
            return HttpResponse(error.code, _read_response(error))
        except (OSError, urllib.error.URLError) as error:
            write_trace("model", "transport", "fail", code=_transport_failure_code(error))
            raise TransportFailure(error, retryable=True) from None


def _transport_failure_code(error: OSError) -> str:
    # Never emit exception messages, dynamic class names, or request data.
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    for kind, code in (
        (TimeoutError, "timeout"),
        (ConnectionResetError, "connection_reset"),
        (ConnectionRefusedError, "connection_refused"),
        (socket.gaierror, "dns"),
        (ssl.SSLError, "tls"),
    ):
        if isinstance(reason, kind):
            return code
    return "unknown"


class _ParsedResponse:
    __slots__ = ("error", "model", "reasoning_content", "role", "status", "text", "tool_calls", "usage")

    def __init__(
        self,
        *,
        error: AttemptError | None,
        model: str | None,
        role: str | None,
        status: str | None,
        text: str | None,
        usage: ModelUsage,
        tool_calls: tuple[ModelToolCall, ...] = (),
        reasoning_content: str | None = None,
    ) -> None:
        self.error = error
        self.model = model
        self.role = role
        self.status = status
        self.text = text
        self.usage = usage
        self.tool_calls = tool_calls
        self.reasoning_content = reasoning_content


def _token(value: object) -> int | None:
    if type(value) is int and value >= 0:
        return value
    if type(value) is str and value.isdecimal():
        return int(value)
    return None


def _mapping(value: object) -> Mapping[str, object] | None:
    if type(value) is dict:
        return cast(Mapping[str, object], value)
    return None


def _string(value: object) -> str | None:
    return value if type(value) is str else None


def _usage_native(document: Mapping[str, object]) -> ModelUsage:
    result = _mapping(document.get("result"))
    usage = _mapping(result.get("usage")) if result is not None else None
    if usage is None:
        return ModelUsage()
    details = _mapping(usage.get("completionTokensDetails"))
    return ModelUsage(
        _token(usage.get("inputTextTokens")),
        _token(usage.get("completionTokens")),
        _token(usage.get("totalTokens")),
        _token(details.get("reasoningTokens")) if details is not None else None,
    )


def _usage_openai(document: Mapping[str, object]) -> ModelUsage:
    usage = _mapping(document.get("usage"))
    if usage is None:
        return ModelUsage()
    details = _mapping(usage.get("completion_tokens_details"))
    prompt_details = _mapping(usage.get("prompt_tokens_details"))
    return ModelUsage(
        _token(usage.get("prompt_tokens")),
        _token(usage.get("completion_tokens")),
        _token(usage.get("total_tokens")),
        _token(details.get("reasoning_tokens")) if details is not None else None,
        _token(prompt_details.get("cached_tokens")) if prompt_details is not None else None,
    )


def _parse_native(document: Mapping[str, object], role: ModelRole) -> _ParsedResponse:
    usage = _usage_native(document)
    result = _mapping(document.get("result"))
    alternatives = result.get("alternatives") if result is not None else None
    if type(alternatives) is not list or not alternatives:
        return _ParsedResponse(
            error=AttemptError.MALFORMED_RESPONSE,
            model=None,
            role=None,
            status=None,
            text=None,
            usage=usage,
        )
    alternative = _mapping(alternatives[0])
    message = _mapping(alternative.get("message")) if alternative is not None else None
    status = _string(alternative.get("status")) if alternative is not None else None
    text = _string(message.get("text")) if message is not None else None
    response_role = _string(message.get("role")) if message is not None else None
    model = _string(result.get("modelVersion")) if result is not None else None
    error = (
        AttemptError.CONTENT_FILTER
        if status == "ALTERNATIVE_STATUS_CONTENT_FILTER"
        else _semantic_error(status, "ALTERNATIVE_STATUS_FINAL", text, usage, role)
    )
    return _ParsedResponse(
        error=error,
        model=model,
        role=response_role,
        status=status,
        text=text,
        usage=usage,
    )


def _parse_tool_calls(message: Mapping[str, object] | None) -> tuple[ModelToolCall, ...]:
    if message is None:
        return ()
    raw = message.get("tool_calls")
    if raw is None:
        return ()
    if type(raw) is not list or not raw:
        return ()
    parsed: list[ModelToolCall] = []
    for item in raw:
        mapping = _mapping(item)
        if mapping is None:
            return ()
        call_id = _string(mapping.get("id"))
        function = _mapping(mapping.get("function"))
        if call_id is None or function is None:
            return ()
        name = _string(function.get("name"))
        arguments = function.get("arguments")
        if name is None:
            return ()
        if type(arguments) is dict:
            arguments_text = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
        elif type(arguments) is str:
            arguments_text = arguments
        else:
            return ()
        parsed.append(ModelToolCall(call_id, name, arguments_text))
    return tuple(parsed)


def _parse_openai(document: Mapping[str, object], role: ModelRole) -> _ParsedResponse:
    # Some local/test gateways expose the native Yandex envelope even when the
    # OpenAI-compatible endpoint was selected. Accept that envelope as a
    # compatibility response; real OpenAI responses continue through the strict
    # choices parser below.
    if type(document.get("choices")) is not list and "result" in document:
        return _parse_native(document, role)
    usage = _usage_openai(document)
    choices = document.get("choices")
    if type(choices) is not list or not choices:
        return _ParsedResponse(
            error=AttemptError.MALFORMED_RESPONSE,
            model=_string(document.get("model")),
            role=None,
            status=None,
            text=None,
            usage=usage,
        )
    choice = _mapping(choices[0])
    message = _mapping(choice.get("message")) if choice is not None else None
    status = _string(choice.get("finish_reason")) if choice is not None else None
    # content may be JSON null on tool_calls turns; distinguish missing key later.
    raw_content = None if message is None else message.get("content")
    text = _string(raw_content) if raw_content is not None else None
    response_role = _string(message.get("role")) if message is not None else None
    tool_calls = _parse_tool_calls(message)
    error = (
        AttemptError.CONTENT_FILTER
        if status == "content_filter"
        else _semantic_error(status, "stop", text, usage, role, tool_calls=tool_calls)
    )
    return _ParsedResponse(
        error=error,
        model=_string(document.get("model")),
        role=response_role,
        status=status,
        text=text,
        usage=usage,
        tool_calls=tool_calls,
        reasoning_content=_string(message.get("reasoning_content")) if message else None,
    )


def _semantic_error(
    status: str | None,
    final_status: str,
    text: str | None,
    usage: ModelUsage,
    role: ModelRole,
    *,
    tool_calls: tuple[ModelToolCall, ...] = (),
) -> AttemptError | None:
    if status is None:
        return AttemptError.MALFORMED_RESPONSE
    # Intermediate OpenAI tool turn: finish_reason=tool_calls with content=null.
    if status == "tool_calls" and tool_calls:
        return None
    if status != final_status:
        return AttemptError.NON_FINAL
    if text is None:
        return AttemptError.MALFORMED_RESPONSE
    if not text:
        return AttemptError.EMPTY_TEXT
    if role is ModelRole.TRANSLATE and usage.reasoning_tokens not in {None, 0}:
        return AttemptError.REASONING_NOT_DISABLED
    return None


def _document(body: bytes) -> Mapping[str, object] | None:
    try:
        decoded = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return _mapping(decoded)


def _provider_status(document: Mapping[str, object] | None) -> str | None:
    if document is None:
        return None
    for key in ("code", "status"):
        value = _string(document.get(key))
        if value is None and type(document.get(key)) is int:
            value = str(document[key])
        if value is not None:
            return value
    error = _mapping(document.get("error"))
    if error is None:
        return None
    for key in ("code", "status"):
        value = _string(error.get(key))
        if value is None and type(error.get(key)) is int:
            value = str(error[key])
        if value is not None:
            return value
    return None


def _provider_cost(document: Mapping[str, object] | None) -> Decimal | None:
    if document is None:
        return None
    billing = _mapping(document.get("billing"))
    if billing is None:
        return None
    value = billing.get("costRub")
    if type(value) not in {str, int, float} or type(value) is bool:
        return None
    try:
        cost = Decimal(str(value))
    except InvalidOperation:
        return None
    return cost if cost >= 0 else None


# Keep the existing 256K output cap when moving to V4.1 Flash. Its larger
# provider output allowance must not silently increase generation or budget.
_DEEPSEEK_FLASH_MAX_OUTPUT_TOKENS = 262_144


def _context_retry_body(document: Mapping[str, object] | None, body: bytes) -> bytes | None:
    """Use provider token counts to lower output only; never truncate input."""
    error = None if document is None else _mapping(document.get("error"))
    message = None if error is None else error.get("message")
    if not isinstance(message, str):
        return None
    match = re.search(
        r"maximum context length of (\d{1,9}) tokens.*?"
        r"(\d{1,9}) tokens from the input messages",
        message,
        re.DOTALL,
    )
    if match is None:
        return None
    available = int(match[1]) - int(match[2])
    payload = json.loads(body)
    previous = payload.get("max_tokens")
    if type(previous) is not int or not 0 < available < previous:
        return None
    payload["max_tokens"] = available
    return serialize_json(payload)


class _BaseYandexClient:
    endpoint: str

    def __init__(
        self,
        credentials: YandexCredentials,
        transport: HttpTransport,
        recorder: AttemptRecorder,
        *,
        pricing: CostCalculator | None = None,
        execution: ExecutionConfig | None = None,
        now: Callable[[], datetime] | None = None,
        timeout_seconds: float = 600.0,
        context_output_caps: dict[str, int] | None = None,
    ) -> None:
        self.credentials = credentials
        self._transport = transport
        self._recorder = recorder
        self._pricing = pricing
        self._execution = execution or ExecutionConfig()
        self._now = now or (lambda: datetime.now(UTC))
        self._timeout_seconds = timeout_seconds
        self._context_output_caps = context_output_caps

    def __repr__(self) -> str:
        return f"{type(self).__name__}(credentials=<redacted>)"

    def _payload(
        self, request: ModelRequest, model_uri: str, max_tokens: int
    ) -> dict[str, object]:
        raise NotImplementedError

    def _headers(self) -> dict[str, str]:
        raise NotImplementedError

    def _parse(self, document: Mapping[str, object], role: ModelRole) -> _ParsedResponse:
        raise NotImplementedError

    def prepare_request(self, request: ModelRequest, /) -> ContextBudget:
        model_uri = normalize_model_uri(request.model, self.credentials.folder_id)
        max_tokens_cap = request.max_output_tokens
        if {"deepseek-v4-flash", "deepseek-v4.1-flash"}.intersection(model_uri.split("/")):
            max_tokens_cap = min(
                max_tokens_cap if max_tokens_cap is not None else _DEEPSEEK_FLASH_MAX_OUTPUT_TOKENS,
                _DEEPSEEK_FLASH_MAX_OUTPUT_TOKENS,
            )
        return calculate_context_budget(
            lambda max_tokens: serialize_json(self._payload(request, model_uri, max_tokens)),
            max_tokens_cap=max_tokens_cap,
        )

    def invoke(self, request: ModelRequest, /) -> ModelCallResult:
        if request.role is ModelRole.TRANSLATE and "gpt-oss" in request.model.lower():
            return ModelCallResult(None, AttemptError.UNSUPPORTED_MODEL, ())
        body = self.prepare_request(request).body
        original_body_key = hashlib.sha256(body).hexdigest()
        if self._context_output_caps is not None:
            cap = self._context_output_caps.get(original_body_key)
            payload = json.loads(body)
            if cap is not None and type(payload.get("max_tokens")) is int:
                payload["max_tokens"] = min(payload["max_tokens"], cap)
                body = serialize_json(payload)
        wire_request = HttpRequest(
            self.endpoint,
            self._headers(),
            body,
            self._timeout_seconds,
        )
        attempts: list[AttemptResult] = []
        max_attempts = min(self._execution.max_attempts, 2)
        for attempt_number in range(1, max_attempts + 1):
            started_at = self._now()
            try:
                response = self._transport(wire_request)
            except TransportFailure as failure:
                cost = failure.billable_cost_rub
                if cost is None and self._pricing is not None:
                    cost = self._pricing(request.model, failure.usage)
                attempt = AttemptResult(
                    attempt_number,
                    request.role,
                    request.model,
                    request,
                    body,
                    started_at,
                    self._now(),
                    AttemptStatus.FAILED,
                    AttemptError.TRANSPORT,
                    None,
                    failure.raw_response,
                    None,
                    None,
                    None,
                    None,
                    failure.usage,
                    cost,
                )
                self._recorder(attempt)
                attempts.append(attempt)
                return ModelCallResult(None, AttemptError.TRANSPORT, tuple(attempts))
            document = _document(response.body)
            parsed = (
                self._parse(document, request.role)
                if document is not None
                else _ParsedResponse(
                    error=AttemptError.MALFORMED_RESPONSE,
                    model=None,
                    role=None,
                    status=None,
                    text=None,
                    usage=ModelUsage(),
                )
            )
            response_status = (
                parsed.status
                if parsed.status is not None
                else _provider_status(document)
            )
            cost = response.billable_cost_rub
            if cost is None:
                cost = _provider_cost(document)
            if cost is None and self._pricing is not None:
                cost = self._pricing(request.model, parsed.usage)
            error: AttemptError | None
            if response_status in {"content_filter", "ALTERNATIVE_STATUS_CONTENT_FILTER"}:
                error = AttemptError.CONTENT_FILTER
            elif 200 <= response.status_code < 300:
                error = parsed.error
            else:
                error = AttemptError.HTTP_STATUS
            status = AttemptStatus.SUCCEEDED if error is None else AttemptStatus.FAILED
            attempt = AttemptResult(
                attempt_number,
                request.role,
                request.model,
                request,
                body,
                started_at,
                self._now(),
                status,
                error,
                response.status_code,
                response.body,
                response_status,
                parsed.model,
                parsed.role,
                parsed.text,
                parsed.usage,
                cost,
            )
            self._recorder(attempt)
            attempts.append(attempt)
            if error is None:
                return ModelCallResult(
                    parsed.text, None, tuple(attempts), parsed.tool_calls, parsed.reasoning_content
                )
            if response.status_code == 400:
                retry_body = _context_retry_body(document, body)
                if retry_body is not None:
                    # Preserve the correction for an outer retry even when this
                    # invocation owns only one HTTP attempt. No prompt is cached.
                    if self._context_output_caps is not None:
                        self._context_output_caps[original_body_key] = json.loads(retry_body)["max_tokens"]
                    if attempt_number < max_attempts:
                        body = retry_body
                        wire_request = replace(wire_request, body=body)
                        continue
            if error is AttemptError.CONTENT_FILTER and attempt_number < max_attempts:
                continue
            return ModelCallResult(None, error, tuple(attempts))
        raise AssertionError("bounded attempt loop exhausted without returning")


class NativeYandexClient(_BaseYandexClient):
    endpoint = NATIVE_ENDPOINT

    def _payload(
        self, request: ModelRequest, model_uri: str, max_tokens: int
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "modelUri": model_uri,
            "completionOptions": {
                "stream": False,
                "temperature": 0,
                "maxTokens": str(max_tokens),
                "reasoningOptions": {"mode": "DISABLED"},
            },
            "messages": [{"role": "user", "text": request.prompt}],
        }
        if request.schema is not None:
            payload["jsonSchema"] = {"schema": mutable_json(request.schema)}
        return payload

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Api-Key {self.credentials.api_key}",
            "Content-Type": "application/json",
            "x-folder-id": self.credentials.folder_id,
        }

    def _parse(self, document: Mapping[str, object], role: ModelRole) -> _ParsedResponse:
        return _parse_native(document, role)


def openai_payload(
    request: ModelRequest, model_uri: str, max_tokens: int
) -> dict[str, object]:
    if request.messages is not None:
        messages = cast(list[dict[str, object]], mutable_json(request.messages))
    else:
        messages = []
        if request.developer_prompt is not None:
            messages.append({"role": "developer", "content": request.developer_prompt})
        messages.append({"role": "user", "content": request.prompt})
    payload: dict[str, object] = {
        "model": model_uri,
        "stream": False,
        "temperature": 0,
        "max_tokens": max_tokens,
        "reasoning_effort": {
            ModelRole.CRITIC: "medium",
            ModelRole.ARBITER: "none",
        }.get(request.role, "none"),
        "messages": messages,
    }
    if request.tools is not None:
        payload["tools"] = mutable_json(request.tools)
        if request.tool_choice is not None:
            payload["tool_choice"] = request.tool_choice
    if request.schema is not None:
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": "model_response",
                "strict": True,
                "schema": mutable_json(request.schema),
            },
        }
    return payload


class YandexOpenAIClient(_BaseYandexClient):
    endpoint = OPENAI_ENDPOINT

    def _payload(
        self, request: ModelRequest, model_uri: str, max_tokens: int
    ) -> dict[str, object]:
        return openai_payload(request, model_uri, max_tokens)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Api-Key {self.credentials.api_key}",
            "Content-Type": "application/json",
            "OpenAI-Project": self.credentials.folder_id,
        }

    def _parse(self, document: Mapping[str, object], role: ModelRole) -> _ParsedResponse:
        return _parse_openai(document, role)


def normalize_model_uri(model: str, folder_id: str) -> str:
    return model if model.startswith("gpt://") else f"gpt://{folder_id}/{model}"
