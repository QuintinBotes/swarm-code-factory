"""Tree-sitter multi-language code chunking backend (plan Task 1.1, V1 hardening).

This is the multi-language counterpart to the stdlib ``ast`` chunker in
:mod:`scf_knowledge.chunking`. It chunks source into one chunk per top-level
definition (function / class / method / type), grouping the remaining top-level
statements (imports, package clause, constants) into contiguous ``<module>``
preamble chunks — exactly the shape the ``ast`` path produces for Python, but
generalised across languages via `tree-sitter <https://tree-sitter.github.io>`_
grammars.

Supported languages (extension → grammar): Python, JavaScript/JSX, TypeScript,
TSX, Go, C#, Java and Rust. Each language declares the node types that count as a top-level
*definition* and the *wrapper* node types (``decorated_definition`` in Python,
``export_statement`` in JS/TS) that must be unwrapped to find the real
definition and its name.

In C#, Java and Rust nearly all code sits inside a namespace, class or ``impl``
block. Namespaces are looked through, and a type too long for one chunk is cut
into its methods, so a method is one whole chunk with its own name.

Graceful degradation is a first-class concern: if ``tree_sitter`` or a grammar
package is not installed, :func:`chunk_with_treesitter` returns ``None`` so the
caller can fall back to the stdlib ``ast`` path (Python) or a whole-file chunk.
The package therefore imports and runs even with no tree-sitter installed.

Span/content contract (shared with the ``ast`` chunker): a chunk's
``content`` is reconstructable as ``"\\n".join(src_lines[start_line-1:end_line])``
— content is sliced from the source lines, not the tree-sitter byte range, so
line spans and content never disagree.
"""

from __future__ import annotations

import hashlib
import importlib
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from scf_contracts.dtos import Chunk
from scf_contracts.enums import ChunkType

if TYPE_CHECKING:
    from collections.abc import Sequence

    from tree_sitter import Node

__all__ = [
    "TREE_SITTER_LANGUAGES",
    "chunk_with_treesitter",
    "language_for_path",
    "treesitter_available",
]


# --------------------------------------------------------------------------- #
# Language registry                                                            #
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _LanguageSpec:
    """How to load and walk one tree-sitter grammar."""

    #: Importable module providing the compiled grammar (e.g. ``tree_sitter_go``).
    module: str
    #: Attribute on that module returning the grammar pointer/capsule.
    loader: str
    #: Node types that are a top-level definition → their own chunk.
    def_types: frozenset[str]
    #: Wrapper node types whose unwrapped child may be a definition.
    wrapper_types: frozenset[str] = field(default_factory=frozenset)
    #: Nodes that only hold definitions (a namespace): theirs are chunked as top-level.
    scope_types: frozenset[str] = field(default_factory=frozenset)
    #: Definitions cut into the definitions they hold when too long for one chunk.
    split_types: frozenset[str] = field(default_factory=frozenset)
    #: Comments and attributes, which belong to the definition right below them.
    lead_types: frozenset[str] = field(default_factory=frozenset)


# Node-type vocabularies per grammar (tree-sitter grammar node names).
_PY_DEFS = frozenset({"function_definition", "class_definition"})
#: A ``const``/``let``/``var`` counts only when it binds a definition-like value.
_VAR_DECL_TYPES = frozenset({"lexical_declaration", "variable_declaration"})
#: Values that make a variable declaration a definition (#565): functions, classes,
#: calls (styled components, ``createSlice(...)``) and object literals.
_VALUE_DEF_TYPES = frozenset(
    {
        "arrow_function",
        "function_expression",
        "function",
        "generator_function",
        "class",
        "call_expression",
        "object",
        "as_expression",
        "satisfies_expression",
    }
)
_JS_DEFS = frozenset(
    {"function_declaration", "generator_function_declaration", "class_declaration"}
    | _VAR_DECL_TYPES
)
_TS_DEFS = frozenset(
    {
        "function_declaration",
        "generator_function_declaration",
        "function_signature",
        "class_declaration",
        "abstract_class_declaration",
        "interface_declaration",
        "enum_declaration",
        "type_alias_declaration",
        "internal_module",
        "module",
        *_VAR_DECL_TYPES,
    }
)
_GO_DEFS = frozenset({"function_declaration", "method_declaration", "type_declaration"})
_CS_TYPES = frozenset(
    {
        "class_declaration",
        "struct_declaration",
        "interface_declaration",
        "record_declaration",
        "enum_declaration",
    }
)
_CS_DEFS = _CS_TYPES | {
    "delegate_declaration",
    "method_declaration",
    "constructor_declaration",
    "destructor_declaration",
    "operator_declaration",
    "conversion_operator_declaration",
    "indexer_declaration",
}
_JAVA_TYPES = frozenset(
    {
        "class_declaration",
        "interface_declaration",
        "enum_declaration",
        "record_declaration",
        "annotation_type_declaration",
    }
)
_JAVA_DEFS = _JAVA_TYPES | {
    "method_declaration",
    "constructor_declaration",
    "compact_constructor_declaration",
}
_RUST_BLOCKS = frozenset({"impl_item", "trait_item"})
_RUST_DEFS = _RUST_BLOCKS | {
    "struct_item",
    "enum_item",
    "union_item",
    "type_item",
    "function_item",
    "macro_definition",
}

