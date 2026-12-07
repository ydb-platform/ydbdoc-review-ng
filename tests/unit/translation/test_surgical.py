from __future__ import annotations

from ydbdoc_review_ng.domain import (
    FilePair,
    GitSha,
    Locale,
    RepoPath,
    RepositoryId,
    SnapshotRef,
)
from ydbdoc_review_ng.locales import PairKey
from ydbdoc_review_ng.models.types import ModelCallResult
from ydbdoc_review_ng.parser.markdown import build_markdown_plan
from ydbdoc_review_ng.runtime_content import Document, RuntimeContent
from ydbdoc_review_ng.scope import FileOperation, ScopeEntry, ScopeOrigin
from ydbdoc_review_ng.translation import build_translation_request
from ydbdoc_review_ng.translation.surgical import (
    SurgicalMode,
    apply_unique_replacements,
    join_insert_hunk,
    plan_surgical_update,
)

OLD = b"./maintenance/manual/dynamic-config#anchor"
NEW = b"./devops/configuration-management/configuration-v1/dynamic-config#anchor"


def test_unique_url_replacements_patch_existing_english_and_skip_whole_file() -> None:
    source_before = (
        b"* Enable views in [dynamic configuration](" + OLD + b").\n"
        b"* Keep this sentence unchanged.\n"
    )
    source_after = (
        b"* Enable views in [dynamic configuration](" + NEW + b").\n"
        b"* Keep this sentence unchanged.\n"
    )
    existing_en = (
        b"* Enable views in [dynamic configuration](" + OLD + b").\n"
        b"* Keep this sentence unchanged.\n"
    )

    plan = plan_surgical_update(source_before, source_after, existing_en)

    assert plan.mode is SurgicalMode.UNIQUE_REPLACEMENTS
    assert plan.hunks == ()
    assert plan.patched_target == (
        b"* Enable views in [dynamic configuration](" + NEW + b").\n"
        b"* Keep this sentence unchanged.\n"
    )


def test_repeated_identical_url_replacements_update_every_english_copy() -> None:
    source_before = OLD.join((b"A ", b" B ", b" C\n"))
    source_after = NEW.join((b"A ", b" B ", b" C\n"))
    existing_en = OLD.join((b"A ", b" B ", b" C\n"))

    plan = plan_surgical_update(source_before, source_after, existing_en)

    assert plan.mode is SurgicalMode.UNIQUE_REPLACEMENTS
    assert plan.patched_target == NEW.join((b"A ", b" B ", b" C\n"))


def test_identical_source_versions_fall_back_to_whole_file() -> None:
    plan = plan_surgical_update(b"* Same\n", b"* Same\n", b"* Stale English\n")
    assert plan.mode is SurgicalMode.WHOLE_FILE
    assert plan.patched_target is None


def test_structural_insert_appends_hunk_on_existing_target() -> None:
    plan = plan_surgical_update(
        b"* One\n",
        b"* One\n* Two\n",
        b"* One\n",
    )
    assert plan.mode is SurgicalMode.HUNKS
    assert len(plan.hunks) == 1
    hunk = plan.hunks[0]
    assert hunk.source_after == b"* Two\n"
    assert hunk.existing_target_fragment == b""
    assert hunk.target_span == (len(b"* One\n"), len(b"* One\n"))


def test_multiple_structural_inserts_do_not_collapse_into_tail_append() -> None:
    source_before = (
        b"## SELECT\n\nOld introduction.\n\n"
        b"## Procedure {#selectexec}\n\nSteps.\n\n"
        b"## Other section\n"
    )
    source_after = (
        b'{% if backend_name != "YDB" %}\n'
        b"## SELECT\n\nOld introduction.\n\n"
        b"{% endif %}\n\n"
        b'{% if backend_name == "YDB" %}\n\n'
        b"# SELECT\n\nNew reference.\n\n"
        b"{% endif %}\n\n"
        b"## Procedure {#selectexec}\n\nSteps.\n\n"
        b'{% if backend_name != "YDB" %}\n'
        b"## Other section\n"
        b"{% endif %}\n"
    )
    existing_en = (
        b"## SELECT\n\nExisting English introduction.\n\n"
        b"## Procedure {#selectexec}\n\nEnglish steps.\n\n"
        b"## Other section\n"
    )

    plan = plan_surgical_update(source_before, source_after, existing_en)

    assert plan.mode is SurgicalMode.WHOLE_FILE
    assert plan.hunks == ()


