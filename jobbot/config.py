"""Конфигурация: секреты из .env (pydantic-settings) + настройки из config.yaml."""

from __future__ import annotations

from datetime import date, time
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
LOGS_DIR = ROOT_DIR / "logs"


class Settings(BaseSettings):
    """Секреты и параметры окружения (.env / переменные окружения)."""

    model_config = SettingsConfigDict(
        env_file=ROOT_DIR / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    bot_token: SecretStr | None = None
    allowed_user_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)
    database_url: str | None = None
    config_path: Path = ROOT_DIR / "config.yaml"
    tg_api_id: int | None = None
    tg_api_hash: SecretStr | None = None
    superjob_api_key: SecretStr | None = None

    @field_validator("allowed_user_ids", mode="before")
    @classmethod
    def _split_ids(cls, value: object) -> object:
        if isinstance(value, str):
            return [int(part) for part in value.replace(";", ",").split(",") if part.strip()]
        if isinstance(value, int):
            return [value]
        return value

    @field_validator("bot_token", "database_url", "tg_api_id", "tg_api_hash", "superjob_api_key",
                     mode="before")
    @classmethod
    def _empty_to_none(cls, value: object) -> object:
        return None if value == "" else value

    @property
    def db_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite+aiosqlite:///{(DATA_DIR / 'jobbot.db').as_posix()}"


class LoggingConfig(BaseModel):
    level: str = "INFO"


class DefaultsConfig(BaseModel):
    timezone: str = "Asia/Tbilisi"
    catchup_max_hours: int = 72
    history_retention_days: int = 90
    vacancy_retention_days: int = 90
    fingerprint_retention_days: int = 180
    dedup_window_days: int = 30


class SourceConfig(BaseModel):
    title: str | None = None
    enabled: bool = True
    min_interval_min: int = 15
    rate_limit_per_min: int = 30
    # Запас назад от последнего опроса, ч: если источник публикует вакансии с задержкой,
    # запоздавшие не теряются (повторы отсекает дедупликация). Не глубже catchup_max_hours.
    lag_hours: int = 0


INTERVALS_MIN = (15, 30, 60, 180, 360, 720, 1440)


Grade = Literal["intern", "junior", "middle", "senior", "lead", "head"]
WorkFormat = Literal["remote", "office", "hybrid"]
Language = Literal["ru", "en", "ka"]
Employment = Literal["full", "part", "project", "internship", "shift"]
Currency = Literal["USD", "EUR", "RUB", "GEL"]


def _as_list(value: object) -> object:
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return value


class ProfileConfig(BaseModel):
    """Профиль поиска из config.yaml — те же поля, что задаёт мастер в чате (раздел 4)."""

    name: str
    user_id: int | None = None  # Telegram ID владельца; по умолчанию первый из ALLOWED_USER_IDS
    enabled: bool = True
    keywords: list[str] = Field(default_factory=list)
    search_in: Literal["all", "title"] = "all"
    exclude: list[str] = Field(default_factory=list)
    grades: list[Grade] = Field(default_factory=list)
    formats: list[WorkFormat] = Field(default_factory=list)
    locations: list[str] = Field(default_factory=list)
    salary_min: float | None = None
    currency: Currency = "USD"
    show_no_salary: bool = True
    languages: list[Language] = Field(default_factory=list)
    employment: list[Employment] = Field(default_factory=list)
    max_age_hours: Literal[1, 6, 24, 72, 168] | None = None
    since_date: date | None = None
    sources: list[str] = Field(default_factory=list)
    strict_unknown: bool = False
    interval_min: int = 60
    schedule_times: list[time] = Field(default_factory=list)  # «в заданное время», вместо interval_min
    delivery_mode: Literal["batch", "single"] = "batch"
    quiet_from: time | None = None
    quiet_to: time | None = None
    quiet_mode: Literal["defer", "silent"] = "defer"

    _split = field_validator(
        "keywords", "exclude", "grades", "formats", "locations", "languages", "employment",
        "sources", "schedule_times", mode="before",
    )(_as_list)

    @field_validator("interval_min")
    @classmethod
    def _check_interval(cls, value: int) -> int:
        if value not in INTERVALS_MIN:
            raise ValueError(f"interval_min должен быть одним из {INTERVALS_MIN}")
        return value

    def filters(self) -> dict:
        data = {
            "keywords": self.keywords, "search_in": self.search_in, "exclude": self.exclude,
            "grades": self.grades, "formats": self.formats, "locations": self.locations,
            "salary_min": self.salary_min, "currency": self.currency,
            "show_no_salary": self.show_no_salary, "languages": self.languages,
            "employment": self.employment, "max_age_hours": self.max_age_hours,
            "since_date": self.since_date.isoformat() if self.since_date else None,
            "sources": self.sources,
        }
        return {k: v for k, v in data.items() if v not in (None, [], "")}


class TelegramRulesConfig(BaseModel):
    """Признаки «это вакансия» для постов из каналов (раздел 7). Слово совпадает по началу:
    «вакансия» найдёт и «вакансии». Регистр и ё/е не важны."""

    vacancy_markers: list[str] = Field(default_factory=lambda: [
        "#вакансия", "#vacancy", "#job", "вакансия", "ищем", "требуется", "обязанности",
        "требования", "зарплата", "вилка", "responsibilities",
    ])
    ad_stopwords: list[str] = Field(default_factory=lambda: [
        "курс", "промокод", "#реклама", "erid",
    ])
    join_pause_sec: float = 10  # пауза между подписками на каналы — не вступать массово
    default_currency: str = "RUB"  # сумма без валюты в посте на русском («зп 100-200к»)


class LLMConfig(BaseModel):
    enabled: bool = False


class AppConfig(BaseModel):
    """Содержимое config.yaml."""

    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    defaults: DefaultsConfig = Field(default_factory=DefaultsConfig)
    sources: dict[str, SourceConfig] = Field(default_factory=dict)
    channels: list[str] = Field(default_factory=list)
    telegram: TelegramRulesConfig = Field(default_factory=TelegramRulesConfig)
    profiles: list[ProfileConfig] = Field(default_factory=list)
    llm: LLMConfig = Field(default_factory=LLMConfig)

    def enabled_sources(self) -> dict[str, SourceConfig]:
        return {name: src for name, src in self.sources.items() if src.enabled}


def load_app_config(path: Path) -> AppConfig:
    """Читает config.yaml; если файла нет — берёт config.example.yaml."""
    if not path.exists():
        example = ROOT_DIR / "config.example.yaml"
        if not example.exists():
            return AppConfig()
        path = example
    with path.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    return AppConfig.model_validate(data)


@lru_cache
def get_settings() -> Settings:
    return Settings()
