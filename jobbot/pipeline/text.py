"""Текстовые утилиты: HTML → текст, приведение для сравнения (регистр, ё/е)."""

from __future__ import annotations

import re
from html import unescape
from html.parser import HTMLParser

_BLOCK_TAGS = {"p", "br", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr"}
_WS = re.compile(r"[ \t\r\f\v\xa0​]+")
_NL = re.compile(r"\n{3,}")


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def html_to_text(html: str | None) -> str | None:
    if not html:
        return None
    if "<" not in html:
        text = unescape(html)
    else:
        parser = _TextExtractor()
        parser.feed(html)
        parser.close()
        text = "".join(parser.parts)
    lines = [_WS.sub(" ", line).strip() for line in text.split("\n")]
    text = _NL.sub("\n\n", "\n".join(lines)).strip()
    return text or None


def fold(text: str | None) -> str:
    """Нижний регистр и ё→е — для сравнения без учёта регистра и ё/е."""
    return (text or "").lower().replace("ё", "е")
