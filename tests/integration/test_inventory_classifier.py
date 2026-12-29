"""T07 witnesses at the installed HTTP and persistence boundaries."""

import base64
import json
from decimal import Decimal

import pytest
from _runtime_services import RuntimeServices, request_prompt, request_schema

from ydbdoc_review_ng.application import TranslateWorkflowInput, WorkflowError
from ydbdoc_review_ng.domain import GitSha
from ydbdoc_review_ng.models import HttpResponse
from ydbdoc_review_ng.runtime import create_runtime

PAGE = "ydb/docs/ru/core/page.md"
TARGET = "ydb/docs/en/core/page.md"
IMAGE = "ydb/docs/ru/core/new.png"
OLD_IMAGE = "ydb/docs/ru/core/old.png"


class ClassifierServices(RuntimeServices):
    def __init__(self, rows, answers):
        super().__init__()
        self.rows, self.answers = rows, answers
        self.source_pr_body = None
        self.requests = []
        self.before = {
            PAGE: b"# Before\n\nComplete old text.\n",
            OLD_IMAGE: b"\x89PNG\x00old",
            TARGET: b"# Previous target\n",
        }
        self.after = {
            PAGE: b"# After\n\nComplete new text.\n",
            TARGET: b"# Target\n",
            IMAGE: b"\x89PNG\x00new",
        }
        self.files.update(self.after)

    def github(self, method, path, payload):
        relative = path.removeprefix("/repos/ydb-platform/ydb")
        if relative == "/pulls/42/files?per_page=100":
            return self.rows
        if relative.startswith("/contents/"):
            name, ref = relative[10:].split("?ref=", 1)
            content = (self.before if ref == self.base else self.after).get(name)
            return (
                None
                if content is None
                else {
                    "type": "file",
                    "encoding": "base64",
                    "content": base64.b64encode(content).decode(),
                }
            )
        result = super().github(method, path, payload)
        if relative == "/pulls/42":
            result["changed_files"] = len(self.rows)
            if self.source_pr_body is not None:
                result["body"] = self.source_pr_body
        return result

    def model(self, request):

        body = json.loads(request.body)
        if body.get("tools"):
            roles = [
                message.get("role")
                for message in body.get("messages", [])
                if isinstance(message, dict)
            ]
            if roles == ["developer", "user"] or roles == ["user"]:
                self.requests.append(request)
                if self.answers and isinstance(self.answers[0], str):
                    data = json.loads(self.answers[0])
                    if "files" in data:
                        self.answers.pop(0)
                        self.semantic_responses = [data] + [
                            item
                            for item in self.semantic_responses
                            if "verdict" in item
                        ]
            return super().model(request)
        self.requests.append(request)
        answer = self.answers.pop(0)
        if type(answer) is int:
            return HttpResponse(answer, b"{}", None)
        schema = request_schema(body)
        if schema is not None and "translation_action" in schema["schema"]["properties"]:
            try:
                scripted = json.loads(answer)
            except ValueError:
                scripted = None
            if isinstance(scripted, dict) and set(scripted) == {"translation_required", "direction", "reason"}:
                pair = json.loads(request_prompt(body).split("\nPair evidence: ", 1)[1])
                answer = json.dumps({"key": pair["key"],
                    "action": (scripted["direction"] or "conflict") if scripted["translation_required"] else "no_translation",
                    "reason": scripted["reason"]})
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
                                "content": answer,
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                }
            ).encode(),
            Decimal("0.01"),
        )


def answer(rows, *, required=False, direction=None):
    del rows
    return json.dumps(
        {
            "translation_required": required,
            "direction": direction,
            "reason": "Changes are already reflected in both locales.",
        }
    )


def runtime(services):
    return create_runtime(
        environment={
            "GITHUB_ACTOR": "m",
            "YDBDOC_ALLOWED_ACTORS": "m",
            "YANDEX_API_KEY": "offline",
            "YANDEX_FOLDER_ID": "offline",
        },
        ydb_executor=services,
        github_transport=services.github,
        model_transport=services.model,
    )