def test_nonterminal_insert_matching_existing_suffix_does_not_append() -> None:
    plan = plan_surgical_update(
        b"B\nA\n",
        b"A\nB\nA\n",
        b"English B\nEnglish A\n",
    )

    assert plan.mode is SurgicalMode.WHOLE_FILE
    assert plan.hunks == ()


def test_join_insert_hunk_adds_blank_line_before_heading() -> None:
    existing = b"**KiKiMR** is the old name.\n"
    insert = b"### Tablet recovery mode {#tablet-recovery-mode}\n\nBody.\n"
    assert join_insert_hunk(existing, insert) == (
        b"\n### Tablet recovery mode {#tablet-recovery-mode}\n\nBody.\n"
    )


def test_join_insert_hunk_keeps_leading_blank_already_in_insert() -> None:
    existing = b"**KiKiMR** is the old name.\n"
    insert = b"\n### Tablet recovery mode {#tablet-recovery-mode}\n"
    assert join_insert_hunk(existing, insert) == insert


def test_glossary_tail_insert_does_not_whole_file_existing_english() -> None:
    source_before = b"### KiKiMR {#kikimr}\n\n**KiKiMR** is the old name.\n"
    source_after = source_before + (
        "\n### Recovery-режим таблетки {#tablet-recovery-mode}\n\n"
        "**Recovery-режим** — режим восстановления.\n"
    ).encode()
    existing_en = b"### KiKiMR {#kikimr}\n\n**KiKiMR** is the old name.\n"
    plan = plan_surgical_update(source_before, source_after, existing_en)
    assert plan.mode is SurgicalMode.HUNKS
    assert len(plan.hunks) == 1
    assert b"tablet-recovery-mode" in plan.hunks[0].source_after
    assert b"**KiKiMR** is the old name." not in plan.hunks[0].source_after
    assert plan.hunks[0].target_span == (len(existing_en), len(existing_en))


def test_prose_change_with_shared_url_yields_located_hunk() -> None:
    source_before = b"* Old wording [cfg](" + OLD + b").\n* Untouched.\n"
    source_after = b"* New wording [cfg](" + NEW + b").\n* Untouched.\n"
    # EN still has the old URL; wording differs from RU.
    existing_en = b"* Previous English [cfg](" + OLD + b").\n* Untouched.\n"

    plan = plan_surgical_update(source_before, source_after, existing_en)

    assert plan.mode is SurgicalMode.HUNKS
    assert len(plan.hunks) == 1
    hunk = plan.hunks[0]
    assert hunk.source_after.startswith(b"* New wording")
    assert hunk.existing_target_fragment.startswith(b"* Previous English")
    stitched = (
        existing_en[: hunk.target_span[0]]
        + b"* Translated [cfg](" + NEW + b").\n"
        + existing_en[hunk.target_span[1] :]
    )
    assert b"* Untouched.\n" in stitched
    assert b"* Previous English" not in stitched


