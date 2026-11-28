"""Все фильтры раздела 4 через evaluate() и тест-кейсы TC-03, TC-04, TC-05, TC-11."""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from jobbot.pipeline.filters import (
    FilterContext,
    candidate_countries,
    evaluate,
    location_ok,
    remote_restriction_ok,
)

NOW = datetime(2026, 11, 27, 12, 0)
RATES = {"USD": 1.0, "RUB": 1 / 80, "EUR": 1.1, "GEL": 0.37}


def vac(**kw):
    base = dict(title="QA Engineer", description="", company="Acme", grade=None,
                work_format=None, employment=None, language=None, location=None,
                salary_from=None, salary_to=None, currency=None, salary_period=None,
                published_at=NOW - timedelta(hours=1), first_seen_at=NOW)
    return SimpleNamespace(**{**base, **kw})


def ev(filters, v, sources=("remoteok",), strict=False, **ctx):
    return evaluate(filters, v, set(sources), FilterContext(rates=RATES, now=NOW, **ctx),
                    strict=strict)


def test_empty_filters_pass():
    r = ev({}, vac())
    assert r.ok and r.unknown == []


# --- ключевые слова и исключения --------------------------------------------

def test_search_in_title_only():
    v = vac(title="Developer", description="Работа с QA-командой")
    assert ev({"keywords": ["qa"]}, v).ok
    assert not ev({"keywords": ["qa"], "search_in": "title"}, v).ok


def test_tc03_exclude_case_and_yo():
    v = vac(title="Стажер-тестировщик")
    r = ev({"exclude": ["стажёр"]}, v)
    assert not r.ok and r.reason == "exclude"


def test_exclude_in_description():
    assert not ev({"exclude": ["1С", "геймдев"]}, vac(description="Знание 1С")).ok
    assert ev({"exclude": ["геймдев"]}, vac(description="Финтех")).ok


# --- мультиселекты и неизвестные поля --------------------------------------

@pytest.mark.parametrize("key,attr,good,bad", [
    ("grades", "grade", "senior", "junior"),
    ("formats", "work_format", "remote", "office"),
    ("languages", "language", "en", "ru"),
    ("employment", "employment", "full", "part"),
])
def test_multiselect(key, attr, good, bad):
    filters = {key: [good, "lead" if key == "grades" else good]}
    assert ev(filters, vac(**{attr: good})).ok
    assert not ev(filters, vac(**{attr: bad})).ok
    unknown = ev(filters, vac())
    assert unknown.ok and len(unknown.unknown) == 1
    assert not ev(filters, vac(), strict=True).ok


def test_unknown_labels():
    r = ev({"grades": ["senior"], "formats": ["remote"]}, vac())
    assert r.unknown == ["грейд", "формат"]


# --- локация -----------------------------------------------------------------

def test_candidate_countries():
    assert candidate_countries(["Батуми", "Тбилиси"]) == {"грузия"}
    assert candidate_countries(["Россия", "Москва"]) == {"россия"}
    assert candidate_countries(["Berlin"]) == set()


def test_location_office():
    assert location_ok(["Батуми"], "office", "Batumi, Georgia", None) is True
    assert location_ok(["Батуми"], "office", "Тбилиси", None) is False
    assert location_ok(["Грузия"], "hybrid", "Tbilisi", None) is True
    assert location_ok(["Россия"], "office", "Москва", None) is True
    assert location_ok(["Berlin"], "office", "Berlin, Germany", None) is True
    assert location_ok(["Тбилиси"], "office", None, None) is None
    assert location_ok(["Любая"], "office", "Tokyo", None) is True
    assert location_ok([], "office", "Tokyo", None) is True


@pytest.mark.parametrize("location,description,countries,expected", [
    ("US Only", None, {"грузия"}, False),
    ("Worldwide", None, {"грузия"}, True),
    ("Europe", None, {"грузия"}, True),
    ("EMEA", None, {"россия"}, True),
    (None, "This is a remote only role", {"грузия"}, True),
    (None, "Candidates must be based in the US.", {"грузия"}, False),
    (None, "Работа только для граждан РФ", {"грузия"}, False),
    (None, "Работа только для граждан РФ", {"россия"}, True),
    (None, "Open to Georgia and Armenia only", {"грузия"}, True),
    ("US Only", None, set(), None),
    ("", "Remote anywhere", set(), True),
])
def test_remote_restriction(location, description, countries, expected):
    assert remote_restriction_ok(location, description, countries) is expected


