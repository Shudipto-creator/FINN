"""Shared, format-agnostic value parsing for bill import.

CSV, Excel, PDF, DOCX and OCR all end up as strings that must be interpreted
the same way. Each format previously carried its own copy of a small parser,
so the same statement could import cleanly as CSV and fail as PDF. These
helpers are the single source of truth.

Everything here is deterministic: the same string always parses to the same
value, and ambiguous day/month order is resolved once per document from the
document's own dates rather than per row.

Nothing here trusts the document. A cell is only an amount if it survives
digit folding, currency stripping and separator normalisation, and a date only
exists if it resolves to a real calendar day. Rejecting a value is always
preferable to importing a guessed one.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime
from typing import Any, Iterable, Optional, Tuple

# Characters that decorate amounts on real statements but are not part of the
# value: currency marks, thousands separators written as spaces, full-width
# punctuation introduced by NFKC normalisation, and the unicode minus.
_CURRENCY_CHARS = "¥￥$€£₩₹₽₺฿₫₪₴₦₱₲₵₡"
_MINUS_CHARS = "−–—‐‑‒"
_BLANK_TOKENS = {
    "", "-", "--", "—", "–", "n/a", "na", "null", "none", "nan", "nil",
    "无", "无数据", "空",
}
#: Zero-width and bidi-control characters. They have no place in a number and
#: are stripped before parsing; their *presence* is reported separately by the
#: integrity pass, because in a statement they are a tampering signal.
_INVISIBLE_CHARS = "\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2060\ufeff\u00ad"

#: ISO-4217 codes that appear on statements. `RMB` is kept because Chinese
#: exports use it, and normalised to CNY by :func:`extract_currency_token`.
ISO_CODES: Tuple[str, ...] = (
    "CNY", "RMB", "USD", "EUR", "GBP", "JPY", "HKD", "SGD", "AUD", "CAD",
    "CHF", "INR", "KRW", "RUB", "THB", "TRY", "BRL", "MXN", "NZD", "SEK",
    "NOK", "DKK", "PLN", "ZAR", "AED", "SAR", "TWD", "IDR", "MYR", "PHP",
    "VND", "CZK", "HUF", "ILS", "CLP", "COP", "ARS", "EGP", "NGN", "PKR",
)
_ISO_RE = re.compile(r"(?<![A-Za-z])(" + "|".join(ISO_CODES) + r")(?![A-Za-z])", re.IGNORECASE)
_ISO_TAIL_RE = re.compile(r"(?<![A-Za-z])(" + "|".join(ISO_CODES) + r")\s*$", re.IGNORECASE)
_SYMBOL_RE = re.compile("[" + re.escape(_CURRENCY_CHARS) + "]")

#: Words that mean "this number is money" in the languages we ingest.
_CURRENCY_WORDS = re.compile(
    r"人民币|元|円|원|руб\.?|рублей|евро|доллар\w*|บาท|ريال|درهم|جنيه"
    r"|rupiah|ringgit|peso\w*|reais|zloty|koruna|forint"
    r"|(?<![A-Za-z])(?:real)(?![A-Za-z])",
    re.IGNORECASE,
)

_CRDR_RE = re.compile(r"(?i)\s*(cr|dr)\.?$")
_DIGITS_ONLY_RE = re.compile(r"^\d+$")
#: A cell that is only separators and digits, i.e. plausibly a number.
_NUMERIC_SHAPE_RE = re.compile(r"^[\d.,'\s]+$")


def _as_text(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return repr(raw) if isinstance(raw, float) else str(raw)
    return str(raw)


def _fold_minus(text: str) -> str:
    for char in _MINUS_CHARS:
        text = text.replace(char, "-")
    return text


def strip_invisible(text: str) -> str:
    """Remove zero-width and bidi-control characters from a value."""
    if not text:
        return ""
    for char in _INVISIBLE_CHARS:
        if char in text:
            text = text.replace(char, "")
    return text


def normalise_numerals(text: str) -> str:
    """Map non-ASCII digits and Arabic separators onto their ASCII forms."""
    if not text:
        return text
    # Arabic decimal separator (U+066B) and thousands separator (U+066C) are
    # distinct characters, not a comma and a dot, so ``float`` cannot read an
    # Arabic-formatted amount until they are translated.
    text = text.replace("\u066b", ".").replace("\u066c", ",")
    return fold_digits(text)


def fold_digits(text: str) -> str:
    """Convert any Unicode decimal digit to its ASCII equivalent.

    Arabic-Indic (٠١٢), Eastern Arabic (۰۱۲), Devanagari (०१२), Thai (๐๑๒) and
    full-width (０１２) digits are all decimal digits to ``unicodedata`` but not
    to ``float``. Folding them first is what lets an Arabic or Thai statement
    parse at all instead of failing every row.
    """
    if not text:
        return text
    if all(ord(char) < 128 for char in text):
        return text
    out = []
    for char in text:
        if ord(char) < 128:
            out.append(char)
            continue
        if unicodedata.category(char) == "Nd":
            try:
                out.append(str(unicodedata.digit(char)))
                continue
            except (TypeError, ValueError):
                pass
        out.append(char)
    return "".join(out)


def extract_currency_token(raw: Any) -> Tuple[Optional[str], Optional[str]]:
    """Return ``(iso_code, symbol)`` found in a raw cell, if any.

    The code is normalised (``RMB`` -> ``CNY``); the symbol is returned as
    written so a caller can reason about ambiguity (``$`` is not a currency).
    """
    text = unicodedata.normalize("NFKC", strip_invisible(_as_text(raw)))
    code: Optional[str] = None
    match = _ISO_RE.search(text.upper()) or _ISO_TAIL_RE.search(text.upper())
    if match:
        code = match.group(1)
        if code == "RMB":
            code = "CNY"
    symbol = None
    symbol_match = _SYMBOL_RE.search(text)
    if symbol_match:
        symbol = symbol_match.group(0)
    return code, symbol


def parse_amount(raw: Any) -> Optional[float]:
    """Parse a monetary cell, or return ``None`` if it is not an amount.

    Handles the shapes that appear on real statements: ``¥1,234.56``,
    ``1.234,56`` (European), ``1,23,456.78`` (Indian lakh grouping),
    ``(128.00)`` for negatives, ``128.00 CR`` / ``128.00 DR``, ``−128``,
    ``1 234.56``, ``1'234.56`` (Swiss), Arabic-Indic digits, and numeric cells
    from Excel.
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)

    text = unicodedata.normalize("NFKC", _as_text(raw))
    text = normalise_numerals(strip_invisible(text)).strip()
    if text.lower() in _BLANK_TOKENS:
        return None

    sign = 1.0
    # Parentheses are accounting notation for a negative value.
    if text.startswith("(") and text.endswith(")"):
        sign = -1.0
        text = text[1:-1].strip()

    credit_debit = _CRDR_RE.search(text)
    if credit_debit:
        if credit_debit.group(1).upper() == "DR":
            sign = -1.0
        text = text[: credit_debit.start()].strip()

    text = _fold_minus(text)
    if text.startswith("-"):
        sign *= -1.0
        text = text[1:].strip()
    elif text.startswith("+"):
        text = text[1:].strip()

    # Currency marks and codes can sit on either side, and some banks write
    # "USD 1,234.56" while others write "1,234.56 USD".
    text = _ISO_RE.sub("", text)
    text = _ISO_TAIL_RE.sub("", text)
    text = _CURRENCY_WORDS.sub("", text)
    for char in _CURRENCY_CHARS:
        text = text.replace(char, "")
    text = text.replace("\u00a0", "").replace("\u2009", "").replace(" ", "").replace("'", "")
    if not text:
        return None
    if not _NUMERIC_SHAPE_RE.match(text):
        return None

    if "," in text and "." in text:
        # Whichever separator comes last is the decimal mark.
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        parts = text.split(",")
        if len(parts) > 2:
            text = text.replace(",", "")           # 1,234,567 or 1,23,456
        elif len(parts) == 2 and len(parts[1]) == 3 and len(parts[0]) <= 3:
            text = text.replace(",", "")           # 1,234 -> thousands
        else:
            text = text.replace(",", ".")          # 12,34 -> decimal comma
    elif text.count(".") > 1:
        # 1.234.567 can only be dot-grouped thousands: a number has one
        # decimal mark, so the rest cannot be decimals.
        text = text.replace(".", "")

    try:
        return round(sign * float(text), 2)
    except ValueError:
        return None


