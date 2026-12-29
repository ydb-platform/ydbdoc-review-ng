"""Thin whole-file Markdown translation (chat-style DeepSeek loop).

Send the full source Markdown, receive the full target Markdown. No segment
JSON map, no opaque placeholders. Python publication gates decide whether the
result may ship.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

from markdown_it import MarkdownIt

_OPTION = re.compile(r"`(--[a-zA-Z0-9][a-zA-Z0-9-]*)(?:[ =][^`]+)?`")


@dataclass(frozen=True)
class _OptionRow:
    line: int
    syntax: str
    description: str


def _option_rows(markdown: str) -> dict[str, _OptionRow]:
    """Find unambiguous two-column CLI rows keyed by their long option."""
    tokens = MarkdownIt().enable("table").parse(markdown)
    lines = markdown.splitlines()
    candidates: list[tuple[str, _OptionRow]] = []
    for index, token in enumerate(tokens):
        if token.type != "tr_open" or token.map is None:
            continue
        line = token.map[0]
        if not lines[line].startswith(("|", "`")):
            continue
        row = tokens[index + 1:index + 8]
        if [item.type for item in row] != [
            "td_open", "inline", "td_close", "td_open", "inline", "td_close", "tr_close"
        ]:
            continue
        syntax, description = row[1].content, row[4].content
        option = _OPTION.fullmatch(syntax)
        if option:
            candidates.append((option[1], _OptionRow(line, syntax, description)))
    counts = Counter(key for key, _row in candidates)
    return {key: row for key, row in candidates if counts[key] == 1}


def reconcile_later_option_edits(
    source: bytes,
    target_at_merge: bytes,
    current_target: bytes,
    draft: bytes,
    /,
    *,
    reconcile: Callable[[str, str, str], str],
) -> bytes:
    """Reconcile overlapping option descriptions without regenerating the page."""
    source_rows = _option_rows(source.decode())
    prior_rows = _option_rows(target_at_merge.decode())
    current_rows = _option_rows(current_target.decode())
    overlaps = {
        option for option in source_rows.keys() & prior_rows.keys() & current_rows.keys()
        if prior_rows[option].description != current_rows[option].description
    }
    if not overlaps:
        return draft
    draft_rows = _option_rows(draft.decode())
    lines = draft.decode().splitlines(keepends=True)
    for option in sorted(overlaps):
        source_row = source_rows[option]
        target_row = draft_rows.get(option)
        if target_row is None:
            raise ValueError("translation_missing_overlapping_option")
        description = reconcile(
            source_row.syntax, source_row.description, current_rows[option].description
        ).strip()
        if not description or len(description.splitlines()) != 1 or "|" in description:
            raise ValueError("translation_invalid_option_description")
        old_line = lines[target_row.line]
        body = old_line.rstrip("\r\n")
        ending = old_line[len(body):]
        leading = "| " if body.startswith("|") else ""
        trailing = " |" if body.endswith("|") else ""
        lines[target_row.line] = (
            f"{leading}{source_row.syntax} | {description}{trailing}{ending}"
        )
    return "".join(lines).encode()


_THIN_SYSTEM = """You translate YDB Diplodoc/YFM documentation.
Return ONLY the full translated Markdown file. No preamble, no explanation,
no markdown fence wrapped around the entire file.
Rules:
- Preserve YFM/Diplodoc markup, {% include %}, {% note %}, anchors {#...},
  links, and templates like {{ ydb-short-name }} / {{ ydb-ui-name }}.
- Preserve every [[YDBDOC_OPAQUE_...]] token exactly once, in the same position.
  Python restores code and HTML from the source. Never expand or modify tokens.
- Never emit a raw code fence or copy a code block from the old target. The
  opaque tokens are the complete set of code blocks for the output. Preserve
  inline commands, paths, identifiers, flags, and JSON/YAML keys exactly.
- Translate prose to natural technical English (or Russian when the target
  locale is ru).
- Never emit split-backtick underscore mangling such as `foo`_`bar`,
  word`_`word, or `_`path.
- Keep one logical paragraph on one physical Markdown line (no hard-wrap).
"""


def build_thin_translate_prompt(
    source_text: str,
    /,
    *,
    source_path: str,
    source_locale: str,
    target_locale: str,
    existing_target: str | None = None,
) -> str:
    """Build the user prompt for one thin whole-file translation call."""
    if type(source_text) is not str:
        raise TypeError("source_text must be str")
    direction = f"{source_locale}→{target_locale}"
    parts = [
        f"Translate this YDB documentation file from {direction}.",
        f"Source path: {source_path}",
        "Return the complete target Markdown only.",
    ]
    if existing_target:
        parts.append(
            "Use the source for every technical statement and link. The existing target "
            "provides established phrasing and anchors. It must not replace a source "
            "statement or narrow a general rule to one example or provider. "
            "Preserve every explicit anchor from the old target. If its section moves "
            "or merges, place the old anchor next to the corresponding new content. "
            "Keep navigational anchors even if the source lacks them. If keeping an "
            "anchor for a removed section, use a short target-language heading with "
            "the original {#id} and a sentence pointing to the related guidance. "
            "Do not restore examples or obsolete instructions from the old section."
        )
        parts.append("=== OLD TARGET (reference) ===")
        parts.append(existing_target)
        parts.append("=== END OLD TARGET ===")
    parts.append("=== SOURCE ===")
    parts.append(source_text)
    parts.append("=== END SOURCE ===")
    return "\n".join(parts)


def thin_developer_prompt() -> str:
    return _THIN_SYSTEM


_WRAPPER_INFO = frozenset({"", "markdown", "md"})


def unwrap_thin_response(text: str, /) -> str:
    """Strip a provider whole-file wrapper, not a document that starts with a fence."""
    if type(text) is not str:
        raise TypeError("text must be str")
    body = text.strip("\n")
    lines = body.splitlines()
    if len(lines) >= 2:
        first = lines[0].lstrip()
        last = lines[-1].strip()
        if first.startswith("```") and last == "```":
            info = first[3:].strip()
            lang = info.split()[0].lower() if info else ""
            if lang in _WRAPPER_INFO:
                body = "\n".join(lines[1:-1])
    if body and not body.endswith("\n"):
        body += "\n"
    return body
