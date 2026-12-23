"""The switch and the mark of a reversal come and go (#767)."""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect


def test_auto_accept_upgrade_and_downgrade(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    engine = create_engine(url)

    def there() -> tuple[bool, bool]:
        found = inspect(engine)
        columns = {column["name"] for column in found.get_columns("world_proposal")}
        return found.has_table("world_auto_accept"), "reversed_at" in columns

    try:
        command.upgrade(cfg, "0127_world_auto_accept")
        assert there() == (True, True)
        command.downgrade(cfg, "-1")
        assert there() == (False, False)
        command.upgrade(cfg, "0127_world_auto_accept")
        assert there() == (True, True)
    finally:
        engine.dispose()
