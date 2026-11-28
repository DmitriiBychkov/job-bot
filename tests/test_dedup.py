from datetime import datetime, timedelta

from sqlalchemy import func, select

from jobbot.db.models import Vacancy, VacancyLink
from jobbot.pipeline.dedup import (
    fingerprint,
    normalize_company,
    normalize_title,
    normalize_url,
    save_new,
)
from jobbot.pipeline.normalize import normalize
from jobbot.sources.base import RawVacancy

NOW = datetime(2026, 11, 27, 12, 0)


def item(source="remoteok", url="https://remoteok.com/j/1", ext="1", title="QA Engineer",
         company="Acme Inc."):
    return normalize(RawVacancy(source=source, url=url, external_id=ext, title=title,
                                company=company))


def test_normalize_company():
    assert normalize_company("ООО «Ромашка»") == "ромашка"
    assert normalize_company("Acme, Inc.") == "acme"
    assert normalize_company("Acme LLC") == "acme"
    assert normalize_company(None) == ""


def test_normalize_title():
    assert normalize_title("QA Engineer (Senior)") == "qa engineer"
    assert normalize_title("Тестировщик [Ведущий]") == "тестировщик"
    assert normalize_title("QA Engineer (Java)") == "qa engineer java"
    assert normalize_title("Ёлочный QA!") == "елочный qa"


def test_fingerprint_cross_source():
    assert fingerprint("Acme Inc.", "QA Engineer (Senior)") == fingerprint("acme", "qa engineer")
    assert fingerprint("Acme", "QA") != fingerprint("Other", "QA")


def test_normalize_url():
    assert normalize_url("HTTPS://Site.COM/a/b/?utm_source=x&id=5#top") == "https://site.com/a/b?id=5"


async def test_exact_duplicate_skipped(sessionmaker):
    async with sessionmaker() as s:
        assert len(await save_new(s, [item()], now=NOW)) == 1
        assert await save_new(s, [item()], now=NOW) == []  # та же (source, external_id)
        assert await save_new(s, [item(ext="2")], now=NOW) == []  # тот же URL
        await s.commit()
        assert await s.scalar(select(func.count()).select_from(Vacancy)) == 1


async def test_tc06_cross_source_adds_link(sessionmaker):
    async with sessionmaker() as s:
        first = await save_new(s, [item()], now=NOW)
        dup = item(source="telegram", url="https://t.me/chan/5", ext="chan/5",
                   title="QA Engineer (Senior)", company="ACME")
        assert await save_new(s, [dup], now=NOW + timedelta(hours=1)) == []
        await s.commit()
        links = (await s.execute(select(VacancyLink).order_by(VacancyLink.id))).scalars().all()
    assert [l.source for l in links] == ["remoteok", "telegram"]
    assert {l.vacancy_id for l in links} == {first[0].id}


async def test_fingerprint_outside_window_is_new(sessionmaker):
    async with sessionmaker() as s:
        await save_new(s, [item()], now=NOW - timedelta(days=31))
        again = item(url="https://remoteok.com/j/2", ext="2")
        assert len(await save_new(s, [again], window_days=30, now=NOW)) == 1


async def test_extra_urls_saved(sessionmaker):
    n = item()
    n.extra_urls = ["https://acme.com/careers/1"]
    async with sessionmaker() as s:
        await save_new(s, [n], now=NOW)
        await s.commit()
        urls = (await s.execute(select(VacancyLink.url))).scalars().all()
    assert sorted(urls) == ["https://acme.com/careers/1", "https://remoteok.com/j/1"]