def looks_numeric(raw: Any) -> bool:
    """True when a cell is number-shaped, whether or not it parses cleanly.

    Used to tell "this row lost its amount" (a deformity worth reporting) from
    "this cell was never a number" (a label).
    """
    text = normalise_numerals(unicodedata.normalize("NFKC", _as_text(raw))).strip()
    if not text:
        return False
    if parse_amount(text) is not None:
        return True
    cleaned = _ISO_RE.sub("", text)
    for char in _CURRENCY_CHARS:
        cleaned = cleaned.replace(char, "")
    cleaned = cleaned.replace("(", "").replace(")", "").replace("-", "").strip()
    return bool(cleaned) and bool(_NUMERIC_SHAPE_RE.match(cleaned.replace(" ", "")))


# ----------------------------------------------------------------------
# Dates
# ----------------------------------------------------------------------

_DATE_PART_RE = re.compile(r"^(\d{1,2})\s*[/.\-]\s*(\d{1,2})\s*[/.\-]\s*(\d{2,4})$")
#: Year-first dates, including the CJK and Korean suffix forms:
#: ``2026-11-08``, ``2026/11/08``, ``2026年11月8日``, ``2026년 11월 8일``,
#: ``2026. 11. 08.``.
_YEAR_FIRST_RE = re.compile(
    r"^(\d{4})\s*[/.\-年년]\s*(\d{1,2})\s*[/.\-月월]\s*(\d{1,2})\s*[日일]?\s*\.?$"
)
_COMPACT_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
#: ``8 de noviembre de 2026``, ``8. November 2026``, ``8 ноября 2026``.
_DAY_MONTH_YEAR_RE = re.compile(
    r"^(\d{1,2})\s*(?:de\s+|\.\s*|\s+)?([^\W\d_]{3,14})\.?\s*(?:de\s+)?,?\s*(\d{2,4})$",
    re.UNICODE,
)
#: ``Noviembre 8, 2026``, ``Nov 1 2026``.
_MONTH_DAY_YEAR_RE = re.compile(
    r"^([^\W\d_]{3,14})\.?\s*(\d{1,2})(?:,|\s|\.)*\s*(\d{2,4})$",
    re.UNICODE,
)

