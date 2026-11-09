"""Deterministic language and locale detection for uploaded documents.

Why this exists
---------------
A statement is not "an English CSV". It may arrive in Chinese with GBK bytes,
in Spanish with a decimal comma, in Arabic with Arabic-Indic digits, or in
Japanese with era-free numeric dates. Everything downstream - header aliases,
date order, currency inference, number formatting - depends on knowing which
of those it is, and the file name is not evidence.

The detector is deliberately two-stage and completely deterministic:

1. **Script**. Count letters per Unicode script. Kana, Hangul, Cyrillic,
   Arabic, Devanagari and Thai each identify a language family on their own,
   and script counting is immune to vocabulary drift.
2. **Vocabulary**. For Latin text, score the function words and statement
   column labels that are actually printed on bills (``saldo``, ``solde``,
   ``Konto``, ``conto``), plus diacritics that only some languages use.

No model, no sampling, no network. The same bytes always produce the same
answer, which is what lets the audit report be reproducible.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, Optional

#: ``(name, first_codepoint, last_codepoint)`` for the scripts we distinguish.
_SCRIPT_RANGES: tuple[tuple[str, int, int], ...] = (
    ("latin", 0x0041, 0x024F),
    ("greek", 0x0370, 0x03FF),
    ("cyrillic", 0x0400, 0x04FF),
    ("hebrew", 0x0590, 0x05FF),
    ("arabic", 0x0600, 0x06FF),
    ("arabic", 0x0750, 0x077F),
    ("devanagari", 0x0900, 0x097F),
    ("thai", 0x0E00, 0x0E7F),
    ("hangul", 0xAC00, 0xD7AF),
    ("hangul", 0x1100, 0x11FF),
    ("kana", 0x3040, 0x30FF),
    ("han", 0x3400, 0x4DBF),
    ("han", 0x4E00, 0x9FFF),
    ("han", 0xF900, 0xFAFF),
)

#: Display names for the languages we can name with confidence.
LANGUAGE_NAMES: Dict[str, str] = {
    "en": "English",
    "zh": "Chinese",
    "ja": "Japanese",
    "ko": "Korean",
    "ru": "Russian",
    "ar": "Arabic",
    "hi": "Hindi",
    "th": "Thai",
    "he": "Hebrew",
    "es": "Spanish",
    "pt": "Portuguese",
    "fr": "French",
    "de": "German",
    "it": "Italian",
    "unknown": "Unknown",
}

#: The same names in Chinese, emitted alongside the English ones so a Chinese
#: report never has to fall back to Latin script for its own language label.
LANGUAGE_NAMES_ZH: Dict[str, str] = {
    "en": "英语",
    "zh": "中文",
    "ja": "日语",
    "ko": "韩语",
    "ru": "俄语",
    "ar": "阿拉伯语",
    "hi": "印地语",
    "th": "泰语",
    "he": "希伯来语",
    "es": "西班牙语",
    "pt": "葡萄牙语",
    "fr": "法语",
    "de": "德语",
    "it": "意大利语",
    "unknown": "未知",
}

#: Right-to-left scripts, needed by the UI when it renders raw extracted text.
_RTL = {"ar", "he"}

#: Column labels and function words printed on statements. Chosen to be
#: discriminative *between* these languages, not merely frequent: "de" appears
#: in Spanish, Portuguese and French, so it is weighted low, while "importe",
#: "importo" and "betrag" identify one language each.
_LANGUAGE_WORDS: Dict[str, tuple[str, ...]] = {
    "en": (
        "account", "balance", "amount", "debit", "credit", "description",
        "statement", "transaction", "withdrawal", "deposit", "opening",
        "closing", "date", "reference", "total", "the", "and", "of",
    ),
    "es": (
        "cuenta", "saldo", "importe", "movimiento", "descripcion", "cargo",
        "abono", "fecha", "banco", "sucursal", "comprobante", "retiro",
        "deposito", "de", "el", "la", "los", "las", "del", "por", "con",
    ),
    "pt": (
        "conta", "saldo", "valor", "lancamento", "descricao", "debito",
        "credito", "data", "agencia", "banco", "saque", "deposito",
        "do", "da", "dos", "das", "nao", "com", "para",
    ),
    "fr": (
        "compte", "solde", "montant", "libelle", "operation", "debit",
        "credit", "date", "agence", "banque", "retrait", "versement",
        "le", "la", "les", "des", "du", "pour", "avec", "et",
    ),
    "de": (
        "konto", "saldo", "betrag", "buchung", "verwendungszweck", "soll",
        "haben", "datum", "filiale", "bank", "abhebung", "einzahlung",
        "der", "die", "das", "und", "mit", "von", "fuer",
    ),
    "it": (
        "conto", "saldo", "importo", "movimento", "descrizione", "addebito",
        "accredito", "data", "banca", "filiale", "prelievo", "versamento",
        "il", "lo", "gli", "del", "della", "con", "per",
    ),
}

#: Diacritics that narrow a Latin-script guess without needing a vocabulary hit.
_DIACRITIC_HINTS: tuple[tuple[str, str], ...] = (
    ("ãõç", "pt"),
    ("ñ¿¡", "es"),
    ("àèêëîïôûœç", "fr"),
    ("äöüß", "de"),
    ("ìòù", "it"),
)

_WORD_RE_CACHE: Dict[str, re.Pattern[str]] = {}


def _word_re(word: str) -> re.Pattern[str]:
    pattern = _WORD_RE_CACHE.get(word)
    if pattern is None:
        pattern = re.compile(rf"(?<![^\W\d_]){re.escape(word)}(?![^\W\d_])", re.IGNORECASE)
        _WORD_RE_CACHE[word] = pattern
    return pattern


def _is_letter(char: str) -> bool:
    return unicodedata.category(char).startswith("L")


def script_profile(text: str) -> Dict[str, float]:
    """Return the share of letters written in each script.

    Shares, not raw counts, so a long document and a one-page statement are
    compared on the same scale. Characters outside the mapped ranges fall into
    ``other`` so the shares always sum to about 1.
    """
    sample = (text or "")[:200_000]
    counts: Dict[str, int] = {}
    total = 0
    for char in sample:
        code = ord(char)
        if code < 0x0041:
            continue
        if not _is_letter(char):
            continue
        total += 1
        script = "other"
        for name, start, stop in _SCRIPT_RANGES:
            if start <= code <= stop:
                script = name
                break
        counts[script] = counts.get(script, 0) + 1
    if not total:
        return {}
    return {name: round(count / total, 4) for name, count in sorted(counts.items())}


def _latin_scores(text: str) -> Dict[str, int]:
    scores: Dict[str, int] = {}
    folded = unicodedata.normalize("NFC", text or "")
    for language, words in _LANGUAGE_WORDS.items():
        score = 0
        for word in words:
            # Short tokens ("de", "el") are too common across these languages
            # to be worth a full point; long ones are close to decisive.
            weight = 1 if len(word) <= 3 else 2
            if _word_re(word).search(folded):
                score += weight
        if score:
            scores[language] = score
    lowered = folded.lower()
    for characters, language in _DIACRITIC_HINTS:
        hits = sum(1 for char in characters if char in lowered)
        if hits:
            scores[language] = scores.get(language, 0) + min(4, hits)
    return scores


def _result(
    code: str,
    confidence: float,
    scripts: Dict[str, float],
    evidence: list[str],
    scores: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    return {
        "code": code,
        "name": LANGUAGE_NAMES.get(code, LANGUAGE_NAMES["unknown"]),
        "name_zh": LANGUAGE_NAMES_ZH.get(code, LANGUAGE_NAMES_ZH["unknown"]),
        "confidence": round(max(0.0, min(0.99, confidence)), 3),
        "direction": "rtl" if code in _RTL else "ltr",
        "scripts": scripts,
        "scores": scores or {},
        "evidence": evidence,
    }


def detect_language(text: str = "", filename: str = "") -> Dict[str, Any]:
    """Identify the document language from script mix and statement vocabulary.

    The file name is only a weak tiebreak: a file called ``statement_fr.csv``
    can contain German rows, and the audit must describe the contents, not the
    label a clerk typed.
    """
    body = text or ""
    scripts = script_profile(body)
    evidence: list[str] = []

    def share(name: str) -> float:
        return float(scripts.get(name, 0.0))

    kana, hangul, han = share("kana"), share("hangul"), share("han")
    cyrillic, arabic, devanagari, thai = (
        share("cyrillic"),
        share("arabic"),
        share("devanagari"),
        share("thai"),
    )
    hebrew = share("hebrew")

    if kana >= 0.02:
        evidence.append(f"kana characters present ({kana:.0%} of letters)")
        return _result("ja", 0.95, scripts, evidence)
    if hangul >= 0.10:
        evidence.append(f"Hangul characters present ({hangul:.0%} of letters)")
        return _result("ko", 0.95, scripts, evidence)
    if han >= 0.20:
        evidence.append(f"Han characters present ({han:.0%} of letters)")
        return _result("zh", 0.9 + min(0.08, han / 5), scripts, evidence)
    if cyrillic >= 0.20:
        evidence.append(f"Cyrillic characters present ({cyrillic:.0%} of letters)")
        return _result("ru", 0.9, scripts, evidence)
    if arabic >= 0.20:
        evidence.append(f"Arabic script present ({arabic:.0%} of letters)")
        return _result("ar", 0.9, scripts, evidence)
    if devanagari >= 0.20:
        evidence.append(f"Devanagari characters present ({devanagari:.0%} of letters)")
        return _result("hi", 0.9, scripts, evidence)
    if thai >= 0.20:
        evidence.append(f"Thai characters present ({thai:.0%} of letters)")
        return _result("th", 0.9, scripts, evidence)
    if hebrew >= 0.20:
        evidence.append(f"Hebrew characters present ({hebrew:.0%} of letters)")
        return _result("he", 0.9, scripts, evidence)

    scores = _latin_scores(body)
    if not scores:
        hint = _filename_language_hint(filename)
        if hint:
            evidence.append(f"no distinctive vocabulary; language tag in file name ({hint})")
            return _result(hint, 0.4, scripts, evidence)
        evidence.append("no distinctive vocabulary; assuming English")
        return _result("en", 0.3, scripts, evidence, scores)

    ranked = sorted(scores.items(), key=lambda pair: (-pair[1], pair[0]))
    winner, best = ranked[0]
    runner_up = ranked[1][1] if len(ranked) > 1 else 0
    margin = best - runner_up
    confidence = 0.45 + 0.05 * best + 0.04 * margin
    evidence.append(
        f"statement vocabulary matched {best} point(s) for {LANGUAGE_NAMES[winner]}"
        + (f", {runner_up} for {LANGUAGE_NAMES[ranked[1][0]]}" if len(ranked) > 1 else "")
    )
    return _result(winner, confidence, scripts, evidence, scores)


def _filename_language_hint(filename: str) -> Optional[str]:
    """Extract an ``_fr``/``-de`` style language tag from a file name."""
    stem = (filename or "").rsplit(".", 1)[0].lower()
    for tag in ("zh", "ja", "ko", "en", "es", "pt", "fr", "de", "it", "ru", "ar"):
        if re.search(rf"(?:^|[_\-\s]){tag}(?:$|[_\-\s])", stem):
            return tag
    return None


def localise_number_format(text: str) -> Dict[str, Any]:
    """Describe how the document writes numbers (delegates to the parser)."""
    from .parsing import detect_decimal_style

    return detect_decimal_style(text)


__all__ = [
    "LANGUAGE_NAMES",
    "LANGUAGE_NAMES_ZH",
    "detect_language",
    "localise_number_format",
    "script_profile",
]
