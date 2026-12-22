"""``edit_file`` replaces exact text in place, and ``read_file`` reads a line range (#641)."""

from __future__ import annotations

from pathlib import Path

from scf_agent.tools import ToolResult, agent_tool_belt, default_tool_registry


def _edit(root: Path, **args: object) -> ToolResult:
    return default_tool_registry(root).dispatch("edit_file", {"path": "a.txt", **args})


def test_a_unique_match_is_replaced(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("one\ntwo\nthree\n")
    result = _edit(tmp_path, old_text="two", new_text="2")
    assert result.ok, result.error
    assert result.data == {"replacements": 1}
    assert (tmp_path / "a.txt").read_text() == "one\n2\nthree\n"


def test_no_match_is_refused_and_the_file_is_unchanged(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("one\n")
    result = _edit(tmp_path, old_text="four", new_text="4")
    assert not result.ok
    assert "not found" in (result.error or "")
    assert (tmp_path / "a.txt").read_text() == "one\n"


def test_several_matches_are_refused_without_replace_all(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("x = 1\nx = 1\n")
    result = _edit(tmp_path, old_text="x = 1", new_text="x = 2")
    assert not result.ok
    assert "matches 2 places" in (result.error or "")
    assert (tmp_path / "a.txt").read_text() == "x = 1\nx = 1\n"


def test_replace_all_replaces_every_match(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("x = 1\ny\nx = 1\n")
    result = _edit(tmp_path, old_text="x = 1", new_text="x = 2", replace_all=True)
    assert result.ok, result.error
    assert result.data == {"replacements": 2}
    assert (tmp_path / "a.txt").read_text() == "x = 2\ny\nx = 2\n"


def test_an_empty_old_text_or_a_missing_file_is_refused(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("one\n")
    assert not _edit(tmp_path, old_text="", new_text="x").ok
    assert not _edit(tmp_path, path="missing.txt", old_text="one", new_text="x").ok
    assert not (tmp_path / "missing.txt").exists()


def test_a_path_outside_the_root_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "run"
    root.mkdir()
    (tmp_path / "secret.txt").write_text("secret\n")
    belt = agent_tool_belt(root, run_id="r")
    result = belt.dispatch(
        "edit_file", {"path": "../secret.txt", "old_text": "secret", "new_text": "x"}
    )
    assert not result.ok
    assert "escapes" in (result.error or "")
    assert (tmp_path / "secret.txt").read_text() == "secret\n"


def test_a_large_file_is_edited_without_rewriting_it(tmp_path: Path) -> None:
    lines = [f"line {n}\n" for n in range(1, 10_001)]
    (tmp_path / "a.txt").write_text("".join(lines))
    result = _edit(tmp_path, old_text="line 5000\n", new_text="line five thousand\n")
    assert result.ok, result.error
    # The reply stays small: the file is never sent back to the model.
    assert len(result.output) < 100
    lines[4999] = "line five thousand\n"
    assert (tmp_path / "a.txt").read_text() == "".join(lines)


def test_crlf_line_endings_are_kept(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_bytes(b"one\r\ntwo\r\nthree\r\n")
    result = _edit(tmp_path, old_text="one\ntwo\n", new_text="one\n2\n")
    assert result.ok, result.error
    assert (tmp_path / "a.txt").read_bytes() == b"one\r\n2\r\nthree\r\n"


def test_edit_file_is_advertised_as_a_write_code_tool(tmp_path: Path) -> None:
    registry = default_tool_registry(tmp_path)
    assert registry.action_for("edit_file") == "write_code"
    schema = next(s for s in registry.schemas() if s["name"] == "edit_file")
    assert schema["input_schema"]["required"] == ["path", "old_text", "new_text"]
    write = next(s for s in registry.schemas() if s["name"] == "write_file")
    assert "edit_file" in write["description"]


def test_read_file_returns_a_line_range(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("".join(f"{n}\n" for n in range(1, 11)))
    registry = default_tool_registry(tmp_path)
    result = registry.dispatch("read_file", {"path": "a.txt", "offset": 3, "limit": 2})
    assert result.ok and result.output == "3\n4\n"
    assert result.data == {"total_lines": 10}
    tail = registry.dispatch("read_file", {"path": "a.txt", "offset": 9})
    assert tail.output == "9\n10\n"