#: Month names keyed by their accent-folded, lower-case form. Several languages
#: share spellings (``mai`` is May in French and German), which is harmless
#: because the month number is the same.
_MONTH_NAMES: dict[str, int] = {
    # English
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11,
    "december": 12,
    # Spanish / Portuguese
    "enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6,
    "julio": 7, "agosto": 8, "septiembre": 9, "setiembre": 9, "octubre": 10,
    "noviembre": 11, "diciembre": 12,
    "janeiro": 1, "fevereiro": 2, "marco": 3, "junho": 6, "julho": 7,
    "setembro": 9, "outubro": 10, "novembro": 11, "dezembro": 12,
    # French
    "janvier": 1, "fevrier": 2, "mars": 3, "avril": 4, "mai": 5, "juin": 6,
    "juillet": 7, "aout": 8, "septembre": 9, "octobre": 10, "novembre": 11,
    "decembre": 12,
    # German
    "januar": 1, "februar": 2, "marz": 3, "juni": 6, "juli": 7, "oktober": 10,
    "dezember": 12,
    # Italian
    "gennaio": 1, "febbraio": 2, "aprile": 4, "maggio": 5, "giugno": 6,
    "luglio": 7, "settembre": 9, "ottobre": 10, "dicembre": 12,
    # Russian (nominative and genitive, which statements use)
    "январь": 1, "января": 1, "февраль": 2, "февраля": 2, "март": 3, "марта": 3,
    "апрель": 4, "апреля": 4, "май": 5, "мая": 5, "июнь": 6, "июня": 6,
    "июль": 7, "июля": 7, "август": 8, "августа": 8, "сентябрь": 9,
    "сентября": 9, "октябрь": 10, "октября": 10, "ноябрь": 11, "ноября": 11,
    "декабрь": 12, "декабря": 12,
    # Turkish (written folded: _month_number looks these up after folding)
    "ocak": 1, "subat": 2, "mart": 3, "nisan": 4, "mayis": 5, "haziran": 6,
    "temmuz": 7, "agustos": 8, "eylul": 9, "ekim": 10, "kasim": 11,
    "aralik": 12,
}

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}

