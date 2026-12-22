"""Tests for the tree-sitter multi-language chunking backend (Task H2).

The tree-sitter backend (:mod:`scf_knowledge.treesitter_chunking`) is the
primary code chunker behind the existing :func:`scf_knowledge.chunk_code` /
:func:`scf_knowledge.chunk_file` interface; the stdlib ``ast`` chunker remains
the Python fallback. These tests prove:

* multi-language chunking for JavaScript, TypeScript, and Go (>=2 languages),
  with one chunk per top-level definition and a ``<module>`` preamble for the
  rest (mirroring the ``ast`` chunker's shape);
* the span/content contract holds — every chunk reconstructs from its line span;
* :func:`chunk_file` routes recognised code extensions through tree-sitter;
* graceful fallback: with tree-sitter unavailable, Python degrades to the
  stdlib ``ast`` path and other code degrades to whole-file / text chunking;
* an error parse degrades to a single whole-file chunk (never raises).

All hermetic: pure in-process parsing, no network, no external services.
"""

from __future__ import annotations

import scf_knowledge.chunking as chunking
from scf_contracts.enums import ChunkType
from scf_knowledge import (
    TREE_SITTER_LANGUAGES,
    chunk_code,
    chunk_file,
    treesitter_available,
)
from scf_knowledge.treesitter_chunking import (
    chunk_with_treesitter,
    language_for_path,
)

JS_SRC = """import x from "y";

export function greet(name) {
  return "hi " + name;
}

class Service {
  run() {
    return 1;
  }
}

const arrow = (a) => a * 2;
"""

TS_SRC = """interface Props {
  id: number;
}

export function greet(name: string): string {
  return `hi ${name}`;
}

export class Service {
  run(): void {}
}
"""

GO_SRC = (
    "package main\n"
    "\n"
    'import "fmt"\n'
    "\n"
    "func Add(a int, b int) int {\n"
    "\treturn a + b\n"
    "}\n"
    "\n"
    "type Server struct {\n"
    "\tAddr string\n"
    "}\n"
    "\n"
    "func (s *Server) Start() error {\n"
    "\treturn nil\n"
    "}\n"
)


def _real_symbols(chunks: list) -> set[str]:
    return {c.symbol for c in chunks if c.symbol and c.symbol != "<module>"}


def _assert_reconstructs(src: str, chunks: list) -> None:
    src_lines = src.splitlines()
    for c in chunks:
        assert c.start_line is not None and c.end_line is not None
        assert c.content == "\n".join(src_lines[c.start_line - 1 : c.end_line])


# --------------------------------------------------------------------------- #
# availability / registry                                                      #
# --------------------------------------------------------------------------- #


def test_tree_sitter_languages_registered() -> None:
    assert {"python", "javascript", "typescript", "tsx", "go"} <= TREE_SITTER_LANGUAGES
    assert {"csharp", "java", "rust"} <= TREE_SITTER_LANGUAGES


def test_grammars_available_in_this_environment() -> None:
    # Task H2 ships these grammars as hard deps — they must be importable.
    for language in ("python", "javascript", "typescript", "go", "csharp", "java", "rust"):
        assert treesitter_available(language), language


def test_language_for_path_maps_extensions() -> None:
    assert language_for_path("pkg/app.py") == "python"
    assert language_for_path("src/index.js") == "javascript"
    assert language_for_path("src/index.jsx") == "javascript"
    assert language_for_path("src/index.ts") == "typescript"
    assert language_for_path("src/App.tsx") == "tsx"
    assert language_for_path("cmd/main.go") == "go"
    assert language_for_path("src/Foo.cs") == "csharp"
    assert language_for_path("src/Foo.java") == "java"
    assert language_for_path("src/lib.rs") == "rust"
    assert language_for_path("docs/guide.md") is None
    assert language_for_path("Makefile") is None
    assert language_for_path(None) is None


# --------------------------------------------------------------------------- #
# JavaScript                                                                   #
# --------------------------------------------------------------------------- #


def test_javascript_chunks_functions_and_classes() -> None:
    chunks = chunk_code("src/app.js", JS_SRC, language="javascript")
    assert _real_symbols(chunks) == {"greet", "Service", "arrow"}
    assert all(c.chunk_type is ChunkType.CODE for c in chunks)
    assert all(c.language == "javascript" for c in chunks)


def test_javascript_export_span_includes_export_keyword() -> None:
    chunks = chunk_code("src/app.js", JS_SRC, language="javascript")
    greet = next(c for c in chunks if c.symbol == "greet")
    assert greet.content.splitlines()[0].startswith("export function greet")