#: Lines that only close what holds the definitions, and say nothing alone.
_CLOSERS = frozenset({"", "}", "#endregion", "#endif"})

#: Registry of every language this backend understands.
_LANGUAGES: dict[str, _LanguageSpec] = {
    "python": _LanguageSpec(
        "tree_sitter_python", "language", _PY_DEFS, frozenset({"decorated_definition"})
    ),
    "javascript": _LanguageSpec(
        "tree_sitter_javascript", "language", _JS_DEFS, frozenset({"export_statement"})
    ),
    "typescript": _LanguageSpec(
        "tree_sitter_typescript",
        "language_typescript",
        _TS_DEFS,
        frozenset({"export_statement"}),
    ),
    "tsx": _LanguageSpec(
        "tree_sitter_typescript", "language_tsx", _TS_DEFS, frozenset({"export_statement"})
    ),
    "go": _LanguageSpec("tree_sitter_go", "language", _GO_DEFS),
    "csharp": _LanguageSpec(
        "tree_sitter_c_sharp",
        "language",
        _CS_DEFS,
        scope_types=frozenset({"namespace_declaration", "file_scoped_namespace_declaration"}),
        split_types=_CS_TYPES,
        lead_types=frozenset({"comment", "documentation_comment"}),
    ),
    "java": _LanguageSpec(
        "tree_sitter_java",
        "language",
        _JAVA_DEFS,
        scope_types=frozenset({"enum_body_declarations"}),
        split_types=_JAVA_TYPES,
        lead_types=frozenset({"line_comment", "block_comment"}),
    ),
    "rust": _LanguageSpec(
        "tree_sitter_rust",
        "language",
        _RUST_DEFS,
        scope_types=frozenset({"mod_item", "foreign_mod_item"}),
        split_types=_RUST_BLOCKS,
        lead_types=frozenset({"line_comment", "block_comment", "attribute_item"}),
    ),
}

#: Public, stable view of the language names this backend can chunk.
TREE_SITTER_LANGUAGES: frozenset[str] = frozenset(_LANGUAGES)

# File extension → language name. ``chunk_file`` routes code files here.
_EXT_TO_LANGUAGE: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".go": "go",
    ".cs": "csharp",
    ".java": "java",
    ".rs": "rust",
}

# tree-sitter field name carrying the real definition inside a wrapper node.
_UNWRAP_FIELD: dict[str, str] = {
    "decorated_definition": "definition",
    "export_statement": "declaration",
}


def language_for_path(path: str | None) -> str | None:
    """Return the tree-sitter language name for ``path``, or ``None`` if unknown."""
    if not path:
        return None
    name = path.replace("\\", "/").rsplit("/", 1)[-1].lower()
    dot = name.rfind(".")
    if dot <= 0:
        return None
    return _EXT_TO_LANGUAGE.get(name[dot:])


# --------------------------------------------------------------------------- #
# Grammar loading (cached, lazy, degrades to None)                            #
# --------------------------------------------------------------------------- #


#: Parsers of the calling thread: a tree-sitter ``Parser`` refuses a second
#: concurrent ``parse`` ("the parser is already in use"), and sync handlers run
#: on a thread pool.
_thread_parsers = threading.local()