#: Letters that carry meaning in a supported language but do not decompose
#: under NFKD, so ``_fold_accents`` has to map them explicitly.
_FOLD_TRANSLITERATION = str.maketrans({"ı": "i", "ł": "l"})


def _fold_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    folded = "".join(char for char in decomposed if not unicodedata.combining(char))
    # A few letters are distinct codepoints rather than accented forms, so NFKD
    # leaves them alone: Turkish dotless i is the one that matters here, and
    # without it "Kasım" never matches "kasim".
    return folded.translate(_FOLD_TRANSLITERATION)


def _month_number(name: str) -> Optional[int]:
    """Resolve a month name in any supported language."""
    raw = _fold_accents(name).strip().lower().rstrip(".")
    if not raw:
        return None
    if raw in _MONTH_NAMES:
        return _MONTH_NAMES[raw]
    # Genitive Slavic forms can differ by their final soft sign.
    trimmed = raw.rstrip("ья")
    if trimmed in _MONTH_NAMES:
        return _MONTH_NAMES[trimmed]
    if raw[:3] in _MONTHS:
        return _MONTHS[raw[:3]]
    if raw[:4] in _MONTH_NAMES:
        return _MONTH_NAMES[raw[:4]]
    return None


def _expand_year(text: str) -> Optional[int]:
    if not _DIGITS_ONLY_RE.match(text):
        return None
    year = int(text)
    if len(text) == 4:
        return year if 1900 <= year <= 2199 else None
    # Two-digit years: treat 00-68 as 2000s, 69-99 as 1900s (POSIX convention).
    return 2000 + year if year <= 68 else 1900 + year


def _iso(year: int, month: int, day: int) -> Optional[str]:
    try:
        return date(year, month, day).isoformat()
    except ValueError:  # month 13, day 32, 30 Feb ...
        return None


def _order_violations(samples: Iterable[Any], order: str) -> int:
    """Count adjacent rows that go backwards in time under ``order``.

    A statement is chronological, so the correct day/month interpretation
    produces a mostly non-decreasing sequence of dates and the wrong one
    produces jumps. This is the only signal available when every date in the
    document has both components <= 12.
    """
    previous: Optional[str] = None
    violations = 0
    for raw in samples:
        parsed = parse_date(raw, order)
        if not parsed:
            continue
        if previous is not None and parsed < previous:
            violations += 1
        previous = parsed
    return violations


def _is_order_free(raw: str) -> bool:
    """True when a date's format settles day/month order on its own.

    ``2026-11-08``, ``20261108`` and ``8 November 2026`` cannot be misread, so
    a document made of those formats needs no day/month inference at all - and
    must not be flagged as having an assumed order.
    """
    text = raw.strip()
    if not text:
        return False
    return bool(
        _YEAR_FIRST_RE.match(text)
        or _COMPACT_RE.match(text)
        or _DAY_MONTH_YEAR_RE.match(text)
        or _MONTH_DAY_YEAR_RE.match(text)
    )


