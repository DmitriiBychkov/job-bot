import pytest

from jobbot.pipeline.filters import KeywordFilter, parse_keywords, profile_matches


def kf(s: str) -> KeywordFilter:
    return KeywordFilter.from_keywords(s)


def test_parse_keywords():
    assert parse_keywords("qa, тестировщик ,  test   engineer,") == ["qa", "тестировщик", "test engineer"]
    assert parse_keywords(["qa", " "]) == ["qa"]
    assert parse_keywords(None) == []


def test_tc01_qa_lead_passes():
    assert kf("qa").matches("QA Lead", None)


def test_tc02_word_boundary():
    assert not kf("qa").matches("Aquarium keeper", "We love aquarium fish")


@pytest.mark.parametrize("keyword,text", [
    ("стажёр", "Стажер-тестировщик"),
    ("стажер", "СТАЖЁР"),
    ("тестировщик", "Ведущий ТЕСТИРОВЩИК"),
])
def test_case_and_yo_insensitive(keyword, text):
    assert kf(keyword).matches(text, None)


def test_any_of():
    f = kf("qa, тестировщик, test engineer")
    assert f.matches("Senior Test Engineer", None)
    assert f.matches("Backend dev", "ищем тестировщика? нет, тестировщик нужен")
    assert not f.matches("Backend developer", "Python, Django")


def test_phrase_spans_whitespace():
    assert kf("test engineer").matches("Test\nEngineer", None)
    assert not kf("test engineer").matches("Test automation engineer", None)


def test_required_plus():
    f = kf("qa, тестировщик, +remote")
    assert f.matches("QA Engineer", "Fully remote")
    assert not f.matches("QA Engineer", "Office in Tbilisi")
    only_required = kf("+python")
    assert only_required.matches("Dev", "Python 3")
    assert not only_required.matches("Dev", "Go")


def test_searches_description():
    assert kf("qa").matches("Engineer", "Join our QA team")


def test_empty_filter_passes_all():
    assert kf("").matches("Anything", None)
    assert kf("+").empty
    assert profile_matches({}, "x", None)


def test_special_characters():
    assert kf("c++").matches("C++ developer", None)
    assert kf("1с").matches("Программист 1С", None)