def _load_parser(language: str) -> object | None:
    """This thread's cached tree-sitter ``Parser`` for ``language`` (or ``None``)."""
    parsers: dict[str, object | None] = _thread_parsers.__dict__.setdefault("parsers", {})
    if language not in parsers:
        parsers[language] = _new_parser(language)
    return parsers[language]


def _new_parser(language: str) -> object | None:
    """Build a tree-sitter ``Parser`` for ``language`` (or ``None``).

    Returns ``None`` — never raises — when ``tree_sitter`` or the grammar
    package is not installed, so callers fall back to the ``ast`` path.
    """
    spec = _LANGUAGES.get(language)
    if spec is None:
        return None
    try:
        from tree_sitter import Language, Parser

        grammar_module = importlib.import_module(spec.module)
        grammar = getattr(grammar_module, spec.loader)()
        ts_language = Language(grammar)
        try:
            return Parser(ts_language)
        except TypeError:  # pragma: no cover - older tree-sitter API
            parser = Parser()
            parser.language = ts_language
            return parser
    except (ImportError, AttributeError, ValueError, TypeError):
        return None


def treesitter_available(language: str) -> bool:
    """Whether a working tree-sitter parser exists for ``language`` right now."""
    return _load_parser(language) is not None


# --------------------------------------------------------------------------- #
# Node walking                                                                 #
# --------------------------------------------------------------------------- #


def _unwrap(node: Node) -> Node | None:
    field_name = _UNWRAP_FIELD.get(node.type)
    if field_name is None:
        return None
    return node.child_by_field_name(field_name)


def _defined_value(node: Node) -> Node | None:
    """The first declarator of a variable declaration that binds a definition."""
    for declarator in node.named_children:
        name = declarator.child_by_field_name("name")
        value = declarator.child_by_field_name("value")
        if name is None or name.type != "identifier" or value is None:
            continue
        if value.type not in _VALUE_DEF_TYPES:
            continue
        callee = value.child_by_field_name("function")
        if callee is not None and callee.text == b"require":
            continue  # a CommonJS import stays in the <module> preamble
        return declarator
    return None


def _is_definition(node: Node, spec: _LanguageSpec) -> bool:
    """Whether ``node`` is a top-level definition worth its own chunk."""
    inner = _unwrap(node) if node.type in spec.wrapper_types else node
    if inner is None:
        return False
    if inner.type in _VAR_DECL_TYPES:
        return inner.type in spec.def_types and _defined_value(inner) is not None
    return inner.type in spec.def_types or (inner is not node and inner.type in spec.wrapper_types)


def _symbol_of(node: Node, source: bytes) -> str | None:
    """Best-effort definition name (e.g. ``alpha``, ``Gamma``, ``Add``)."""
    cur: Node | None = node
    for _ in range(5):  # unwrap decorated_definition / export_statement chains
        if cur is None or cur.type not in _UNWRAP_FIELD:
            break
        cur = _unwrap(cur)
    if cur is None:
        return None
    if cur.type in _VAR_DECL_TYPES:
        cur = _defined_value(cur)
        if cur is None:
            return None
    if cur.type == "impl_item":  # named after its type: ``impl<T> fmt::Display for Row<T>``
        cur = cur.child_by_field_name("type") or cur
        cur = cur.child_by_field_name("type") or cur  # without its type arguments
        if cur.type == "type_identifier":
            return source[cur.start_byte : cur.end_byte].decode("utf-8", "replace")
    named = cur.child_by_field_name("name")
    if named is not None:
        return source[named.start_byte : named.end_byte].decode("utf-8", "replace")
    # Go puts the name a level down: type_declaration → type_spec → name.
    for child in cur.named_children:
        spec_name = child.child_by_field_name("name")
        if spec_name is not None:
            return source[spec_name.start_byte : spec_name.end_byte].decode("utf-8", "replace")
    return None


def _lines_of(node: Node) -> tuple[int, int]:
    """The first and last line of ``node``; a newline it ends with is not a line of it."""
    start, end = node.start_point[0] + 1, node.end_point[0] + 1
    return start, max(start, end - (node.end_point[1] == 0))


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_chunk(
    *,
    path: str,
    content: str,
    start_line: int,
    end_line: int,
    symbol: str | None,
    language: str,
    weight: float,
) -> Chunk:
    return Chunk(
        content=content,
        chunk_type=ChunkType.CODE,
        path=path,
        start_line=start_line,
        end_line=end_line,
        language=language,
        symbol=symbol,
        weight=weight,
        content_hash=_hash(content),
    )


