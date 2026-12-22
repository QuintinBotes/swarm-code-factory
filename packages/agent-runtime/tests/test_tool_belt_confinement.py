"""Every tool-belt tool that takes a path stays inside the run root (#185, PT-02)."""

from __future__ import annotations

from pathlib import Path

import pytest

from scf_agent.tools import agent_tool_belt

_SECRET = "outside-the-run-root\n"
#: Extra arguments a path tool needs to get as far as touching the path.
_EXTRA = {
    "write_file": {"content": "overwritten"},
    "edit_file": {"old_text": "outside", "new_text": "overwritten"},
    "search_code": {"query": "outside"},
}


@pytest.fixture
def layout(tmp_path: Path) -> tuple[Path, Path]:
    root, outside = tmp_path / "run", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "secret.txt").write_text(_SECRET)
    (root / "linkdir").symlink_to(outside, target_is_directory=True)
    (root / "linkfile").symlink_to(outside / "secret.txt")
    return root, outside


def _escapes(outside: Path) -> list[str]:
    return [
        "../outside",
        "../outside/secret.txt",
        "sub/../../outside/secret.txt",
        str(outside),
        str(outside / "secret.txt"),
        "linkdir",
        "linkdir/secret.txt",
        "linkfile",
    ]


def _path_tools(root: Path) -> list[str]:
    belt = agent_tool_belt(root, run_id="r")
    return [
        s["name"]
        for s in belt.schemas()
        if "path" in s.get("input_schema", {}).get("properties", {})
    ]


def test_the_path_tools_are_found(tmp_path: Path) -> None:
    assert set(_path_tools(tmp_path)) >= {
        "read_file",
        "write_file",
        "edit_file",
        "list_dir",
        "search_code",
    }


def test_every_path_tool_refuses_an_escaping_path(layout: tuple[Path, Path]) -> None:
    root, outside = layout
    belt = agent_tool_belt(root, run_id="r")
    for tool in _path_tools(root):
        for path in _escapes(outside):
            result = belt.dispatch(tool, {"path": path, **_EXTRA.get(tool, {})})
            assert result.ok is False, (tool, path, result)
            assert "outside-the-run-root" not in result.output, (tool, path)
    assert (outside / "secret.txt").read_text() == _SECRET
    assert sorted(p.name for p in outside.iterdir()) == ["secret.txt"]
