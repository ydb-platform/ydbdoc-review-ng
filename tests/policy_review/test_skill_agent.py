import json

import pytest

from ydbdoc_review_ng.policy_review.agent import review_pr
from ydbdoc_review_ng.policy_review.github import ReviewGitHub
from ydbdoc_review_ng.policy_review.types import ReviewError

pytestmark = pytest.mark.unit


def _github(api):
    def read(method, route, payload=None):
        if "/contents/ydb/docs/.ruler/" in route:
            return None
        return api(method, route, payload)
    return ReviewGitHub(read)



@pytest.mark.parametrize("name", ["changelog-server.md", "release-notes/v26.md", "version-history.md"])
def test_history_tool_returns_only_changed_lines_without_fetching_full_file(name):
    from ydbdoc_review_ng.policy_review.agent import public_changes, read_source
    path = "ydb/docs/ru/core/" + name
    changes = [{"filename": path, "patch": "@@ -900,2 +900,2 @@\n-old\n+new\n unrelated record"}]
    assert "unrelated record" not in public_changes(changes)[0]["patch"]
    github = _github(lambda *_: pytest.fail("requested full history"))
    args = {"path": path, "revision": "head", "start_line": 900, "end_line": 900}
    result = read_source(github, changes, "a" * 40, "b" * 40, "read_file", args)
    assert "new" in json.dumps(result)
    args["start_line"] = 1
    with pytest.raises(ReviewError):
        read_source(github, changes, "a" * 40, "b" * 40, "read_file", args)


def test_new_version_page_in_releases_stays_out_of_model_context_and_file_reads():
    from ydbdoc_review_ng.policy_review.agent import public_changes, read_source
    path = "ydb/docs/en/core/releases/26.4.md"
    changes = [{"filename": path, "status": "added", "patch": "@@ -0,0 +1 @@\n+Release history"}]
    assert "patch" not in public_changes(changes)[0]
    github = _github(lambda *_: pytest.fail("requested historical file"))
    with pytest.raises(ReviewError, match="historical_read_outside_changed_entry"):
        read_source(github, changes, "a" * 40, "b" * 40, "read_file",
                    {"path": path, "revision": "head", "start_line": 1, "end_line": 1})


