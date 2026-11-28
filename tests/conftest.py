from __future__ import annotations

from pathlib import Path

import pytest

from jobbot.config import ROOT_DIR, load_app_config
from jobbot.db.session import create_engine, create_sessionmaker, run_migrations


@pytest.fixture
def db_url(tmp_path: Path) -> str:
    url = f"sqlite+aiosqlite:///{(tmp_path / 'test.db').as_posix()}"
    run_migrations(url)  # синхронно, до запуска event loop теста
    return url


@pytest.fixture
async def sessionmaker(db_url: str):
    engine = create_engine(db_url)
    yield create_sessionmaker(engine)
    await engine.dispose()


@pytest.fixture
def app_config():
    return load_app_config(ROOT_DIR / "config.example.yaml")
