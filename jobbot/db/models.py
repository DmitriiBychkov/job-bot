"""Модель данных (раздел 7 ТЗ). Все даты хранятся в UTC без tzinfo."""

from __future__ import annotations

from datetime import UTC, datetime, time

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    Time,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    timezone: Mapped[str] = mapped_column(String(64), default="Asia/Tbilisi")
    paused: Mapped[bool] = mapped_column(Boolean, default=False)
    history_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    export_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    history_retention_days: Mapped[int] = mapped_column(Integer, default=90)
    timezone_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)  # выбран при /start
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Profile(Base):
    __tablename__ = "profiles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    filters: Mapped[dict] = mapped_column(JSON, default=dict)
    interval_min: Mapped[int] = mapped_column(Integer, default=60)
    # «В заданное время»: ["09:00", "18:00"] в часовом поясе пользователя; тогда interval_min не используется
    schedule_times: Mapped[list | None] = mapped_column(JSON, nullable=True)
    delivery_mode: Mapped[str] = mapped_column(String(16), default="batch")  # batch / single
    quiet_from: Mapped[time | None] = mapped_column(Time, nullable=True)
    quiet_to: Mapped[time | None] = mapped_column(Time, nullable=True)
    quiet_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)  # defer / silent
    strict_unknown: Mapped[bool] = mapped_column(Boolean, default=False)
    last_delivered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Водяной знак: вакансии с id ≤ него профиль уже рассмотрел (отправил или отсеял).
    # None — профиль ещё ни разу не запускался.
    last_vacancy_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Профиль из config.yaml, не менявшийся в чате: при старте обновляется из файла.
    # После правки в чате — False, и файл его больше не перезаписывает.
    managed_by_config: Mapped[bool] = mapped_column(Boolean, default=False)


class Vacancy(Base):
    __tablename__ = "vacancies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), index=True)
    title: Mapped[str] = mapped_column(String(512))
    company: Mapped[str | None] = mapped_column(String(256), nullable=True)
    salary_from: Mapped[float | None] = mapped_column(Float, nullable=True)
    salary_to: Mapped[float | None] = mapped_column(Float, nullable=True)
    currency: Mapped[str | None] = mapped_column(String(8), nullable=True)
    salary_period: Mapped[str | None] = mapped_column(String(16), nullable=True)
    work_format: Mapped[str | None] = mapped_column(String(32), nullable=True)
    employment: Mapped[str | None] = mapped_column(String(32), nullable=True)
    grade: Mapped[str | None] = mapped_column(String(32), nullable=True)
    location: Mapped[str | None] = mapped_column(String(256), nullable=True)
    language: Mapped[str | None] = mapped_column(String(8), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class VacancyLink(Base):
    __tablename__ = "vacancy_links"
    __table_args__ = (UniqueConstraint("source", "external_id", name="uq_link_source_ext"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    vacancy_id: Mapped[int] = mapped_column(
        ForeignKey("vacancies.id", ondelete="CASCADE"), index=True
    )
    source: Mapped[str] = mapped_column(String(64), index=True)
    url: Mapped[str] = mapped_column(String(1024), index=True)
    external_id: Mapped[str | None] = mapped_column(String(256), nullable=True)


class Delivery(Base):
    __tablename__ = "deliveries"
    __table_args__ = (UniqueConstraint("profile_id", "vacancy_id", name="uq_delivery"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    profile_id: Mapped[int] = mapped_column(
        ForeignKey("profiles.id", ondelete="CASCADE"), index=True
    )
    vacancy_id: Mapped[int] = mapped_column(
        ForeignKey("vacancies.id", ondelete="CASCADE"), index=True
    )
    status: Mapped[str] = mapped_column(String(16), default="queued")  # queued/sent/hidden/favorite
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class HiddenCompany(Base):
    __tablename__ = "hidden_companies"
    __table_args__ = (UniqueConstraint("user_id", "company_normalized", name="uq_hidden_company"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    company_normalized: Mapped[str] = mapped_column(String(256))
    company: Mapped[str | None] = mapped_column(String(256), nullable=True)  # как в вакансии — для /hidden
    created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=utcnow)


class SourceState(Base):
    __tablename__ = "source_state"

    source: Mapped[str] = mapped_column(String(64), primary_key=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    last_alert_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Channel(Base):
    __tablename__ = "channels"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(128), unique=True)
    title: Mapped[str | None] = mapped_column(String(256), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class FxRate(Base):
    __tablename__ = "fx_rates"

    currency: Mapped[str] = mapped_column(String(8), primary_key=True)
    rate_to_usd: Mapped[float] = mapped_column(Float)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
