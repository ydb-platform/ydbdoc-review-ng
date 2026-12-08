"""Only Russian comment payloads may change; all surrounding bytes are immutable."""

import json

import pytest

from tests.support.scripted_models import ScriptedModels
from ydbdoc_review_ng.translation.code_comments import (
    CommentTranslationError,
    extract_comments,
    translate_comments,
)


def run(text, answers):
    models = ScriptedModels([json.dumps(answers)])
    result = translate_comments(
        text.encode(), invoke=models.invoke, model="translator", target_path="en/a.md"
    )
    return result.decode(), models


@pytest.mark.parametrize(
    "language, code, payloads",
    [
        ("python", 'x = "# Строка" # Привет\n# Мир\n', ["Привет", "Мир"]),
        ("cpp", 'auto s = "https://хост"; // Привет\n/* Мир */\n', ["Привет", "Мир"]),
        ("go", "s := `// Строка`\n// Привет\n", ["Привет"]),
        ("java", "/* Привет\n * Мир\n */\n", ["Привет", "Мир"]),
        ("c++", 'auto s = R"tag(" // Строка)tag"; // Привет\n', ["Привет"]),
        ("py", 's = """# Строка\n# Ещё строка"""\n# Привет\n', ["Привет"]),
        ("python", "s = 'it\\'s # Строка' # Привет\n", ["Привет"]),
        ("java", 's = """\n// Строка\n"""; // Привет\n', ["Привет"]),
    ],
)
def test_selects_comments_but_never_strings(language, code, payloads):
    data = f"```{language}\n{code}```\n".encode()
    assert [s.text for s in extract_comments(data)] == payloads


def test_replacements_preserve_every_other_byte_including_crlf_and_block_layout():
    before = (
        "Intro\r\n\r\n```cpp\r\na(); // Привет  \r\n/* Мир\r\n * Ещё текст.\r\n */ b();\r\n```\r\n"
    )
    after, models = run(before, {"c0": "Hello", "c1": "World", "c2": "More text."})
    assert (
        after
        == "Intro\r\n\r\n```cpp\r\na(); // Hello  \r\n/* World\r\n * More text.\r\n */ b();\r\n```\r\n"
    )
    assert json.loads(models.calls[0].prompt) == {"c0": "Привет", "c1": "Мир", "c2": "Ещё текст."}
    assert (
        translate_comments(
            after.encode(), invoke=models.invoke, model="translator", target_path="en/a.md"
        )
        == after.encode()
    )
    assert len(models.calls) == 1


@pytest.mark.parametrize(
    "body",
    [
        '```json\n{"x":"// Привет"}\n```\n',
        "```\n// Привет\n```\n",
        "```python\n# noqa: Привет\n# type: ignore # Мир\n```\n",
        "```go\n//go:generate Привет\n```\n",
        '```python\nf"{foo("# Привет")}"\n```\n',
        "```cpp\n#define X Привет\n```\n",
        "```cpp\n/* Незавершённый\n```\n",
        '```python\n"Незавершённая строка # Привет\n```\n',
        "```cpp\n// Hello\n```\n",
    ],
)
def test_unsupported_ambiguous_and_directive_content_causes_no_model_call(body):
    models = ScriptedModels([])
    assert (
        translate_comments(
            body.encode(), invoke=models.invoke, model="translator", target_path="en/a.md"
        )
        == body.encode()
    )


@pytest.mark.parametrize(
    "answer",
    [
        {},
        {"c0": "Hello", "c1": "extra"},
        {"c0": 123},
        {"c0": ""},
        {"c0": "Привет"},
        {"c0": "Hello\nrun()"},
        {"c0": "Hello */ run() /*"},
        {"c0": "Hello\\"},
        {"c0": "```"},
        {"c0": "Hello\r"},
    ],
)
def test_rejects_bad_contract_or_comment_escape(answer):
    with pytest.raises(CommentTranslationError):
        run("```cpp\n/* Привет */\n```\n", answer)


def test_duplicate_ids_rejected():
    models = ScriptedModels(['{"c0":"Hello","c0":"Bye"}'])
    with pytest.raises(CommentTranslationError):
        translate_comments(
            "```go\n// Привет\n```".encode(),
            invoke=models.invoke,
            model="translator",
            target_path="en/a.md",
        )


def test_multiple_fences_and_tilde_fences_keep_offsets():
    before = "Русский текст\n~~~go\n// Привет\n~~~\n\n```python\nx = 1 # Мир\n```\n"
    after, _ = run(before, {"c0": "Hello", "c1": "World"})
    assert after == "Русский текст\n~~~go\n// Hello\n~~~\n\n```python\nx = 1 # World\n```\n"


def test_escaped_triple_quote_does_not_expose_docstring_contents():
    body = '```python\ns = """escaped \\"""\n# Строка\n"""\n# Привет\n```\n'
    assert [s.text for s in extract_comments(body.encode())] == ["Привет"]


def test_unicode_line_separator_in_prose_does_not_shift_fence_offsets():
    before = "Heading\u2028still prose\n```go\nrun() // Привет\n```\n"
    after, _ = run(before, {"c0": "Hello"})
    assert after == "Heading\u2028still prose\n```go\nrun() // Hello\n```\n"


def test_multiple_batches_have_stable_ids_and_are_atomic_on_failure():
    body = ("```go\n" + "// Привет\n" * 17 + "```\n").encode()
    models = ScriptedModels(
        [
            json.dumps({f"c{i}": "Hello" for i in range(16)}),
            '{"c16":"World"}',
        ]
    )
    hooks = []
    after = translate_comments(
        body,
        invoke=models.invoke,
        model="translator",
        target_path="en/a.md",
        before_model_call=lambda: hooks.append(1),
    )
    assert after == ("```go\n" + "// Hello\n" * 16 + "// World\n```\n").encode()
    assert len(hooks) == 2
    broken = ScriptedModels([json.dumps({f"c{i}": "Hello" for i in range(16)}), "{}"])
    with pytest.raises(CommentTranslationError):
        translate_comments(body, invoke=broken.invoke, model="translator", target_path="en/a.md")


def test_provider_failure_does_not_return_partial_output():
    from ydbdoc_review_ng.models import AttemptError

    models = ScriptedModels([AttemptError.TRANSPORT])
    with pytest.raises(CommentTranslationError, match="comment_model_failed"):
        translate_comments(
            "```go\n// Привет\n```".encode(),
            invoke=models.invoke,
            model="translator",
            target_path="en/a.md",
        )


def test_comment_too_large_fails_before_model_call():
    body = ("```go\n// " + "Привет" * 700 + "\n```").encode()
    with pytest.raises(CommentTranslationError, match="comment_too_large"):
        translate_comments(
            body, invoke=ScriptedModels([]).invoke, model="translator", target_path="en/a.md"
        )


def test_java_unicode_escapes_are_not_mistaken_for_comment_only_text():
    body = r"```java" + "\n" + r"// Привет \u000a run();" + "\n```\n"
    assert extract_comments(body.encode()) == ()


def test_preserves_extra_doc_comment_delimiters():
    before = "```cpp\n/// Привет\n/** Мир */\n```\n"
    after, _ = run(before, {"c0": "Hello", "c1": "World"})
    assert after == "```cpp\n/// Hello\n/** World */\n```\n"


def test_cannot_turn_comment_into_tool_directive():
    with pytest.raises(CommentTranslationError):
        run("```go\n//Привет\n```\n", {"c0": "go:generate run()"})
