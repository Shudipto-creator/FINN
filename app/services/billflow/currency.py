"""Currency detection for statements that do not declare a currency.

A symbol is not a currency. ``$`` can be USD, MXN, ARS, CLP, COP, SGD, HKD,
AUD, CAD or TWD, and ``¥`` is CNY in Shanghai and JPY in Tokyo. Picking one
silently is how a $1,200 peso charge becomes $1,200 of US dollars.

Resolution is evidence-ordered and deterministic:

1. **ISO codes** printed anywhere in the document (``USD``, ``CNY``, ``Kč``
   style words are handled separately). Strongest: banks that bother to print
   a code use it consistently.
2. **Geographic and linguistic hints** - ``México``, ``Singapore``, a Chinese
   or Japanese sentence - which disambiguate a shared symbol.
3. **The symbol itself**, only when it maps to a single currency.

When the evidence cannot separate the candidates, the result says so and lists
them; the audit then reports "currency ambiguous" instead of inventing one.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence

CURRENCY_NAMES: Dict[str, str] = {
    "CNY": "Chinese yuan",
    "USD": "US dollar",
    "EUR": "Euro",
    "GBP": "Pound sterling",
    "JPY": "Japanese yen",
    "HKD": "Hong Kong dollar",
    "SGD": "Singapore dollar",
    "AUD": "Australian dollar",
    "CAD": "Canadian dollar",
    "CHF": "Swiss franc",
    "INR": "Indian rupee",
    "KRW": "South Korean won",
    "RUB": "Russian ruble",
    "THB": "Thai baht",
    "TRY": "Turkish lira",
    "BRL": "Brazilian real",
    "MXN": "Mexican peso",
    "NZD": "New Zealand dollar",
    "SEK": "Swedish krona",
    "NOK": "Norwegian krone",
    "DKK": "Danish krone",
    "PLN": "Polish zloty",
    "ZAR": "South African rand",
    "AED": "UAE dirham",
    "SAR": "Saudi riyal",
    "TWD": "New Taiwan dollar",
    "IDR": "Indonesian rupiah",
    "MYR": "Malaysian ringgit",
    "PHP": "Philippine peso",
    "VND": "Vietnamese dong",
    "CZK": "Czech koruna",
    "HUF": "Hungarian forint",
    "ILS": "Israeli new shekel",
    "CLP": "Chilean peso",
    "COP": "Colombian peso",
    "ARS": "Argentine peso",
    "EGP": "Egyptian pound",
    "NGN": "Nigerian naira",
    "PKR": "Pakistani rupee",
    "PEN": "Peruvian sol",
    "MOP": "Macanese pataca",
}

#: Symbols that map to exactly one currency are stated as such; the rest carry
#: every currency that legitimately uses the symbol.
SYMBOL_CODES: Dict[str, tuple[str, ...]] = {
    "$": ("USD", "MXN", "ARS", "CLP", "COP", "SGD", "HKD", "AUD", "CAD", "TWD", "NZD"),
    "US$": ("USD",),
    "S$": ("SGD",),
    "HK$": ("HKD",),
    "A$": ("AUD",),
    "AU$": ("AUD",),
    "C$": ("CAD",),
    "CA$": ("CAD",),
    "NT$": ("TWD",),
    "NZ$": ("NZD",),
    "R$": ("BRL",),
    "¥": ("CNY", "JPY"),
    "￥": ("CNY", "JPY"),
    "€": ("EUR",),
    "£": ("GBP",),
    "₩": ("KRW",),
    "₹": ("INR",),
    "₽": ("RUB",),
    "฿": ("THB",),
    "₺": ("TRY",),
    "₫": ("VND",),
    "₪": ("ILS",),
    "₴": ("UAH",),
    "₦": ("NGN",),
    "₱": ("PHP",),
    "zł": ("PLN",),
    "Kč": ("CZK",),
    "kr": ("SEK", "NOK", "DKK"),
}

#: Words that name exactly one currency in the document body. Ambiguous names
#: (dollar, peso, krone, rupee) are deliberately absent: returning USD for
#: "dollars" in a Canadian statement is the failure this module exists to stop.
#: They are handled by :data:`_AMBIGUOUS_WORDS` with country resolution.
_CURRENCY_WORDS: tuple[tuple[str, str], ...] = (
    (r"人民币|人民幣|人民元|(?<![一-龥])元(?![素旦])", "CNY"),
    (r"円|日元", "JPY"),
    (r"원", "KRW"),
    (r"руб(?:\.|лей|ля|ль)?", "RUB"),
    (r"บาท", "THB"),
    (r"ريال", "SAR"),
    (r"درهم", "AED"),
    (r"جنيه", "EGP"),
    (r"rupiah", "IDR"),
    (r"ringgit", "MYR"),
    (r"reais", "BRL"),
    (r"zloty|złoty", "PLN"),
    (r"koruna|korun\b", "CZK"),
    (r"forint", "HUF"),
    (r"euros?\b", "EUR"),
    (r"sterling", "GBP"),
    (r"shekel", "ILS"),
    (r"pataca", "MOP"),
    (r"nuevos?\s+soles?\b", "PEN"),
)

#: Names shared by several currencies. Only resolved when a place hint in the
#: same document separates them; otherwise the currency stays undetected.
_AMBIGUOUS_WORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (r"dollars?\b", ("USD", "CAD", "AUD", "NZD", "SGD", "HKD")),
    (r"pesos?\b", ("MXN", "ARS", "CLP", "COP", "PHP")),
    (r"kron(?:e|er|a|or)\b", ("SEK", "NOK", "DKK")),
    (r"rupees?\b", ("INR", "PKR")),
    (r"francs?\b", ("CHF", "EUR")),
)

#: Place and demonym hints that separate shared symbols.
_COUNTRY_HINTS: tuple[tuple[str, str], ...] = (
    (r"m[eé]xico|mexican", "MXN"),
    (r"argentin", "ARS"),
    (r"chile", "CLP"),
    (r"colombia", "COP"),
    (r"per[uú]|peruvian", "PEN"),
    (r"brasil|brazil", "BRL"),
    (r"canad[aá]|canadian", "CAD"),
    (r"australia|australian", "AUD"),
    (r"singapore|singapura", "SGD"),
    (r"hong\s*kong|香港", "HKD"),
    (r"taiwan|台灣|台湾", "TWD"),
    (r"macau|macao|澳门|澳門", "MOP"),
    (r"new\s*zealand", "NZD"),
    (r"switzerland|schweiz|suisse|swiss|瑞士", "CHF"),
    (r"india|indian|भारत", "INR"),
    (r"japan|japanese|日本", "JPY"),
    (r"china|chinese|中国|中國|人民币", "CNY"),
    (r"united\s*kingdom|\buk\b|britain|british|england|英国|英國", "GBP"),
    # Spelled out or abbreviated, never a bare "us": "contact us" is prose.
    (r"united\s*states|\bu\.?s\.?a?\b|america|美元|美金", "USD"),
    (r"euro\s*zone|eurozone|european\s+union|\beu\b|欧元|歐元", "EUR"),
    (r"russia|russian|россия|俄罗斯", "RUB"),
    (r"thailand|thai|ไทย|泰国", "THB"),
    (r"turkey|t[uü]rkiye|turkish|土耳其", "TRY"),
    (r"korea|korean|한국|韩国|韓國", "KRW"),
    (r"vietnam|viet\s*nam|việt", "VND"),
    (r"indonesia|indonesian", "IDR"),
    (r"malaysia|malaysian", "MYR"),
    (r"philippines|filipino", "PHP"),
    (r"south\s*africa", "ZAR"),
    (r"egypt", "EGP"),
    (r"nigeria", "NGN"),
    (r"pakistan", "PKR"),
    (r"israel", "ILS"),
    (r"saudi", "SAR"),
    (r"emirates|\buae\b|dubai", "AED"),
    (r"czech", "CZK"),
    (r"hungary|hungarian", "HUF"),
    (r"poland|polish", "PLN"),
    (r"sweden|swedish", "SEK"),
    (r"norway|norwegian", "NOK"),
    (r"denmark|danish", "DKK"),
)

#: Language -> most likely currency when a shared symbol is all there is.
_LANGUAGE_PRIOR: Dict[str, str] = {
    "zh": "CNY",
    "ja": "JPY",
    "ko": "KRW",
    "ru": "RUB",
    "th": "THB",
    "hi": "INR",
    "he": "ILS",
    "ar": "AED",
}

_ISO_TOKEN_RE = re.compile(
    r"(?<![A-Za-z])(" + "|".join(sorted(CURRENCY_NAMES, key=len, reverse=True)) + r")(?![A-Za-z])"
)
_SYMBOL_TOKEN_RE = re.compile(
    "(" + "|".join(re.escape(symbol) for symbol in sorted(SYMBOL_CODES, key=len, reverse=True)) + ")"
)

#: ``RMB`` prints on countless Chinese exports but is not an ISO code, so the
#: code scan above cannot see it. Normalised to ``CNY`` before scanning.
_RMB_RE = re.compile(r"(?<![A-Za-z])RMB(?![A-Za-z])", re.IGNORECASE)

#: Money-shaped contexts that make a bare three-letter token count as a
#: currency even in lower case or mixed case. Without such a context the
#: case-sensitive scan above stays authoritative: ``try again`` is prose and
#: ``Opening 100.00`` must never read as Peruvian soles.
_AMOUNT_CONTEXT_RE = re.compile(
    r"(?:amount|amt|total|sum|value|price|balance|debit|credit|charge|fee|"
    r"currency|curr|金额|金額|幣種|币种|余额|餘額|合计|總計|总计)"
    r"\s*[\(\[\-–:：/\s]*\s*([A-Za-z]{3})\b",
    re.IGNORECASE,
)
#: ``Amount (usd)``, ``total [eur]`` and ``1,234.56 usd`` — bracketed or glued
#: to a decimal number. The decimal requirement keeps ``2024``-style integers
#: and month abbreviations from matching.
_BRACKETED_ISO_RE = re.compile(r"[\(\[]\s*([A-Za-z]{3})\s*[\)\]]")
_TRAILING_ISO_RE = re.compile(r"\d[\d.,]*\.\d+\s*([A-Za-z]{3})\b")

#: Currencies whose minor-unit scale makes ordinary charges print in the
#: hundreds of thousands. Used only as a tie-break on ambiguous symbols.
_HIGH_DENOMINATION = frozenset({"JPY", "KRW", "VND", "IDR", "CLP", "ISK", "UZS", "KHR", "MMK"})


def _resolve_by_place(body: str, candidates: Sequence[str]) -> Optional[str]:
    """Pick the candidate justified by a place named in the document.

    Scans the place hints in order and returns the first candidate that both
    appears in ``candidates`` and is named by the text. Returns ``None`` when
    the document names no place that helps, which is the common case and must
    stay distinguishable from "resolved by elimination".
    """
    for pattern, code in _COUNTRY_HINTS:
        if code not in candidates:
            continue
        if re.search(pattern, body, re.IGNORECASE):
            return code
    return None


def _empty(reason: str) -> Dict[str, Any]:
    return {
        "code": None,
        "name": None,
        "symbol": None,
        "confidence": 0.0,
        "candidates": [],
        "mixed": [],
        "evidence": [reason],
        "detected": False,
    }


def detect_currency(
    text: str = "",
    *,
    language: Optional[str] = None,
    amounts: Optional[Sequence[float]] = None,
    declared: Optional[str] = None,
) -> Dict[str, Any]:
    """Determine the document's currency from explicit and contextual evidence.

    Args:
        text: Full extracted body. Currency marks are usually in the header,
            the totals block or the footer, so the whole text is scanned.
        language: Result of :func:`app.services.billflow.locale.detect_language`.
            Used only to break a tie between currencies that share a symbol.
        amounts: Parsed amounts, used to sanity-check magnitudes (a statement
            whose charges are all in the hundreds of thousands is unlikely to
            be in USD when the symbol is ambiguous).
        declared: A currency asserted by an upstream layer (for example a
            column header). Treated as evidence, not as truth.

    Returns:
        ``code``, ``name``, ``symbol``, ``confidence``, ``candidates``,
        ``mixed`` (other currencies also present), ``evidence``, ``detected``.
    """
    body = text or ""
    evidence: List[str] = []
    # ``RMB`` is a printed name, not an ISO code; fold it into CNY so the code
    # scan below sees Chinese exports the same way it sees "CNY".
    scan = _RMB_RE.sub("CNY", body)

    if declared:
        code = declared.upper()
        if code == "RMB":
            code = "CNY"
        if code in CURRENCY_NAMES:
            evidence.append(f"currency declared upstream as {code}")
            return {
                "code": code,
                "name": CURRENCY_NAMES[code],
                "symbol": _symbol_for(code),
                "confidence": 0.9,
                "candidates": [code],
                "mixed": [],
                "evidence": evidence,
                "detected": True,
            }

    # 1. Explicit ISO codes, weighted by how often they appear.
    iso_hits: Dict[str, int] = {}
    # Case-sensitive on purpose: "TRY" and "PEN" are also English words, and a
    # statement that says "try again" must not be read as Turkish lira.
    for match in _ISO_TOKEN_RE.finditer(scan):
        code = match.group(1)
        iso_hits[code] = iso_hits.get(code, 0) + 1
    # 1b. Lower-case or free-standing codes count only in money context:
    # "Amount (usd)", "1,234.56 eur", "total [gbp]". Prose like "try again"
    # has none of those shapes and stays excluded.
    if not iso_hits:
        for pattern in (_AMOUNT_CONTEXT_RE, _BRACKETED_ISO_RE, _TRAILING_ISO_RE):
            for match in pattern.finditer(scan):
                token = match.group(1)
                code = token.upper()
                if code == "RMB":
                    code = "CNY"
                if code not in CURRENCY_NAMES:
                    continue
                iso_hits[code] = iso_hits.get(code, 0) + 1
                if f"money-context token {token!r}" not in evidence:
                    evidence.append(f"money-context token {token!r} names {code}")
    if iso_hits:
        ranked = sorted(iso_hits.items(), key=lambda pair: (-pair[1], pair[0]))
        winner, count = ranked[0]
        mixed = [code for code, _ in ranked[1:]]
        evidence.append(f"ISO code {winner} appears {count} time(s)")
        if mixed:
            evidence.append("other currency codes also appear: " + ", ".join(mixed))
        return {
            "code": winner,
            "name": CURRENCY_NAMES.get(winner, winner),
            "symbol": _symbol_for(winner),
            "confidence": 0.9 if count >= 2 and not mixed else 0.78,
            "candidates": [code for code, _ in ranked],
            "mixed": mixed,
            "evidence": evidence,
            "detected": True,
        }

    # 2. Names that map to exactly one currency, e.g. 人民币 or "euros".
    word_hits: Dict[str, int] = {}
    for pattern, code in _CURRENCY_WORDS:
        hits = len(re.findall(pattern, scan, re.IGNORECASE))
        if hits:
            word_hits[code] = word_hits.get(code, 0) + hits
    if word_hits:
        ranked = sorted(word_hits.items(), key=lambda pair: (-pair[1], pair[0]))
        winner, count = ranked[0]
        evidence.append(f"currency name for {winner} appears {count} time(s)")
        return {
            "code": winner,
            "name": CURRENCY_NAMES.get(winner, winner),
            "symbol": _symbol_for(winner),
            "confidence": 0.8,
            "candidates": [code for code, _ in ranked],
            "mixed": [code for code, _ in ranked[1:]],
            "evidence": evidence,
            "detected": True,
        }

    # 2b. Names shared by several currencies. A place hint settles them; without
    # one the honest answer is "ambiguous", not a guess.
    ambiguous_candidates: List[str] = []
    for pattern, candidates in _AMBIGUOUS_WORDS:
        if not re.search(pattern, scan, re.IGNORECASE):
            continue
        resolved = _resolve_by_place(scan, candidates)
        if resolved:
            evidence.append(f"'{pattern}' is narrowed to {resolved} by a place named in the document")
            return {
                "code": resolved,
                "name": CURRENCY_NAMES.get(resolved, resolved),
                "symbol": _symbol_for(resolved),
                "confidence": 0.72,
                "candidates": list(candidates),
                "mixed": [],
                "evidence": evidence,
                "detected": True,
            }
        ambiguous_candidates = list(candidates)
        evidence.append(
            "the document names a currency that several countries share ("
            + ", ".join(candidates)
            + ") with no place to disambiguate it"
        )
        break

    # 3. Symbols, disambiguated by place hints, then by language.
    symbol_hits: Dict[str, int] = {}
    for match in _SYMBOL_TOKEN_RE.finditer(scan):
        symbol = match.group(1)
        symbol_hits[symbol] = symbol_hits.get(symbol, 0) + 1
    if not symbol_hits:
        if ambiguous_candidates:
            return {
                "code": None,
                "name": None,
                "symbol": None,
                "confidence": 0.0,
                "candidates": ambiguous_candidates,
                "mixed": [],
                "evidence": evidence,
                "detected": False,
            }
        return _empty("no currency code, name or symbol was found")

    symbol = max(sorted(symbol_hits), key=lambda item: symbol_hits[item])
    candidates = list(SYMBOL_CODES.get(symbol, ()))
    evidence.append(f"symbol '{symbol}' appears {symbol_hits[symbol]} time(s)")

    if len(candidates) == 1:
        code = candidates[0]
        evidence.append(f"'{symbol}' maps to a single currency")
        return {
            "code": code,
            "name": CURRENCY_NAMES.get(code, code),
            "symbol": symbol,
            "confidence": 0.85,
            "candidates": candidates,
            "mixed": [],
            "evidence": evidence,
            "detected": True,
        }

    resolved = _resolve_by_place(scan, candidates)
    if resolved:
        evidence.append(f"document mentions a place that uses {resolved}")
        return {
            "code": resolved,
            "name": CURRENCY_NAMES.get(resolved, resolved),
            "symbol": symbol,
            "confidence": 0.8,
            "candidates": candidates,
            "mixed": [],
            "evidence": evidence,
            "detected": True,
        }

    prior = _LANGUAGE_PRIOR.get((language or "").lower())
    if prior and prior in candidates:
        evidence.append(f"{LANGUAGE_NAMES_SAFE(prior)} is the default for this language")
        return {
            "code": prior,
            "name": CURRENCY_NAMES.get(prior, prior),
            "symbol": symbol,
            "confidence": 0.62,
            "candidates": candidates,
            "mixed": [],
            "evidence": evidence,
            "detected": True,
        }

    # Magnitude tie-break: charges in the hundreds of thousands are how
    # high-denomination currencies print everyday amounts. Only used when the
    # symbol is ambiguous and nothing else settled it.
    finite = [abs(a) for a in (amounts or []) if a is not None and a == a]
    if finite:
        median_amount = sorted(finite)[len(finite) // 2]
        if median_amount >= 100_000:
            rich = [code for code in candidates if code in _HIGH_DENOMINATION]
            if rich and rich[0] != candidates[0]:
                evidence.append(
                    f"median charge {median_amount:,.0f} is large for {candidates[0]}; "
                    f"{rich[0]} prints everyday amounts at that scale"
                )
                return {
                    "code": rich[0],
                    "name": CURRENCY_NAMES.get(rich[0], rich[0]),
                    "symbol": symbol,
                    "confidence": 0.55,
                    "candidates": rich + [code for code in candidates if code not in rich],
                    "mixed": [],
                    "evidence": evidence,
                    "detected": True,
                }

    # A bare "$" in an English statement is USD in practice, but the audit has
    # to record that the other candidates were impossible to exclude.
    default = candidates[0]
    evidence.append(
        f"'{symbol}' could not be narrowed beyond {', '.join(candidates[:5])}; "
        f"reporting {default} with low confidence"
    )
    return {
        "code": default,
        "name": CURRENCY_NAMES.get(default, default),
        "symbol": symbol,
        "confidence": 0.45,
        "candidates": candidates,
        "mixed": [],
        "evidence": evidence,
        "detected": True,
    }


def LANGUAGE_NAMES_SAFE(code: str) -> str:  # noqa: N802 - reads as a proper noun
    """Language name without importing the locale module (avoids a cycle)."""
    return {
        "zh": "Chinese",
        "ja": "Japanese",
        "ko": "Korean",
        "ru": "Russian",
        "th": "Thai",
        "hi": "Hindi",
        "he": "Hebrew",
        "ar": "Arabic",
    }.get(code, code.upper())


def _symbol_for(code: str) -> Optional[str]:
    """Return the one symbol that unambiguously means ``code``, if any."""
    for symbol, codes in SYMBOL_CODES.items():
        if codes == (code,):
            return symbol
    return None


def currency_label(currency: Optional[Dict[str, Any]]) -> str:
    """Human-readable label used in the audit summary."""
    if not currency or not currency.get("code"):
        return "Undetected currency"
    name = currency.get("name") or currency["code"]
    return f"{currency['code']} ({name})"


__all__ = [
    "CURRENCY_NAMES",
    "SYMBOL_CODES",
    "currency_label",
    "detect_currency",
]