def test_location_in_evaluate():
    f = {"locations": ["Батуми"]}
    assert not ev(f, vac(work_format="remote", location="US Only")).ok
    assert ev(f, vac(work_format="remote", location="Worldwide")).ok
    assert ev(f, vac(work_format="office", location="Batumi")).ok
    unknown = ev(f, vac(work_format="office"))
    assert unknown.ok and unknown.unknown == ["локация"]
    assert not ev(f, vac(work_format="office"), strict=True).ok


# --- зарплата ----------------------------------------------------------------

def test_tc04_salary_rub_vs_usd_by_rate():
    f = {"salary_min": 2500, "currency": "USD"}
    v = vac(salary_from=200000, currency="RUB", salary_period="month")
    r = ev(f, v)  # 200 000 / 80 = 2500 USD
    assert r.ok and r.salary_converted == pytest.approx(2500)
    assert not evaluate(f, v, set(), FilterContext(rates={**RATES, "RUB": 1 / 90}, now=NOW)).ok


def test_salary_upper_bound_and_periods():
    f = {"salary_min": 2500}
    assert ev(f, vac(salary_from=2000, salary_to=3000, currency="USD")).ok  # верхняя граница
    assert not ev(f, vac(salary_from=1000, salary_to=2000, currency="USD")).ok
    assert ev(f, vac(salary_from=36000, currency="USD", salary_period="year")).ok  # 3000/мес
    assert not ev(f, vac(salary_from=12, currency="USD", salary_period="hour")).ok  # 1920/мес
    assert ev(f, vac(salary_to=2500, currency="USD")).ok


def test_salary_other_currency_profile():
    f = {"salary_min": 7000, "currency": "GEL"}
    r = ev(f, vac(salary_to=3000, currency="USD"))  # 3000 / 0.37 ≈ 8108 GEL
    assert r.ok and r.salary_converted == pytest.approx(3000 / 0.37)


def test_tc05_no_salary_hidden():
    assert not ev({"show_no_salary": False}, vac()).ok
    assert ev({"show_no_salary": True}, vac()).ok
    assert ev({}, vac()).ok  # по умолчанию показывать


def test_salary_unknown_currency():
    f = {"salary_min": 1000}
    r = ev(f, vac(salary_to=5000, currency="JPY"))
    assert r.ok and r.unknown == ["зарплата"]
    assert not ev(f, vac(salary_to=5000, currency="JPY"), strict=True).ok


# --- давность, источники, скрытые компании -----------------------------------

def test_max_age():
    f = {"max_age_hours": 6}
    assert ev(f, vac(published_at=NOW - timedelta(hours=5))).ok
    assert not ev(f, vac(published_at=NOW - timedelta(hours=7))).ok
    assert ev(f, vac(published_at=None, first_seen_at=NOW - timedelta(hours=1))).ok


def test_since_date_in_user_timezone():
    f = {"since_date": "2026-11-27"}  # 27.11 00:00 Тбилиси = 26.11 20:00 UTC
    assert ev(f, vac(published_at=datetime(2026, 11, 26, 21, 0))).ok
    assert not ev(f, vac(published_at=datetime(2026, 11, 26, 19, 0))).ok


def test_sources_filter():
    f = {"sources": ["remotive"]}
    assert not ev(f, vac(), sources=["remoteok"]).ok
    assert ev(f, vac(), sources=["remoteok", "remotive"]).ok


def test_tc11_hidden_company():
    r = ev({}, vac(company="Acme, Inc."), hidden_companies={"acme"})
    assert not r.ok and r.reason == "hidden_company"
    assert ev({}, vac(company="Other"), hidden_companies={"acme"}).ok


def test_filters_combine_with_and():
    f = {"keywords": ["qa"], "formats": ["remote"], "salary_min": 1000}
    assert ev(f, vac(work_format="remote", salary_to=2000, currency="USD")).ok
    assert not ev(f, vac(title="Dev", work_format="remote", salary_to=2000, currency="USD")).ok
    assert not ev(f, vac(work_format="office", salary_to=2000, currency="USD")).ok
