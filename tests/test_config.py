from pathlib import Path

from jobbot.config import ROOT_DIR, Settings, load_app_config


def make_settings(**env) -> Settings:
    return Settings(_env_file=None, **env)


def test_allowed_ids_comma_separated(monkeypatch):
    monkeypatch.setenv("ALLOWED_USER_IDS", "111, 222,333")
    assert make_settings().allowed_user_ids == [111, 222, 333]


def test_allowed_ids_empty(monkeypatch):
    monkeypatch.setenv("ALLOWED_USER_IDS", "")
    assert make_settings().allowed_user_ids == []


def test_default_db_url_is_sqlite_in_data(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    url = make_settings().db_url
    assert url.startswith("sqlite+aiosqlite:///")
    assert url.endswith("data/jobbot.db")


def test_database_url_override(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@h/db")
    assert make_settings().db_url == "postgresql+asyncpg://u:p@h/db"


def test_empty_optional_values_are_none(monkeypatch):
    monkeypatch.setenv("TG_API_ID", "")
    monkeypatch.setenv("DATABASE_URL", "")
    s = make_settings()
    assert s.tg_api_id is None
    assert s.database_url is None


def test_example_config_loads():
    cfg = load_app_config(ROOT_DIR / "config.example.yaml")
    assert cfg.defaults.timezone == "Asia/Tbilisi"
    assert cfg.defaults.catchup_max_hours == 72
    assert cfg.llm.enabled is False
    assert {
        "remoteok", "remotive", "weworkremotely", "habr_career",
        "superjob", "jobs_ge", "hr_ge", "telegram",
    } == set(cfg.sources)
    assert "promopoisk" in cfg.channels


def test_missing_config_falls_back_to_example(tmp_path: Path):
    cfg = load_app_config(tmp_path / "nope.yaml")
    assert "remoteok" in cfg.sources


def test_enabled_sources(tmp_path: Path):
    path = tmp_path / "c.yaml"
    path.write_text(
        "sources:\n  a: {enabled: true}\n  b: {enabled: false}\n", encoding="utf-8"
    )
    assert list(load_app_config(path).enabled_sources()) == ["a"]


def test_empty_bot_token_is_none(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "")
    assert make_settings().bot_token is None
