"""Source chunking for the SCF Knowledge/RAG pipeline (plan Task 1.1, spine).

This module turns raw source into :class:`scf_contracts.dtos.Chunk` objects —
the un-indexed unit that the embedding + hybrid-search layers (Tasks 1.2-1.4)
consume. Two strategies, mirroring the spec's *Chunk Types and Priority Weights*
table:

* :func:`chunk_code` — function/class-level code chunking. The primary backend
  is :mod:`scf_knowledge.treesitter_chunking` (multi-language: Python,
  JavaScript/JSX, TypeScript/TSX, Go, C#, Java, Rust); the stdlib ``ast``
  chunker is the Python fallback when tree-sitter is unavailable. Either way, each top-level
  ``def``/``class``/func/type becomes one chunk (decorators / ``export``
  included in the span); the remaining top-level statements (module docstring,
  imports, constants, ``__main__`` guard) are grouped into contiguous
  ``<module>`` chunks. Malformed input degrades to a single whole-file chunk —
  chunking never raises on bad input.
* :func:`chunk_markdown` — section chunking (spec J §2.4.1, D-a). A heading and
  its body up to the next heading of the same or a higher level is one chunk
  when it fits ``max_chars``; otherwise it is packed at paragraph boundaries,
  keeping lists and fenced code blocks whole. Every chunk starts with a
  breadcrumb line: the path and headings joined by `` \u203a `` (single
  right angle quote), then ``(status: …)``. It doubles as the generic text
  chunker for non-Python files.

Chunk-type weights come from the frozen ``CHUNK_TYPE_WEIGHTS`` table in
``scf_contracts.constants`` (single source of truth): README 1.3,
policy/AGENTS.md 1.5, spec/plan/validation 1.4, summary 1.2, default 1.0.
"""

from __future__ import annotations

import ast
import csv
import hashlib
import io
import os
import re
import sys
import textwrap
from dataclasses import dataclass, field

from scf_contracts.constants import CHUNK_TYPE_WEIGHTS
from scf_contracts.dtos import Chunk
from scf_contracts.enums import ChunkType
from scf_knowledge.treesitter_chunking import (
    TREE_SITTER_LANGUAGES,
    chunk_with_treesitter,
    language_for_path,
    treesitter_available,
)
from scf_reader.marks import markdown_table

__all__ = [
    "CELL_END_RE",
    "CHUNKER_VERSION",
    "DEFAULT_MAX_CHARS",
    "TABLE_RULE_RE",
    "TREE_SITTER_LANGUAGES",
    "chunk_code",
    "chunk_file",
    "chunk_markdown",
    "chunk_paragraphs",
    "classify_path",
    "csv_to_markdown",
    "treesitter_available",
    "weight_for",
]

#: Default soft ceiling (characters) for a single markdown/text chunk. Over-long
#: paragraphs are split on line boundaries so no single chunk dwarfs the
#: embedding context window. :func:`chunk_file` cuts code chunks to it too (#570).
DEFAULT_MAX_CHARS: int = 1200

