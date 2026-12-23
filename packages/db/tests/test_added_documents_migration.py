"""The columns of documents added by hand come and go (#777)."""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect


def test_added_document_columns_upgrade_and_downgrade(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    engine = create_engine(url)
    names = {"title", "added_by", "index_state", "index_error"}

    def columns() -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns("world_document")}

    try:
        command.upgrade(cfg, "0111_added_documents")
        assert names <= columns()
        command.downgrade(cfg, "0118_world_vocabulary_import")
        assert not names & columns()
        command.upgrade(cfg, "0111_added_documents")
        assert names <= columns()
    finally:
        engine.dispose()