@pytest.mark.parametrize(
    "rows",
    [
        [{"filename": PAGE, "status": "modified"}],
        [{"filename": PAGE, "status": "modified"}, {"filename": TARGET, "status": "modified"}],
        [{"filename": IMAGE, "status": "renamed", "previous_filename": OLD_IMAGE, "changes": 2}],
    ],
)
def test_every_run_classifies_once_and_leaves_a_new_noop_comment(rows):
    services = ClassifierServices(rows, [answer(rows), answer(rows)])
    for run in range(2):
        runtime(services).doc_translate(
            TranslateWorkflowInput(42, GitSha(services.source), Decimal(10))
        )
        assert len(services.source_comments) == run + 1
    assert len(services.requests) == 2
    assert all("перевод не требуется" in comment["body"].lower()
               for comment in services.source_comments)
    assert not any(method == "PATCH" and "/issues/comments/" in path
                   for method, path in services.events)
    assert not services.pr_exists and services.branch_head is None
    # §5.1 may DELETE the previous translation ref; §0 removes the trigger label.
    assert not any(
        method in {"POST", "PATCH"} and "/git/" in path for method, path in services.events
    )


def test_bilingual_inventory_requires_explicit_synchronized_semantic_decision():
    """Both changed locales are still sent to the semantic classifier."""
    rows = [{"filename": PAGE, "status": "modified"},
            {"filename": TARGET, "status": "modified"}]
    services = ClassifierServices(rows, [answer(rows)])
    runtime(services).doc_translate(
        TranslateWorkflowInput(42, GitSha(services.source), Decimal(10)))
    assert len(services.requests) == 1
    body = json.loads(services.requests[0].body)
    assert set(request_schema(body)["schema"]["properties"]) == {"key", "translation_action", "reason"}
    pair = json.loads(request_prompt(body).split("\nPair evidence: ", 1)[1])
    assert pair["ru"]["changed"] and pair["en"]["changed"]
    assert "перевод не требуется" in services.source_comments[0]["body"].lower()
    assert not services.pr_exists and services.branch_head is None


def test_synchronized_bilingual_examples_keep_localized_sample_literals():
    rows = [{"filename": PAGE, "status": "modified"},
            {"filename": TARGET, "status": "modified"}]
    services = ClassifierServices(rows, [answer(rows)])
    for path, phrase in ((PAGE, "Как сбросить пароль?"), (TARGET, "How do I reset my password?")):
        services.before[path] = b"# Example\n"
        services.after[path] = (
            f"# Example\n\n```yql\nSELECT Embed('{phrase}', 'fixed-model');\n```\n"
        ).encode()
    runtime(services).doc_translate(
        TranslateWorkflowInput(42, GitSha(services.source), Decimal(10)))

    assert len(services.requests) == 1
    assert "перевод не требуется" in services.source_comments[0]["body"].lower()
    assert not services.pr_exists and services.branch_head is None


def test_existing_translation_pr_skips_without_direction_call():
    """#55244: doc_translate on an already-translated PR must not nest another PR."""
    rows = [{"filename": PAGE, "status": "modified"}]
    services = ClassifierServices(rows, [])
    services.source_pr_body = (
        "<!-- ydbdoc-source-pr:53033 -->\n<!-- ydbdoc-source-sha:" + "a" * 40 + " -->\n"
    )
    runtime(services).doc_translate(
        TranslateWorkflowInput(42, GitSha(services.source), Decimal(10))
    )
    assert services.requests == []
    assert "перевод не требуется" in services.source_comments[0]["body"].lower()
    assert services.source_comments[0]["body"].split("\n", 1)[0] == "Перевод не требуется."
    assert not services.pr_exists and services.branch_head is None


