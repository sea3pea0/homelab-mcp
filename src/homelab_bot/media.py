"""Turn `MEDIA:/path` lines in an agent reply into photos, safely."""
from __future__ import annotations

import re
from pathlib import Path

MEDIA_RE = re.compile(r"^\s*`?MEDIA:(\S+?)`?\s*$", re.MULTILINE)
ALLOWED_SUFFIXES = {".jpg", ".jpeg", ".png"}


def extract_media(text: str, media_dir: str) -> tuple[str, list[Path]]:
    """Return the reply without MEDIA lines, and the files that are safe to send.

    A file is sent only if it resolves inside media_dir (no symlink or ../ escapes), exists and is an image.
    """
    root = Path(media_dir).resolve()
    files: list[Path] = []
    for raw in MEDIA_RE.findall(text):
        try:
            p = Path(raw).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if p.is_file() and p.suffix.lower() in ALLOWED_SUFFIXES and p.is_relative_to(root) and p not in files:
            files.append(p)
    clean = MEDIA_RE.sub("", text)
    clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
    return clean, files


def chunk(text: str, size: int = 4000) -> list[str]:
    """Split for Telegram's 4096-char limit, preferring paragraph then line breaks."""
    out: list[str] = []
    while len(text) > size:
        cut = text.rfind("\n\n", 0, size)
        if cut < size // 2:
            cut = text.rfind("\n", 0, size)
        if cut < size // 2:
            cut = size
        out.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        out.append(text)
    return out