def analyse_date_order(samples: Iterable[Any]) -> dict[str, Any]:
    """Infer the date order *and* report how strong the evidence was.

    The order alone is not enough for a zero-trust audit: ``03/04/2026`` under
    a wrong assumption silently moves a transaction by months. The audit needs
    to know whether the order was proven by the data or merely assumed.
    """
    raws = [normalise_numerals(_as_text(raw)) for raw in samples]
    raws = [raw for raw in raws if raw.strip()]
    day_first = 0
    month_first = 0
    for raw in raws:
        token = raw.strip().split(" ")[0]
        match = _DATE_PART_RE.match(token)
        if not match:
            continue
        first, second = int(match.group(1)), int(match.group(2))
        if first > 12 >= second:
            day_first += 1
        elif second > 12 >= first:
            month_first += 1

    violations_dmy = _order_violations(raws, "DMY")
    violations_mdy = _order_violations(raws, "MDY")

    if day_first or month_first:
        order = "DMY" if day_first > month_first else "MDY"
        return {
            "order": order,
            "proven": True,
            "basis": "a day or month component exceeds 12",
            "day_first_votes": day_first,
            "month_first_votes": month_first,
            "violations_dmy": violations_dmy,
            "violations_mdy": violations_mdy,
        }

    if raws and all(_is_order_free(raw) for raw in raws):
        return {
            "order": "MDY",
            "proven": True,
            "basis": "every date uses an unambiguous format",
            "day_first_votes": 0,
            "month_first_votes": 0,
            "violations_dmy": violations_dmy,
            "violations_mdy": violations_mdy,
        }

    if violations_dmy != violations_mdy:
        order = "DMY" if violations_dmy < violations_mdy else "MDY"
        return {
            "order": order,
            "proven": True,
            "basis": "the chosen order keeps the statement chronological",
            "day_first_votes": 0,
            "month_first_votes": 0,
            "violations_dmy": violations_dmy,
            "violations_mdy": violations_mdy,
        }

    return {
        "order": "MDY",
        "proven": False,
        "basis": "no deciding evidence; month-first assumed",
        "day_first_votes": 0,
        "month_first_votes": 0,
        "violations_dmy": violations_dmy,
        "violations_mdy": violations_mdy,
    }


def detect_date_order(samples: Iterable[Any]) -> str:
    """Infer ``MDY`` or ``DMY`` from the document's own dates.

    Three signals, in order of strength:

    1. A day or month component greater than 12 settles the order outright.
    2. Otherwise, the interpretation that keeps the statement chronological
       wins, because statement rows are ordered by date.
    3. If both interpretations are equally consistent, ``MDY`` is used - the
       convention of this app's statement fixtures and of the previous parser,
       so behaviour does not silently change for existing files.
    """
    return str(analyse_date_order(samples)["order"])


