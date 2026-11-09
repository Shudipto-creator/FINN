"""Localized message catalog for user-facing agent replies.

Messages live in ``en.json`` / ``zh.json`` beside this module. The catalog is
data, not code: adding a language means adding one JSON file — call sites
never change. ``msg(language, key, **params)`` renders a template with
``str.format`` placeholders; it falls back to English for unknown languages
and raises ``KeyError`` on unknown keys so a typo fails tests instead of
shipping a blank reply.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

_CATALOG_DIR = Path(__file__).resolve().parent
_DEFAULT_LANGUAGE = "en"


@lru_cache(maxsize=None)
def _load(language: str) -> dict[str, str]:
    path = _CATALOG_DIR / f"{language}.json"
    if not path.is_file():
        path = _CATALOG_DIR / f"{_DEFAULT_LANGUAGE}.json"
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def available_languages() -> tuple[str, ...]:
    """Language codes that have a catalog file on disk."""
    return tuple(sorted(p.stem for p in _CATALOG_DIR.glob("*.json")))


def msg(language: str, message_key: str, **params: Any) -> str:
    """Return the catalog entry for ``message_key`` rendered with ``params``.

    Unknown languages fall back to English; a key missing from a language
    falls back to the English template; a key missing from every catalog
    raises ``KeyError``.  The key parameter is named ``message_key`` (not
    ``key``) so templates may use ``{key}`` as a placeholder.
    """
    if language not in _LANGUAGES:
        language = _DEFAULT_LANGUAGE
    template = _load(language).get(message_key)
    if template is None:
        template = _load(_DEFAULT_LANGUAGE)[message_key]
    return template.format(**params)


_LANGUAGES = frozenset(available_languages())
