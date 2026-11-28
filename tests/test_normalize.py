from datetime import datetime, timedelta, timezone

from jobbot.pipeline.normalize import normalize
from jobbot.pipeline.text import fold, html_to_text
from jobbot.sources.base import RawVacancy


def raw(**kw) -> RawVacancy:
    base = dict(source="remoteok", url="https://Example.com/job/1/", title="QA Engineer")
    return RawVacancy(**{**base, **kw})


def test_html_to_text():
    html = "<p>Hello&nbsp;<b>world</b></p><ul><li>one</li><li>two &amp; three</li></ul>"
    assert html_to_text(html) == "Hello world\n\none\n\ntwo & three"
    assert html_to_text("") is None
    assert html_to_text("plain &amp; text") == "plain & text"
    assert html_to_text("<p> </p>") is None


def test_fold():
    assert fold("Стажёр QA") == "стажер qa"
    assert fold(None) == ""


def test_normalize_basic():
    n = normalize(raw(company="  Acme   Corp ", description="<p>Test</p>", location=" "))
    assert n.url == "https://example.com/job/1"
    assert n.company == "Acme Corp"
    assert n.description == "Test"
    assert n.location is None
    assert len(n.fingerprint) == 64


def test_normalize_requires_title_and_url():
    assert normalize(raw(title="  ")) is None
    assert normalize(raw(url="")) is None


def test_normalize_salary():
    n = normalize(raw(salary_from=5000, salary_to=3000, currency="usd", salary_period="month"))
    assert (n.salary_from, n.salary_to, n.currency, n.salary_period) == (3000, 5000, "USD", "month")
    n = normalize(raw(currency="usd", salary_period="month"))  # без суммы — без валюты
    assert n.currency is None and n.salary_period is None
    n = normalize(raw(salary_from=1, salary_period="week"))
    assert n.salary_period is None


def test_normalize_dates_to_utc_naive():
    tz = timezone(timedelta(hours=4))
    n = normalize(raw(published_at=datetime(2026, 11, 27, 14, 0, tzinfo=tz)))
    assert n.published_at == datetime(2026, 11, 27, 10, 0)
    assert n.published_at.tzinfo is None


def test_normalize_work_format_and_extra_urls():
    n = normalize(raw(work_format="space", extra_urls=[
        "https://example.com/job/1", "https://other.com/a?utm_source=tg", "https://other.com/a",
    ]))
    assert n.work_format is None
    assert n.extra_urls == ["https://other.com/a"]