@pytest.mark.parametrize("synchronized", [True, False])
def test_bilingual_include_deltas_use_the_paths_from_matching_pages(synchronized):
    """#59405: page wrappers pair differently named includes, including S3."""
    roots = {locale: f"ydb/docs/{locale}/core/reference/ydb-cli/export-import"
             for locale in ("ru", "en")}
    names = {
        "tools-dump": ("tools-dump", "tools_dump"),
        "tools-restore": ("tools-restore", "tools_restore"),
        "import-s3": ("import-s3", "s3_import"),
    }
    rows = [
        {"filename": f"{roots[locale]}/_includes/{name}.md", "status": "modified"}
        for pair in names.values()
        for locale, name in zip(roots, pair, strict=True)
    ]
    direction = None if synchronized else "ru_to_en"
    replies = [answer(rows, required=not synchronized, direction=direction)] * len(rows)
    services = ClassifierServices(rows, replies)
    for wrapper, names_by_locale in names.items():
        for locale, include in zip(roots, names_by_locale, strict=True):
            page = f"{roots[locale]}/{wrapper}.md"
            file = f"{roots[locale]}/_includes/{include}.md"
            services.before[page] = services.after[page] = (
                f"{{% include [content](_includes/{include}.md) %}}\n".encode()
            )
            header = "# Ограничения" if locale == "ru" else "# Limitations"
            removed = "Только строковые таблицы." if locale == "ru" else "Row tables only."
            services.after[file] = f"{header}\n\n`--path`\n".encode()
            services.before[file] = services.after[file] + f"\n{removed}\n".encode()
            if locale == "en" and not synchronized:
                # EN changes a different claim and still has the RU restriction.
                services.after[file] = services.before[file] + b"\nPaths are relative.\n"
    # S3 also has an unused include at the mechanically mirrored name.
    orphan = f"{roots['en']}/_includes/import-s3.md"
    services.before[orphan] = services.after[orphan] = b"# Unused file\n"

    rt = runtime(services)
    request = TranslateWorkflowInput(42, GitSha(services.source), Decimal(10))
    if synchronized:
        rt.doc_translate(request)
        assert "перевод не требуется" in services.source_comments[0]["body"].lower()
    else:
        with pytest.raises(WorkflowError, match="failed during prepare"):
            rt.doc_translate(request)
        assert any("conflict" in comment["body"] for comment in services.source_comments)
    assert len(services.requests) == 3
    pairs = [
        json.loads(request_prompt(json.loads(call.body)).split("\nPair evidence: ", 1)[1])
        for call in services.requests
    ]
    assert {(p["ru"]["path"], p["en"]["path"]) for p in pairs} == {
        (f"{roots['ru']}/_includes/{ru}.md", f"{roots['en']}/_includes/{en}.md")
        for ru, en in names.values()
    }
    assert all(p["ru"]["changed"] and p["en"]["changed"] for p in pairs)
    assert not services.pr_exists and services.branch_head is None


def test_classifier_reads_complete_pinned_before_after_and_binary_metadata():
    rows = [
        {"filename": PAGE, "status": "modified"},
        {"filename": IMAGE, "status": "renamed", "previous_filename": OLD_IMAGE, "changes": 2},
    ]
    services = ClassifierServices(rows, [answer(rows), json.dumps({"verdict": "GREEN", "findings": []})])
    runtime(services).doc_translate(
        TranslateWorkflowInput(42, GitSha(services.source), Decimal(10))
    )
    body = json.loads(services.requests[0].body)
    prompt = request_prompt(body)
    payload = json.loads(prompt.split("\nPair evidence: ", 1)[1])
    assert payload["ru"]["path"] == PAGE
    assert [b["text"] for b in payload["ru"]["before_blocks"]] == ["# Before", "Complete old text."]
    assert [b["text"] for b in payload["ru"]["after_blocks"]] == ["# After", "Complete new text."]
    assert payload["en"]["path"] == TARGET
    assert "PNG" not in prompt
    assert payload["before_sha"] == services.base and payload["after_sha"] == services.source
    assert request_schema(body)["schema"]["additionalProperties"] is False


