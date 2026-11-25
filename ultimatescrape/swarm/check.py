"""Deterministic helpers for page-grounded verification.

A model's verdict is only as good as its evidence. In page mode the verifier is
shown the cited page's own text and must quote it; this module decides, in code,
whether that quote is actually on the page, and which part of a long page the
verifier gets to read.
"""

from __future__ import annotations

import re
import unicodedata

_PUNCT = str.maketrans(
    {
        "‘": "'",
        "’": "'",
        "“": '"',
        "”": '"',
        "–": "-",
        "—": "-",
        " ": " ",
    }
)
_WORD = re.compile(r"[\w%.,]+", re.UNICODE)


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").translate(_PUNCT).lower()
    return " ".join(text.split())


def _words(text: str) -> list[str]:
    return [w.strip(".,") for w in _WORD.findall(normalise(text)) if w.strip(".,")]


def quote_in_page(quote: str, page: str, *, shingle: int = 5, min_share: float = 0.8) -> bool:
    """True when ``quote`` is on ``page``: verbatim after normalising case, spacing and
    typographic punctuation, or (for quotes of 6+ words) when at least 80% of its
    5-word shingles appear on the page, which tolerates an elided clause or a line
    break inside a table cell but not a paraphrase.
    """
    q = normalise(quote).strip(" .\"'")
    if len(q) < 12 or not page:
        return False
    p = normalise(page)
    if q in p:
        return True
    qw, pw = _words(quote), _words(page)
    if len(qw) < 6:
        return False
    page_shingles = {tuple(pw[i : i + shingle]) for i in range(max(0, len(pw) - shingle + 1))}
    grams = [tuple(qw[i : i + shingle]) for i in range(len(qw) - shingle + 1)]
    return bool(grams) and sum(g in page_shingles for g in grams) / len(grams) >= min_share


def excerpt(page: str, claim_text: str, *, limit: int) -> str:
    """The page itself when it fits, else the passages that share the most terms
    (and every number) with the claim, in page order, up to ``limit`` characters."""
    if len(page) <= limit:
        return page
    terms = {w for w in _words(claim_text) if len(w) > 3 or any(c.isdigit() for c in w)}
    chunks = [c for c in re.split(r"(?<=[.!?])\s+|\n+", page) if c.strip()]
    windows: list[str] = []
    buf = ""
    for c in chunks:  # ~500-char windows keep a sentence with its neighbours
        buf = f"{buf} {c}".strip()
        if len(buf) >= 500:
            windows.append(buf)
            buf = ""
    if buf:
        windows.append(buf)

    def score(w: str) -> int:
        ws = set(_words(w))
        return sum(2 if any(ch.isdigit() for ch in t) else 1 for t in terms if t in ws)

    ranked = sorted(range(len(windows)), key=lambda i: (-score(windows[i]), i))
    keep: set[int] = set()
    used = 0
    for i in ranked:
        if used + len(windows[i]) > limit:
            continue
        keep.add(i)
        used += len(windows[i]) + 5
    return "\n[...]\n".join(windows[i] for i in sorted(keep))


def is_numeric(finding: dict, fields: tuple[str, ...]) -> bool:
    return any(finding.get(f) not in (None, "", [], {}) for f in fields)


def claim_key(finding: dict, url: str | None) -> str:
    from .merge import normalize_url

    text = finding.get("summary") or finding.get("name") or ""
    return f"{normalize_url(url) if url else ''}|{normalise(str(text))}"