def test_replace_plus_insert_locates_by_unique_inline_code_not_whole_file() -> None:
    """#53033 authentication.md: mid-file replace+note without ](url) in before."""
    source_before = (
        b"Prefix stays.\n\n"
        b"Client and IdP refresh the token. {{ ydb-short-name }} does not "
        b"exchange `authorization code` for tokens.\n\n"
        b"### How it works\n"
    )
    source_after = (
        b"Prefix stays.\n\n"
        b"Client and IdP refresh the token. The {{ ydb-short-name }} server "
        b"does not exchange `authorization code` for tokens.\n\n"
        b"{% note info %}\n\n"
        b"SSO is in [Enterprise Manager](../devops/enterprise-manager/sso.md).\n\n"
        b"{% endnote %}\n\n"
        b"### How it works\n"
    )
    existing_en = (
        b"Prefix English stays.\n\n"
        b"Obtaining the JWT is on the client. {{ ydb-short-name }} does not "
        b"exchange `authorization code` for tokens.\n\n"
        b"Unrelated English drift that whole_file must not rewrite.\n\n"
        b"### How it works\n"
    )

    plan = plan_surgical_update(source_before, source_after, existing_en)

    assert plan.mode is SurgicalMode.HUNKS
    assert len(plan.hunks) == 1
    hunk = plan.hunks[0]
    assert b"`authorization code`" in hunk.existing_target_fragment
    assert b"Unrelated English drift" not in hunk.existing_target_fragment
    assert b"{% note info %}" in hunk.source_after
    assert b"server" in hunk.source_after
    stitched = (
        existing_en[: hunk.target_span[0]]
        + b"Translated server line.\n\n{% note info %}\n\nSSO.\n\n{% endnote %}\n"
        + existing_en[hunk.target_span[1] :]
    )
    assert b"Prefix English stays." in stitched
    assert b"Unrelated English drift that whole_file must not rewrite." in stitched
    assert b"{% note info %}" in stitched


def test_unique_url_replacements_do_not_rewrite_sibling_manual_paths() -> None:
    sibling = b"./maintenance/manual/virtual_storage_groups_decommit.md"
    source_before = (
        b"* [cfg](./maintenance/manual/dynamic-config).\n"
        b"* [other](" + sibling + b").\n"
    )
    source_after = (
        b"* [cfg](./devops/configuration-management/configuration-v1/dynamic-config).\n"
        b"* [other](" + sibling + b").\n"
    )
    existing_en = (
        b"* [cfg](./devops/configuration-management/configuration-v1/dynamic-config).\n"
        b"* [other](" + sibling + b").\n"
    )
    plan = plan_surgical_update(source_before, source_after, existing_en)
    assert plan.mode is SurgicalMode.UNIQUE_REPLACEMENTS
    assert plan.patched_target == existing_en
    assert sibling in plan.patched_target


def test_unique_path_replacements_keep_english_anchor_fragments() -> None:
    source_before = b"* [cfg](./maintenance/manual/dynamic-config#ru-anchor).\n"
    source_after = (
        b"* [cfg](./devops/configuration-management/configuration-v1/dynamic-config#ru-anchor).\n"
    )
    existing_en = (
        b"* [cfg](./devops/configuration-management/configuration-v1/dynamic-config#en-anchor).\n"
    )
    plan = plan_surgical_update(source_before, source_after, existing_en)
    assert plan.mode is SurgicalMode.UNIQUE_REPLACEMENTS
    assert plan.patched_target == existing_en


def test_runtime_unique_replacements_do_not_run_presentation_map() -> None:
    source_before = b"* Enable views in [cfg](" + OLD + b").\n"
    source_after = b"* Enable views in [cfg](" + NEW + b").\n"
    existing_en = (
        b"* Enable views in [cfg](" + OLD + b").\n"
        b"* Added `SELECT` support and also SELECT again.\n"
    )
    content = RuntimeContent(_SourceBefore(source_before, source_after), _BoomModels(), {})

    _accepted, translated = content._translate_document(_document(source_after, existing_en))

    assert "also SELECT again" in translated.translated_markdown
    assert "`SELECT` support" in translated.translated_markdown
    assert NEW.decode() in translated.translated_markdown