@pytest.mark.parametrize("responses", [[503, 503], ["not JSON", "{}"], [503, "{}"]])
def test_classifier_failure_checkpoints_without_arbitrary_direction_and_updates_one_comment(responses):
    rows = [{"filename": PAGE, "status": "modified"}]
    services = ClassifierServices(rows, list(responses) * 2)
    for _ in range(2):
        with pytest.raises(WorkflowError, match="prepare"):
            runtime(services).doc_translate(
                TranslateWorkflowInput(42, GitSha(services.source), Decimal(10))
            )
    assert len(services.requests) == 4
    assert len({request.body for request in services.requests}) == 1
    assert len(services.source_comments) == 1
    assert "/ydbdoc continue" in services.source_comments[0]["body"]
    assert not services.pr_exists and services.branch_head is None
    assert [row["status"] for row in services.audit if "finished_at" in row and "attempt_id" not in row][-1] == "failed"


def test_classifier_malformed_response_retries_identically_and_recovers():
    rows = [{"filename": PAGE, "status": "modified"}]
    services = ClassifierServices(rows, ["{}", answer(rows)])
    runtime(services).doc_translate(
        TranslateWorkflowInput(42, GitSha(services.source), Decimal(10)))
    assert len(services.requests) == 2
    assert services.requests[0].body == services.requests[1].body
    assert "перевод не требуется" in services.source_comments[0]["body"].lower()
    assert not services.pr_exists and services.branch_head is None


def test_classifier_includes_added_and_deleted_non_markdown_paths():
    rows = [
        {"filename": "README.txt", "status": "added"},
        {"filename": "ydb/docs/ru/core/manual.pdf", "status": "removed"},
    ]
    services = ClassifierServices(rows, [answer(rows)])
    services.after["README.txt"] = b"Complete added text.\n"
    services.before["ydb/docs/ru/core/manual.pdf"] = b"\x00binary-pdf"
    runtime(services).doc_translate(
        TranslateWorkflowInput(42, GitSha(services.source), Decimal(10))
    )
    prompt = request_prompt(json.loads(services.requests[0].body))
    files = json.loads(prompt.split("\nInventory: ", 1)[1])["files"]
    assert len(files) == 2
    assert files[0]["old_path"] is None and files[0]["before"] is None
    assert files[0]["after"]["text"] == "Complete added text.\n"
    assert files[1]["new_path"] is None and files[1]["after"] is None
    assert files[1]["before"]["kind"] == "binary"
    assert "binary-pdf" not in prompt


def test_ascii_pdf_is_binary_metadata_not_model_text():
    rows = [{"filename": "ydb/docs/ru/core/manual.pdf", "status": "modified"}]
    services = ClassifierServices(rows, [answer(rows)])
    services.before["ydb/docs/ru/core/manual.pdf"] = b"%PDF-1.4\nOld PDF body.\n"
    services.after["ydb/docs/ru/core/manual.pdf"] = b"%PDF-1.4\nNew PDF body.\n"
    runtime(services).doc_translate(
        TranslateWorkflowInput(42, GitSha(services.source), Decimal(10))
    )
    prompt = request_prompt(json.loads(services.requests[0].body))
    row = json.loads(prompt.split("\nInventory: ", 1)[1])["files"][0]
    assert row["before"]["kind"] == row["after"]["kind"] == "binary"
    assert "%PDF" not in prompt


@pytest.mark.parametrize("version", ["before", "after"])
def test_missing_required_inventory_version_fails_before_classifier(version):
    rows = [{"filename": PAGE, "status": "modified"}]
    services = ClassifierServices(rows, [answer(rows)])
    getattr(services, version).pop(PAGE)
    with pytest.raises(WorkflowError, match="source_inventory_version_missing"):
        runtime(services).doc_translate(
            TranslateWorkflowInput(42, GitSha(services.source), Decimal(10))
        )
    assert services.requests == [] and not services.pr_exists


