"""Find the thing somebody named: a timer, a reminder, an ingredient or an item on the shopping list.

Whole words only: "tea" is not in "steak" and "salt" is not in "unsalted butter", but "egg" is in "large eggs".
"""
from __future__ import annotations

import difflib
import re


def holds(text: str, words: str) -> bool:
    """True when `words` stand in `text` as whole words, singular or plural. Both in lower case."""
    return bool(words) and bool(re.search(rf"\b{re.escape(words)}(?:e?s)?\b", text))


def find(want: str, names: list[str], cutoff: float | None = None, inner: int = 1) -> int | None:
    """Index of the name that `want` means, or None: the same name, then a name that holds `want`, then a name
    of at least `inner` letters that `want` holds, then (with a cutoff) the closest spelling, for misheard words."""
    want, low = want.lower().strip(), [n.lower() for n in names]
    if not want:
        return None
    for fits in (lambda n: n == want, lambda n: holds(n, want), lambda n: len(n) >= inner and holds(want, n)):
        for i, n in enumerate(low):
            if fits(n):
                return i
    if cutoff is None:
        return None
    # one inside the other, but not as a word, is another thing ("ice", "rice"), not a misheard one
    near = [n for n in low if want not in n[1:] and n not in want[1:]]
    close = difflib.get_close_matches(want, near, n=1, cutoff=cutoff)
    return low.index(close[0]) if close else None
