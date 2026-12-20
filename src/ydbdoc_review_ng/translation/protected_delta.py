"""Copy changed code from source; expose only opaque tokens in editable Markdown."""

from __future__ import annotations

import difflib
import hashlib
import re
from collections import Counter
from dataclasses import dataclass

from markdown_it import MarkdownIt

_TOKEN = re.compile(rb"\[\[YDBDOC_OPAQUE_[0-9a-f]{24}\]\]")
_ANCHOR = re.compile(
    rb"<a\b[^>]*\b(?:id|name)\s*=\s*[\"\'][^\"\']+[\"\'][^>]*>\s*</a>", re.IGNORECASE
)
_SQL_FENCE = re.compile(rb"[ \t]*(?:`{3,}|~{3,})(?:sql|yql)[ \t]*\r?\n", re.IGNORECASE)
_SQL_TOKENS = re.compile(
    rb"'(?:''|\\[\s\S]|[^'\\])*(?:'|\Z)"
    rb'|"(?:""|\\[\s\S]|[^"\\])*(?:"|\Z)'
    rb"|`(?:``|\\[\s\S]|[^`\\])*(?:`|\Z)"
    rb"|@@[\s\S]*?(?:@@|\Z)"
    rb"|(?P<dollar>\$(?:[a-zA-Z_\x80-\xff][\w\x80-\xff]*)?\$)"
    rb"[\s\S]*?(?:(?P=dollar)|\Z)"
    rb"|/\*[\s\S]*?(?:\*/|\Z)"
    rb"|(?P<comment>[ \t]*--(?=[ \t])[^\r\n]*)"
)


@dataclass(frozen=True)
class Fence:
    start: int
    end: int
    data: bytes


def fences(text: bytes) -> tuple[Fence, ...]:
    lines = text.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    return tuple(
        Fence(offsets[t.map[0]], offsets[t.map[1]], text[offsets[t.map[0]] : offsets[t.map[1]]])
        for t in MarkdownIt().parse(text.decode("utf-8"))
        if t.type in {"fence", "code_block"} and t.map is not None
    )


