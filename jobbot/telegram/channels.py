"""Список каналов: разбор @имени/ссылки и перезапись блока channels в config.yaml.

/channels переписывает только блок `channels:` — остальной файл и комментарии не трогает.
"""

from __future__ import annotations

import re
from pathlib import Path

from jobbot.config_edit import read_config, write_config

_USERNAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}")
_LINK_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?([^/?#\s]+)/?(?:[/?#].*)?$",
    re.IGNORECASE,
)
_TOP_KEY_RE = re.compile(r"^[^\s#-]")


class ChannelRefError(ValueError):
    pass


def parse_channel_ref(text: str) -> str:
    """@name, name, t.me/name, https://t.me/s/name → name (в нижнем регистре).

    Приватные ссылки-приглашения (t.me/+…, joinchat) не поддерживаются: бот читает только
    публичные каналы.
    """
    ref = (text or "").strip()
    m = _LINK_RE.match(ref)
    if m:
        ref = m.group(1)
    elif ref.startswith("@"):
        ref = ref[1:]
    if ref.startswith("+") or ref.lower() == "joinchat":
        raise ChannelRefError("приватные ссылки-приглашения не поддерживаются — нужен публичный канал")
    if not _USERNAME_RE.fullmatch(ref):
        raise ChannelRefError("не похоже на имя канала: нужно @имя или ссылка t.me/имя")
    return ref.lower()


def render_channels_block(channels: list[str]) -> list[str]:
    if not channels:
        return ["channels: []\n"]
    return ["channels:\n"] + [f"  - {name}\n" for name in channels]


def replace_channels_block(text: str, channels: list[str]) -> str:
    """Заменяет значение ключа channels (список строк), не трогая остальной YAML."""
    lines = text.splitlines(keepends=True)
    start = next((i for i, ln in enumerate(lines) if re.match(r"^channels\s*:", ln)), None)
    block = render_channels_block(channels)
    if start is None:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        return "".join(lines + ["\n"] + block)
    end = start + 1  # однострочная запись «channels: [a, b]» — заменяется только эта строка
    if re.match(r"^channels\s*:\s*(#.*)?$", lines[start].rstrip("\r\n")):
        while end < len(lines) and not _TOP_KEY_RE.match(lines[end]):
            end += 1
        # хвостовые пустые строки и комментарии относятся к следующему разделу
        while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")):
            end -= 1
    return "".join(lines[:start] + block + lines[end:])


def save_channels(config_path: Path, channels: list[str]) -> None:
    """Пишет список в config.yaml (если файла нет — создаёт из config.example.yaml)."""
    write_config(config_path, replace_channels_block(read_config(config_path), channels))
