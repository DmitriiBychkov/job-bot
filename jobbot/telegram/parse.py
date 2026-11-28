"""Разбор поста из Telegram-канала в RawVacancy (раздел 7).

- Вакансия — если есть маркер (#вакансия, «ищем», «требования»…) и нет стоп-слов рекламы.
- Название — выделенный жирным текст в начале поста или первая содержательная строка.
- Зарплата — из строки с валютой или словом «зарплата/вилка/оклад/salary».
- Формат, грейд, занятость, язык определяет общая нормализация по тексту.
- Ссылка — на пост t.me/<канал>/<id>, внешние ссылки поста — дополнительные.
- Дайджест из нескольких вакансий — одна запись, фильтр применяется ко всему тексту.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from html import escape

from jobbot.config import TelegramRulesConfig
from jobbot.pipeline.salary_text import detect_currency, infer_period, parse_salary_text
from jobbot.pipeline.text import fold
from jobbot.sources.base import RawVacancy

SOURCE = "telegram"
TITLE_MAX = 200


@dataclass(slots=True)
class Post:
    """Пост канала в виде, не зависящем от Telethon."""

    channel: str  # username без @
    message_id: int
    date: datetime | None
    text: str
    bold: list[str] = field(default_factory=list)  # фрагменты, выделенные жирным
    urls: list[str] = field(default_factory=list)  # ссылки из текста, разметки и кнопок


def post_url(channel: str, message_id: int) -> str:
    return f"https://t.me/{channel}/{message_id}"


_RU_ENDING_RE = re.compile(r"(?<=[а-я]{4})[аеиоуыэюяйь]$")


def _stem(term: str) -> str:
    """«вакансия» → «ваканси»: чтобы находились и «вакансии», «вакансий», «зарплаты»."""
    return term if term.startswith("#") else _RU_ENDING_RE.sub("", term)


def _term_re(terms: list[str]) -> re.Pattern | None:
    """Совпадение по началу слова без учёта окончания: «вакансия» найдёт «вакансии»,
    но не «привакансия»."""
    parts = []
    for term in terms:
        t = _stem(fold(term).strip())
        if not t:
            continue
        parts.append((r"(?<![\w#])" if t.startswith("#") else r"(?<!\w)") + re.escape(t))
    return re.compile("|".join(parts)) if parts else None


class VacancyRules:
    def __init__(self, cfg: TelegramRulesConfig) -> None:
        self.markers = _term_re(cfg.vacancy_markers)
        self.stopwords = _term_re(cfg.ad_stopwords)
        self.default_currency = cfg.default_currency

    def is_vacancy(self, text: str | None) -> bool:
        t = fold(text)
        if not t.strip():
            return False
        if self.stopwords is not None and self.stopwords.search(t):
            return False
        return bool(self.markers is not None and self.markers.search(t))


_CYRILLIC_RE = re.compile(r"[а-яё]", re.IGNORECASE)
_HASHTAG_RE = re.compile(r"#[\w-]+")
_LEADING_JUNK_RE = re.compile(r"^[\W_]+", re.UNICODE)
_TRAILING_JUNK_RE = re.compile(r"[\s:–—\-|•·,.!]+$")
_TITLE_PREFIX_RE = re.compile(
    r"^(?:вакансия|vacancy|job|position|позиция|должность|ищем|требуется|hiring)\s*[:—–\-]?\s*",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://\S+|t\.me/\S+", re.IGNORECASE)
_FIELD_RE = {
    "company": re.compile(
        r"^[\W_]*(?:компания|company|работодатель|employer)\s*[:—–\-]\s*(.+)$", re.IGNORECASE),
    "location": re.compile(
        r"^[\W_]*(?:город|локация|location|местоположение|место работы|офис)\s*[:—–\-]\s*(.+)$",
        re.IGNORECASE),
}
_SALARY_WORDS_RE = re.compile(
    r"(?<!\w)(?:зарплат|з/п|зп(?!\w)|вилк|оклад|доход|компенсаци|salary|compensation|ставк)",
)


_NUMBERING_RE = re.compile(r"^\d{1,2}[.)]\s+")
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s")
_TITLE_COMPANY_RES = (
    re.compile(r"^(?P<title>.+?)\s+\|\s+(?P<company>.+)$"),  # «Аналитик | VK»
    re.compile(r"^(?P<title>.+?)\s+в\s+(?P<company>[A-ZА-ЯЁ0-9«\"'].+)$"),  # «QA в Яндекс»
)
_COMPANY_SEEKS_RE = re.compile(  # «LIVSKY ищет менеджера», «Издательство «Эксмо» ищет»
    r"^(?P<company>[A-ZА-ЯЁ«\"][^\s]*(?:\s+[A-ZА-ЯЁ«\"][^\s]*){0,3})\s+ищ(?:ет|ут)\s+"
)
_TRAILING_PAREN_RE = re.compile(r"\s*\([^()]*\)$")
LONG_LINE = 120


def _clean_title(line: str) -> str:
    line = _URL_RE.sub(" ", line)
    line = _HASHTAG_RE.sub(" ", line)
    line = _LEADING_JUNK_RE.sub("", line.strip())
    line = _NUMBERING_RE.sub("", line)  # дайджест: «1. SMM-лид в Litetouch»
    line = _TITLE_PREFIX_RE.sub("", line)
    line = _TRAILING_JUNK_RE.sub("", " ".join(line.split()))
    if len(line) > LONG_LINE:  # первая строка — целый абзац: берём первое предложение
        line = _SENTENCE_END_RE.split(line, maxsplit=1)[0]
    return line[:TITLE_MAX].strip()


def _lines(text: str) -> list[str]:
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


def _first_line(post: Post) -> str | None:
    for line in _lines(post.text):
        if not _is_field(line) and len(_clean_title(line)) >= 3:
            return line
    return None


def extract_title(post: Post) -> str | None:
    """Первая содержательная строка. Жирный фрагмент — только если эта строка длинная
    и он стоит в ней (иначе жирным в постах часто выделены подзаголовки «Требования»)."""
    line = _first_line(post)
    if line is None:
        return None
    if len(line) > LONG_LINE:
        for bold in post.bold:
            b = bold.strip()
            title = _clean_title(b)
            if 3 <= len(title) <= LONG_LINE and b in line and not _is_field(b):
                return title
    return _clean_title(line)


def split_company(title: str) -> tuple[str, str | None]:
    """«Аналитик в Альфа-Банк» → («Аналитик», «Альфа-Банк»); компания — с заглавной буквы."""
    for rx in _TITLE_COMPANY_RES:
        m = rx.match(title)
        if m:
            head = m.group("title")
            company = _TRAILING_PAREN_RE.sub("", m.group("company")).strip(" .,")
            if (company and head.count("(") == head.count(")")  # не внутри «(…съемки в Москве)»
                    and "ваканси" not in fold(company)):  # «БИРЖА | 5 ВАКАНСИЙ»
                return head.strip(), company
    m = _COMPANY_SEEKS_RE.match(title)
    if m:
        return title, m.group("company")
    return title, None


def _is_field(line: str) -> bool:
    return any(rx.match(line.strip()) for rx in _FIELD_RE.values())


def extract_field(text: str, name: str) -> str | None:
    rx = _FIELD_RE[name]
    for line in _lines(text):
        m = rx.match(line)
        if m:
            value = _TRAILING_JUNK_RE.sub("", _HASHTAG_RE.sub(" ", m.group(1))).strip()
            return value[:200] or None
    return None


def extract_salary(text: str):
    """Первая строка с валютой или словом «зарплата»; без них число зарплатой не считается."""
    for line in _lines(text):
        folded = fold(line)
        if not (_SALARY_WORDS_RE.search(folded) or detect_currency(line)):
            continue
        salary = parse_salary_text(_URL_RE.sub(" ", line))
        if salary is not None:
            return salary
    return None


def parse_post(post: Post, rules: VacancyRules) -> RawVacancy | None:
    """None — если пост не вакансия или у него не найти название."""
    if not rules.is_vacancy(post.text):
        return None
    title = extract_title(post)
    if not title:
        return None
    company = extract_field(post.text, "company")
    if company is None:
        title, company = split_company(title)
    salary = extract_salary(post.text)
    currency = salary.currency if salary else None
    if salary and currency is None and _CYRILLIC_RE.search(post.text):
        currency = rules.default_currency  # «зп 100-200к» в русском посте — рубли
    url = post_url(post.channel, post.message_id)
    own_prefix = f"https://t.me/{post.channel.lower()}/"
    extra = [u for u in dict.fromkeys(post.urls)
             if u.startswith(("http://", "https://")) and not u.lower().startswith(own_prefix)]
    return RawVacancy(
        source=SOURCE,
        url=url,
        title=escape(title, quote=False),  # нормализация разбирает HTML — «<3 лет» не тег
        external_id=f"{post.channel.lower()}/{post.message_id}",
        company=company,
        description=escape(post.text, quote=False),
        published_at=post.date,
        salary_from=salary.salary_from if salary else None,
        salary_to=salary.salary_to if salary else None,
        currency=currency,
        salary_period=infer_period(salary) if salary else None,
        location=extract_field(post.text, "location"),
        extra_urls=extra,
    )