def changed_code(before: bytes, after: bytes) -> tuple[tuple[bytes, bytes], ...]:
    old = [f.data for f in fences(before)]
    new = [f.data for f in fences(after)]
    changes: list[tuple[bytes, bytes]] = []
    for tag, i, j, a, b in difflib.SequenceMatcher(a=old, b=new, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        # Do not guess pairings across multiple insertions/deletions.
        if j - i == b - a:
            changes.extend(zip(old[i:j], new[a:b]))
        elif tag == "replace":
            raise ValueError("ambiguous_code_block_replacement")
        else:
            changes.extend((x, b"") for x in old[i:j])
            changes.extend((b"", x) for x in new[a:b])
    return tuple(changes)


def _code_identity(block: bytes) -> bytes:
    # Locale-specific explanation comments need not agree. Code lines must.
    return b"\n".join(
        line.strip()
        for line in block.splitlines()
        if line.strip() and not line.lstrip().startswith((b"--", b"//", b"# "))
    )


def _inserted_code_identity(block: bytes) -> bytes:
    """Match SQL examples whose existing translation only localizes line comments."""
    header = _SQL_FENCE.match(block)
    if header is None:
        return block
    return block[: header.end()] + _SQL_TOKENS.sub(
        lambda match: b"" if match.group("comment") is not None else match[0],
        block[header.end() :],
    )


def synchronize_code(before: bytes, after: bytes, target: bytes) -> tuple[bytes, tuple[bytes, ...]]:
    """Apply unambiguous changed fences; return new blocks requiring placement."""
    old_blocks = [f.data for f in fences(before)]
    new_blocks = [f.data for f in fences(after)]
    target_blocks = fences(target)
    if [f.data for f in target_blocks] == new_blocks:
        return target, ()
    # Repeated examples cannot be located by content. When the complete sequence
    # agrees, ordinal correspondence is proven; otherwise fail closed.
    repeated = any(n > 1 for n in Counter(old_blocks + new_blocks).values())
    changed_repeated = any(
        (old and old_blocks.count(old) > 1) or (new and new_blocks.count(new) > 1)
        for old, new in changed_code(before, after)
    )
    if repeated and changed_repeated:
        if len(old_blocks) == len(new_blocks) and [f.data for f in target_blocks] == old_blocks:
            for f, new in reversed(list(zip(target_blocks, new_blocks))):
                target = target[: f.start] + new + target[f.end :]
            return target, ()
        raise ValueError("ambiguous_repeated_changed_code")
    new_identities = Counter(map(_inserted_code_identity, new_blocks))
    missing = []
    for old, new in changed_code(before, after):
        blocks = fences(target)
        candidates = [f for f in blocks if f.data == old] if old else []
        if old and not candidates:
            candidates = [f for f in blocks if _code_identity(f.data) == _code_identity(old)]
        if len(candidates) == 1:
            f = candidates[0]
            target = target[: f.start] + new + target[f.end :]
        elif new and not any(f.data == new for f in blocks):
            if candidates:
                raise ValueError("ambiguous_changed_code")
            if not old:
                identity = _inserted_code_identity(new)
                if new_identities[identity] == 1 and sum(
                    _inserted_code_identity(f.data) == identity for f in blocks
                ) == 1:
                    continue
            missing.append(new)
        elif old and not new and candidates:
            raise ValueError("ambiguous_deleted_code")
    return target, tuple(missing)


def code_only_delta(before: bytes, after: bytes) -> bool:
    def prose(text: bytes) -> bytes:
        for f in reversed(fences(text)):
            text = text[: f.start] + b"[[CODE]]\n" + text[f.end :]
        return text

    return before != after and prose(before) == prose(after)


class ProtectedDelta:
    def __init__(self, before: bytes, after: bytes, target: bytes):
        self.target, missing = synchronize_code(before, after, target)
        self.values: dict[bytes, bytes] = {}
        self.before = self.mask(before)
        self.after = self.mask(after)
        self.masked_target = self.mask(self.target)
        self.required = Counter(_TOKEN.findall(self.masked_target))
        inserted = Counter(new for old, new in changed_code(before, after) if not old)
        self.missing = tuple(block for block in missing if inserted[block])
        self.historical_missing = tuple(block for block in missing if not inserted[block])
        for block in self.missing:
            self.required[self.token(block)] += 1

    def token(self, value: bytes) -> bytes:
        token = b"[[YDBDOC_OPAQUE_" + hashlib.sha256(value).hexdigest()[:24].encode() + b"]]"
        self.values[token] = value
        return token

    def mask(self, text: bytes) -> bytes:
        if b"[[YDBDOC_OPAQUE_" in text:
            raise ValueError("reserved_opaque_token_in_source")
        spans = [(f.start, f.end) for f in fences(text)]
        spans.extend(
            (m.start(), m.end())
            for m in _ANCHOR.finditer(text)
            if not any(a <= m.start() < b for a, b in spans)
        )
        for start, end in sorted(spans, reverse=True):
            value = text[start:end]
            # Keep block boundaries visible to the model.
            text = (
                text[:start]
                + self.token(value)
                + (b"\n" if value.endswith(b"\n") else b"")
                + text[end:]
            )
        return text

    def restore(self, text: bytes) -> bytes:
        if Counter(_TOKEN.findall(text)) != self.required:
            raise ValueError("protected_delta_token_mismatch")
        restored = text
        for token in set(_TOKEN.findall(text)):
            value = self.values[token]
            needle = token + (b"\n" if value.endswith(b"\n") else b"")
            restored = restored.replace(needle, value)
        if b"YDBDOC_OPAQUE_" in restored:
            raise ValueError("unrestored_opaque_token")
        # An LLM may not introduce raw code in addition to the opaque source blocks.
        expected = Counter(f.data for f in fences(self.target)) + Counter(self.missing)
        if Counter(f.data for f in fences(restored)) != expected:
            raise ValueError("generated_code_not_allowed")
        return restored
