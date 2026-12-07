import sys
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from ydbdoc_review_ng.runtime_ydb import SDKExecutor, parameter_types


@pytest.mark.parametrize(
    ("source_sha", "expected_type"),
    [
        ("a" * 40, "Utf8"),
        (None, "Utf8?"),
    ],
)
def test_parameter_types_binds_source_sha_by_nullability(source_sha, expected_type) -> None:
    assert parameter_types({"source_sha": source_sha}) == {"source_sha": expected_type}


def test_non_null_job_and_continuation_parameters_have_explicit_sdk_types() -> None:
    assert parameter_types(
        {
            "source_sha": None,
            "job_id": "job-1",
            "source_pr": 42,
            "trigger_pr": 52,
            "state": b"{}",
            "created_at": object(),
            "target_sha": None,
            "consumed_by_job_id": None,
        }
    ) == {
        "source_sha": "Utf8?",
        "job_id": "Utf8",
        "source_pr": "Uint64",
        "trigger_pr": "Uint64",
        "state": "String",
        "created_at": "Timestamp",
        "target_sha": "Utf8?",
        "consumed_by_job_id": "Utf8?",
    }


def test_sdk_naive_utc_timestamp_is_returned_as_aware_utc(monkeypatch) -> None:
    naive = datetime(2026, 9, 21, 9, 17, 2, 123456)  # noqa: DTZ001 - SDK returns naive UTC.
    rows = [{"created_at": naive, "state": b"{}", "target_sha": None}]
    pool = SimpleNamespace(execute_with_retries=lambda query, params: [SimpleNamespace(rows=rows)])
    sdk = SimpleNamespace(
        Driver=lambda **kwargs: SimpleNamespace(wait=lambda **kwargs: None),
        QuerySessionPool=lambda driver: pool,
        AccessTokenCredentials=lambda token: object(),
    )
    monkeypatch.setitem(sys.modules, "ydb", sdk)

    result = SDKExecutor("grpcs://example.test", "/database", "secret").execute("SELECT 1", {})

    assert result == [
        {
            "created_at": datetime(2026, 9, 21, 9, 17, 2, 123456, tzinfo=UTC),
            "state": b"{}",
            "target_sha": None,
        }
    ]
    assert rows[0]["created_at"] is naive


@pytest.mark.parametrize(
    ("parameter", "value", "declaration", "value_type"),
    [
        ("job_id", "job-1", "DECLARE $job_id AS Utf8;", "Utf8"),
        ("job_id", None, "DECLARE $job_id AS Utf8?;", "Optional<Utf8>"),
        (
            "target_path",
            "en/concepts/overview.md",
            "DECLARE $target_path AS Utf8;",
            "Utf8",
        ),
        ("target_path", None, "DECLARE $target_path AS Utf8?;", "Optional<Utf8>"),
    ],
)
def test_sdk_executor_binds_attempt_parameters_by_nullability(
    monkeypatch, parameter, value, declaration, value_type
) -> None:
    calls = []
    pool = SimpleNamespace(
        execute_with_retries=lambda query, params: calls.append((query, params)) or []
    )
    sdk = SimpleNamespace(
        Driver=lambda **kwargs: SimpleNamespace(wait=lambda **kwargs: None),
        QuerySessionPool=lambda driver: pool,
        AccessTokenCredentials=lambda token: object(),
        PrimitiveType=SimpleNamespace(Utf8="Utf8"),
        OptionalType=lambda item: f"Optional<{item}>",
        TypedValue=lambda value, item_type: (value, item_type),
    )
    monkeypatch.setitem(sys.modules, "ydb", sdk)

    SDKExecutor("grpcs://example.test", "/database", "secret").execute(
        f"SELECT ${parameter}", {parameter: value}
    )

    assert declaration in calls[0][0]
    assert calls[0][1] == {f"${parameter}": (value, value_type)}


def test_sdk_executor_stops_pool_and_driver_once(monkeypatch) -> None:
    stopped = []
    pool = SimpleNamespace(
        execute_with_retries=lambda query, params: [],
        stop=lambda: stopped.append("pool"),
    )
    driver = SimpleNamespace(
        wait=lambda **kwargs: None,
        stop=lambda: stopped.append("driver"),
    )
    sdk = SimpleNamespace(
        Driver=lambda **kwargs: driver,
        QuerySessionPool=lambda supplied: pool,
        AccessTokenCredentials=lambda token: object(),
    )
    monkeypatch.setitem(sys.modules, "ydb", sdk)
    executor = SDKExecutor("grpcs://example.test", "/database", "secret")
    executor.execute("SELECT 1", {})

    executor.close()
    executor.close()

    assert stopped == ["pool", "driver"]


def test_create_runtime_shuts_down_its_owned_ydb_executor_once(monkeypatch) -> None:
    import ydbdoc_review_ng.runtime as runtime_module

    stopped = []

    class Executor:
        def __init__(self, endpoint, database, token, service_account_key):
            pass

        def execute(self, statement, parameters):
            return []

        def close(self):
            stopped.append("executor")

    monkeypatch.setattr(runtime_module, "SDKExecutor", Executor)
    runtime = runtime_module.create_runtime(environment={})

    runtime.shutdown()
    runtime.shutdown()

    assert stopped == ["executor"]