# --------------------------------------------------------------------------- #
# Public entry point                                                           #
# --------------------------------------------------------------------------- #


def chunk_with_treesitter(
    path: str, src: str, language: str, *, weight: float = 1.0, max_chars: int = 0
) -> list[Chunk] | None:
    """Chunk ``src`` with tree-sitter, or return ``None`` to signal fallback.

    A C#, Java or Rust type longer than ``max_chars`` (0: no limit) becomes one
    chunk per definition in it, and chunks of what stands between them.

    Returns ``None`` (not an empty list) when:

    * ``tree_sitter`` or the grammar for ``language`` is unavailable; or
    * no top-level node parsed: the whole source is an error (the caller falls
      back to the ``ast`` path / a whole-file chunk — mirroring the ``ast``
      chunker's "never raises on bad input" contract).

    A parse with errors keeps every top-level definition that parsed; the run of
    other top-level nodes around an ``ERROR`` region becomes a chunk with no
    symbol (#587).

    Empty / whitespace-only source yields ``[]`` (parsed cleanly, nothing to do).
    """
    if not src.strip():
        return []
    parser = _load_parser(language)
    if parser is None:
        return None
    spec = _LANGUAGES[language]

    source_bytes = src.encode("utf-8")
    tree = parser.parse(source_bytes)  # type: ignore[attr-defined]
    root = tree.root_node

    lines = src.splitlines()
    chunks: list[Chunk] = []
    #: First line, last line and node type of what stands between two definitions.
    run: list[tuple[int, int, str]] = []

    def text_of(start: int, end: int) -> str:
        return "\n".join(lines[start - 1 : end])

    def emit(start: int, end: int, symbol: str | None) -> None:
        chunks.append(
            _make_chunk(
                path=path,
                content=text_of(start, end),
                start_line=start,
                end_line=end,
                symbol=symbol,
                language=language,
                weight=weight,
            )
        )

    def flush_run(symbol: str | None, before: int | None = None) -> None:
        if not run:
            return
        start = min(first for first, _, _ in run)
        end = max(last for _, last, _ in run)
        # A run holding a region tree-sitter could not parse falls back unnamed (#587),
        # whole with its neighbours, so text split by the error (a PEM block) stays together.
        error = any(node_type == "ERROR" for _, _, node_type in run)
        run.clear()
        if spec.scope_types:
            # A definition's chunk has its whole lines, brackets of what holds it included.
            start = max(start, (chunks[-1].end_line or 0) + 1 if chunks else 1)
            end = min(end, before - 1) if before is not None else end
        content = text_of(start, end)
        closes = spec.scope_types and {line.strip() for line in content.splitlines()} <= _CLOSERS
        if content.strip() and not closes:
            emit(start, end, None if error else symbol)

    def lead(start: int) -> int:
        """Take the comments and attributes right above ``start`` off the run."""
        while run and run[-1][2] in spec.lead_types and run[-1][1] == start - 1:
            start = run.pop()[0]
        return start

    def walk(nodes: Sequence[Node], symbol: str | None) -> None:
        """Chunk ``nodes``; ``symbol`` names the runs between definitions."""
        for child in nodes:
            first, last = _lines_of(child)
            if child.type in spec.scope_types:
                body = child.child_by_field_name("body")
                if body is not None:
                    run.append((first, _lines_of(body)[0], child.type))
                walk((body or child).children, symbol)
            elif _is_definition(child, spec):
                start = lead(first)
                flush_run(symbol, start)
                name = _symbol_of(child, source_bytes)
                body = child.child_by_field_name("body")
                if (
                    child.type in spec.split_types
                    and body is not None
                    and 0 < max_chars < len(text_of(start, last))
                ):
                    # Up to its first member the chunk declares the type, so it has the name.
                    run.append((start, _lines_of(body)[0], child.type))
                    declared = len(chunks)
                    walk(body.children, None)
                    if len(chunks) > declared and chunks[declared].start_line == start:
                        chunks[declared].symbol = name
                else:
                    emit(start, last, name)
            else:
                run.append((first, last, child.type))
        flush_run(symbol)

    walk(root.children, "<module>")

    if all(chunk.symbol is None for chunk in chunks):
        return None

    chunks.sort(key=lambda chunk: chunk.start_line or 0)
    return chunks