def tools_reply(*calls):
    from ydbdoc_review_ng.models import HttpResponse
    return HttpResponse(200, json.dumps({
        "choices": [{"finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": None, "tool_calls": [
                {"type": "function", "id": f"call-{i}-{name}",
                 "function": {"name": name, "arguments": json.dumps(args)}}
                for i, (name, args) in enumerate(calls)]}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
    }).encode())


def json_reply(summary="Review complete.", findings=None):
    from ydbdoc_review_ng.models import HttpResponse
    report = {"summary": summary, "findings": findings or [], "checked": "Available diff.", "gaps": ["Preview unavailable."]}
    return HttpResponse(200, json.dumps({
        "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(report)}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
    }).encode())


@pytest.mark.parametrize("plain_markdown", [False, True])
def test_native_provider_can_read_head_then_complete_report(plain_markdown):
    import base64
    from decimal import Decimal

    from ydbdoc_review_ng.models import YandexCredentials
    from ydbdoc_review_ng.policy_review.agent import SKILL
    from ydbdoc_review_ng.policy_review.budget import RunBudget
    from ydbdoc_review_ng.policy_review.model import BudgetedPolicyModel
    from ydbdoc_review_ng.policy_review.types import ReviewDiff

    path = "ydb/docs/en/core/contributor/release-process.md"
    body = b"# How to publish a release\n1. Build the archive.\n"
    diff = ReviewDiff("a" * 40, "b" * 40, "c" * 40, {"pr": 42}, [
        {"filename": path, "status": "added",
         "patch": "@@ -0,0 +1,2 @@\n+# How to publish a release\n+1. Build the archive."}])
    def api(method, url, payload):
        assert method == "GET" and url.endswith(f"/contents/{path}?ref={diff.head_sha}")
        return {"type": "file", "encoding": "base64", "size": len(body),
                "content": base64.b64encode(body).decode()}

    wires = []
    events = []
    def transport(request):
        wires.append(json.loads(request.body))
        assert events[-1].kind == "reserved"
        if len(wires) == 1:
            return tools_reply(("read_file", {"path": path, "revision": "head",
                                              "start_line": 2, "end_line": 2}))
        if plain_markdown and len(wires) == 2:
            from ydbdoc_review_ng.models import HttpResponse
            return HttpResponse(200, json.dumps({
                "choices": [{"finish_reason": "stop", "message": {
                    "role": "assistant", "content": "Changed wording. Preview unavailable."}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            }).encode())
        if plain_markdown:
            assert wires[-1]["response_format"]["type"] == "json_schema"
            return json_reply("Changed wording.")
        return tools_reply(("finish_review", {"summary": "Changed wording.", "checked": "Line 1.",
                           "gaps": ["Preview unavailable."], "findings": []}))
    model = BudgetedPolicyModel(YandexCredentials("private-api-key", "test"), transport,
                                RunBudget(Decimal(100), events.append), lambda _: None)
    report = review_pr(diff, _github(api), model)
    expected_turns = 3 if plain_markdown else 2
    assert len(wires) == expected_turns and all(w["max_tokens"] == 8192 for w in wires)
    assert all(w.get("tool_choice", "auto") == "auto" for w in wires)
    assert all(w["reasoning_effort"] == "medium" for w in wires)
    assert wires[0]["messages"][0]["role"] == "system"
    assert wires[0]["messages"][0]["content"].startswith((SKILL / "SKILL.md").read_text())
    refs = json.loads(wires[0]["messages"][0]["content"].split("\n\nTrusted skill references:\n", 1)[1])
    assert refs["public-map"]["text"] == (SKILL / "public-map.md").read_text()
    assert json.loads(wires[0]["messages"][1]["content"])["changed_file_count"] == 1
    assert "+1. Build the archive." in wires[0]["messages"][1]["content"]
    assert json.loads(wires[1]["messages"][-1]["content"])["lines"] == [[2, "1. Build the archive."]]
    assert "private-api-key" not in json.dumps(wires)
    assert [e.kind for e in events] == ["reserved", "settled"] * expected_turns
    assert "Changed wording." in report["markdown"] and "Preview unavailable." in report["markdown"]
    if plain_markdown:
        assert report["status"] != "clean"


@pytest.mark.parametrize("limit", ["0", "0.01"])
def test_insufficient_budget_before_agent_turn_never_contacts_provider(limit):
    from decimal import Decimal

    from ydbdoc_review_ng.models import YandexCredentials
    from ydbdoc_review_ng.policy_review.budget import RunBudget
    from ydbdoc_review_ng.policy_review.model import BudgetedPolicyModel
    from ydbdoc_review_ng.policy_review.types import ReviewDiff

    diff = ReviewDiff("a" * 40, "b" * 40, "c" * 40, {}, [])
    model = BudgetedPolicyModel(YandexCredentials("fake", "test"), lambda _: pytest.fail("paid"),
                                RunBudget(Decimal(limit), lambda _: pytest.fail("reserved")), lambda _: None)
    with pytest.raises(ReviewError, match="budget_(exceeded|insufficient)"):
        review_pr(diff, _github(lambda *_: pytest.fail("unexpected GitHub read")), model)


def test_identical_failed_tool_stops_after_one_correction_attempt(capsys):
    from decimal import Decimal

    from ydbdoc_review_ng.models import YandexCredentials
    from ydbdoc_review_ng.policy_review.budget import RunBudget
    from ydbdoc_review_ng.policy_review.model import BudgetedPolicyModel
    from ydbdoc_review_ng.policy_review.types import ReviewDiff

    wires, events = [], []
    def transport(request):
        wires.append(json.loads(request.body))
        if len(wires) == 2:
            assert json.loads(wires[-1]["messages"][-1]["content"])["error"] == "invalid_line_window"
        return tools_reply(("read_file", {
            "path": "ydb/docs/en/topic.md", "revision": "head", "start_line": 1,
            "end_line": 200, "literal": "DO_NOT_LOG_ARGUMENT_CONTENT",
        }))

    model = BudgetedPolicyModel(YandexCredentials("private-key", "test"), transport,
                               RunBudget(Decimal(100), events.append), lambda _: None)
    with pytest.raises(ReviewError, match="repeated_tool_failure"):
        review_pr(ReviewDiff("a" * 40, "b" * 40, "c" * 40, {}, []),
                  _github(lambda *_: pytest.fail("invalid window must not fetch a file")), model)
    assert len(wires) == 2
    assert [e.kind for e in events] == ["reserved", "settled"] * 2
    output = capsys.readouterr().out
    assert "invalid_line_window" in output
    assert "DO_NOT_LOG_ARGUMENT_CONTENT" not in output and "private-key" not in output


def test_identical_successful_read_cannot_repeat_forever():
    from decimal import Decimal

    from ydbdoc_review_ng.models import YandexCredentials
    from ydbdoc_review_ng.policy_review.budget import RunBudget
    from ydbdoc_review_ng.policy_review.model import BudgetedPolicyModel
    from ydbdoc_review_ng.policy_review.types import ReviewDiff

    requests = []
    def transport(request):
        requests.append(request)
        return tools_reply(("read_resource", {"name": "placement"}))
    model = BudgetedPolicyModel(YandexCredentials("test", "test"), transport,
                               RunBudget(Decimal(100), lambda _: None), lambda _: None)
    with pytest.raises(ReviewError, match="repeated_tool_call"):
        review_pr(ReviewDiff("a" * 40, "b" * 40, "c" * 40, {}, []),
                  _github(lambda *_: pytest.fail("local resource needs no network")), model)
    assert len(requests) == 3


def test_report_links_current_hunk_and_rejects_fabricated_anchor():
    from ydbdoc_review_ng.policy_review.agent import finish
    from ydbdoc_review_ng.policy_review.types import ReviewDiff
    path = "ydb/docs/en/topic.md"
    diff = ReviewDiff("a" * 40, "b" * 40, "c" * 40, {}, [
        {"filename": path, "patch": "@@ -12 +12 @@\n-old\n+typoo"}])
    finding = {"path": path, "line": 12, "problem": "Typo.", "proof": "`typoo`", "original": "typoo", "correction_kind": "replacement", "correction": "typo"}
    args = {"summary": "One typo.", "checked": "The changed line.", "findings": [finding], "gaps": []}
    report = finish(diff, args, [])
    assert f"/blob/{diff.head_sha}/{path}#L12" in report["markdown"]
    assert "Исправление:\n\n```suggestion\ntypo\n```" in report["markdown"]
    finding["line"] = 11
    with pytest.raises(ReviewError, match="outside_head_hunk"):
        finish(diff, args, [])


@pytest.mark.parametrize(("bound", "reason"), [("MAX_TURNS", "review_turn_limit"),
                                              ("MAX_CALLS", "review_tool_limit")])
def test_agent_stops_at_step_limits(monkeypatch, bound, reason):
    from decimal import Decimal

    from ydbdoc_review_ng.models import YandexCredentials
    from ydbdoc_review_ng.policy_review import agent
    from ydbdoc_review_ng.policy_review.budget import RunBudget
    from ydbdoc_review_ng.policy_review.model import BudgetedPolicyModel
    from ydbdoc_review_ng.policy_review.types import ReviewDiff

    monkeypatch.setattr(agent, bound, 1)
    calls = []
    def transport(request):
        calls.append(request)
        return tools_reply(("read_resource", {"name": "placement"}),
                           ("read_resource", {"name": "public-map"}))
    model = BudgetedPolicyModel(YandexCredentials("test", "test"), transport,
                                RunBudget(Decimal(100), lambda _: None), lambda _: None)
    with pytest.raises(ReviewError, match=reason):
        review_pr(ReviewDiff("a" * 40, "b" * 40, "c" * 40, {}, []),
                  _github(lambda *_: pytest.fail("unexpected source read")), model)
    assert len(calls) == 1


def test_agent_finishes_before_reading_uses_remaining_report_budget():
    from decimal import Decimal

    from ydbdoc_review_ng.models import YandexCredentials
    from ydbdoc_review_ng.policy_review.budget import RunBudget
    from ydbdoc_review_ng.policy_review.model import BudgetedPolicyModel
    from ydbdoc_review_ng.policy_review.types import ReviewDiff

    wires, events = [], []
    budget = RunBudget(Decimal(100), events.append)

    def transport(request):
        wire = json.loads(request.body)
        wires.append(wire)
        if len(wires) == 1:
            # Previous audited calls left enough for a report, but not safe further exploration.
            budget.spent = Decimal(70)
            return tools_reply(("read_resource", {"name": "placement"}))
        assert not wire.get("tools")
        assert wire["messages"][-1]["role"] == "user"
        assert "final" in wire["messages"][-1]["content"].lower()
        assert wire["response_format"]["type"] == "json_schema"
        return json_reply("Reviewed available diff.")

    model = BudgetedPolicyModel(YandexCredentials("test", "test"), transport, budget, lambda _: None)
    result = review_pr(ReviewDiff("a" * 40, "b" * 40, "c" * 40, {}, []),
                       _github(lambda *_: pytest.fail("no remote reads")), model)
    assert len(wires) == 2
    assert result["status"] == "incomplete"
    assert "Reviewed available diff" in result["markdown"]
    assert budget.spent < budget.limit


def test_empty_historical_search_is_explicitly_limited_to_changed_lines():
    from ydbdoc_review_ng.policy_review.agent import read_source

    path = "ydb/docs/ru/core/changelog-server.md"
    changes = [{"filename": path, "patch": "@@ -90 +90 @@\n-логгировать\n+логировать"}]
    result = read_source(_github(lambda *_: pytest.fail("must not fetch history")),
                         changes, "a" * 40, "b" * 40, "search",
                         {"path": path, "revision": "head", "literal": "логгир"})
    assert result["lines"] == []
    assert result["scope"] == "changed_lines_only"
    assert "entire file" in result["coverage_notice"]


def test_regular_search_reports_scope_and_truncation():
    import base64

    from ydbdoc_review_ng.policy_review.agent import read_source

    body = ("match\n" * 21).encode()
    github = _github(lambda *_: {"type": "file", "encoding": "base64", "size": len(body),
                                     "content": base64.b64encode(body).decode()})
    result = read_source(github, [], "a" * 40, "b" * 40, "search",
                         {"path": "ydb/docs/en/topic.md", "revision": "head", "literal": "match"})
    assert result["scope"] == "entire_file"
    assert result["truncated"] is True
    assert len(result["lines"]) == 20


def test_thinking_tool_round_preserves_opaque_provider_state_without_logging(capsys):
    from decimal import Decimal

    from ydbdoc_review_ng.models import HttpResponse, YandexCredentials
    from ydbdoc_review_ng.policy_review.budget import RunBudget
    from ydbdoc_review_ng.policy_review.model import BudgetedPolicyModel
    from ydbdoc_review_ng.policy_review.types import ReviewDiff

    wires = []
    opaque = "opaque-provider-state-never-publish"

    def transport(request):
        wire = json.loads(request.body)
        wires.append(wire)
        assert wire["reasoning_effort"] == "medium"
        if len(wires) == 1:
            response = tools_reply(("read_resource", {"name": "placement"}))
            body = json.loads(response.body)
            body["choices"][0]["message"]["reasoning_content"] = opaque
            return HttpResponse(200, json.dumps(body).encode())
        assistant = [m for m in wire["messages"] if m["role"] == "assistant"][-1]
        assert assistant["reasoning_content"] == opaque
        return tools_reply(("finish_review", {"summary": "Review complete.", "findings": [],
                                             "checked": "Available diff.", "gaps": ["Preview unavailable."]}))

    model = BudgetedPolicyModel(YandexCredentials("test", "test"), transport,
                               RunBudget(Decimal(100), lambda _: None), lambda _: None)
    result = review_pr(ReviewDiff("a" * 40, "b" * 40, "c" * 40, {}, []),
                       _github(lambda *_: pytest.fail("no remote source")), model)
    assert len(wires) == 2
    assert opaque not in json.dumps(result)
    assert opaque not in capsys.readouterr().out


def test_diff_supplies_exact_head_line_numbers_without_unchanged_context():
    from ydbdoc_review_ng.policy_review.agent import public_changes

    files = [{"filename": "ydb/docs/ru/core/page.md", "patch":
              "@@ -101,7 +101,7 @@\n context1\n context2\n context3\n-old\n+new\n context4\n context5\n context6"}]
    result = public_changes(files)[0]
    assert result["head_changed_lines"] == {"104": "new"}
    assert result["patch"] == files[0]["patch"]


def test_withheld_historical_page_does_not_serialize_a_large_line_inventory():
    from ydbdoc_review_ng.policy_review.agent import public_changes

    result = public_changes([{"filename": "ydb/docs/en/core/releases/26.4.md", "status": "added",
                              "patch": "@@ -0,0 +1 @@\n+Historical release"}])[0]
    assert "patch" not in result and "head_changed_lines" not in result


@pytest.mark.parametrize("correction", ["typo", "```suggestion\ntypo\n```", "        typo"])
def test_structured_suggestion_renders_as_a_code_block(correction):
    from markdown_it import MarkdownIt

    from ydbdoc_review_ng.policy_review.agent import finish
    from ydbdoc_review_ng.policy_review.types import ReviewDiff

    path = "ydb/docs/en/topic.md"
    diff = ReviewDiff("a" * 40, "b" * 40, "c" * 40, {}, [
        {"filename": path, "patch": "@@ -12 +12 @@\n-old\n+typoo"}])
    result = finish(diff, {"summary": "One typo.", "checked": "Changed line.", "gaps": [],
                          "findings": [{"path": path, "line": 12, "problem": "Typo.",
                                        "proof": "typoo", "original": "typoo", "correction_kind": "replacement", "correction": correction}]}, [])
    fences = [t for t in MarkdownIt().parse(result["markdown"]) if t.type == "fence"]
    assert len(fences) == 1
    expected = "        typo\n" if correction.startswith("        ") else "typo\n"
    assert fences[0].info == "suggestion" and fences[0].content == expected


def test_original_quote_must_match_the_changed_head_line():
    from ydbdoc_review_ng.policy_review.agent import finish
    from ydbdoc_review_ng.policy_review.types import ReviewDiff

    path = "ydb/docs/ru/core/topic.md"
    diff = ReviewDiff("a" * 40, "b" * 40, "c" * 40, {}, [{"filename": path, "patch":
        "@@ -29,2 +29,2 @@\n metering_mode - old untouched description\n-old path\n+min_active_partitions new path"}])
    finding = {"path": path, "line": 30, "original": "metering_mode - old untouched description",
               "problem": "Wrong dash.", "proof": "The quoted line.", "correction": "metering_mode — old untouched description"}
    args = {"summary": "One finding.", "findings": [finding], "checked": "Changed line.", "gaps": []}
    with pytest.raises(ReviewError, match="original_does_not_match"):
        finish(diff, args, [])
    finding["line"] = 29
    with pytest.raises(ReviewError, match="outside_head_hunk"):
        finish(diff, args, [])


def test_invalid_final_quote_is_repaired_before_a_report_can_be_returned():
    from decimal import Decimal

    from ydbdoc_review_ng.models import YandexCredentials
    from ydbdoc_review_ng.policy_review.budget import RunBudget
    from ydbdoc_review_ng.policy_review.model import BudgetedPolicyModel
    from ydbdoc_review_ng.policy_review.types import ReviewDiff

    path = "ydb/docs/ru/core/topic.md"
    diff = ReviewDiff("a" * 40, "b" * 40, "c" * 40, {}, [{"filename": path,
        "patch": "@@ -30 +30 @@\n-old\n+min_active_partitions new path"}])
    bad = {"path": path, "line": 30, "original": "metering_mode - unrelated line",
           "problem": "Bad dash.", "proof": "Wrong neighboring quote.", "correction": "DANGEROUS_REPLACEMENT"}
    wires = []
    def transport(request):
        wire = json.loads(request.body)
        wires.append(wire)
        if len(wires) == 1:
            return json_reply("Bad draft.", [bad])
        assert not wire.get("tools") and wire["response_format"]["type"] == "json_schema"
        assert "finding_original_does_not_match_head" in wire["messages"][-1]["content"]
        return json_reply("No in-scope finding.")

    model = BudgetedPolicyModel(YandexCredentials("test", "test"), transport,
                               RunBudget(Decimal(100), lambda _: None), lambda _: None)
    result = review_pr(diff, _github(lambda *_: pytest.fail("all evidence in patch")), model)
    assert len(wires) == 2
    assert result["findings"] == []
    assert "DANGEROUS_REPLACEMENT" not in result["markdown"]


@pytest.mark.parametrize("failure", ["http", "non_final", "empty", "malformed"])
def test_retryable_model_failure_resumes_same_turn_with_new_budget(failure, monkeypatch):
    import time
    from decimal import Decimal

    from ydbdoc_review_ng.models import HttpResponse, YandexCredentials
    from ydbdoc_review_ng.policy_review.budget import RunBudget
    from ydbdoc_review_ng.policy_review.model import BudgetedPolicyModel
    from ydbdoc_review_ng.policy_review.types import ReviewDiff

    monkeypatch.setattr(time, "sleep", lambda _: None)
    replies = {
        "http": HttpResponse(503, b'{}', billable_cost_rub=Decimal(0)),
        "non_final": HttpResponse(200, json.dumps({"choices": [{"finish_reason": "length",
            "message": {"content": "unfinished"}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20}}).encode()),
        "empty": HttpResponse(200, json.dumps({"choices": [{"finish_reason": "stop",
            "message": {"content": ""}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20}}).encode()),
        "malformed": HttpResponse(200, b'{}', billable_cost_rub=Decimal("0.1")),
    }
    wires, events = [], []
    def transport(request):
        wires.append(json.loads(request.body))
        assert events[-1].kind == "reserved"
        if len(wires) == 1:
            return tools_reply(("read_resource", {"name": "public-map"}))
        return replies[failure] if len(wires) == 2 else json_reply("Recovered review")
    budget = RunBudget(Decimal(100), events.append)
    model = BudgetedPolicyModel(YandexCredentials("secret", "test"), transport, budget, lambda _: None)
    diff = ReviewDiff("a" * 40, "b" * 40, "c" * 40, {}, [])
    result = review_pr(diff, _github(lambda *_: None), model)
    assert "Recovered review" in result["markdown"]
    assert len(wires) == 3
    assert wires[1]["messages"] == wires[2]["messages"]
    assert wires[2]["max_tokens"] == (16384 if failure == "non_final" else 8192)
    assert wires[2]["messages"][-1]["role"] == "tool"
    assert [e.kind for e in events] == ["reserved", "settled"] * 3


@pytest.mark.parametrize("status,expected_calls", [(503, 3), (403, 1)])
def test_model_retries_are_bounded_and_do_not_retry_permanent_errors(status, expected_calls, monkeypatch):
    import time
    from decimal import Decimal

    from ydbdoc_review_ng.models import HttpResponse, YandexCredentials
    from ydbdoc_review_ng.policy_review.budget import RunBudget
    from ydbdoc_review_ng.policy_review.model import BudgetedPolicyModel
    from ydbdoc_review_ng.policy_review.types import ReviewDiff

    monkeypatch.setattr(time, "sleep", lambda _: None)
    calls = []
    def transport(request):
        calls.append(request)
        return HttpResponse(status, b'{}', billable_cost_rub=Decimal(0))
    model = BudgetedPolicyModel(YandexCredentials("secret", "test"), transport,
                               RunBudget(Decimal(100), lambda _: None), lambda _: None)
    with pytest.raises(ReviewError, match="model_error"):
        review_pr(ReviewDiff("a" * 40, "b" * 40, "c" * 40, {}, []), _github(lambda *_: None), model)
    assert len(calls) == expected_calls


def test_truncated_reasoning_grows_output_budget_without_losing_context(monkeypatch):
    import time
    from decimal import Decimal

    from ydbdoc_review_ng.models import HttpResponse, YandexCredentials
    from ydbdoc_review_ng.policy_review.budget import RunBudget
    from ydbdoc_review_ng.policy_review.model import BudgetedPolicyModel
    from ydbdoc_review_ng.policy_review.types import ReviewDiff

    monkeypatch.setattr(time, "sleep", lambda _: None)
    wires, events = [], []
    def transport(request):
        wire = json.loads(request.body)
        wires.append(wire)
        assert events[-1].kind == "reserved"
        if wire["max_tokens"] < 32768:
            return HttpResponse(200, json.dumps({"choices": [{"finish_reason": "length",
                "message": {"content": "", "reasoning_content": "private reasoning"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": wire["max_tokens"],
                          "completion_tokens_details": {"reasoning_tokens": wire["max_tokens"]}}}).encode())
        return json_reply("Finished after truncation")
    model = BudgetedPolicyModel(YandexCredentials("secret", "test"), transport,
                               RunBudget(Decimal(500), events.append), lambda _: None)
    result = review_pr(ReviewDiff("a" * 40, "b" * 40, "c" * 40, {}, []), _github(lambda *_: None), model)
    assert "Finished after truncation" in result["markdown"]
    assert [w["max_tokens"] for w in wires] == [8192, 16384, 32768]
    assert all(w["messages"] == wires[0]["messages"] for w in wires)
    assert "private reasoning" not in json.dumps(wires)
    assert [e.kind for e in events] == ["reserved", "settled"] * 3


def test_process_advice_is_never_rendered_as_replacement():
    from ydbdoc_review_ng.policy_review.agent import finish
    from ydbdoc_review_ng.policy_review.types import ReviewDiff
    path = "ydb/docs/en/core/test.md"
    diff = ReviewDiff("a" * 40, "b" * 40, "c" * 40, {}, [
        {"filename": path, "patch": "@@ -1 +1 @@\n-old\n+new"}])
    finding = {"path": path, "line": 1, "original": "new", "problem": "Merge dependency",
               "proof": "PR description", "correction_kind": "advice",
               "correction": "Merge the prerequisite PR first; keep this text unchanged."}
    result = finish(diff, {"summary": "Review", "findings": [finding], "checked": "Diff", "gaps": []}, [])
    assert "Merge the prerequisite PR first" in result["markdown"]
    assert "```suggestion" not in result["markdown"]