def test_javascript_module_preamble_groups_non_defs() -> None:
    chunks = chunk_code("src/app.js", JS_SRC, language="javascript")
    module_text = "\n".join(c.content for c in chunks if c.symbol == "<module>")
    assert 'import x from "y";' in module_text
    assert "const arrow" not in module_text  # a function value is a definition (#565)


def test_javascript_spans_reconstruct() -> None:
    _assert_reconstructs(JS_SRC, chunk_code("src/app.js", JS_SRC, language="javascript"))


# --------------------------------------------------------------------------- #
# TypeScript                                                                   #
# --------------------------------------------------------------------------- #


def test_typescript_chunks_interface_function_class() -> None:
    chunks = chunk_code("src/app.ts", TS_SRC, language="typescript")
    assert _real_symbols(chunks) == {"Props", "greet", "Service"}
    assert all(c.language == "typescript" for c in chunks)


def test_typescript_spans_reconstruct() -> None:
    _assert_reconstructs(TS_SRC, chunk_code("src/app.ts", TS_SRC, language="typescript"))


def test_typescript_const_declarations_are_symbols() -> None:
    # #565: arrow functions, styled components and objects were merged into <module>.
    src = (
        'import styled from "styled-components";\n'
        'const fs = require("fs");\n'
        "const LIMIT = 5;\n"
        "export const FooPanel = styled.div``;\n"
        "export const BarView = () => 1;\n"
        "export const routes = { home: '/' } as const;\n"
        "const useThing = function () { return 1; };\n"
        "export function baz(){}\n"
    )
    chunks = chunk_file("a.tsx", src)
    assert _real_symbols(chunks) == {"FooPanel", "BarView", "routes", "useThing", "baz"}
    module_text = "\n".join(c.content for c in chunks if c.symbol == "<module>")
    assert "require" in module_text and "LIMIT" in module_text
    _assert_reconstructs(src, chunks)


# --------------------------------------------------------------------------- #
# Go                                                                           #
# --------------------------------------------------------------------------- #


def test_go_chunks_func_method_and_type() -> None:
    chunks = chunk_code("cmd/main.go", GO_SRC, language="go")
    assert _real_symbols(chunks) == {"Add", "Server", "Start"}
    assert all(c.language == "go" for c in chunks)


def test_go_module_preamble_captures_package_and_imports() -> None:
    chunks = chunk_code("cmd/main.go", GO_SRC, language="go")
    module_text = "\n".join(c.content for c in chunks if c.symbol == "<module>")
    assert "package main" in module_text
    assert 'import "fmt"' in module_text


def test_go_spans_reconstruct() -> None:
    _assert_reconstructs(GO_SRC, chunk_code("cmd/main.go", GO_SRC, language="go"))


# --------------------------------------------------------------------------- #
# C#, Java and Rust: code sits inside namespaces, types and impl blocks (#947)  #
# --------------------------------------------------------------------------- #

CS_SRC = """using System;

namespace Acme.Billing
{
    /// <summary>Prices invoices.</summary>
    [Service]
    public sealed class Pricing<T> : IPricing where T : class
    {
        private readonly IStore _store;
        public int Limit { get; set; }

        public Pricing(IStore store) { _store = store; }

        #region tax
        /// <summary>Adds the tax.</summary>
        [Pure]
        public decimal AddTax(decimal net)
        {
            var rate = _store.Rate;

            return net * rate;
        }
        #endregion

        public static Pricing<T> operator +(Pricing<T> a, int b) => a;

        public enum Mode { Net, Gross }
    }

    public record Money(decimal Amount);
}
"""

JAVA_SRC = """package acme;

import java.util.List;

/** The sizes. */
public enum Size {
    SMALL, LARGE;

    private int stock;

    /** Takes one from stock. */
    @Override
    public void take() {
        stock -= 1;

        log(stock);
    }

    // a helper
    static void log(int left) { }
}

record Point(int x, int y) { }
"""

RUST_SRC = """use std::fmt;

/// One row.
#[derive(Debug)]
pub struct Row<T> {
    value: T,
}

impl<T: fmt::Debug> fmt::Display for Row<T> {
    /// Writes the value.
    fn fmt(&self, f: &mut fmt::Formatter) -> fmt::Result {
        write!(f, "{:?}", self.value)
    }
}

mod helpers {
    pub fn double(x: i32) -> i32 { x * 2 }
}

macro_rules! row { ($x:expr) => { Row { value: $x } } }
"""


