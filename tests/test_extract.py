import pytest

from jobbot.pipeline.extract import (
    detect_employment,
    detect_grade,
    detect_language,
    detect_work_format,
    grade_from_years,
)
from jobbot.pipeline.normalize import normalize
from jobbot.sources.base import RawVacancy


@pytest.mark.parametrize("title,expected", [
    ("Senior QA Engineer", "senior"),
    ("Ведущий тестировщик", "senior"),
    ("Старший аналитик", "senior"),
    ("QA Team Lead", "lead"),
    ("Тимлид разработки", "lead"),
    ("Head of QA", "head"),
    ("Руководитель отдела тестирования", "head"),
    ("Junior Python Developer", "junior"),
    ("Младший специалист", "junior"),
    ("Middle Frontend", "middle"),
    ("Стажёр-аналитик", "intern"),
    ("QA Intern", "intern"),
    ("QA Engineer", None),
])
def test_grade_from_title(title, expected):
    assert detect_grade(title, None) == expected


@pytest.mark.parametrize("description,expected", [
    ("Требования: опыт от 3 лет в тестировании", "senior"),
    ("Опыт работы от 1 года", "middle"),
    ("опыт коммерческой разработки от 6 лет", "lead"),
    ("5+ years of experience with Python", "senior"),
    ("At least 2 years in QA", "middle"),
    ("Опыт не обязателен", None),
])
def test_grade_from_experience(description, expected):
    assert detect_grade("QA Engineer", description) == expected


def test_grade_from_years_boundaries():
    assert [grade_from_years(y) for y in (0, 0.5, 1, 2.9, 3, 5, 6, 10)] == [
        "junior", "junior", "middle", "middle", "senior", "senior", "lead", "lead"]


def test_title_grade_wins_over_experience():
    assert detect_grade("Junior QA", "опыт от 5 лет") == "junior"


@pytest.mark.parametrize("texts,expected", [
    (("QA (remote)",), "remote"),
    (("Тестировщик", None, "Работа удалённо из любой точки"), "remote"),
    (("Тестировщик", "Тбилиси", "Гибридный формат: 2 дня в офисе"), "hybrid"),
    (("Тестировщик", "Москва", "Работа в офисе на Тверской"), "office"),
    (("QA", None, "Fully on-site role"), "office"),
    (("QA", None, None), None),
])
def test_work_format(texts, expected):
    assert detect_work_format(*texts) == expected


@pytest.mark.parametrize("description,expected", [
    ("Full-time position", "full"),
    ("Полная занятость, полный день", "full"),
    ("Part-time, 20 h/week", "part"),
    ("Частичная занятость", "part"),
    ("Freelance project", "project"),
    ("Проектная работа на 3 месяца", "project"),
    ("Оплачиваемая стажировка", "internship"),
    ("Вахтовый метод 30/30", "shift"),
    ("Интересные задачи", None),
])
def test_employment(description, expected):
    assert detect_employment("Вакансия", description) == expected


@pytest.mark.parametrize("title,description,expected", [
    ("Тестировщик", "Ищем тестировщика в команду, опыт с Selenium и Python", "ru"),
    ("QA Engineer", "We are looking for a QA engineer to join our team", "en"),
    ("ტესტერი", "ვეძებთ ტესტერს ჩვენს გუნდში", "ka"),
    ("", "", None),
])
def test_language(title, description, expected):
    assert detect_language(title, description) == expected


def test_normalize_fills_detected_fields():
    n = normalize(RawVacancy(source="x", url="https://x/1", title="Senior тестировщик",
                             description="Удалённо, полная занятость. Ищем в команду."))
    assert (n.grade, n.work_format, n.employment, n.language) == ("senior", "remote", "full", "ru")


def test_normalize_source_fields_win():
    n = normalize(RawVacancy(source="x", url="https://x/1", title="Senior QA",
                             grade="lead", work_format="office", employment="part"))
    assert (n.grade, n.work_format, n.employment) == ("lead", "office", "part")


@pytest.mark.parametrize("description,expected", [
    ("Lead contract negotiations with enterprise clients", None),
    ("Manage vendor/contractor relationships", None),
    ("This is a remote, flexible freelance engagement", "project"),
    ("Job type: Contract - USA", "project"),
    ("Employment type: freelance / independent contract", "project"),
    ("Hired on a contract basis for 6 months", "project"),
])
def test_employment_contract_false_positives(description, expected):
    assert detect_employment("Manager", description) == expected
