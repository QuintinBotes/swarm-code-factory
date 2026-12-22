"""A Word file as Markdown. Every file here is made by the test."""

from __future__ import annotations

import io
import zipfile
from typing import Any

import pytest
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls

from scf_reader import office
from scf_reader.kinds import Refused
from scf_reader.word import read


def saved(document: Any) -> bytes:
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def with_parts(data: bytes, parts: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(data)) as old,
        zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as new,
    ):
        for name in old.namelist():
            if name not in parts:
                new.writestr(name, old.read(name))
        for name, body in parts.items():
            new.writestr(name, body)
    return out.getvalue()


def test_headings_lists_and_tables() -> None:
    document = Document()
    document.add_heading("The handbook", 0)
    document.add_heading("Leave", 2)
    document.add_paragraph("Ask in time.")
    document.add_paragraph("one", style="List Bullet")
    document.add_paragraph("two", style="List Bullet")
    document.add_paragraph("first", style="List Number")
    table = document.add_table(2, 2)
    for cell, text in zip(
        [*table.rows[0].cells, *table.rows[1].cells], ["Plan", "a|b", "Small", "two\nlines"],
        strict=True,
    ):  # fmt: skip
        cell.text = text
    document.add_paragraph("After.")
    assert read(saved(document))["text"].split("\n\n") == [
        "# The handbook",
        "## Leave",
        "Ask in time.",
        "- one\n- two\n1. first",
        "| Plan | a\\|b |\n| --- | --- |\n| Small | two lines |",
        "After.",
    ]


def test_it_reads_as_if_every_change_was_accepted() -> None:
    document = Document()
    document.element.body.insert(
        0,
        parse_xml(
            f"<w:p {nsdecls('w')}><w:r><w:t xml:space='preserve'>The price is </w:t></w:r>"
            "<w:del w:id='1' w:author='a'><w:r><w:delText>10</w:delText></w:r></w:del>"
            "<w:ins w:id='2' w:author='a'><w:r><w:t>12</w:t></w:r></w:ins></w:p>"
        ),
    )
    document.element.body.insert(
        1,
        parse_xml(
            f"<w:sdt {nsdecls('w')}><w:sdtContent><w:p><w:r><w:t>In a control.</w:t></w:r></w:p>"
            "</w:sdtContent></w:sdt>"
        ),
    )
    document.add_comment(document.paragraphs[0].runs, text="Is this so?", author="a")
    assert read(saved(document))["text"] == "The price is 12\n\nIn a control."


def test_footnotes_are_kept_and_other_parts_are_not() -> None:
    document = Document()
    document.sections[0].header.paragraphs[0].text = "On every page"
    document.add_paragraph("A claim")._p.append(
        parse_xml(f"<w:r {nsdecls('w')}><w:footnoteReference w:id='2'/></w:r>")
    )
    data = saved(document)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        links = archive.read("word/_rels/document.xml.rels")
        types = archive.read("[Content_Types].xml")
    kind = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes"
    link = f'<Relationship Id="rId99" Type="{kind}" Target="footnotes.xml"/></Relationships>'
    notes = (
        f"<w:footnotes {nsdecls('w')}><w:footnote w:type='separator' w:id='0'><w:p><w:r><w:t>x"
        "</w:t></w:r></w:p></w:footnote><w:footnote w:id='2'><w:p><w:r><w:t>Its source."
        "</w:t></w:r></w:p></w:footnote></w:footnotes>"
    )
    part = (
        '<Override PartName="/word/footnotes.xml" ContentType="application/vnd.openxmlformats-'
        'officedocument.wordprocessingml.footnotes+xml"/></Types>'
    )
    changed = with_parts(
        data,
        {
            "word/_rels/document.xml.rels": links.replace(b"</Relationships>", link.encode()),
            "[Content_Types].xml": types.replace(b"</Types>", part.encode()),
            "word/footnotes.xml": notes.encode(),
        },
    )
    assert read(changed)["text"] == "A claim[^2]\n\n[^2]: Its source."


def test_an_outside_entity_is_not_read(tmp_path: Any) -> None:
    (tmp_path / "note.txt").write_text("from the disk")
    body = (
        f'<!DOCTYPE d [<!ENTITY e SYSTEM "file://{tmp_path}/note.txt">]>'
        f"<w:document {nsdecls('w')}><w:body><w:p><w:r><w:t>a&e;</w:t></w:r></w:p></w:body>"
        "</w:document>"
    )
    found = read(with_parts(saved(Document()), {"word/document.xml": body.encode()}))
    assert "disk" not in found["text"]


@pytest.mark.parametrize(
    ("parts", "reason"),
    [
        ({"word/vbaProject.bin": b"x"}, "macros"),
        ({"word/media/a.xml": b"0" * 5_000_000}, "expands to far more"),
    ],
)
def test_a_trap_is_refused(parts: dict[str, bytes], reason: str) -> None:
    with pytest.raises(Refused, match=reason):
        read(with_parts(saved(Document()), parts))


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"\xd0\xcf\x11\xe0" + "EncryptedPackage".encode("utf-16-le"), "locked with a password"),
        (b"\xd0\xcf\x11\xe0", "older Office file"),
    ],
)
def test_a_file_that_is_not_a_zip_says_why(data: bytes, reason: str) -> None:
    with pytest.raises(Refused, match=reason):
        read(data)


@pytest.mark.parametrize("limit", ["MAX_EXPANDED", "MAX_ENTRIES"])
def test_the_whole_of_what_it_unpacks_to_is_limited(
    limit: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(office, limit, 1)
    with pytest.raises(Refused, match="expands to far more"):
        read(saved(Document()))