def test_required_resource_is_classified_and_mirrored_without_markdown() -> None:
    rows = [{"filename": IMAGE, "status": "renamed", "previous_filename": OLD_IMAGE, "changes": 0}]
    services = ClassifierServices(
        rows,
        [
            answer(rows, required=True, direction="ru_to_en"),
            json.dumps({"verdict": "GREEN", "findings": []}),
        ],
    )
    result = runtime(services).doc_translate(
        TranslateWorkflowInput(42, GitSha(services.source), Decimal(10))
    )
    assert len(services.requests) == 2
    assert not any(json.loads(request.body).get("tools") for request in services.requests)
    assert result.verdict.value == "GREEN"
    assert services.pr_exists or services.branch_head is not None


@pytest.mark.parametrize("second_page", ["complete", "missing", "duplicate"])
def test_complete_inventory_paginates_and_rejects_inconsistent_pages_before_models(second_page):
    rows = [
        {"filename": f"shared/file-{index:03}.txt", "status": "modified"} for index in range(101)
    ]

    class Services(ClassifierServices):
        def github(self, method, path, payload):
            if path.endswith("/pulls/42/files?per_page=100"):
                return self.rows[:100]
            if path.endswith("/pulls/42/files?per_page=100&page=2"):
                return (
                    []
                    if second_page == "missing"
                    else (self.rows[:1] if second_page == "duplicate" else self.rows[100:])
                )
            return super().github(method, path, payload)

    services = Services(rows, [answer(rows)])
    services.before.update({row["filename"]: b"Before text" for row in rows})
    services.after.update({row["filename"]: b"After text" for row in rows})
    request = TranslateWorkflowInput(42, GitSha(services.source), Decimal(10))
    if second_page != "complete":
        with pytest.raises(WorkflowError):
            runtime(services).doc_translate(request)
        assert services.requests == [] and services.source_comments == []
        return
    runtime(services).doc_translate(request)
    assert services.requests == []
    assert len(services.source_comments) == 1
    assert "перевод не требуется" in services.source_comments[0]["body"].lower()
    assert not services.pr_exists and services.branch_head is None


def test_budget_rejection_precedes_classifier():
    from ydbdoc_review_ng.persistence import DailyBudgetExceeded

    services = ClassifierServices([{"filename": PAGE, "status": "modified"}], [])
    with pytest.raises(DailyBudgetExceeded):
        runtime(services).doc_translate(
            TranslateWorkflowInput(42, GitSha(services.source), Decimal(0))
        )
    assert services.requests == [] and services.source_comments == []


def test_selected_direction_translates_in_same_job_without_another_classifier():
    rows = [{"filename": PAGE, "status": "modified"}]
    services = ClassifierServices(
        rows,
        [
            answer(rows, required=True, direction="ru_to_en"),
            json.dumps({"replacements": [{"block_id": "block_0002", "new": "New statement.\n"}]}),
            json.dumps({"verdict": "GREEN", "findings": []}),
        ],
    )
    services.before[PAGE] = "# Heading\n\nСтарое утверждение.\n".encode()
    services.after[PAGE] = "# Heading\n\nНовое утверждение.\n".encode()
    services.before[TARGET] = services.after[TARGET] = b"# Heading\n\nOld statement.\n"
    services.files.update(services.after)

    result = runtime(services).doc_translate(
        TranslateWorkflowInput(42, GitSha(services.source), Decimal(10))
    )
    assert result.verdict.value == "GREEN"
    assert services.pr_exists
    assert services.files[TARGET] == b"# Heading\n\nNew statement.\n"
    bodies = [json.loads(request.body) for request in services.requests]
    assert not any(body.get("tools") for body in bodies)
    assert [set(request_schema(body)["schema"]["properties"]) for body in bodies] == [
        {"key", "translation_action", "reason"}, {"replacements"}, {"verdict", "findings"},
    ]


