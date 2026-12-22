"""The table of past passages comes and goes, and history begins at the upgrade (#781)."""

import uuid
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text


def test_past_passages_upgrade_and_downgrade(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    engine = create_engine(url)

    def there() -> tuple[bool, bool]:
        found = inspect(engine)
        return (
            found.has_table("retrieval_chunk_past"),
            "history_from" in {c["name"] for c in found.get_columns("knowledge_source")},
        )

    try:
        command.upgrade(cfg, "0113_past_passages")
        assert there() == (True, True)
        command.downgrade(cfg, "0104_external_run_delivery")
        assert there() == (False, False)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO knowledge_source (id, workspace_id, kind, name, uri, sync_mode, "
                    "config, created_at, updated_at) VALUES (:id, :id, 'repo', 'n', 'u', 'full', "
                    "'{}', '2020-01-01', '2020-01-01')"
                ),
                {"id": uuid.uuid4().hex},
            )
        command.upgrade(cfg, "0113_past_passages")
        assert there() == (True, True)
        with engine.connect() as conn:
            began = conn.scalar(text("SELECT history_from FROM knowledge_source"))
        assert str(began) > "2026"
    finally:
        engine.dispose()
