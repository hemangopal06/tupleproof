"""Text as MySQL's default collation compares it: ``'Café'``, ``'CAFE'`` and ``'cafe'`` are equal."""

from __future__ import annotations

import unicodedata

#: Letters that Unicode does not take apart and the collation does. Checked against MySQL 8.0.
_ALSO = str.maketrans({"æ": "ae", "œ": "oe", "ø": "o", "ð": "d", "đ": "d", "ħ": "h", "ł": "l", "ŀ": "l"})


def fold(text: str) -> str:
    """Without letter case and accents."""
    if text.isascii():
        return text.lower()
    apart = unicodedata.normalize("NFKD", text.casefold().translate(_ALSO))
    return "".join(c for c in apart if not unicodedata.combining(c)).casefold().translate(_ALSO)
