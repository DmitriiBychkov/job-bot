from alembic import command
from sqlalchemy import create_engine, inspect

from jobbot.db.session import alembic_config

EXPECTED_TABLES = {
    "users", "profiles", "vacancies", "vacancy_links", "deliveries",
    "hidden_companies", "source_state", "channels", "fx_rates",
}


def test_migrations_create_all_tables(db_url):
    engine = create_engine(db_url.replace("+aiosqlite", ""))
    tables = set(inspect(engine).get_table_names())
    engine.dispose()
    assert EXPECTED_TABLES <= tables
    assert "alembic_version" in tables


def test_models_match_migrations(db_url):
    # Падает, если модели изменены, а миграция не создана
    command.check(alembic_config(db_url))


def test_migrations_idempotent(db_url):
    from jobbot.db.session import run_migrations

    run_migrations(db_url)  # повторный запуск не ломается


def test_downgrade_and_upgrade(db_url):
    cfg = alembic_config(db_url)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