def parse_date(raw: Any, order: str = "MDY") -> Optional[str]:
    """Parse a date cell into an ISO ``YYYY-MM-DD`` string.

    ``order`` disambiguates ``03/04/2026``; it is ignored by formats that carry
    the year first. Returns ``None`` when the text is not a valid date, so
    callers can skip summary rows ("Opening balance") without guessing.
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, datetime):
        return raw.date().isoformat()
    if isinstance(raw, date):
        return raw.isoformat()

    text = unicodedata.normalize("NFKC", _as_text(raw))
    text = normalise_numerals(strip_invisible(text)).strip()
    if not text or text.lower() in _BLANK_TOKENS:
        return None
    # Drop a trailing time component: "2026-11-01 13:45:22".
    text = re.split(r"[T ]\d{1,2}:\d{2}", text)[0].strip()

    match = _COMPACT_RE.match(text)
    if match:
        return _iso(int(match.group(1)), int(match.group(2)), int(match.group(3)))

    # Year-first: unambiguous regardless of locale (also 2026年11月8日 and
    # 2026. 11. 08., which Korean and Japanese exports use).
    match = _YEAR_FIRST_RE.match(text)
    if match:
        return _iso(int(match.group(1)), int(match.group(2)), int(match.group(3)))

    match = _DATE_PART_RE.match(text)
    if match:
        first, second = int(match.group(1)), int(match.group(2))
        year = _expand_year(match.group(3))
        if year is None:
            return None
        if first > 12:                      # unambiguous day-first
            return _iso(year, second, first)
        if second > 12:                     # unambiguous month-first
            return _iso(year, first, second)
        if order == "DMY":
            return _iso(year, second, first)
        return _iso(year, first, second)

    match = _DAY_MONTH_YEAR_RE.match(text)  # 01 Nov 2026 / 8 de noviembre de 2026
    if match:
        month = _month_number(match.group(2))
        year = _expand_year(match.group(3))
        if month and year:
            return _iso(year, month, int(match.group(1)))

    match = _MONTH_DAY_YEAR_RE.match(text)  # Nov 1, 2026 / Noviembre 8, 2026
    if match:
        month = _month_number(match.group(1))
        year = _expand_year(match.group(3))
        if month and year:
            return _iso(year, month, int(match.group(2)))

    return None


def detect_decimal_style(text: str) -> dict[str, Any]:
    """Infer the number-formatting convention from the document body.

    A document that writes ``1.234,56`` is European; one that writes
    ``1,234.56`` is not. Detecting this once per document is what lets a single
    parser handle both without a per-row guess.
    """
    body = text or ""
    decimal_comma = len(re.findall(r"\d,\d{2}(?!\d)", body))
    decimal_dot = len(re.findall(r"\d\.\d{2}(?!\d)", body))
    grouped_dot = len(re.findall(r"\d{1,3}(?:\.\d{3})+\s*,\d{2}", body))
    grouped_comma = len(re.findall(r"\d{1,3}(?:,\d{3})+\s*\.\d{2}", body))
    style = "dot"
    evidence = "amounts use a decimal point"
    if (decimal_comma + grouped_dot) > (decimal_dot + grouped_comma):
        style = "comma"
        evidence = "amounts use a decimal comma and dot grouping"
    return {
        "style": style,
        "decimal_separator": "," if style == "comma" else ".",
        "thousands_separator": "." if style == "comma" else ",",
        "decimal_comma_hits": decimal_comma,
        "decimal_dot_hits": decimal_dot,
        "evidence": evidence,
    }


def looks_like_amount(raw: Any) -> bool:
    return parse_amount(raw) is not None


def normalize_header(name: Any) -> str:
    """Fold a header cell to a comparable key, in any script.

    Accents are removed so ``Descripción`` matches ``descripcion``, and every
    Unicode letter is kept rather than only Latin and CJK - otherwise the
    Russian, Greek and Korean aliases would normalise to an empty string and
    their columns would never be found.

    The final NFC pass matters for Korean: NFKC can leave Hangul as separated
    jamo, so ``거래일`` and ``거래일`` would not compare equal and the date
    column of every Korean statement would go unrecognised.
    """
    text = unicodedata.normalize("NFKC", _as_text(name)).strip().lower()
    text = _fold_accents(text)
    text = unicodedata.normalize("NFC", text)
    return re.sub(r"[\W_]+", "", text)


def decode_bytes(content: bytes) -> str:
    """Decode a text-based statement, honouring BOMs and real-world encodings.

    Chinese bank exports are frequently GBK/GB18030 rather than UTF-8. Decoding
    those as UTF-8 with ``errors="replace"`` destroys the header cells, and the
    statement then looks unreadable instead of merely being in another charset.
    ``charset-normalizer`` is consulted before the Latin-1 fallback so a
    Cyrillic or Thai export is not mangled into mojibake.
    """
    if content[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return content.decode("utf-16", errors="replace")
    if content[:3] == b"\xef\xbb\xbf":
        return content.decode("utf-8-sig", errors="replace")
    for encoding in ("utf-8", "gb18030"):
        try:
            return content.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    try:
        from charset_normalizer import from_bytes

        best = from_bytes(content[:200_000]).best()
        if best is not None and best.encoding:
            return str(best)
    except Exception:  # noqa: BLE001 - detection is best-effort, never fatal
        pass
    return content.decode("latin-1", errors="replace")


def is_blank_row(row: Iterable[Any]) -> bool:
    return all(_as_text(cell).strip() == "" for cell in row)


__all__ = [
    "ISO_CODES",
    "analyse_date_order",
    "decode_bytes",
    "detect_date_order",
    "detect_decimal_style",
    "extract_currency_token",
    "fold_digits",
    "is_blank_row",
    "looks_like_amount",
    "looks_numeric",
    "normalise_numerals",
    "normalize_header",
    "parse_amount",
    "parse_date",
    "strip_invisible",
]
