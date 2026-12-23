"""Jira status/priority default maps + best-effort markdown<->ADF conversion.

Status mapping is by Jira ``statusCategory.key`` (``new`` / ``indeterminate`` /
``done``) because Jira status names are project-defined; the adapter resolves the
concrete transition whose target category matches at write time.
"""

from __future__ import annotations

from typing import Any

# SCF StatusCategory -> Jira statusCategory.key (OUT)
STATUS_OUT: dict[str, str] = {
    "backlog": "new",
    "unstarted": "new",
    "started": "indeterminate",
    "completed": "done",
    "canceled": "done",
}

# Jira statusCategory.key -> SCF StatusCategory (IN)
STATUS_IN: dict[str, str] = {
    "new": "backlog",
    "indeterminate": "started",
    "done": "completed",
}

# SCF ScfPriority -> Jira priority name (OUT)
PRIORITY_OUT: dict[str, str] = {
    "none": "Medium",
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "urgent": "Highest",
}

# Jira priority name -> SCF ScfPriority (IN)
PRIORITY_IN: dict[str, str] = {
    "lowest": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "highest": "urgent",
}


def markdown_to_adf(markdown: str | None) -> dict[str, Any]:
    """Best-effort markdown -> Atlassian Document Format (paragraphs only).

    Unconvertible content is preserved verbatim as paragraph text; sync is never
    blocked on formatting fidelity (rich nodes are out of scope, see §12).
    """
    text = markdown or ""
    paragraphs = text.split("\n\n") if text else []
    content: list[dict[str, Any]] = []
    for para in paragraphs:
        para = para.strip()
        if not para:
            continue
        content.append({"type": "paragraph", "content": [{"type": "text", "text": para}]})
    if not content:
        content.append({"type": "paragraph", "content": []})
    return {"type": "doc", "version": 1, "content": content}


#: What holds text itself. Anything else holds blocks, as a list holds its items.
_TEXT_BLOCKS = frozenset(
    {"paragraph", "heading", "codeBlock", "caption", "taskItem", "decisionItem"}
)


def adf_to_markdown(adf: Any) -> str:
    """Best-effort ADF -> markdown: a blank line between blocks, a line for what is in one."""
    if adf is None:
        return ""
    if isinstance(adf, str):
        return adf
    if not isinstance(adf, dict):
        return ""
    blocks: list[str] = []

    def walk(node: dict[str, Any]) -> str:
        kind = node.get("type")
        if kind == "text":
            return str(node.get("text", ""))
        if kind == "hardBreak":
            return "\n"
        if not node.get("content"):  # a mention, an emoji or a link's card
            attrs = node.get("attrs") or {}
            return str(attrs.get("text") or attrs.get("url") or "")
        inner = [walk(child) for child in node["content"]]
        return "".join(inner) if kind in _TEXT_BLOCKS else "\n".join(i for i in inner if i)

    for block in adf.get("content", []) or []:
        blocks.append(walk(block))
    return "\n\n".join(b for b in blocks if b)


__all__ = [
    "PRIORITY_IN",
    "PRIORITY_OUT",
    "STATUS_IN",
    "STATUS_OUT",
    "adf_to_markdown",
    "markdown_to_adf",
]
