"""The table of uploaded files comes and goes (#784)."""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect


def test_upload_table_upgrade_and_downgrade(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    engine = create_engine(url)

    def there() -> bool:
        return inspect(engine).has_table("knowledge_upload")

    try:
        command.upgrade(cfg, "0121_knowledge_upload")
        assert there()
        command.downgrade(cfg, "0111_added_documents")
        assert not there()
        command.upgrade(cfg, "0121_knowledge_upload")
        assert there()
    finally:
        engine.dispose()
