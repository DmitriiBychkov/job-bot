"""Точечная правка config.yaml из чата: меняется одна строка, комментарии и порядок — как были."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from jobbot.config import ROOT_DIR


def read_config(config_path: Path) -> str:
    """Текст config.yaml; если файла нет — создаётся из config.example.yaml."""
    if not config_path.exists():
        example = ROOT_DIR / "config.example.yaml"
        if example.exists():
            shutil.copyfile(example, config_path)
        else:
            config_path.write_text("", encoding="utf-8")
    return config_path.read_text(encoding="utf-8")


def write_config(config_path: Path, text: str) -> None:
    """Через временный файл, чтобы сбой не оставил полфайла. В Docker config.yaml смонтирован
    отдельным файлом, и подменить его переименованием нельзя — тогда пишем на месте."""
    tmp = config_path.with_suffix(config_path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        tmp.replace(config_path)
    except OSError:
        config_path.write_text(text, encoding="utf-8")
        tmp.unlink(missing_ok=True)


def replace_source_enabled(text: str, name: str, enabled: bool) -> str:
    """sources.<name>.enabled = true/false. Нет ключа — дописывается."""
    value = "true" if enabled else "false"
    lines = text.splitlines(keepends=True)
    try:
        top = next(i for i, ln in enumerate(lines) if re.match(r"^sources\s*:", ln))
    except StopIteration:
        sep = "" if not lines or lines[-1].endswith("\n") else "\n"
        return text + f"{sep}\nsources:\n  {name}:\n    enabled: {value}\n"
    i = top + 1
    head = None
    while i < len(lines) and (not lines[i].strip() or lines[i][:1] in (" ", "#")):
        if re.match(rf"^  {re.escape(name)}\s*:\s*(#.*)?$", lines[i].rstrip("\r\n")):
            head = i
            break
        i += 1
    if head is None:  # источника нет — добавить в конец блока sources
        end = i
        while end > top + 1 and not lines[end - 1].strip():
            end -= 1
        lines[end:end] = [f"  {name}:\n", f"    enabled: {value}\n"]
        return "".join(lines)
    j = head + 1
    while j < len(lines) and (not lines[j].strip() or lines[j].startswith("    ")
                              or lines[j].lstrip().startswith("#") and lines[j].startswith("   ")):
        m = re.match(r"^(\s{4,}enabled\s*:\s*)(\S+)(.*)$", lines[j].rstrip("\r\n"))
        if m:
            eol = lines[j][len(lines[j].rstrip("\r\n")):]
            lines[j] = f"{m.group(1)}{value}{m.group(3)}{eol or chr(10)}"
            return "".join(lines)
        j += 1
    lines.insert(head + 1, f"    enabled: {value}\n")
    return "".join(lines)


def save_source_enabled(config_path: Path, name: str, enabled: bool) -> None:
    write_config(config_path, replace_source_enabled(read_config(config_path), name, enabled))
