"""Извлечение полей из текста, когда источник их не отдаёт: грейд, формат, занятость, язык.

Значения:
  grade       — intern / junior / middle / senior / lead / head
  work_format — remote / office / hybrid
  employment  — full / part / project / internship / shift
  language    — ru / en / ka
"""

from __future__ import annotations

import re

from jobbot.pipeline.text import fold

GRADES = ("intern", "junior", "middle", "senior", "lead", "head")
FORMATS = ("remote", "office", "hybrid")
EMPLOYMENTS = ("full", "part", "project", "internship", "shift")
LANGUAGES = ("ru", "en", "ka")


def _rx(*words: str) -> re.Pattern:
    return re.compile(r"(?<!\w)(?:" + "|".join(words) + r")(?!\w)")


# Грейд по названию: порядок важен — «team lead» раньше общего, «head of» раньше «lead».
_GRADE_TITLE = (
    ("head", _rx(r"head of", r"head", r"director", r"cto", r"cpo", r"vp", r"руководитель\w*",
                 r"начальник\w*", r"директор\w*")),
    ("lead", _rx(r"team ?lead", r"tech ?lead", r"lead", r"principal", r"тимлид\w*",
                 r"техлид\w*", r"лид")),
    ("senior", _rx(r"senior", r"sr\.?", r"сеньор\w*", r"синьор\w*", r"старш\w+", r"ведущ\w+")),
    ("middle", _rx(r"middle", r"mid", r"mid-level", r"мидл\w*")),
    ("junior", _rx(r"junior", r"jr\.?", r"джун\w*", r"младш\w+", r"начинающ\w+")),
    ("intern", _rx(r"intern", r"internship", r"trainee", r"стажер\w*", r"стажир\w*",
                   r"практикант\w*")),
)

# «опыт от 3 лет», «опыт работы от 1 года», «3+ years of experience», «at least 5 years»
_EXPERIENCE = (
    re.compile(r"опыт\w*(?:\s+\w+){0,3}?\s+от\s+(\d+(?:[.,]\d+)?)\s*(?:-|–)?\s*(?:х\s*)?(?:год|лет)"),
    re.compile(r"(\d+(?:[.,]\d+)?)\s*\+?\s*(?:-\s*\d+\s*)?years?\s+(?:of\s+)?(?:\w+\s+){0,3}?experience"),
    re.compile(r"(?:at least|minimum(?: of)?)\s+(\d+(?:[.,]\d+)?)\s+years?"),
)


def grade_from_years(years: float) -> str:
    """Подсказка ТЗ: Junior до 1 года, Middle 1–3, Senior 3–6, Lead 6+."""
    if years < 1:
        return "junior"
    if years < 3:
        return "middle"
    if years < 6:
        return "senior"
    return "lead"


def detect_grade(title: str | None, description: str | None) -> str | None:
    t = fold(title)
    for grade, rx in _GRADE_TITLE:
        if rx.search(t):
            return grade
    d = fold(description)
    for rx in _EXPERIENCE:
        m = rx.search(d)
        if m:
            return grade_from_years(float(m.group(1).replace(",", ".")))
    return None


_HYBRID = _rx(r"hybrid", r"гибрид\w*", r"смешанн\w+ формат\w*")
_REMOTE = _rx(r"remote\w*", r"удален\w*", r"удаленк\w*", r"дистанционн\w*", r"work from home",
              r"wfh", r"из дома", r"fully distributed")
_OFFICE = _rx(r"office", r"on-?site", r"in-office", r"офис\w*", r"в офисе")


def detect_work_format(*texts: str | None) -> str | None:
    """texts — по убыванию надёжности (название, локация, описание)."""
    for text in texts:
        t = fold(text)
        if not t:
            continue
        if _HYBRID.search(t):
            return "hybrid"
        if _REMOTE.search(t):
            return "remote"
        if _OFFICE.search(t):
            return "office"
    return None


_EMPLOYMENT = (
    ("internship", _rx(r"internship", r"стажировк\w*")),
    ("shift", _rx(r"вахт\w*")),
    ("part", _rx(r"part-?time", r"частичн\w+ занятост\w*", r"неполн\w+ (?:рабоч\w+ )?(?:день|занятост\w*)",
                 r"подработк\w*")),
    # «contract» само по себе слишком частое («contract negotiations») — только явные формулировки
    ("project", _rx(r"freelance (?:role|position|engagement|project|basis|work)",
                    r"(?:job|employment) type:? (?:contract|freelance)\w*",
                    r"contract (?:role|position|basis|job|work|engagement|to hire|-to-hire)",
                    r"on a contract basis", r"independent contract\w*", r"фриланс\w*",
                    r"проектн\w+ (?:работ\w*|занятост\w*)", r"разов\w+ (?:работ\w*|проект\w*)")),
    ("full", _rx(r"full-?time", r"полн\w+ занятост\w*", r"полн\w+ (?:рабоч\w+ )?день",
                 r"полный день")),
)


def detect_employment(title: str | None, description: str | None) -> str | None:
    for text in (title, description):
        t = fold(text)
        for kind, rx in _EMPLOYMENT:
            if rx.search(t):
                return kind
    return None


def detect_language(title: str | None, description: str | None) -> str | None:
    """По алфавиту: грузинский, кириллица, латиница. Достаточно для трёх языков ТЗ."""
    text = f"{title or ''} {description or ''}"
    georgian = cyrillic = latin = 0
    for ch in text:
        if "Ⴀ" <= ch <= "ჿ" or "Ა" <= ch <= "Ჿ":
            georgian += 1
        elif "Ѐ" <= ch <= "ӿ":
            cyrillic += 1
        elif ("a" <= ch <= "z") or ("A" <= ch <= "Z"):
            latin += 1
    total = georgian + cyrillic + latin
    if total < 3:
        return None
    if georgian / total >= 0.2:
        return "ka"
    if cyrillic / total >= 0.3:  # в русских вакансиях много английских терминов
        return "ru"
    return "en"
