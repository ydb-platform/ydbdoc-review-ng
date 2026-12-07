"""Failed article dependencies remain recoverable before critic publication."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from tests.unit.quality.test_pr_review import FifoModels
from tests.unit.test_runtime_pr_review import CURRENT, EN, RU, TARGET, frozen_content
from ydbdoc_review_ng.application import WorkflowCandidate
from ydbdoc_review_ng.continuation import SourceSemanticAction
from ydbdoc_review_ng.domain import FilePair, GitSha, Locale, RepoPath
from ydbdoc_review_ng.locales import PairKey
from ydbdoc_review_ng.models import AttemptError, ModelCallResult
from ydbdoc_review_ng.parser.markdown import build_markdown_plan
from ydbdoc_review_ng.publication import GitPublicationAdapter, PublicationContext
from ydbdoc_review_ng.quality import Verdict
from ydbdoc_review_ng.runtime_content import Document, pack, unpack
from ydbdoc_review_ng.scope import FileOperation, ScopeEntry, ScopeOrigin
from ydbdoc_review_ng.translation import build_translation_request


@pytest.mark.parametrize("dependency_ready", [False, True])
def test_critic_dependency_validation_preserves_publication_and_checkpoint(dependency_ready):
    sources = {
        "a.md": b"# Metrics\n\n## Aggregation {#topic-aggregation}\n",
        "b.md": b"# Diagnostics\n\nSee [aggregation](a.md#topic-aggregation).\n",
        "c.md": b"# Independent\n",
    }
    files = {(CURRENT, RU + name): value for name, value in sources.items()}
    files[TARGET, EN + "c.md"] = sources["c.md"]
    content, reader = frozen_content(files, {RU + name: "modified" for name in sources})
    documents = []
    for name, source in sources.items():
        pair = FilePair(Locale.RU, Locale.EN, RepoPath(RU + name), RepoPath(EN + name))
        entry = ScopeEntry(
            pair,
            source,
            sources["c.md"] if name == "c.md" else None,
            ScopeOrigin.INITIAL,
            FileOperation.TRANSLATE,
            (PairKey(RepoPath(name)),),
            None,
            None,
        )
        plan = build_markdown_plan(CURRENT, pair.source_path, source)
        documents.append(Document(entry, source, plan, build_translation_request(source, plan)))
    content.documents = tuple(documents)
    content.plans = replace(
        content.plans,
        documents=tuple(documents),
        manifest=replace(
            content.plans.manifest,
            entries=tuple(doc.entry for doc in documents),
            source_character_count=sum(len(value) for value in sources.values()),
        ),
    )
    context = PublicationContext(
        "ydb-platform/ydb", "translation", "main", "main", TARGET.commit_sha
    )
    snapshot = replace(content.plans.preparation.snapshot, context=context)
    inventory = replace(
        content.plans.preparation.inventory,
        source_base_sha=TARGET.commit_sha,
        source_head_sha=CURRENT.commit_sha,
        semantic_actions=tuple(
            SourceSemanticAction(change.path, change.operation, "page", None)
            for change in content.plans.preparation.inventory.files
        ),
    )
    content.plans = replace(
        content.plans,
        preparation=replace(content.plans.preparation, snapshot=snapshot, inventory=inventory),
    )
    content.source.context = context
    content.source.source_pr = 61166
    published = {EN + "c.md": sources["c.md"]}
    if dependency_ready:
        published.update({EN + "a.md": b"# Metrics\n", EN + "b.md": sources["b.md"]})
        reader.files.update({(TARGET, path): value for path, value in published.items()})
    head = TARGET.commit_sha
    commits = []

    def commit(context, plan):
        nonlocal head
        commits.append(plan)
        published.update({item.path.value: item.after for item in plan.files})
        head = GitSha(f"{len(commits) + 10:040x}")
        for path, value in published.items():
            if value is not None:
                reader.files[replace(TARGET, commit_sha=head), path] = value
        return head

    reader.head = lambda branch: head
    backend = SimpleNamespace(
        commit=commit,
        push=lambda context, sha: None,
        find_pr=lambda *args: 62160,
        update_pr=lambda *args: None,
    )
    content.publisher = GitPublicationAdapter(
        backend, content.publication_plan, content.validate_plan
    )
    candidate = WorkflowCandidate(pack({EN + "a.md": None, EN + "b.md": None, **published}), None)
    failed = ModelCallResult(None, AttemptError.TRANSPORT, ())
    script = (
        [json.dumps({"files": {EN + "a.md": sources["a.md"].decode()}})]
        if dependency_ready
        else [failed, failed]
    )
    correction = json.dumps({"files": {EN + "b.md": sources["b.md"].decode()}})
    script += [correction] if dependency_ready else [correction, correction]
    script += [json.dumps({"files": {EN + "c.md": sources["c.md"].decode()}})]
    script += [json.dumps({"verdict": "GREEN", "findings": []})] * (3 if dependency_ready else 1)
    content.models = FifoModels(script)

    review = content.review(snapshot, candidate)

    assert not content.models.responses
    assert published[EN + "c.md"] == sources["c.md"]
    if dependency_ready:
        assert review.final.verdict is Verdict.GREEN
        assert published == {EN + name: source for name, source in sources.items()}
        assert unpack(review.final_candidate) == published
    else:
        assert review.final.verdict is Verdict.RED
        assert {finding.target_path for finding in review.final.findings} == {
            EN + "a.md",
            EN + "b.md",
        }
        assert unpack(review.final_candidate) == {EN + "a.md": None, EN + "b.md": None, **published}
        assert not commits
        capture = content.review_checkpoint(snapshot, review, head)
        assert capture.state.pending_paths == (RepoPath(EN + "a.md"), RepoPath(EN + "b.md"))
        assert capture.state.review_paths == capture.state.pending_paths
        assert capture.target_sha == TARGET.commit_sha
