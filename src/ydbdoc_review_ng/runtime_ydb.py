"""Lazy YDB query-service executor. SDK import/connection happens at the first audit write."""

from __future__ import annotations

import importlib
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from ydbdoc_review_ng.persistence import PersistenceError
from ydbdoc_review_ng.trace import write_trace

DEFAULT_YDB_ENDPOINT = "grpcs://ydb.serverless.yandexcloud.net:2135"
DEFAULT_YDB_DATABASE = "/ru-central1/b1g7gqj2vnq67gjseuva/etns0641qf73btm7j21k"


# Public diagnostics must never include SDK messages, discovery details or payloads.
_SAFE_ERROR_TYPES = frozenset(
    [
        "Aborted",
        "AlreadyExists",
        "BadRequest",
        "BadSession",
        "Cancelled",
        "ClientInternalError",
        "ConnectionError",
        "ConnectionFailure",
        "ConnectionLost",
        "DeadlineExceed",
        "Error",
        "ExternalError",
        "GenericError",
        "InternalError",
        "NotFound",
        "Overloaded",
        "PreconditionFailed",
        "SchemeError",
        "SessionBusy",
        "SessionExpired",
        "SessionPoolClosed",
        "SessionPoolEmpty",
        "Timeout",
        "TruncatedResponseError",
        "Unauthenticated",
        "Unauthorized",
        "Unavailable",
        "Undetermined",
        "UnexpectedGrpcMessage",
        "Unimplemented",
        "Unsupported",
        "ImportError",
        "ModuleNotFoundError",
        "ValueError",
        "TypeError",
        "AttributeError",
        "PersistenceError",
    ]
)
_SAFE_STATUS_CODES = frozenset(
    [
        "BAD_REQUEST",
        "UNAUTHORIZED",
        "INTERNAL_ERROR",
        "ABORTED",
        "UNAVAILABLE",
        "OVERLOADED",
        "SCHEME_ERROR",
        "GENERIC_ERROR",
        "TIMEOUT",
        "BAD_SESSION",
        "PRECONDITION_FAILED",
        "ALREADY_EXISTS",
        "NOT_FOUND",
        "SESSION_EXPIRED",
        "CANCELLED",
        "UNDETERMINED",
        "UNSUPPORTED",
        "SESSION_BUSY",
        "EXTERNAL_ERROR",
        "CONNECTION_LOST",
        "CONNECTION_FAILURE",
        "DEADLINE_EXCEEDED",
        "CLIENT_INTERNAL_ERROR",
        "UNIMPLEMENTED",
        "UNAUTHENTICATED",
        "SESSION_POOL_EMPTY",
        "SESSION_POOL_CLOSED",
    ]
)


def _safe_failure_details(error: Exception) -> tuple[str, str]:
    error_type = type(error).__name__
    if error_type not in _SAFE_ERROR_TYPES:
        return "UnknownError", "unknown"
    # SDK exceptions expose a StatusCode enum. Unknown/custom descriptors must not
    # replace the original failure or disclose arbitrary diagnostic strings.
    try:
        code = getattr(getattr(error, "status", None), "name", None)
    except Exception:  # noqa: BLE001 - diagnostics must preserve the original failure.
        code = None
    return error_type, code if type(code) is str and code in _SAFE_STATUS_CODES else "unknown"


def parameter_types(parameters: Mapping[str, object]) -> dict[str, str]:
    types = {
        "pr_number": "Uint64",
        "source_pr": "Uint64",
        "trigger_pr": "Uint64",
        "source_sha": "Utf8?" if parameters.get("source_sha") is None else "Utf8",
        "job_id": "Utf8?" if parameters.get("job_id") is None else "Utf8",
        "target_path": "Utf8?" if parameters.get("target_path") is None else "Utf8",
        "consumed_by_job_id": "Utf8?",
        "state": "String",
        "source_inventory": "String",
        "scope_target_paths": "String",
        "request": "String",
        "response": "String?",
        "cost_rub": "Decimal(22,9)?",
        "target_sha": "Utf8?",
        "error": "Utf8?",
    }
    return {
        name: types.get(
            name, "Timestamp" if name.endswith("_at") or name in {"start", "end"} else "Utf8"
        )
        for name in parameters
    }


class SDKExecutor:
    def __init__(
        self, endpoint: str, database: str, token: str, service_account_key: str = ""
    ) -> None:
        self._endpoint, self._database, self._token = endpoint, database, token
        self._service_account_key = service_account_key
        self._pool: Any = None
        self._driver: Any = None

    def close(self) -> None:
        pool, self._pool = self._pool, None
        driver, self._driver = self._driver, None
        try:
            try:
                if pool is not None:
                    pool.stop()
            finally:
                if driver is not None:
                    driver.stop()
        except Exception:  # noqa: BLE001 - SDK diagnostics may contain credentials.
            raise PersistenceError("YDB shutdown failed") from None

    def execute(
        self, statement: str, parameters: Mapping[str, object], /
    ) -> Sequence[Mapping[str, object]]:
        stage = "sdk_import"
        try:
            sdk = importlib.import_module("ydb")
            if self._pool is None:
                stage = "configuration"
                if (
                    not self._endpoint
                    or not self._database
                    or not (self._token or self._service_account_key)
                ):
                    raise PersistenceError("YDB configuration is incomplete")
                stage = "credentials"
                credentials = (
                    sdk.AccessTokenCredentials(self._token)
                    if self._token
                    else sdk.iam.ServiceAccountCredentials.from_content(self._service_account_key)
                )
                stage = "driver_create"
                self._driver = sdk.Driver(
                    endpoint=self._endpoint,
                    database=self._database,
                    credentials=credentials,
                )
                stage = "driver_wait"
                self._driver.wait(timeout=30, fail_fast=True)
                stage = "session_pool"
                self._pool = sdk.QuerySessionPool(self._driver)
            stage = "parameters"
            declarations = []
            values = {}
            for name, type_name in parameter_types(parameters).items():
                optional = type_name.endswith("?")
                base = type_name.rstrip("?")
                value_type = (
                    sdk.DecimalType(22, 9)
                    if base.startswith("Decimal")
                    else getattr(sdk.PrimitiveType, base)
                )
                if optional:
                    value_type = sdk.OptionalType(value_type)
                declarations.append(f"DECLARE ${name} AS {type_name};")
                values["$" + name] = sdk.TypedValue(parameters[name], value_type)
            stage = "query"
            results = self._pool.execute_with_retries(
                "\n".join(declarations) + "\n" + statement, values
            )
            stage = "result_decode"
            # The SDK decodes native YDB Timestamp values as naive UTC datetimes.
            return [
                {
                    name: value.replace(tzinfo=UTC)
                    if isinstance(value, datetime) and value.tzinfo is None
                    else value
                    for name, value in row.items()
                }
                for result in results
                for row in result.rows
            ]
        except Exception as error:  # noqa: BLE001 - SDK diagnostics may contain credentials.
            error_type, code = _safe_failure_details(error)
            write_trace("ydb_sdk", "execute", "fail", stage=stage, error_type=error_type, code=code)
            raise PersistenceError("YDB query execution failed") from None
