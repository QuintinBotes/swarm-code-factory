"""Reads a vocabulary file (Turtle, RDF/XML, JSON-LD) into kinds and relations (#787)."""

from __future__ import annotations

from typing import Any

from scf_reader.kinds import Refused
from scf_world.ledger import WorldValidationError
from scf_world.vocabulary_file import FileFormat, read_vocabulary


def _read(data: bytes, format: FileFormat) -> dict[str, Any]:
    try:
        return read_vocabulary(data, format).model_dump(mode="json")
    except WorldValidationError as exc:
        raise Refused(str(exc)) from exc


def turtle(data: bytes) -> dict[str, Any]:
    return _read(data, "turtle")


def xml(data: bytes) -> dict[str, Any]:
    return _read(data, "xml")


def json_ld(data: bytes) -> dict[str, Any]:
    return _read(data, "json-ld")