# Greedy capture to end-of-line (no lazy `.*?` + trailing `\s*` overlap, which
# CodeQL flags as polynomial/ReDoS); the closing ATX `#`s + spaces are stripped
# from group(2) in code below, which is linear.
_HEADING_RE = re.compile(r"^[ ]{0,3}(#{1,6})[ \t]+(\S.*)$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
#: Markdown, and what the file reader turns into it (#784).
_MARKDOWN_SUFFIXES = (
    *(".md", ".mdx", ".mdc", ".markdown", ".csv"),
    *(".pdf", ".docx", ".pptx", ".xlsx", ".png", ".jpg", ".jpeg", ".tif", ".tiff"),
)
#: The row of dashes under a table's heading row, and what ends a cell.
TABLE_RULE_RE = re.compile(r"^\s*(?=[^|]*\|)(?=[^-]*-)[\s|:-]+$")
CELL_END_RE = re.compile(r"(?<!\\)\|")
#: A quoted cell of a CSV file, with what stands before it.
_QUOTED_RE = re.compile(r'(^|[,;\t|\n])"(?:[^"]|"")*(?:"|$)')
#: Where in a file that isn't text itself what follows is from (``scf_reader.marks``).
_MARK_RE = re.compile(
    r"^<!-- (?:(?P<kind>page|slide) (?P<number>\d{1,6})"
    r"|sheet (?P<sheet>.+) (?P<cells>[A-Z]+\d+:[A-Z]+\d+)"
    r"|time (?P<start>\d+:\d\d:\d\d) (?P<end>\d+:\d\d:\d\d) (?P<speaker>Speaker \d+)) -->$"
)
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
# A top-level front-matter key (no indentation), and a body line that starts
# exactly with `Status:` or `**Status:**` (never a list item or a quote).
_FRONT_STATUS_RE = re.compile(r"^status[ \t]*:[ \t]*(\S.*)$")
_STATUS_LINE_RE = re.compile(r"^(?:Status:|\*\*Status:\*\*)[ \t]*(\S.*)$")
_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")

#: Joins the path and headings in a chunk's breadcrumb line (U+203A, spec J §2.4.1).
_CRUMB_SEP = " \u203a "

#: The longest name of a sheet that every chunk of it carries.
MAX_SHEET_CHARS = 100

#: Longest document status carried in every chunk's breadcrumb line.
_MAX_STATUS_CHARS = 120

#: Bumped whenever chunk output changes, so syncs that skip unchanged
#: resources (the MCP ledger) re-chunk each of them once.
CHUNKER_VERSION = 7

# File extensions treated as source code for path classification.
_CODE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py",
        ".pyi",
        ".js",
        ".jsx",
        ".ts",
        ".tsx",
        ".go",
        ".rs",
        ".java",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".hpp",
        ".cs",
        ".rb",
        ".php",
        ".scala",
        ".kt",
        ".swift",
        ".sh",
        ".bash",
        ".sql",
        ".scss",
        ".ps1",
        ".psm1",
    }
)

#: Code with no tree-sitter grammar installed, chunked by blank-line blocks (#571, #586, #676).
_BLOCK_LANGUAGES: dict[str, str] = {
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".hpp": "cpp",
    ".rb": "ruby",
    ".php": "php",
    ".scala": "scala",
    ".kt": "kotlin",
    ".swift": "swift",
    ".sh": "shell",
    ".bash": "shell",
    ".sql": "sql",
    ".scss": "scss",
    ".ps1": "powershell",
    ".psm1": "powershell",
}

# Basenames that always denote spec/plan/validation artifacts (boosted 1.4).
_SPEC_BASENAMES: frozenset[str] = frozenset(
    {
        "spec.md",
        "plan.md",
        "tasks.md",
        "clarify.md",
        "validation.md",
        "decisions.md",
    }
)


# --------------------------------------------------------------------------- #
# Weights + path classification                                               #
# --------------------------------------------------------------------------- #


def weight_for(chunk_type: ChunkType) -> float:
    """Return the priority weight for ``chunk_type`` (spec weights table)."""
    return CHUNK_TYPE_WEIGHTS.get(chunk_type, 1.0)


def classify_path(path: str | None) -> ChunkType:
    """Infer the :class:`ChunkType` (and thus weight) from a file path.

    Priority mirrors the spec's freshness ordering: policy/AGENTS.md (1.5) wins,
    then README (1.3), then spec/plan/validation (1.4), then code, then markdown.
    """
    if not path:
        return ChunkType.MARKDOWN

    normalized = path.replace("\\", "/")
    parts = [segment.lower() for segment in normalized.split("/") if segment]
    name = parts[-1] if parts else ""
    _, _, ext = name.rpartition(".")
    ext = f".{ext}" if "." in name else ""

    # Policy files / AGENTS.md — highest freshness.
    if (
        name == "agents.md"
        or name in {"policy.yaml", "policy.yml"}
        or {".scf", ".forge"} & set(parts)
    ):  # .forge: pre-rename repos
        return ChunkType.POLICY

    # README files.
    if name.startswith("readme"):
        return ChunkType.README

    # Spec / plan / validation artifacts.
    if name in _SPEC_BASENAMES or "specs" in parts:
        return ChunkType.SPEC

    # Source code.
    if ext in _CODE_EXTENSIONS:
        return ChunkType.CODE

    return ChunkType.MARKDOWN


# --------------------------------------------------------------------------- #
# Helpers                                                                      #
# --------------------------------------------------------------------------- #