@pytest.mark.parametrize("mixed", [False, True])
def test_verify_uses_frozen_target_inventory_without_classifier(mixed):
    from ydbdoc_review_ng.application import VerifyWorkflowInput

    class Services(RuntimeServices):
        def github(self, method, path, payload):
            value = super().github(method, path, payload)
            if mixed and path.endswith("/pulls/42/files?per_page=100"):
                return value + [{"filename": TARGET, "status": "modified"}]
            if mixed and path.endswith("/pulls/42"):
                value["changed_files"] = 2
            return value

    services = Services()
    services.branch_head, services.pr_exists = services.translated, True
    runtime(services).doc_verify(
        VerifyWorkflowInput(43, GitSha(services.source), GitSha(services.translated))
    )
    assert not any(event[0] == "CLASSIFIER" for event in services.events)
    assert any("/pulls/43/files?" in path for method, path in services.events if method == "GET")


def test_verify_rejects_target_movement_while_freezing_inventory():
    from ydbdoc_review_ng.application import VerifyWorkflowInput

    class Services(RuntimeServices):
        def github(self, method, path, payload):
            value = super().github(method, path, payload)
            if path.endswith("/pulls/43/files?per_page=100"):
                self.translated = "f" * 40
            return value

    services = Services()
    services.branch_head, services.pr_exists = services.translated, True
    with pytest.raises(WorkflowError, match="verification_head_mismatch"):
        runtime(services).doc_verify(
            VerifyWorkflowInput(43, GitSha(services.source), GitSha(services.translated))
        )
    assert not any(event[0] in {"CLASSIFIER", "MODEL"} for event in services.events)


def test_verify_rejects_duplicate_target_inventory_before_models():
    from ydbdoc_review_ng.application import VerifyWorkflowInput

    class Services(RuntimeServices):
        def github(self, method, path, payload):
            value = super().github(method, path, payload)
            if path.endswith("/pulls/43"):
                value["changed_files"] = 2
            if path.endswith("/pulls/43/files?per_page=100"):
                return value + value
            return value

    services = Services()
    services.branch_head, services.pr_exists = services.translated, True
    with pytest.raises(WorkflowError):
        runtime(services).doc_verify(
            VerifyWorkflowInput(43, GitSha(services.source), GitSha(services.translated))
        )
    assert not any(
        event[0] in {"CLASSIFIER", "MODEL", "POST", "PATCH"} for event in services.events
    )


def test_pr55307_tools_only_leaves_fresh_noop_comments_without_models():
    paths = [
        '.github/workflows/docs_build.yaml', '.github/workflows/docs_release.yaml',
        'ydb/docs/build.sh', 'ydb/docs/tools/feature_flags/README.md',
        'ydb/docs/tools/feature_flags/generate.py',
        'ydb/docs/tools/feature_flags/requirements.txt',
        'ydb/docs/tools/feature_flags/sources.json',
        'ydb/docs/tools/feature_flags/test_generate.py',
    ]
    rows = [{'filename': path, 'status': 'modified'} for path in paths]
    services = ClassifierServices(rows, [])
    services.before.update({path: b'old tool content' for path in paths})
    services.after.update({path: b'new tool content' for path in paths})
    for _ in range(2):
        runtime(services).doc_translate(
            TranslateWorkflowInput(42, GitSha(services.source), Decimal(10)))
    assert services.requests == []
    assert len(services.source_comments) == 2
    assert all(c['body'].startswith('Перевод не требуется.') for c in services.source_comments)
    assert not services.pr_exists and services.branch_head is None
    assert [row['status'] for row in services.audit
            if 'finished_at' in row and 'attempt_id' not in row][-1] == 'succeeded'


@pytest.mark.parametrize('localized', [PAGE, IMAGE])
def test_external_files_do_not_hide_localized_pages_or_assets(localized):
    rows = [{'filename': 'ydb/docs/build.sh', 'status': 'modified'},
            {'filename': localized, 'status': 'added' if localized == IMAGE else 'modified'}]
    services = ClassifierServices(rows, [answer(rows)])
    services.before['ydb/docs/build.sh'] = b'old'
    services.after['ydb/docs/build.sh'] = b'new'
    runtime(services).doc_translate(
        TranslateWorkflowInput(42, GitSha(services.source), Decimal(10)))
    assert len(services.requests) == 1