def _pieces(path: str, src: str, max_chars: int) -> list[tuple[str | None, str, str]]:
    """Each chunk's symbol, first line and last line."""
    chunks = chunk_file(path, src, max_chars=max_chars)
    _assert_reconstructs(src, chunks)
    return [
        (c.symbol, *(line.strip() for line in (c.content.splitlines()[i] for i in (0, -1))))
        for c in chunks
    ]


def test_csharp_types_inside_a_namespace_are_symbols() -> None:
    pieces = _pieces("a.cs", CS_SRC, 5000)
    assert pieces == [
        ("<module>", "using System;", "{"),
        ("Pricing", "/// <summary>Prices invoices.</summary>", "}"),
        ("Money", *("public record Money(decimal Amount);",) * 2),
    ]


def test_a_long_csharp_class_is_cut_at_its_members() -> None:
    assert _pieces("a.cs", CS_SRC, 400) == [
        ("<module>", "using System;", "{"),
        ("Pricing", "/// <summary>Prices invoices.</summary>", "public int Limit { get; set; }"),
        ("Pricing", *("public Pricing(IStore store) { _store = store; }",) * 2),
        (None, "#region tax", "#region tax"),
        ("AddTax", "/// <summary>Adds the tax.</summary>", "}"),
        (None, *("public static Pricing<T> operator +(Pricing<T> a, int b) => a;",) * 2),
        ("Mode", *("public enum Mode { Net, Gross }",) * 2),
        ("Money", *("public record Money(decimal Amount);",) * 2),
    ]


def test_a_file_scoped_csharp_namespace_is_looked_through() -> None:
    src = "namespace A.B;\n\npublic class Foo { }\npublic interface IBar { }\n"
    assert _pieces("a.cs", src, 5000) == [
        ("<module>", "namespace A.B;", "namespace A.B;"),
        ("Foo", *("public class Foo { }",) * 2),
        ("IBar", *("public interface IBar { }",) * 2),
    ]


def test_types_that_share_one_long_line_are_kept() -> None:
    src = "class A { } class B { " + "int x; " * 60 + "}\n"
    chunks = chunk_file("a.cs", src, max_chars=100)
    assert {c.symbol for c in chunks} == {"A"}
    assert "".join(c.content for c in chunks) == src.rstrip("\n")


def test_java_types_and_the_members_of_a_long_one_are_symbols() -> None:
    head = ("<module>", "package acme;", "import java.util.List;")
    point = ("Point", *("record Point(int x, int y) { }",) * 2)
    assert _pieces("Size.java", JAVA_SRC, 5000) == [
        head,
        ("Size", "/** The sizes. */", "}"),
        point,
    ]
    assert _pieces("Size.java", JAVA_SRC, 150) == [
        head,
        ("Size", "/** The sizes. */", "private int stock;"),
        ("take", "/** Takes one from stock. */", "}"),
        ("log", "// a helper", "static void log(int left) { }"),
        point,
    ]


def test_rust_impl_blocks_are_named_after_their_type() -> None:
    around = [
        ("<module>", "use std::fmt;", "use std::fmt;"),
        ("Row", "/// One row.", "}"),
    ]
    after = [
        ("<module>", "mod helpers {", "mod helpers {"),
        ("double", *("pub fn double(x: i32) -> i32 { x * 2 }",) * 2),
        ("row", *("macro_rules! row { ($x:expr) => { Row { value: $x } } }",) * 2),
    ]
    header = "impl<T: fmt::Debug> fmt::Display for Row<T> {"
    assert _pieces("row.rs", RUST_SRC, 5000) == [*around, ("Row", header, "}"), *after]
    assert _pieces("row.rs", RUST_SRC, 160) == [
        *around,
        ("Row", header, header),
        ("fmt", "/// Writes the value.", "}"),
        *after,
    ]


# --------------------------------------------------------------------------- #
# Python via tree-sitter (primary backend)                                     #
# --------------------------------------------------------------------------- #


def test_python_uses_treesitter_backend() -> None:
    # When tree-sitter is available, chunk_with_treesitter returns chunks (not
    # None), i.e. it — not the ast fallback — is the active Python backend.
    src = "import os\n\n\ndef alpha(x):\n    return x + 1\n"
    chunks = chunk_with_treesitter("app/a.py", src, "python")
    assert chunks is not None
    assert "alpha" in _real_symbols(chunks)


# --------------------------------------------------------------------------- #
# chunk_file dispatch                                                          #
# --------------------------------------------------------------------------- #