def _hash(text: str) -> str:
    """Stable content hash used for incremental-sync dedup (Task 1.4)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _node_start_line(node: ast.stmt) -> int:
    """Start line of a statement, including any decorator lines."""
    start = node.lineno
    for decorator in getattr(node, "decorator_list", []):
        start = min(start, decorator.lineno)
    return start


def _whole_file_code_chunk(path: str, src: str, language: str) -> Chunk:
    """Fallback chunk covering an entire file (unparseable / no AST units)."""
    lines = src.splitlines()
    return Chunk(
        content=src,
        chunk_type=ChunkType.CODE,
        path=path,
        start_line=1,
        end_line=max(len(lines), 1),
        language=language,
        symbol=None,
        weight=weight_for(ChunkType.CODE),
        content_hash=_hash(src),
    )


def _code_chunk(
    path: str,
    content: str,
    start_line: int,
    end_line: int,
    symbol: str | None,
    language: str,
) -> Chunk:
    return Chunk(
        content=content,
        chunk_type=ChunkType.CODE,
        path=path,
        start_line=start_line,
        end_line=end_line,
        language=language,
        symbol=symbol,
        weight=weight_for(ChunkType.CODE),
        content_hash=_hash(content),
    )


def _cap_code(chunks: list[Chunk], max_chars: int) -> list[Chunk]:
    """Cut code chunks over ``max_chars`` into parts, each keeping its symbol (#570).

    Parts break on line boundaries; a single longer line (minified or generated
    code) is cut by characters, every piece keeping that line's span.
    """
    if not max_chars:
        return chunks
    capped: list[Chunk] = []
    for chunk in chunks:
        if len(chunk.content) <= max_chars:
            capped.append(chunk)
            continue
        start = chunk.start_line or 1
        for part, first, last in _split_long_block(chunk.content.splitlines(), start, max_chars):
            update = {"content": part, "start_line": first, "end_line": last}
            capped.append(chunk.model_copy(update={**update, "content_hash": _hash(part)}))
    return capped


def _chunk_blocks(path: str, src: str, language: str, max_chars: int) -> list[Chunk]:
    """Code without a grammar: blank-line blocks packed up to ``max_chars``."""
    lines = src.splitlines()
    budget = max_chars or len(src) + 1
    chunks = []
    for text, start, end in _pack(lines, _split_markdown_blocks(lines), budget):
        if text.strip():
            chunks.append(_code_chunk(path, text, start + 1, end + 1, None, language))
    return chunks


# --------------------------------------------------------------------------- #
# Code chunking (Python AST)                                                   #
# --------------------------------------------------------------------------- #


def chunk_code(
    path: str, src: str, *, language: str = "python", max_chars: int = DEFAULT_MAX_CHARS
) -> list[Chunk]:
    """Chunk source into one chunk per top-level definition.

    A C#, Java or Rust type over ``max_chars`` is cut into its methods (#947).

    The tree-sitter backend (:mod:`scf_knowledge.treesitter_chunking`) is tried
    first for any supported ``language`` (Python, JavaScript/JSX, TypeScript/TSX,
    Go, C#, Java, Rust). A parse error falls back only around the error (#587). When
    tree-sitter or the grammar is unavailable, or nothing parsed, Python falls
    back to the stdlib ``ast`` chunker and other languages to a single
    whole-file chunk.

    Top-level statements that are not functions/classes (module docstring,
    imports, constants, ``__main__`` guard) are grouped into contiguous
    ``<module>`` chunks so identifier-bearing preamble survives for keyword
    (BM25) retrieval. Decorators / ``export`` wrappers are included in a
    definition's line span.

    Never raises on malformed input: a ``SyntaxError`` (or empty AST with
    content present) falls back to a single whole-file chunk.
    """
    if not src.strip():
        return []

    ts_chunks = chunk_with_treesitter(
        path, src, language, weight=weight_for(ChunkType.CODE), max_chars=max_chars
    )
    if ts_chunks is not None:
        return ts_chunks

    if language != "python":
        return [_whole_file_code_chunk(path, src, language)]

    return _chunk_python_ast(path, src, language)


def _chunk_python_ast(path: str, src: str, language: str) -> list[Chunk]:
    """Stdlib ``ast`` Python chunker — the fallback when tree-sitter is absent."""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return [_whole_file_code_chunk(path, src, language)]

    lines = src.splitlines()
    chunks: list[Chunk] = []
    run: list[ast.stmt] = []

    def flush_run() -> None:
        if not run:
            return
        start = min(_node_start_line(node) for node in run)
        end = max(node.end_lineno or node.lineno for node in run)
        content = "\n".join(lines[start - 1 : end])
        if content.strip():
            chunks.append(_code_chunk(path, content, start, end, "<module>", language))
        run.clear()

    definition = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    for node in tree.body:
        if isinstance(node, definition):
            flush_run()
            start = _node_start_line(node)
            end = node.end_lineno or start
            content = "\n".join(lines[start - 1 : end])
            chunks.append(_code_chunk(path, content, start, end, node.name, language))
        else:
            run.append(node)
    flush_run()

    if not chunks:
        return [_whole_file_code_chunk(path, src, language)]

    chunks.sort(key=lambda chunk: chunk.start_line or 0)
    return chunks


# --------------------------------------------------------------------------- #
# Markdown / text chunking                                                     #
# --------------------------------------------------------------------------- #


def _split_markdown_blocks(lines: list[str]) -> list[tuple[int, int]]:
    """Return inclusive 0-based ``(start, end)`` spans for each markdown block.

    A block is a heading line, a mark of a place, a blank-line-separated paragraph, or a fenced
    code block (kept whole — blank lines and headings inside a fence do not
    split it).
    """
    blocks: list[tuple[int, int]] = []
    n = len(lines)
    cur_start: int | None = None
    i = 0

    def flush(end_exclusive: int) -> None:
        nonlocal cur_start
        if cur_start is not None:
            blocks.append((cur_start, end_exclusive - 1))
            cur_start = None

    while i < n:
        line = lines[i]
        if _FENCE_RE.match(line):
            flush(i)
            fence_start = i
            i += 1
            while i < n and not _FENCE_RE.match(lines[i]):
                i += 1
            if i < n:  # include the closing fence line
                i += 1
            blocks.append((fence_start, i - 1))
            continue
        if not line.strip():
            flush(i)
            i += 1
            continue
        if _HEADING_RE.match(line) or _MARK_RE.match(line):
            flush(i)
            blocks.append((i, i))
            i += 1
            continue
        if cur_start is None:
            cur_start = i
        i += 1
    flush(n)
    return blocks


def _is_table_head(lines: list[str], at: int) -> bool:
    """Whether the heading row of a table is at ``at``, with the row of dashes below it."""
    return "|" in lines[at] and at + 1 < len(lines) and bool(TABLE_RULE_RE.match(lines[at + 1]))


def _size(lines: list[str]) -> int:
    return sum(map(len, lines)) + len(lines) - 1


def _split_long_block(
    block_lines: list[str], base_line: int, max_chars: int
) -> list[tuple[str, int, int]]:
    """Split an over-long block on line boundaries into ``(content, start, end)``.

    A single line longer than ``max_chars`` (minified code, one-line JSON) is cut
    by characters, every piece keeping that line's number (#570, #586).
    Every piece of a table starts with its heading row, which is shortened when it takes over
    half of the room, and a row that is too long is cut inside its longest cell (#784);
    ``start`` and ``end`` are then of the rows alone.
    """
    pieces: list[tuple[str, int, int]] = []
    buffer: list[str] = []
    start = base_line
    length = 0
    head: list[str] = []  # what leads the pieces after the first
    rows_from = 0

    def flush(end: int) -> None:
        nonlocal buffer
        # A heading row without a row under it goes with the row that comes next.
        if head and end + 1 >= base_line + rows_from and buffer[-2:] == head:
            buffer, end = buffer[:-2], end - 2
        if any(line.strip() for line in buffer):
            pieces.append(("\n".join(buffer), start, end))
        buffer = []

    for i, line in enumerate(block_lines):
        line_no = base_line + i
        if head and i >= rows_from and "|" not in line:
            head = []
        needed = len(line)
        if not head and _is_table_head(block_lines, i):
            whole, rows_from = block_lines[i : i + 2], i + 2
            head = _short_head(whole, max_chars // 2)
            if head == whole:
                needed = _size(head)
        if head and i == rows_from and len(buffer) == 1:  # a row of dashes with no names above
            buffer = []
        lead = head if i >= rows_from else []
        if buffer and length + 1 + needed > max_chars:
            flush(line_no - 1)
        room = max_chars - (_size(lead) + 1 if lead else 0)
        if len(line) > room:
            parts = _split_row(line, room) if lead else _by_chars(line, room)
            pieces.extend(("\n".join([*lead, part]), line_no, line_no) for part in parts)
            continue
        if not buffer:
            buffer, start = list(lead), line_no
            length = _size(lead) if lead else -1
        length += 1 + len(line)
        buffer.append(line)
    if buffer:
        pieces.append(("\n".join(buffer), start, base_line + len(block_lines) - 1))
    return pieces


def _short_head(head: list[str], room: int) -> list[str]:
    """A table's heading row and the dashes under it in at most ``room``: long names are cut.

    shortcut: nothing for a table with too many columns for four letters each (over about 50);
    split it by column once such tables turn up.
    """
    if _size(head) <= room:
        return head
    names = [name.strip() for name in CELL_END_RE.split(head[0].strip())]
    names = names[not names[0] : len(names) - (not names[-1])]
    left = room - 7 * len(names) - 3  # the bars, spaces and dashes
    if not names or (width := left // len(names)) < 4:
        return []
    longest = max(map(len, names))
    while width < longest and sum(min(len(name), width + 1) for name in names) <= left:
        width += 1
    names = [n if len(n) <= width else n[: width - 1].rstrip("\\ ") + "\u2026" for n in names]
    return ["| " + " | ".join(names) + " |", "|" + "---|" * len(names)]


def _by_chars(line: str, room: int) -> list[str]:
    return [line[i : i + room] for i in range(0, len(line), room)]


def _split_row(row: str, room: int) -> list[str]:
    """A table's row as rows of at most ``room``: the longest cell in parts, the others whole."""
    cells = CELL_END_RE.split(row)
    longest = max(range(len(cells)), key=lambda i: len(cells[i]))
    left = room - (len(row) - len(cells[longest])) - 2
    if left < 20:  # the other cells take all the room
        return _by_chars(row, room)
    return [
        "|".join([*cells[:longest], f" {part} ", *cells[longest + 1 :]])
        for part in textwrap.wrap(cells[longest].strip(), left)
    ]


def _prose_language(path: str) -> str | None:
    """``markdown`` for a file that is or is read as it; any other has no known language."""
    return "markdown" if path.lower().endswith(_MARKDOWN_SUFFIXES) else None


def chunk_paragraphs(
    path: str,
    src: str,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> list[Chunk]:
    """Chunk markdown/text into heading and paragraph chunks (no breadcrumb).

    The pre-section chunker, kept for callers that need each chunk to be a
    verbatim slice of ``src`` (world-model evidence offsets), but for the heading row that
    leads each part of a long table. Each chunk's
    ``chunk_type`` (and weight) is derived from ``path`` via :func:`classify_path`.
    Paragraph chunks carry the active heading breadcrumb in
    ``metadata['heading']`` / ``metadata['heading_path']`` for retrieval
    source attribution. Over-long paragraphs are split by ``max_chars``.
    """
    if not src.strip():
        return []

    lines = src.splitlines()
    chunk_type = classify_path(path)
    weight = weight_for(chunk_type)
    chunks: list[Chunk] = []
    heading_stack: list[tuple[int, str]] = []

    for start, end in _split_markdown_blocks(lines):
        if _MARK_RE.match(lines[start]):
            continue
        block_lines = lines[start : end + 1]
        content = "\n".join(block_lines)
        if not content.strip():
            continue

        heading_match = _HEADING_RE.match(block_lines[0]) if start == end else None
        symbol: str | None = None
        metadata: dict[str, object] = {}

        if heading_match is not None:
            level = len(heading_match.group(1))
            # Strip the optional closing ATX run of `#`s and surrounding spaces.
            text = heading_match.group(2).strip().rstrip("#").strip()
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, text))
            symbol = text
            metadata["level"] = level

        if heading_stack:
            metadata["heading"] = heading_stack[-1][1]
            metadata["heading_path"] = " > ".join(text for _, text in heading_stack)

        if heading_match is None and max_chars and len(content) > max_chars:
            for piece, p_start, p_end in _split_long_block(block_lines, start, max_chars):
                chunks.append(
                    Chunk(
                        content=piece,
                        chunk_type=chunk_type,
                        path=path,
                        start_line=p_start + 1,
                        end_line=p_end + 1,
                        language=_prose_language(path),
                        symbol=symbol,
                        weight=weight,
                        content_hash=_hash(piece),
                        metadata=dict(metadata),
                    )
                )
            continue

        chunks.append(
            Chunk(
                content=content,
                chunk_type=chunk_type,
                path=path,
                start_line=start + 1,
                end_line=end + 1,
                language=_prose_language(path),
                symbol=symbol,
                weight=weight,
                content_hash=_hash(content),
                metadata=dict(metadata),
            )
        )

    return chunks


@dataclass
class _Section:
    """A heading (``level`` 0: the preamble) and its own units, then subsections."""

    level: int
    title: str | None
    units: list[tuple[int, int]] = field(default_factory=list)
    children: list[_Section] = field(default_factory=list)

    def span(self) -> tuple[int, int] | None:
        """Inclusive line span of the section with every subsection."""
        spans = [s for s in (*self.units, *(c.span() for c in self.children)) if s is not None]
        return (spans[0][0], spans[-1][1]) if spans else None


def _subtree_empty(section: _Section) -> bool:
    """Only a heading here and in every subsection: no body to chunk."""
    return len(section.units) == 1 and all(_subtree_empty(c) for c in section.children)


def _units(lines: list[str]) -> list[tuple[int, int, re.Match[str] | None]]:
    """Blocks, with a loose list (blank lines between items) merged into one unit."""
    units: list[tuple[int, int, re.Match[str] | None]] = []
    for start, end in _split_markdown_blocks(lines):
        heading = _HEADING_RE.match(lines[start]) if start == end else None
        if heading is None and units and units[-1][2] is None:
            prev_start, _, _ = units[-1]
            continues = _LIST_ITEM_RE.match(lines[start]) or lines[start][:1] in (" ", "\t")
            if _LIST_ITEM_RE.match(lines[prev_start]) and continues:
                units[-1] = (prev_start, end, None)
                continue
        units.append((start, end, heading))
    return units


def _clean_status(value: str) -> str | None:
    value = " ".join(value.strip("*_'\" \t").split())
    return value[:_MAX_STATUS_CHARS] or None


def _document_status(lines: list[str]) -> str | None:
    """The document's status, from the first of these that has one.

    A top-level ``status:`` key in a leading ``---`` front-matter block; a
    line starting exactly ``Status:`` or ``**Status:**`` before the first
    H2 (outside fences); the first paragraph under a ``## Status`` heading.
    """
    body = 0
    if lines and lines[0].strip() == "---":
        end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
        if end is not None:
            for line in lines[1:end]:
                if match := _FRONT_STATUS_RE.match(line):
                    return _clean_status(match.group(1))
            body = end + 1
    rest = lines[body:]
    blocks = _split_markdown_blocks(rest)
    before_h2 = True
    for i, (start, end) in enumerate(blocks):
        heading = _HEADING_RE.match(rest[start]) if start == end else None
        if heading is not None and len(heading.group(1)) == 2:
            before_h2 = False
            title = heading.group(2).strip().rstrip("#").strip()
            if title.lower() == "status" and i + 1 < len(blocks):
                n_start, n_end = blocks[i + 1]
                first = rest[n_start]
                if not _not_prose(first):
                    return _clean_status(" ".join(rest[n_start : n_end + 1]))
        elif before_h2 and not _FENCE_RE.match(rest[start]) and not _is_comment(rest[start]):
            for line in rest[start : end + 1]:
                if match := _STATUS_LINE_RE.match(line):
                    return _clean_status(match.group(1))
    return None


def _is_comment(line: str) -> bool:
    return line.lstrip().startswith("<!--")


def _not_prose(line: str) -> bool:
    """A heading, fence, list item, quote or HTML comment: never a status paragraph."""
    return bool(
        _HEADING_RE.match(line)
        or _FENCE_RE.match(line)
        or _LIST_ITEM_RE.match(line)
        or line.lstrip().startswith(">")
        or _is_comment(line)
    )


def _place(mark: re.Match[str]) -> dict[str, object]:
    if mark["kind"]:
        return {mark["kind"]: int(mark["number"])}
    if mark["speaker"]:
        start, end = (_seconds(mark[at]) for at in ("start", "end"))
        return {"start": start, "end": end, "speaker": mark["speaker"]}
    # A spreadsheet program allows 31 letters, a file any number.
    return {"sheet": mark["sheet"][:MAX_SHEET_CHARS], "cells": mark["cells"]}


def _seconds(clock: str) -> int:
    hours, minutes, seconds = map(int, clock.split(":"))
    return hours * 3_600 + minutes * 60 + seconds


def _fit_header(header: str, max_chars: int) -> tuple[str, int]:
    """``header``, shortened past half of ``max_chars``, and the body room left after it.

    The header line counts against ``max_chars`` (#670); ``max_chars`` 0 means no cap.
    """
    if not max_chars:
        return header, sys.maxsize
    if len(header) > max_chars // 2:
        header = header[: max(max_chars // 2 - 1, 0)] + "\u2026"
    return header, max(max_chars - len(header) - 1, 1)


def _pack(
    lines: list[str],
    units: list[tuple[int, int]],
    budget: int,
    *,
    places: list[int] | None = None,
    heading_first: bool = False,
) -> list[tuple[str, int, int]]:
    """Group whole units into pieces of at most ``budget`` chars (``(text, start, end)``).

    A unit (a list, fence or paragraph) over the budget is cut on line
    boundaries, and a line over the budget by characters (#586).
    With ``heading_first``, ``units[0]`` is a heading that joins the unit
    after it rather than standing alone; it counts against the budget (#670).
    No piece holds lines of two ``places``.
    """
    pieces: list[tuple[str, int, int]] = []
    current: tuple[int, int] | None = None

    def text(start: int, end: int) -> str:
        return "\n".join(lines[start : end + 1])

    for i, (unit_start, end) in enumerate(units):
        start = unit_start
        together = current is not None and (places is None or places[current[0]] == places[end])
        if current is not None and together and len(text(current[0], end)) <= budget:
            current = (current[0], end)
            continue
        if current is not None and heading_first and i == 1:
            if together:
                start = current[0]  # the lone heading travels with this unit
        elif current is not None:
            pieces.append((text(*current), *current))
        current = None
        if len(text(start, end)) <= budget:
            current = (start, end)
        else:  # cut on lines; a carried heading leads the first piece when it fits there
            cut = _split_long_block(lines[start : end + 1], start, budget)
            if cut[0][2] < unit_start:  # the heading alone: the breadcrumb already names it
                cut = cut[1:]
            pieces.extend(cut)
    if current is not None:
        pieces.append((text(*current), *current))
    return pieces


def chunk_markdown(
    path: str,
    src: str,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> list[Chunk]:
    """Chunk markdown/text by section (spec J §2.4.1, D-a).

    A section is a heading plus its body up to the next heading of the same
    or a higher level; it is one chunk when it fits ``max_chars``, otherwise
    its own body is packed at paragraph boundaries and each subsection is
    chunked the same way. A list (a requirement block) is never split unless
    it alone exceeds the room left after the breadcrumb line. Every chunk,
    breadcrumb included, is at most ``max_chars`` (#670); a breadcrumb longer
    than half of it is shortened. Every chunk's content starts with the
    breadcrumb line ``"{path} \u203a {heading path} (status: …, amended …)"`` —
    status from front matter or the first ``Status:`` line, plus the newest
    amendment-heading date; the parenthesis is omitted when there is
    neither. ``metadata['heading']`` / ``metadata['heading_path']`` carry the
    breadcrumb too; ``start_line``/``end_line`` span the body after it.

    A mark such as ``<!-- page 12 -->`` ends a chunk and isn't part of any; those after it
    have ``page``, ``slide``, or ``sheet`` and ``cells`` in their metadata (#784), or of a
    recording ``start`` and ``end`` in seconds and ``speaker`` (#785).
    """
    if not src.strip():
        return []

    lines = src.splitlines()
    chunk_type = classify_path(path)
    weight = weight_for(chunk_type)

    root = _Section(level=0, title=None)
    stack = [root]
    headings: list[str] = []
    marks: list[dict[str, object]] = [{}]
    places = [0] * len(lines)  # for each line, which of the marks it comes after
    for start, end, heading in _units(lines):
        if mark := _MARK_RE.match(lines[start]):
            marks.append(_place(mark))
            continue
        places[start : end + 1] = [len(marks) - 1] * (end + 1 - start)
        if heading is None:
            stack[-1].units.append((start, end))
            continue
        level = len(heading.group(1))
        # Strip the optional closing ATX run of `#`s and surrounding spaces.
        title = heading.group(2).strip().rstrip("#").strip()
        headings.append(title)
        while stack[-1].level >= level:
            stack.pop()
        section = _Section(level=level, title=title, units=[(start, end)])
        stack[-1].children.append(section)
        stack.append(section)

    notes: list[str] = []
    status = _document_status(lines)
    if status:
        notes.append(f"status: {status}")
    amended = [d for h in headings if "amend" in h.lower() for d in _DATE_RE.findall(h)]
    if amended:
        notes.append(f"amended {max(amended)}")
    suffix = f" ({', '.join(notes)})" if notes else ""

    chunks: list[Chunk] = []

    def emit(
        section: _Section, crumbs: list[str], carry: int | None = None, *, last: bool = True
    ) -> int | None:
        """Chunk ``section``, starting at ``carry`` (an earlier lone heading) if given.

        Returns the start of a lone heading still waiting for a body (an empty
        section with more of the document after it) for the next section.
        """
        header, budget = _fit_header(_CRUMB_SEP.join([path, *crumbs]) + suffix, max_chars)
        metadata: dict[str, object] = {}
        if crumbs:
            metadata = {
                "heading": crumbs[-1],
                "heading_path": " > ".join(crumbs),
                "level": section.level,
            }
        units = list(section.units)
        span = section.span()
        if carry is not None and span and places[carry] != places[span[0]]:
            carry = None  # its title is in the breadcrumb
        if carry is not None and units and span:
            units[0] = (carry, units[0][1])
            span = (carry, span[1])
        whole = "\n".join(lines[span[0] : span[1] + 1]) if span else ""
        children = section.children
        pieces: list[tuple[str, int, int]] = []
        if section.level > 0 and _subtree_empty(section) and not last:
            # Headings with no body anywhere below: the first opens the next section.
            return units[0][0]
        # The preamble (level 0) never absorbs the sections after it.
        fits = len(whole) <= budget
        if section.level > 0 and span and fits and places[span[0]] == places[span[1]]:
            pieces = [(whole, span[0], span[1])]
            children = []
            carry = None
        elif section.level > 0 and len(units) == 1 and children:
            carry = units[0][0]  # a heading with only subsections opens the first one
        else:
            carry = None
            pieces = _pack(lines, units, budget, places=places, heading_first=section.level > 0)
        for body, start, end in pieces:
            content = f"{header}\n{body}"
            place = marks[places[start]]
            chunks.append(
                Chunk(
                    content=content,
                    chunk_type=chunk_type,
                    path=path,
                    start_line=start + 1,
                    end_line=end + 1,
                    language=_prose_language(path),
                    symbol=section.title,
                    weight=weight,
                    # The same words on another page are another passage.
                    content_hash=_hash(f"{content}\0{place}" if place else content),
                    metadata={**metadata, **place},
                )
            )
        for i, child in enumerate(children):
            child_last = last and i == len(children) - 1
            carry = emit(child, [*crumbs, child.title or ""], carry, last=child_last)
        return carry

    emit(root, [])
    return chunks


# --------------------------------------------------------------------------- #
# Dispatcher                                                                   #
# --------------------------------------------------------------------------- #


def chunk_file(path: str, src: str, *, max_chars: int = DEFAULT_MAX_CHARS) -> list[Chunk]:
    """Chunk a file by routing on its path.

    Python files always go through :func:`chunk_code` (tree-sitter primary, stdlib
    ``ast`` fallback). Other code files with a tree-sitter grammar available
    (JavaScript/JSX, TypeScript/TSX, Go, C#, Java, Rust) also go through
    :func:`chunk_code`. Code with no grammar available (SQL, shell, …) is split into
    blank-line blocks labelled with its language. Code chunks over
    ``max_chars`` are cut into parts that keep their symbol. Everything else —
    markdown, docs, policy/spec YAML, JSON — goes through the section chunker.
    """
    language = language_for_path(path)
    if language == "python" or (language is not None and treesitter_available(language)):
        chunks = chunk_code(path, src, language=language, max_chars=max_chars)
        return _cap_code(chunks, max_chars)
    block_language = language or _BLOCK_LANGUAGES.get(os.path.splitext(path)[1].lower())
    if block_language is not None:
        return _cap_code(_chunk_blocks(path, src, block_language, max_chars), max_chars)
    if path.lower().endswith(".csv"):
        src = csv_to_markdown(src)
    return chunk_markdown(path, src, max_chars=max_chars)


def csv_to_markdown(text: str) -> str:
    """A CSV file as one Markdown table, whose first row is the heading (#784).

    A file that is no table, or not one that can be read, stays as it is. It needs no file
    reader: only the standard library looks at it.
    """
    try:
        rows = list(csv.reader(io.StringIO(text), delimiter=_delimiter(text[:4096])))
    except csv.Error:
        return text
    return markdown_table(rows) if max(map(len, rows), default=0) > 1 else text


def _delimiter(sample: str) -> str:
    """What ends a cell: that which is in every one of the first rows, or else the most often.

    Not ``csv.Sniffer``, which takes seconds for a few hundred odd quotes.
    """
    rows = _QUOTED_RE.sub(r"\1", sample).splitlines()[:20]
    counts = {mark: [row.count(mark) for row in rows if row.strip()] for mark in ",;\t|"}
    return max(counts, key=lambda mark: (min(counts[mark], default=0), sum(counts[mark])))
