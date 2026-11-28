"""Фильтры профиля (раздел 4).

Фильтры объединяются по И, варианты внутри мультиселекта — по ИЛИ, незаполненный фильтр
не ограничивает выборку. Если поле вакансии неизвестно, она проходит с пометкой
«не указано»; в строгом режиме (strict) — не проходит.

profile.filters (JSON):
  keywords        list[str]   — ИЛИ; «+слово» обязательно; регистр и ё/е не важны
  search_in       "all"|"title" — где искать ключевые слова (по умолчанию all)
  exclude         list[str]   — любое совпадение в названии или описании → отброс
  grades          list[str]   — intern/junior/middle/senior/lead/head
  formats         list[str]   — remote/office/hybrid
  locations       list[str]   — города/страны; пусто = любая
  salary_min      float       — сравнение верхней границы вилки, помесячно, в currency
  currency        str         — USD/EUR/RUB/GEL (по умолчанию USD)
  show_no_salary  bool        — показывать вакансии без зарплаты (по умолчанию да)
  languages       list[str]   — ru/en/ka
  employment      list[str]   — full/part/project/internship/shift
  max_age_hours   int         — давность публикации
  since_date      "YYYY-MM-DD" — или «с даты» (в часовом поясе пользователя)
  sources         list[str]   — пусто = все включённые
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from jobbot.pipeline.dedup import normalize_company
from jobbot.pipeline.fx import monthly_in
from jobbot.pipeline.text import fold

DEFAULT_CURRENCY = "USD"


def parse_keywords(value: str | list[str] | None) -> list[str]:
    if not value:
        return []
    items = value.split(",") if isinstance(value, str) else value
    return [" ".join(item.split()) for item in items if item and item.strip()]


@lru_cache(maxsize=2048)
def _word_regex(phrase: str) -> re.Pattern:
    words = [re.escape(w) for w in fold(phrase).split()]
    return re.compile(r"(?<!\w)" + r"\s+".join(words) + r"(?!\w)")


def contains_phrase(text: str, phrase: str) -> bool:
    """text уже приведён через fold()."""
    return bool(_word_regex(phrase).search(text))


@dataclass(slots=True)
class KeywordFilter:
    any_of: list[str] = field(default_factory=list)
    required: list[str] = field(default_factory=list)

    @classmethod
    def from_keywords(cls, keywords: str | list[str] | None) -> "KeywordFilter":
        any_of, required = [], []
        for kw in parse_keywords(keywords):
            if kw.startswith("+"):
                word = kw[1:].strip()
                if word:
                    required.append(word)
            else:
                any_of.append(kw)
        return cls(any_of, required)

    @property
    def empty(self) -> bool:
        return not self.any_of and not self.required

    def matches(self, title: str | None, description: str | None) -> bool:
        if self.empty:
            return True
        text = fold(f"{title or ''}\n{description or ''}")
        if not all(contains_phrase(text, kw) for kw in self.required):
            return False
        return not self.any_of or any(contains_phrase(text, kw) for kw in self.any_of)


def has_excluded(words: list[str], title: str | None, description: str | None) -> bool:
    text = fold(f"{title or ''}\n{description or ''}")
    return any(contains_phrase(text, w) for w in parse_keywords(words))


# --- Локация ---------------------------------------------------------------

# Страна → как она пишется в вакансиях (включая города).
COUNTRY_ALIASES: dict[str, tuple[str, ...]] = {
    "грузия": ("грузия", "georgia", "საქართველო", "тбилиси", "tbilisi", "თბილისი",
               "батуми", "batumi", "ბათუმი", "кутаиси", "kutaisi"),
    "россия": ("россия", "russia", "рф", "russian federation", "москва", "moscow",
               "санкт-петербург", "петербург", "спб", "saint petersburg", "st. petersburg",
               "новосибирск", "екатеринбург", "казань"),
}
CITY_ALIASES: dict[str, tuple[str, ...]] = {
    "тбилиси": ("тбилиси", "tbilisi", "თბილისი"),
    "батуми": ("батуми", "batumi", "ბათუმი"),
}
CITY_COUNTRY = {"тбилиси": "грузия", "батуми": "грузия"}
# Регионы, в которые входит страна (для «Europe», «EMEA», «CIS» у удалёнки).
COUNTRY_REGIONS: dict[str, tuple[str, ...]] = {
    "грузия": ("europe", "emea", "европа", "cis", "снг", "caucasus", "кавказ"),
    "россия": ("europe", "emea", "европа", "cis", "снг"),
}
ANY_LOCATION = {"любая", "any", "anywhere"}
# «Без ограничений» в поле локации удалёнки
_WORLDWIDE = re.compile(
    r"(?<!\w)(?:worldwide|anywhere|global|globally|remote|любая страна|весь мир|"
    r"из любой страны|без ограничени\w*)(?!\w)"
)
# Явные ограничения по стране в тексте («US only», «must be based in the UK», «только РФ»).
# Слова — только страны/регионы, чтобы «remote only» не считалось ограничением.
_REGION_TOKENS = (
    r"us|usa|u\.s\.a?\.?|united states|america|north america|canada|uk|u\.k\.|united kingdom|"
    r"britain|ireland|eu|europe|emea|germany|france|spain|portugal|netherlands|poland|"
    r"india|latam|latin america|brazil|mexico|australia|new zealand|apac|asia|israel|"
    r"georgia|russia|ukraine|cis|turkey|armenia|kazakhstan"
)
_RU_TOKENS = r"рф|росси\w*|беларус\w*|казахстан\w*|грузи\w*|снг|евросоюз\w*|сша"
_RESTRICTION_PATTERNS = (
    re.compile(rf"(?<!\w)({_REGION_TOKENS})\s*-?\s*only(?!\w)"),
    re.compile(rf"(?<!\w)only\s+(?:in\s+|from\s+)?(?:the\s+)?({_REGION_TOKENS})(?!\w)"),
    re.compile(
        rf"(?:must|should|need to)\s+(?:be\s+)?(?:based|located|reside|residing|live|living)\s+"
        rf"in\s+(?:the\s+)?({_REGION_TOKENS})(?!\w)"
    ),
    re.compile(
        rf"(?<!\w)только\s+(?:для\s+)?(?:граждан\w*\s+|резидент\w*\s+|из\s+|в\s+)?({_RU_TOKENS})(?!\w)"
    ),
)


def _location_terms(loc: str) -> tuple[str, ...]:
    key = fold(loc).strip()
    return COUNTRY_ALIASES.get(key) or CITY_ALIASES.get(key) or (key,)


def candidate_countries(locations: list[str]) -> set[str]:
    """Страны кандидата — из выбранных локаций (Батуми → Грузия)."""
    result = set()
    for loc in locations:
        key = fold(loc).strip()
        if key in COUNTRY_ALIASES:
            result.add(key)
        elif key in CITY_COUNTRY:
            result.add(CITY_COUNTRY[key])
        else:
            for country, aliases in COUNTRY_ALIASES.items():
                if key in aliases:
                    result.add(country)
    return result


def _mentions(text: str, terms: tuple[str, ...]) -> bool:
    return any(contains_phrase(text, t) for t in terms)


def _country_allowed(region_text: str, countries: set[str]) -> bool:
    for country in countries:
        if _mentions(region_text, COUNTRY_ALIASES[country] + COUNTRY_REGIONS[country]):
            return True
    return False


def remote_restriction_ok(
    location: str | None, description: str | None, countries: set[str]
) -> bool | None:
    """Пускают ли кандидата из countries на эту удалёнку.

    True — ограничений нет или страна подходит; False — ограничение не пускает;
    None — страна кандидата не определена, проверить нельзя.
    """
    loc = fold(location)
    if loc and not _WORLDWIDE.search(loc):
        if not countries:
            return None
        if not _country_allowed(loc, countries):
            return False
    desc = fold(description)
    for rx in _RESTRICTION_PATTERNS:
        for m in rx.finditer(desc):
            if not countries:
                return None
            # окно вокруг совпадения: «Georgia and Armenia only» тоже пускает Грузию
            window = desc[max(0, m.start() - 60): m.end() + 60]
            if not _country_allowed(window, countries):
                return False
    return True


def location_ok(
    locations: list[str], work_format: str | None, location: str | None,
    description: str | None,
) -> bool | None:
    """True/False — решение; None — неизвестно (поле локации пустое)."""
    selected = [l for l in locations if fold(l).strip() not in ANY_LOCATION]
    if not selected:
        return True
    if work_format == "remote":
        return remote_restriction_ok(location, description, candidate_countries(selected))
    if not location:
        return None
    loc = fold(location)
    return any(_mentions(loc, _location_terms(l)) for l in selected)


# --- Итоговая проверка -----------------------------------------------------

@dataclass(slots=True)
class FilterContext:
    rates: dict[str, float] = field(default_factory=lambda: {"USD": 1.0})
    hidden_companies: set[str] = field(default_factory=set)
    hidden_fingerprints: set[str] = field(default_factory=set)  # «Скрыть» — и её дубли
    now: datetime | None = None  # UTC без tzinfo
    tz: str = "Asia/Tbilisi"


@dataclass(slots=True)
class MatchResult:
    ok: bool
    unknown: list[str] = field(default_factory=list)  # поля «не указано»
    salary_converted: float | None = None  # верхняя граница, помесячно, в валюте профиля
    reason: str | None = None


UNKNOWN_LABELS = {
    "grade": "грейд", "format": "формат", "location": "локация", "salary": "зарплата",
    "language": "язык", "employment": "занятость",
}


def _age_ok(filters: dict, published: datetime, ctx: FilterContext) -> bool:
    now = ctx.now or datetime.utcnow()
    hours = filters.get("max_age_hours")
    if hours and published < now - timedelta(hours=int(hours)):
        return False
    since = filters.get("since_date")
    if since:
        tz = ZoneInfo(ctx.tz)
        start = datetime.combine(date.fromisoformat(since), datetime.min.time(), tz)
        start_utc = start.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
        if published < start_utc:
            return False
    return True


def evaluate(
    filters: dict,
    vacancy,
    sources: list[str] | set[str],
    ctx: FilterContext,
    strict: bool = False,
) -> MatchResult:
    """vacancy — объект с полями модели Vacancy."""
    unknown: list[str] = []

    def unknown_field(name: str) -> bool:
        """Отметить неизвестное поле; True — вакансия всё ещё проходит."""
        unknown.append(UNKNOWN_LABELS[name])
        return not strict

    def fail(reason: str) -> MatchResult:
        return MatchResult(False, unknown, None, reason)

    title, description = vacancy.title, vacancy.description

    selected_sources = filters.get("sources") or []
    if selected_sources and not set(sources) & set(selected_sources):
        return fail("source")

    if vacancy.company and normalize_company(vacancy.company) in ctx.hidden_companies:
        return fail("hidden_company")
    if getattr(vacancy, "fingerprint", None) in ctx.hidden_fingerprints:
        return fail("hidden")

    search_text = description if filters.get("search_in", "all") != "title" else None
    if not KeywordFilter.from_keywords(filters.get("keywords")).matches(title, search_text):
        return fail("keywords")

    if has_excluded(filters.get("exclude") or [], title, description):
        return fail("exclude")

    published = vacancy.published_at or vacancy.first_seen_at
    if published is not None and not _age_ok(filters, published, ctx):
        return fail("age")

    for key, attr, label in (
        ("grades", "grade", "grade"),
        ("formats", "work_format", "format"),
        ("languages", "language", "language"),
        ("employment", "employment", "employment"),
    ):
        wanted = filters.get(key) or []
        if not wanted:
            continue
        value = getattr(vacancy, attr)
        if value is None:
            if not unknown_field(label):
                return fail(label)
        elif value not in wanted:
            return fail(label)

    loc = location_ok(filters.get("locations") or [], vacancy.work_format, vacancy.location,
                      description)
    if loc is False:
        return fail("location")
    if loc is None and not unknown_field("location"):
        return fail("location")

    converted = None
    salary_min = filters.get("salary_min")
    currency = filters.get("currency") or DEFAULT_CURRENCY
    upper = vacancy.salary_to if vacancy.salary_to is not None else vacancy.salary_from
    if upper is None:
        if not filters.get("show_no_salary", True):
            return fail("no_salary")
    else:
        converted = monthly_in(upper, vacancy.currency, vacancy.salary_period, currency, ctx.rates)
        if salary_min:
            if converted is None:  # валюта неизвестна или нет курса
                if not unknown_field("salary"):
                    return fail("salary")
            elif converted < float(salary_min):
                return fail("salary")

    return MatchResult(True, unknown, converted)


def profile_matches(filters: dict, title: str | None, description: str | None) -> bool:
    """Только ключевые слова — для совместимости и простых проверок."""
    return KeywordFilter.from_keywords(filters.get("keywords")).matches(title, description)