def test_create_runtime_composes_distinct_github_read_and_mutation_credentials(monkeypatch) -> None:
    import ydbdoc_review_ng.runtime as runtime_module

    credentials = []

    def github_http(read_token, mutation_token):
        credentials.append((read_token, mutation_token))
        return lambda method, path, payload: None

    executor = SimpleNamespace(execute=lambda statement, parameters: [], close=lambda: None)
    monkeypatch.setattr(runtime_module, "GitHubHTTP", github_http)

    runtime = runtime_module.create_runtime(
        environment={
            "YDBDOC_GITHUB_READ_TOKEN": "read-token",
            "YDB_GH_TOKEN": "mutation-token",
        },
        ydb_executor=executor,
    )

    assert credentials == [("read-token", "mutation-token")]
    runtime.shutdown()


def test_create_runtime_validates_candidate_without_diplodoc(monkeypatch, tmp_path) -> None:
    import ydbdoc_review_ng.diplodoc as diplodoc_module
    import ydbdoc_review_ng.runtime as runtime_module
    import ydbdoc_review_ng.runtime_content as content_module

    events = []
    captured = {}

    def validate_content(self, snapshot, candidate, plan):
        events.append("candidate")

    def forbidden_build(*args, **kwargs):
        raise AssertionError("semantic runtime accessed the Diplodoc builder")

    def make_publisher(github, build_plan, validate_plan):
        captured["validate_plan"] = validate_plan
        return SimpleNamespace()

    executor = SimpleNamespace(execute=lambda statement, parameters: [], close=lambda: None)
    monkeypatch.setattr(content_module.RuntimeContent, "validate_plan", validate_content)
    for name in ("__init__", "validate_baseline", "__call__"):
        monkeypatch.setattr(diplodoc_module.DiplodocBuildValidator, name, forbidden_build)
    monkeypatch.setattr(runtime_module, "GitPublicationAdapter", make_publisher)

    runtime = runtime_module.create_runtime(
        environment={"YDBDOC_DOCS_ROOT": str(tmp_path / "ydb/docs")},
        ydb_executor=executor,
    )
    captured["validate_plan"](object(), object(), object())

    assert events == ["candidate"]
    runtime.shutdown()


@pytest.mark.parametrize("stage", ["credentials", "driver_wait", "session_pool", "query"])
def test_sdk_failure_reports_only_allowlisted_stage_class_and_status(monkeypatch, capsys, stage):
    import json

    from ydbdoc_review_ng.persistence import PersistenceError

    class ConnectionFailure(Exception):
        status = SimpleNamespace(name="CONNECTION_FAILURE")

    def fail(*args, **kwargs):
        raise ConnectionFailure("private endpoint, token, service-account key and query payload")

    sdk = SimpleNamespace(
        Driver=lambda **kwargs: SimpleNamespace(
            wait=fail if stage == "driver_wait" else lambda **kw: None
        ),
        QuerySessionPool=fail
        if stage == "session_pool"
        else lambda driver: SimpleNamespace(execute_with_retries=fail),
        AccessTokenCredentials=fail if stage == "credentials" else lambda token: object(),
        PrimitiveType=SimpleNamespace(Utf8="Utf8"),
        TypedValue=lambda value, value_type: value,
    )
    monkeypatch.setitem(sys.modules, "ydb", sdk)

    with pytest.raises(PersistenceError, match="^YDB query execution failed$"):
        SDKExecutor("private endpoint", "private database", "private token").execute(
            "private query", {"private_parameter": "private payload"}
        )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "private" not in captured.err
    assert json.loads(captured.err.removeprefix("YDBDOC_TRACE ")) == {
        "component": "ydb_sdk",
        "operation": "execute",
        "status": "fail",
        "stage": stage,
        "error_type": "ConnectionFailure",
        "code": "CONNECTION_FAILURE",
    }


@pytest.mark.parametrize("status", [SimpleNamespace(name="secret_status"), ["secret_status"]])
def test_sdk_unknown_error_metadata_never_leaks(monkeypatch, capsys, status):
    from ydbdoc_review_ng.persistence import PersistenceError

    error_class = type("secret_exception_class", (Exception,), {"status": status})

    def fail(*args, **kwargs):
        raise error_class("secret_message")

    monkeypatch.setitem(sys.modules, "ydb", SimpleNamespace(AccessTokenCredentials=fail))
    with pytest.raises(PersistenceError, match="^YDB query execution failed$"):
        SDKExecutor("secret_endpoint", "secret_database", "secret_token").execute(
            "secret_query", {}
        )
    captured = capsys.readouterr()
    assert "secret" not in captured.out + captured.err
    assert '"error_type":"UnknownError"' in captured.err
    assert '"code":"unknown"' in captured.err


def test_sdk_broken_status_descriptor_preserves_sanitized_failure(monkeypatch, capsys):
    from ydbdoc_review_ng.persistence import PersistenceError

    class ConnectionFailure(Exception):
        @property
        def status(self):
            raise ValueError("secret descriptor payload")

        def __str__(self):
            raise AssertionError("exception messages must not be inspected")

    def fail(*args, **kwargs):
        raise ConnectionFailure()

    monkeypatch.setitem(sys.modules, "ydb", SimpleNamespace(AccessTokenCredentials=fail))
    with pytest.raises(PersistenceError, match="^YDB query execution failed$"):
        SDKExecutor("endpoint", "database", "token").execute("query", {})
    captured = capsys.readouterr()
    assert "secret" not in captured.out + captured.err
    assert '"error_type":"ConnectionFailure"' in captured.err
    assert '"code":"unknown"' in captured.err
