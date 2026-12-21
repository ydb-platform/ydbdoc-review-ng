"""Review continuation through the public runtime, with remote I/O fakes only."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from _runtime_services import (
    raw_repair_context,
    request_prompt,
    request_schema,
)
from test_continue_translation import CONTEXT, EN, RU, LifecycleServices

from ydbdoc_review_ng import application
from ydbdoc_review_ng.continuation import decode_state, encode_state
from ydbdoc_review_ng.domain import GitSha
from ydbdoc_review_ng.models import HttpResponse
from ydbdoc_review_ng.persistence import PersistenceError
from ydbdoc_review_ng.quality import Verdict


class ReviewServices(LifecycleServices):
    def __init__(self, **kwargs):
        super().__init__(stop="review", **kwargs)
        self.outcomes = {}
        self.calls = []
        self.timeline = []
        self.invalid_arbiter_response = False
        self.move_after = None
        self.waiting_ci = False
        self.move_during_report = False
        for tree in [self.files, *self.snapshots.values()]:
            tree[RU + "a.md"] += b"\n```sql\nSELECT 1;\n```\n"
            tree[RU + "b.md"] += b"\nSource detail b\n"
            tree[RU + "concepts/glossary.md"] = ("# Glossary RU\n" + "Definition\n" * 900).encode()
            tree[EN + "concepts/glossary.md"] = b"# Glossary EN\nFull definition\n"

    def start_review(self):
        assert self.translate().verdict is Verdict.RED
        saved = self.checkpoint()
        self.original = saved.continuation_id
        self.continuing = True
        self.stop = None
        self.roles.clear()
        self.prompts.clear()
        self.events.clear()
        self.operations.clear()
        self.parents.clear()
        self.timeline.clear()
        self.reads.clear()
        self.critics = 0
        self.initial_commits = self.commits
        return saved

    def execute(self, statement, parameters):
        if self.continuing and "/continuations`" in statement and "UPSERT" in statement:
            self.timeline.append("checkpoint")
        return super().execute(statement, parameters)

    def github(self, method, path, payload):
        if self.continuing:
            if method == "POST" and path.endswith("/git/commits"):
                self.timeline.append("commit")
            if method == "PATCH" and "/git/refs/" in path:
                self.timeline.append("push")
            if method in {"POST", "PATCH"} and "/comments" in path:
                self.timeline.append("report")
                if self.failure == "report":
                    raise OSError("report unavailable")
            if self.waiting_ci and "/check-runs?" in path:
                return {"total_count": 0, "check_runs": []}
            if self.move_during_report and path.endswith("/issues/43/comments?per_page=100"):
                self.branch_head = "f" * 40
        return super().github(method, path, payload)

    def model(self, request):
        body = json.loads(request.body)
        assert not body.get("tools")
        schema = request_schema(body)
        if not self.continuing or schema is None:
            return super().model(request)
        schema = schema["schema"]
        if "findings" not in schema["properties"]:
            return super().model(request)

        assert set(schema["properties"]) == {"verdict", "findings"}
        prompt = request_prompt(body)
        files = json.loads(raw_repair_context(prompt, "translation-pr-files"))
        self.roles.append("arbiter")
        self.prompts.append(("arbiter", prompt))
        self.calls.append(("arbiter", tuple(files), schema))
        self.timeline.append("arbiter")
        findings = []
        verdict = "GREEN"
        for path, current in files.items():
            outcomes = self.outcomes.get(path, [])
            outcome = outcomes.pop(0) if outcomes else "green"
            if outcome in {"red", "yellow"}:
                findings.append(
                    {
                        "reason": "Missing meaning in the heading.",
                        "expected_correction": "Restore the full meaning.",
                        "searchable_snippet": current.splitlines()[0],
                        "target_path": path,
                    }
                )
                if verdict != "RED":
                    verdict = outcome.upper()
        if self.move_after == "arbiter":
            self.branch_head = "f" * 40
            self.snapshots[self.branch_head] = dict(self.files)
        values = {} if self.invalid_arbiter_response else {"verdict": verdict, "findings": findings}
        return HttpResponse(
            200,
            json.dumps(
                {
                    "result": {
                        "alternatives": [
                            {
                                "status": "ALTERNATIVE_STATUS_FINAL",
                                "message": {"role": "assistant", "text": json.dumps(values)},
                            }
                        ],
                        "usage": {"inputTextTokens": "10", "completionTokens": "5"},
                    }
                }
            ).encode(),
            Decimal("0.01"),
        )


def test_continue_yellow_closes_checkpoint_without_repair():
    services = ReviewServices(names=("a", "b"))
    saved = services.start_review()
    services.outcomes = {EN + "b.md": ["yellow"]}
    result = services.resume()
    assert result.verdict is Verdict.YELLOW
    assert services.rows[saved.continuation_id]["status"] == "closed"
    assert services.roles == ["arbiter", "arbiter"]
    assert services.commits == services.initial_commits
    assert "Missing meaning in the heading." in services.comments[0]["body"]


def metadata_review_services(toc_name="toc.yaml", href="a.md"):
    services = ReviewServices(names=("a", "b"))
    services.changes.append({"status": "modified", "filename": RU + toc_name})
    for tree in [services.files, *services.snapshots.values()]:
        tree[RU + toc_name] = f"items:\n  - name: Source title\n    href: {href}\n".encode()
        tree[EN + toc_name] = b"items: []\n"
    services.changes[0]["status"] = "added"
    services.snapshots[services.base].pop(RU + "a.md", None)
    services.snapshots[services.base][RU + toc_name] = b"items:\n"
    return services


@pytest.mark.parametrize(
    "toc_name,href",
    [("toc.yaml", "a.md"), ("nav/toc.yaml", "../a.md"), ("nav/toc-ide.yaml", "../a.md")],
)
def test_continue_preserves_pinned_toc_with_residual_finding(toc_name, href):
    services = metadata_review_services(toc_name, href)
    saved = services.start_review()
    pinned_toc = services.files[EN + toc_name].decode()
    services.outcomes = {EN + toc_name: ["red"]}
    assert services.resume().verdict is Verdict.RED
    following = services.checkpoint()
    assert following.expires_at == saved.expires_at
    assert following.state.target_sha == following.target_sha == saved.target_sha
    assert services.files[EN + toc_name].decode() == pinned_toc
    services.prompts.clear()
    assert services.resume().verdict is Verdict.GREEN
    for role, prompt in services.prompts:
        if role != "arbiter":
            continue
        targets = json.loads(raw_repair_context(prompt, "translation-pr-files"))
        if EN + toc_name not in targets:
            continue
        assert targets[EN + toc_name] == pinned_toc
    assert services.files[EN + toc_name].decode() == pinned_toc


@pytest.mark.parametrize("fault", ["outside", "binary"])
def test_review_metadata_replay_rejects_tampering_before_models(fault):
    """Path/type swaps are still fail-closed. Malformed YAML is soft-publish (§7)."""
    services = metadata_review_services()
    saved = services.start_review()
    snapshot = services.snapshots[saved.target_sha.value]
    path = EN + ("toc_other.yaml" if fault == "outside" else "asset.png")
    snapshot[path] = snapshot.pop(EN + "toc.yaml")
    with pytest.raises(application.WorkflowError):
        services.resume()
    # Critic/arbiter must not run after metadata tampering is proven.
    assert not any(role in {"critic", "arbiter"} for role in services.roles)
    assert not any(method in {"POST", "PATCH"} for method, _ in services.events)
    assert services.rows[saved.continuation_id]["status"] == "open"


def test_review_metadata_replay_allows_soft_published_malformed_yaml_toc() -> None:
    """§7: continue after soft-published malformed TOC UTF-8 must reach the arbiter."""
    services = metadata_review_services()
    saved = services.start_review()
    snapshot = services.snapshots[saved.target_sha.value]
    snapshot[EN + "toc.yaml"] = b"items: ["
    result = services.resume()
    assert result.verdict in {Verdict.GREEN, Verdict.YELLOW, Verdict.RED}
    assert "arbiter" in services.roles
    assert services.rows[saved.continuation_id]["status"] in {"closed", "open"}


def test_green_review_only_updates_current_verdict_and_consumes_without_commit(capsys):
    services = ReviewServices(names=("a", "b"))
    saved = services.start_review()
    before = dict(services.files)
    saved_state = services.rows[saved.continuation_id]["state"]
    result = services.resume(43)
    assert result.verdict is Verdict.GREEN and result.final_commit_sha == saved.target_sha
    assert services.roles == ["arbiter", "arbiter"]
    assert [paths for _, paths, _ in services.calls] == [
        (EN + "a.md",),
        (EN + "b.md",),
    ]
    assert services.files == before
    assert services.rows[saved.continuation_id]["state"] == saved_state
    assert services.commits == services.initial_commits
    assert services.timeline == [
        "arbiter",
        "arbiter",
        "report",
        "report",
    ]
    assert services.rows[saved.continuation_id]["status"] == "closed"
    assert services.rows[saved.continuation_id]["consumed_by_job_id"] == result.job_id
    assert services.jobs[result.job_id]["status"] == "succeeded"
    assert len(services.comments) == 1 and services.comments[0]["body"].startswith("🟢 GREEN\n")
    assert all(CONTEXT in prompt for _, prompt in services.prompts)
    b_prompt = next(
        prompt
        for role, prompt in services.prompts
        if role == "arbiter" and EN + "b.md" in json.loads(raw_repair_context(prompt, "translation-pr-files"))
    )
    source = json.loads(raw_repair_context(b_prompt, "source-pr-files"))
    assert source == {RU + "b.md": "# Source b\n\nSource detail b\n"}
    for _, prompt in services.prompts:
        assert "Prior arbiter sentinel" not in prompt
        for tag in ("source-pr-files", "translation-pr-files", "project-glossary"):
            assert CONTEXT not in raw_repair_context(prompt, tag)
    assert CONTEXT not in services.comments[0]["body"]
    assert CONTEXT not in capsys.readouterr().out
    attempts = [params for _, params in services.operations if "attempt_id" in params]
    assert len(attempts) == 2 and all(item["job_id"] == result.job_id for item in attempts)
    assert attempts[0]["cost_rub"] == Decimal("0.01")
    assert not any("SUM" in query for query, _ in services.operations)
    with pytest.raises(application.WorkflowError):
        services.resume()
    assert services.roles == ["arbiter", "arbiter"]


def test_saved_review_paths_do_not_narrow_the_complete_review():
    services = ReviewServices()
    saved = services.start_review()
    row = services.rows[saved.continuation_id]
    state = json.loads(row["state"])
    state["review_paths"] = [EN + "c.md", EN + "b.md"]
    row["state"] = encode_state(decode_state(json.dumps(state))).encode()
    before = dict(services.files)
    result = services.resume()
    assert result.verdict is Verdict.GREEN
    assert [(role, path) for role, path, _ in services.calls] == [
        ("arbiter", (EN + "a.md",)),
        ("arbiter", (EN + "b.md",)),
        ("arbiter", (EN + "c.md",)),
    ]
    assert services.files == before
    assert services.commits == services.initial_commits
    with pytest.raises(PersistenceError):
        services.checkpoint()


def test_repeated_red_preserves_unresolved_path_order_for_the_next_continue():
    services = ReviewServices()
    saved = services.start_review()
    row = services.rows[saved.continuation_id]
    state = json.loads(row["state"])
    state["review_paths"] = [EN + "c.md", EN + "b.md"]
    row["state"] = encode_state(decode_state(json.dumps(state))).encode()
    services.outcomes = {EN + "c.md": ["red"], EN + "b.md": ["red"]}
    result = services.resume()
    assert result.verdict is Verdict.RED
    following = services.checkpoint()
    assert [p.value for p in following.state.review_paths] == [EN + "c.md", EN + "b.md"]
    assert following.state.target_sha == saved.state.target_sha
    assert following.target_sha == saved.target_sha
    assert services.resume().verdict is Verdict.GREEN
    assert [paths for _, paths, _ in services.calls] == [
        (EN + "a.md",),
        (EN + "b.md",),
        (EN + "c.md",),
        (EN + "a.md",),
        (EN + "b.md",),
        (EN + "c.md",),
    ]


def test_pinned_rename_review_preserves_branch_bytes_and_replays_metadata():
    services = ReviewServices(names=("a", "b"))
    services.stop = "rename_red"
    services.changes[0] = {
        "status": "renamed",
        "filename": RU + "a.md",
        "previous_filename": RU + "old.md",
        "changes": 0,
    }
    source = b"# Source a\n\nSource detail a\n\n```sql\nSELECT 1;\n```\n"
    pinned = b"# Whole pinned translation\n\nWhole pinned detail\n\n```sql\nSELECT 1;\n```\n"
    for tree in [services.files, *services.snapshots.values()]:
        tree[RU + "a.md"] = source
        tree.pop(EN + "a.md")
        tree[EN + "old.md"] = pinned
        tree[EN + "toc.yaml"] = b"items:\n  - name: Old\n    href: old.md\n"
    saved = services.start_review()
    assert saved.state.target_sha == saved.target_sha
    assert saved.state.review_paths
    assert EN + "toc.yaml" in services.snapshots[saved.target_sha.value]
    metadata = {path: value for path, value in services.files.items() if path.endswith(".yaml")}

    services.outcomes = {EN + "a.md": ["red"]}
    result = services.resume()
    assert result.verdict is Verdict.RED
    assert services.roles == ["arbiter", "arbiter"]
    prompt = services.prompts[0][1]
    assert "Source detail a" in raw_repair_context(prompt, "source-pr-files")
    assert "Whole pinned detail" in raw_repair_context(prompt, "translation-pr-files")
    assert services.files[EN + "a.md"] == pinned
    assert {path: value for path, value in services.files.items() if path.endswith(".yaml")} == metadata
    assert EN + "old.md" not in services.files
    assert services.commits == services.initial_commits
    following = services.checkpoint()
    assert following.state.review_paths == saved.state.review_paths[:1]
    assert following.state.target_sha == saved.state.target_sha
    assert services.resume().verdict is Verdict.GREEN


@pytest.mark.parametrize("fault", ["head", "hash", "path"])
def test_admission_rejects_stale_or_unreconstructible_candidate_before_models(fault):
    """Head/hash/path remain hard admission gates; structure diagnostics do not (§2/§5.3)."""
    services = ReviewServices(names=("a", "b"))
    saved = services.start_review()
    row = services.rows[saved.continuation_id]
    state = json.loads(row["state"])
    if fault == "head":
        services.branch_head = "f" * 40
    elif fault == "hash":
        state["target_sha"] = "0" * 40
    else:
        state["review_paths"] = [EN + "outside.md"]
    row["state"] = json.dumps(state).encode()
    with pytest.raises(application.WorkflowError):
        services.resume()
    assert services.roles == []
    assert not any(method in {"POST", "PATCH"} for method, _ in services.events)
    assert set(services.rows) == {saved.continuation_id}
    assert services.rows[saved.continuation_id]["status"] == "open"


def test_continue_allows_soft_published_structure_mismatch_on_branch() -> None:
    """REQUIREMENTS §2/§5.3: branch UTF-8 with structure diagnostic is still continuable."""
    services = ReviewServices(names=("a", "b"))
    saved = services.start_review()
    services.snapshots[services.branch_head][EN + "a.md"] = b"# Wrong\n"
    result = services.resume()
    assert result.verdict in {Verdict.GREEN, Verdict.YELLOW, Verdict.RED}
    assert services.roles  # models ran after admission
    assert saved.continuation_id in services.rows


@pytest.mark.parametrize("failure", ["report", "attempt"])
def test_infrastructure_failure_preserves_old_checkpoint(failure):
    services = ReviewServices(names=("a", "b"))
    saved = services.start_review()
    services.failure = failure
    with pytest.raises(application.WorkflowError):
        services.resume()
    assert set(services.rows) == {saved.continuation_id}
    assert services.rows[saved.continuation_id]["status"] == "open"
    assert services.jobs[list(services.jobs)[-1]]["status"] == "failed"
    assert "checkpoint" not in services.timeline
    assert services.roles == (["arbiter", "arbiter"] if failure == "report" else ["arbiter"])
def test_head_movement_blocks_later_models_publication_and_verdict():
    services = ReviewServices(names=("a", "b"))
    saved = services.start_review()
    services.move_after = "arbiter"
    with pytest.raises(application.WorkflowError):
        services.resume()
    assert services.roles == ["arbiter"]
    assert "report" not in services.timeline and "commit" not in services.timeline
    assert services.rows[saved.continuation_id]["status"] == "open"


def test_invalid_arbiter_verdict_marks_unreviewed_red():
    services = ReviewServices(names=("a", "b"))
    saved = services.start_review()
    before = dict(services.files)
    services.invalid_arbiter_response = True
    result = services.resume()
    assert result.verdict is Verdict.RED
    assert services.roles == ["arbiter", "arbiter"]
    assert services.files == before
    following = services.checkpoint()
    assert following.expires_at == saved.expires_at
    assert services.rows[following.continuation_id]["status"] == "open"


def test_head_movement_while_loading_comment_blocks_stale_verdict_and_close():
    services = ReviewServices(names=("a", "b"))
    saved = services.start_review()
    services.move_during_report = True
    with pytest.raises(application.WorkflowError, match="report"):
        services.resume()
    assert services.roles == ["arbiter", "arbiter"]
    assert "report" not in services.timeline
    assert services.rows[saved.continuation_id]["status"] == "open"
    assert set(services.rows) == {saved.continuation_id}


@pytest.mark.parametrize("create", [False, True], ids=["patch", "post"])
@pytest.mark.parametrize("verdict", ["green", "red"])
@pytest.mark.parametrize("new_head", ["f" * 40, None], ids=["moved", "deleted"])
def test_head_change_during_comment_write_fails_without_consuming_checkpoint(
    create, verdict, new_head
):
    class ChangedDuringComment(ReviewServices):
        change_head = True

        def github(self, method, path, payload):
            response = super().github(method, path, payload)
            if (
                self.continuing
                and self.change_head
                and method in {"POST", "PATCH"}
                and "/comments" in path
            ):
                self.branch_head = new_head
            return response

    services = ChangedDuringComment(names=("a", "b"))
    saved = services.start_review()
    if create:
        services.comments.clear()
    services.outcomes = {EN + "b.md": [verdict]}
    with pytest.raises(application.WorkflowError, match="report"):
        services.resume()
    failed = list(services.jobs.values())[-1]
    assert failed["status"] == "failed" and failed["error"] == "report_failed"
    expected = ["arbiter", "arbiter"]
    assert services.roles == expected and services.timeline == [*expected, "report", "report"]
    assert services.branch_head == new_head
    assert set(services.rows) == {saved.continuation_id}
    assert services.rows[saved.continuation_id]["status"] == "open"
    assert services.rows[saved.continuation_id].get("consumed_by_job_id") is None
    assert not any(
        "SET consumed_by_job_id" in query or "SET status = 'closed'" in query
        for query, _ in services.operations
    )
    # The completed remote write remains visible but is tied to the failed run's SHA.
    assert len(services.comments) == 1
    comment_id = services.comments[0]["id"]
    icon = "🟢" if verdict == "green" else "🔴"
    assert services.comments[0]["body"].startswith(f"{icon} {verdict.upper()}\n")
    # Restoring the exact saved head makes a later run valid. It updates that same comment.
    services.change_head = False
    services.branch_head = saved.target_sha.value
    result = services.resume()
    assert result.verdict is Verdict.GREEN
    assert services.jobs[result.job_id]["status"] == "succeeded"
    assert services.rows[saved.continuation_id]["status"] == "closed"
    assert len(services.comments) == 1 and services.comments[0]["id"] == comment_id
    assert services.comments[0]["body"].startswith("🟢 GREEN\n")
    assert services.roles == [
        "arbiter",
        "arbiter",
        "arbiter",
        "arbiter",
    ]


@pytest.mark.parametrize("mode", ["continue", "verify"])
@pytest.mark.parametrize("new_head", [None, "f" * 40], ids=["deleted", "moved"])
def test_branch_change_during_comment_localization_commit_blocks_push(mode, new_head):
    class ChangedDuringCommit(ReviewServices):
        def github(self, method, path, payload):
            response = super().github(method, path, payload)
            if self.continuing and method == "POST" and path.endswith("/git/commits"):
                self.branch_head = new_head
            return response

        def model(self, request):
            body = json.loads(request.body)
            schema = request_schema(body)
            if self.continuing and schema and "c0" in schema["schema"]["properties"]:
                self.roles.append("translate")
                return HttpResponse(
                    200,
                    json.dumps(
                        {
                            "model": "test-model",
                            "choices": [
                                {
                                    "finish_reason": "stop",
                                    "message": {
                                        "role": "assistant",
                                        "content": json.dumps({"c0": "Read the value"}),
                                    },
                                }
                            ],
                            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                        }
                    ).encode(),
                    Decimal("0.01"),
                )
            return super().model(request)

    services = ChangedDuringCommit(names=("a", "b"))
    saved = services.start_review()
    path = EN + "a.md"
    services.snapshots[saved.target_sha.value][path] = (
        "# Translated\n\n```java\nreader.read(); // Прочитать значение\n```\n".encode()
    )

    with pytest.raises(application.WorkflowError, match="review"):
        if mode == "continue":
            services.resume()
        else:
            services.runtime().doc_verify(
                application.VerifyWorkflowInput(43, GitSha(services.source), saved.target_sha)
            )

    assert services.roles == ["translate"]
    assert services.timeline[-1] == "commit"
    assert services.branch_head == new_head
    assert not any(
        method in {"POST", "PATCH"} and "/git/refs" in path for method, path in services.events
    )
    assert set(services.rows) == {saved.continuation_id}
    assert services.rows[saved.continuation_id]["status"] == "open"


def test_initial_translate_without_target_still_creates_branch():
    services = ReviewServices(names=("a", "b"))
    services.stop = None
    assert services.branch_head is None
    result = services.translate()
    assert result.verdict is Verdict.GREEN
    assert services.branch_head == result.final_commit_sha.value
    assert services.roles == ["direction", "direction", "translate", "translate", "arbiter", "arbiter"]
    assert (
        sum(method == "POST" and path.endswith("/git/refs") for method, path in services.events)
        == 1
    )


def test_green_review_reports_green_independently_of_ci_and_closes_checkpoint():
    services = ReviewServices(names=("a", "b"))
    saved = services.start_review()
    services.waiting_ci = True
    result = services.resume()
    assert result.verdict is Verdict.GREEN
    assert services.comments[0]["body"].startswith("🟢 GREEN\n")
    assert "build-docs" not in services.comments[0]["body"]
    assert services.rows[saved.continuation_id]["status"] == "closed"


@pytest.mark.parametrize("fault", ["close_before", "close_after", "success_after"])
def test_review_green_consumption_survives_lost_lifecycle_acknowledgements(fault):
    services = ReviewServices(names=("a", "b"))
    saved = services.start_review()
    services.fault = fault
    result = services.resume()
    assert result.verdict is Verdict.GREEN
    assert services.jobs[result.job_id]["status"] == "succeeded"
    assert services.rows[saved.continuation_id]["consumed_by_job_id"] == result.job_id
    with pytest.raises(PersistenceError):
        services.checkpoint()
    with pytest.raises(application.WorkflowError):
        services.resume()
    assert services.roles == ["arbiter", "arbiter"]


@pytest.mark.parametrize("fault", ["activate_before", "activate_after", "close_before"])
def test_review_red_handoff_preserves_one_logical_checkpoint_after_boundary_fault(fault):
    services = ReviewServices(names=("a", "b"))
    saved = services.start_review()
    services.outcomes = {EN + "b.md": ["red"]}
    services.fault = fault
    if fault == "activate_before":
        with pytest.raises(application.WorkflowError):
            services.resume()
    else:
        assert services.resume().verdict is Verdict.RED
    consuming = list(services.jobs)[-1]
    services.fault = None
    eligible = services.checkpoint()
    assert eligible.continuation_id == (
        saved.continuation_id if fault == "activate_before" else consuming
    )
    assert eligible.target_sha == saved.target_sha
    assert eligible.expires_at == saved.expires_at
    assert eligible.state.target_sha == saved.state.target_sha
    assert services.roles == ["arbiter", "arbiter"]
    assert services.resume().verdict is Verdict.GREEN
    with pytest.raises(application.WorkflowError):
        services.resume()
    assert services.roles == [
        "arbiter",
        "arbiter",
        "arbiter",
        "arbiter",
    ]