def test_already_applied_english_is_unique_replacements_noop() -> None:
    source_before = b"* See [cfg](" + OLD + b").\n"
    source_after = b"* See [cfg](" + NEW + b").\n"
    existing_en = b"* See [cfg](" + NEW + b").\n"
    plan = plan_surgical_update(source_before, source_after, existing_en)
    assert plan.mode is SurgicalMode.UNIQUE_REPLACEMENTS
    assert plan.patched_target == existing_en


def test_delete_only_source_notes_absent_from_english_are_noop_not_whole_file() -> None:
    """#55139: RU-only experimental notes deleted; EN never had them."""
    note = (
        b"\n{% note warning \"Experimental\" %}\n\n"
        b"Smart mode is experimental.\n\n"
        b"{% endnote %}\n"
    )
    body = (
        b"### Availability mode {#availability-mode}\n\n"
        b"- **Smart**: behaves like Strong.\n"
    )
    source_before = body + note + b"\n### Priority {#priority}\n"
    source_after = body + b"\n### Priority {#priority}\n"
    existing_en = (
        b"### Availability mode {#availability-mode}\n\n"
        b"- **Weak**: does not exceed the failure model.\n\n"
        b"### Priority {#priority}\n"
    )

    plan = plan_surgical_update(source_before, source_after, existing_en)

    assert plan.mode is SurgicalMode.NOOP
    assert plan.patched_target == existing_en
    assert plan.hunks == ()


def test_delete_only_source_span_present_in_english_still_whole_file() -> None:
    note = (
        b"\n{% note warning \"Experimental\" %}\n\n"
        b"Smart mode is experimental and uses `enable_cms_smart`.\n\n"
        b"{% endnote %}\n"
    )
    source_before = b"### Priority {#priority}\n" + note
    source_after = b"### Priority {#priority}\n"
    existing_en = (
        b"### Priority {#priority}\n"
        b"\n{% note warning \"Experimental\" %}\n\n"
        b"Smart mode is experimental and uses `enable_cms_smart`.\n\n"
        b"{% endnote %}\n"
    )

    plan = plan_surgical_update(source_before, source_after, existing_en)

    assert plan.mode is SurgicalMode.WHOLE_FILE


def test_apply_unique_replacements_rejects_missing_old_string() -> None:
    assert apply_unique_replacements(b"no match\n", ((OLD, NEW),)) is None


class _BoomModels:
    def invoke(self, request) -> None:
        raise AssertionError(f"model must not run for unique replacements: {request.role}")


class _GithubBefore:
    def __init__(self, before: bytes, after: bytes | None = None) -> None:
        self.before = before
        self.after = after
        self.base = SnapshotRef(RepositoryId("ydb-platform/ydb"), GitSha("b" * 40))
        self.change = SnapshotRef(RepositoryId("ydb-platform/ydb"), GitSha("c" * 40))

    def read_bytes(self, snapshot, path):
        del path
        if snapshot == self.base:
            return self.before
        if snapshot == self.change:
            return self.after
        raise AssertionError(snapshot)


class _SourceBefore:
    def __init__(self, before: bytes, after: bytes | None = None) -> None:
        github = _GithubBefore(before, after)
        self.source_base_snapshot = github.base
        self.source_change_snapshot = github.change
        self.github = github


def _document(source: bytes, target: bytes):
    source_path = RepoPath("ydb/docs/ru/core/page.md")
    target_path = RepoPath("ydb/docs/en/core/page.md")
    entry = ScopeEntry(
        FilePair(Locale.RU, Locale.EN, source_path, target_path),
        source,
        target,
        ScopeOrigin.INITIAL,
        FileOperation.TRANSLATE,
        (PairKey(RepoPath("page.md")),),
        None,
        None,
    )
    plan = build_markdown_plan(
        SnapshotRef(RepositoryId("ydb-platform/ydb"), GitSha("a" * 40)),
        source_path,
        source,
    )
    return Document(entry, source, plan, build_translation_request(source, plan))


