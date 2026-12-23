"""Everything a workspace holds, as NDJSON, without its secrets (#949).

One line per row (``{"table": ..., "row": {...}}``) and per spec file (``{"file": ...,
"text": ...}``), after a header line and before an ``{"end": true}`` line: a file without
the last line is incomplete.

No secret is exported: the columns in :data:`SECRET_COLUMNS` and every binary column are
left out, and any other text goes through the shared redaction, since a person may have
pasted a credential into a task or a tool may have printed one.
"""

from __future__ import annotations

import enum
import json
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, LargeBinary, Table, select

from scf_api.observability.redaction import redact_mapping, redact_text
from scf_contracts.redaction import redact_secrets
from scf_db.models import Workspace
from scf_db.workspace_tables import owned_by, owned_tables

__all__ = [
    "DERIVED_COLUMNS",
    "FORMAT",
    "PRIVATE_TABLES",
    "SECRET_COLUMNS",
    "exported_columns",
    "iter_export",
]

FORMAT = "scf-workspace-export/1"

#: Columns that are, identify or verify a credential.
SECRET_COLUMNS = {
    "api_key": {"encrypted_secret", "key_prefix"},
    "device_authorization": {"device_code_hash", "user_code_hash", "user_code_selector"},
    "external_run": {"token_sha256"},
    "oidc_configuration": {"client_secret_encrypted", "client_secret_ref"},
    "platform_api_key": {"key_hash", "key_id", "key_prefix"},
    "pm_connection": {"credential_ref", "webhook_secret_ref"},
    "scim_token": {"token_hash", "token_prefix"},
    "secret": {"ciphertext", "key_prefix", "secret_metadata"},
    "sign_in_link": {"token_hash"},
    "sso_configuration": {"sp_private_key_encrypted"},
    "world_database": {"secret_ref"},
}
#: Large columns that indexing builds from the row's own text.
DERIVED_COLUMNS = {
    "retrieval_chunk": {"embedding", "tsv"},
    "retrieval_chunk_past": {"embedding", "tsv"},
    "world_entity_vector": {"embedding"},
}
#: A chat is only for the person who had it (#774), so an admin does not get it either, nor
#: what it asked a database (#786): with the audit log, that would say who asked.
PRIVATE_TABLES = frozenset({"world_conversation", "world_database_question", "world_message"})


def exported_columns(table: Table) -> list[Any]:
    if table.name in PRIVATE_TABLES:
        return []
    left_out = SECRET_COLUMNS.get(table.name, set()) | DERIVED_COLUMNS.get(table.name, set())
    return [
        c for c in table.columns if c.name not in left_out and not isinstance(c.type, LargeBinary)
    ]


def _plain(value: Any) -> Any:
    """``value`` as JSON holds it, with the secrets in its text masked."""
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, str):
        return redact_text(redact_secrets(value))
    if isinstance(value, dict):
        # The key says a value is secret; a number under such a key is a count of tokens.
        return {
            _plain(str(k)): v
            if v is None or isinstance(v, bool | int | float)
            else _plain(redact_mapping({k: v})[k])
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, uuid.UUID | Decimal):
        return str(value)
    return value


def _line(record: dict[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"


def _spec_files(root: Path) -> Iterator[dict[str, Any]]:
    """The workspace's spec files, which are the source of its ``spec_document`` rows."""
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        yield {"file": f"specs/{path.relative_to(root)}", "text": _plain(text)}


def iter_export(engine: Engine, workspace_id: uuid.UUID, spec_root: Path) -> Iterator[str]:
    """The export's lines. The rows are one snapshot: writes meanwhile are not in it."""
    snapshot: Engine = engine
    if engine.dialect.name == "postgresql":
        snapshot = engine.execution_options(isolation_level="REPEATABLE READ")
    tables = owned_tables()
    rows = files = 0
    with snapshot.connect() as connection:
        workspace = connection.execute(
            select(Workspace.name, Workspace.slug, Workspace.settings, Workspace.created_at).where(
                Workspace.id == workspace_id
            )
        ).one()
        yield _line(
            {
                "format": FORMAT,
                "exported_at": datetime.now(UTC).isoformat(),
                "workspace": {"id": str(workspace_id), **_plain(dict(workspace._mapping))},
                "tables": [table.name for table in tables],
                "left_out": {
                    table.name: sorted(set(table.c.keys()) - {c.name for c in columns})
                    for table in tables
                    if len(columns := exported_columns(table)) < len(table.c)
                },
            }
        )
        for table in tables:
            if table.name in PRIVATE_TABLES:
                continue
            query = (
                select(*exported_columns(table))
                .where(owned_by(table, workspace_id))
                .order_by(table.c.id)
            )
            result = connection.execution_options(yield_per=500).execute(query)
            for row in result:
                rows += 1
                values = {k: _plain(v) for k, v in row._mapping.items()}
                yield _line({"table": table.name, "row": values})
    for record in _spec_files(spec_root / str(workspace_id)):
        files += 1
        yield _line(record)
    yield _line({"end": True, "rows": rows, "files": files})