def test_chunk_file_routes_code_extensions_to_treesitter() -> None:
    for path, src, lang in (
        ("src/app.js", JS_SRC, "javascript"),
        ("src/app.ts", TS_SRC, "typescript"),
        ("cmd/main.go", GO_SRC, "go"),
    ):
        chunks = chunk_file(path, src)
        assert chunks, path
        assert all(c.chunk_type is ChunkType.CODE for c in chunks), path
        assert all(c.language == lang for c in chunks), path
        assert _real_symbols(chunks), path


# --------------------------------------------------------------------------- #
# error handling                                                               #
# --------------------------------------------------------------------------- #


def test_parse_error_returns_none_for_fallback() -> None:
    assert chunk_with_treesitter("src/bad.js", "function (\n", "javascript") is None


def test_a_parse_error_keeps_the_symbols_that_parsed() -> None:
    # #587: one error (a tagged template with an object type argument) dropped every symbol.
    src = "export function keep() { return 1 }\nexport const B = styled.div<{ w?: boolean }>`x`;\n"
    assert [c.symbol for c in chunk_file("p.ts", src)] == ["keep", "B"]


def test_only_the_unparsed_region_falls_back() -> None:
    src = "export function keep() { return 1 }\n)))\nexport function also() {}\n"
    chunks = chunk_file("p.ts", src)
    assert [(c.symbol, c.start_line, c.end_line) for c in chunks] == [
        ("keep", 1, 1),
        (None, 2, 2),
        ("also", 3, 3),
    ]


def test_error_source_degrades_to_whole_file_chunk() -> None:
    bad = "function (\n"
    chunks = chunk_code("src/bad.js", bad, language="javascript")
    assert len(chunks) == 1
    assert chunks[0].content == bad
    assert chunks[0].chunk_type is ChunkType.CODE


def test_empty_source_yields_no_chunks() -> None:
    assert chunk_with_treesitter("src/app.js", "", "javascript") == []
    assert chunk_code("src/app.js", "   \n\n", language="javascript") == []


def test_unknown_language_returns_none() -> None:
    assert chunk_with_treesitter("a.rb", "puts 1\n", "ruby") is None


# --------------------------------------------------------------------------- #
# graceful fallback when tree-sitter is unavailable                            #
# --------------------------------------------------------------------------- #


def test_python_falls_back_to_ast_without_treesitter(monkeypatch) -> None:
    # Simulate tree-sitter being absent: chunk_code must still chunk Python via
    # the stdlib ``ast`` path (the documented fallback).
    monkeypatch.setattr(chunking, "chunk_with_treesitter", lambda *a, **k: None)
    src = "import os\n\n\ndef alpha(x):\n    return x + 1\n\n\nclass Gamma:\n    pass\n"
    chunks = chunk_code("app/a.py", src, language="python")
    assert {"alpha", "Gamma"} <= _real_symbols(chunks)


def test_non_python_code_falls_back_to_whole_file_without_treesitter(
    monkeypatch,
) -> None:
    monkeypatch.setattr(chunking, "chunk_with_treesitter", lambda *a, **k: None)
    chunks = chunk_code("cmd/main.go", GO_SRC, language="go")
    assert len(chunks) == 1
    assert chunks[0].content == GO_SRC
    assert chunks[0].chunk_type is ChunkType.CODE


def test_chunk_file_falls_back_to_blocks_without_treesitter(monkeypatch) -> None:
    # With no grammar available, chunk_file splits code into blank-line blocks
    # labelled with its language (#586) instead of a useless whole-file chunk.
    monkeypatch.setattr(chunking, "treesitter_available", lambda language: False)
    chunks = chunk_file("src/app.js", JS_SRC)
    assert chunks
    assert all(c.language == "javascript" for c in chunks)
    assert all(c.chunk_type is ChunkType.CODE for c in chunks)


def test_chunking_from_many_threads_at_once_never_shares_a_parser() -> None:
    # One process-wide parser made concurrent syncs fail with
    # "the parser is already in use" (#519).
    from concurrent.futures import ThreadPoolExecutor

    big = "\n".join(
        f"export function f{i}(a: number): number {{ return a + {i}; }}" for i in range(400)
    )
    expected = chunk_with_treesitter("big.ts", big, "typescript")
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(
                lambda _: chunk_with_treesitter("big.ts", big, "typescript"),
                range(32),
            )
        )
    assert expected is not None and len(expected) > 1
    assert all(result == expected for result in results)