def test_runtime_skips_model_when_source_only_notes_deleted() -> None:
    note = (
        b"\n{% note warning \"Experimental\" %}\n\n"
        b"Smart mode is experimental.\n\n"
        b"{% endnote %}\n"
    )
    body = b"### Availability mode {#availability-mode}\n\n- **Smart**: strong.\n"
    source_before = body + note + b"\n### Priority {#priority}\n"
    source_after = body + b"\n### Priority {#priority}\n"
    existing_en = (
        b"### Availability mode {#availability-mode}\n\n"
        b"- **Weak**: failure model.\n\n"
        b"### Priority {#priority}\n"
    )
    content = RuntimeContent(
        _SourceBefore(source_before, source_after), _BoomModels(), {}
    )

    _accepted, translated = content._translate_document(
        _document(source_after, existing_en)
    )

    assert translated.translated_markdown == existing_en.decode()


def test_runtime_skips_model_when_existing_english_needs_only_url_rewrites() -> None:
    source_before = b"* Enable views in [cfg](" + OLD + b").\n"
    source_after = b"* Enable views in [cfg](" + NEW + b").\n"
    existing_en = b"* Enable views in [cfg](" + OLD + b").\n"
    content = RuntimeContent(_SourceBefore(source_before), _BoomModels(), {})

    _accepted, translated = content._translate_document(
        _document(source_after, existing_en)
    )

    assert translated.translated_markdown == "* Enable views in [cfg](" + NEW.decode() + ").\n"


def test_runtime_surgical_uses_pr_change_snapshot_not_later_main_source() -> None:
    source_before = b"* Enable views in [cfg](" + OLD + b").\n"
    source_after = b"* Enable views in [cfg](" + NEW + b").\n"
    existing_en = b"* Enable views in [cfg](" + OLD + b").\n"
    later_main = source_after + b"* Unrelated later changelog line.\n"
    content = RuntimeContent(_SourceBefore(source_before, source_after), _BoomModels(), {})

    _accepted, translated = content._translate_document(_document(later_main, existing_en))

    assert translated.translated_markdown == "* Enable views in [cfg](" + NEW.decode() + ").\n"


class _InsertOnlyModels:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    def invoke(self, request) -> ModelCallResult:
        self.prompts.append(request.prompt)
        import json

        assert "tablet-recovery-mode" in request.prompt
        evidence = json.loads(request.prompt.split("Evidence: ", 1)[1])
        old = "**KiKiMR** is the old name.\n"
        assert old in evidence["current_target"]
        return ModelCallResult(
            json.dumps(
                {
                    "replacements": [
                        {
                            "block_id": next(
                                block["block_id"]
                                for block in evidence["target_blocks"]
                                if block["text"] == old
                            ),
                            "new": old + "\n### Tablet Recovery Mode {#tablet-recovery-mode}\n\n"
                            "**Recovery mode** is the restore mode.\n",
                        }
                    ]
                }
            ),
            None,
            (),
        )

def test_runtime_translates_only_inserted_glossary_tail() -> None:
    source_before = "### KiKiMR {#kikimr}\n\n**KiKiMR** — старое имя.\n".encode()
    inserted = (
        "\n### Recovery-режим таблетки {#tablet-recovery-mode}\n\n"
        "**Recovery-режим** — режим восстановления.\n"
    ).encode()
    source_after = source_before + inserted
    existing_en = b"### KiKiMR {#kikimr}\n\n**KiKiMR** is the old name.\n"
    models = _InsertOnlyModels()
    content = RuntimeContent(_SourceBefore(source_before, source_after), models, {})
    _accepted, translated = content._translate_document(_document(source_after, existing_en))
    assert translated.translated_markdown == (
        existing_en.decode()
        + "\n### Tablet Recovery Mode {#tablet-recovery-mode}\n\n"
        + "**Recovery mode** is the restore mode.\n"
    )
    assert len(models.prompts) == 1