def test_rename_out_of_locale_is_not_an_external_only_noop():
    rows = [{'filename': 'tools/old.png', 'previous_filename': OLD_IMAGE,
             'status': 'renamed', 'changes': 0}]
    services = ClassifierServices(rows, [answer(rows)])
    services.after['tools/old.png'] = services.before[OLD_IMAGE]
    try:
        runtime(services).doc_translate(
            TranslateWorkflowInput(42, GitSha(services.source), Decimal(10)))
    except WorkflowError:
        pass  # The planner may reject a cross-locale move after classification.
    assert len(services.requests) == 1


def test_classifier_sees_changed_ru_include_through_public_page_wrappers():
    root = "ydb/docs/{locale}/core/reference/ydb-cli/export-import"
    ru, en = (root.format(locale=locale) for locale in ("ru", "en"))
    shared = f"{ru}/_includes/import-additional-params.md"
    en_s3 = f"{en}/_includes/s3_import.md"
    ru_s3 = f"{ru}/_includes/import-s3.md"
    en_nfs, ru_nfs = f"{en}/import-nfs.md", f"{ru}/import-nfs.md"
    rows = [{"filename": p, "status": "modified"} for p in (shared, en_s3, en_nfs)]
    services = ClassifierServices(rows, [answer(rows)] * 3)
    ru_row = "- `--skip-checksum-validation`: Проверка сумм таблиц и файлов.\n".encode()
    en_row = b"| `--skip-checksum-validation` | Skip table and file checksums. |\n"
    include = b"{% include [options](import-additional-params.md) %}\n"
    files = {
        f"{en}/import-s3.md": b"{% include [s3](_includes/s3_import.md) %}\n",
        f"{ru}/import-s3.md": b"{% include [s3](_includes/import-s3.md) %}\n",
        ru_s3: include,
        ru_nfs: b"{% include [options](_includes/import-additional-params.md) %}\n",
        shared: ru_row,
        en_s3: en_row,
        en_nfs: en_row,
    }
    services.before.update(files)
    services.after.update(files)
    for filename in (shared, en_s3, en_nfs):
        services.before[filename] = b"Old option description.\n"

    runtime(services).doc_translate(
        TranslateWorkflowInput(42, GitSha(services.source), Decimal(10))
    )

    evidence = [
        json.loads(request_prompt(json.loads(call.body)).split("\nPair evidence: ", 1)[1])
        for call in services.requests
    ]
    for filename in (en_s3, en_nfs):
        pair = next(item for item in evidence if item["en"]["path"] == filename)
        assert any(
            item["path"] == shared and item["text"] == ru_row.decode()
            for item in pair["ru"]["included_current"]
        )
    assert not services.pr_exists


def test_classifier_rechecks_both_authored_new_locales_before_rewriting_one():
    rows = [{"filename": p, "status": "added"} for p in (PAGE, TARGET)]
    services = ClassifierServices(rows, [
        json.dumps({"key": "page.md", "translation_action": "ru_to_en",
                    "reason": "The example instruction seems missing in EN"}),
        answer(rows),
    ])
    del services.before[PAGE], services.before[TARGET]
    services.after[PAGE] = "# Клиент\n\nВ примерах замените клиент.\n".encode()
    services.after[TARGET] = b"# Client\n\nSubstitute the client in examples.\n"

    runtime(services).doc_translate(
        TranslateWorkflowInput(42, GitSha(services.source), Decimal(10))
    )

    assert len(services.requests) == 2
    second = json.loads(request_prompt(json.loads(services.requests[1].body))
                        .split("\nPair evidence: ", 1)[1])
    assert second["context"] == "expanded_articles"
    assert not services.pr_exists
