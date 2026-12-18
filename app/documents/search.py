"""Finding the passages that answer a question: BM25 keyword ranking, and joining it with the
ranking by meaning (pgvector, in service.find) when an embedding model is set up.

BM25 runs over one person's own chunks, decrypted in memory for the query, so it needs no
word index in the database (which would have to hold their words in the clear) and no
embedding model. A personal collection is small enough for this to be fast.
"""

import math
import re
from collections import Counter

STOP = frozenset("""
a about above after again all am an and any are as at be because been before being below
between both but by can could did do does doing down during each few for from further
had has have having he her here hers him his how i if in into is it its just me more
most my no nor not of off on once only or other our out over own same she should so some
such than that the their them then there these they this those through to too under
until up very was we were what when where which while who whom why will with would you
your yours tell show give find please
""".split())


def tokens(text: str) -> list[str]:
    """Lower-case words without filler, with a plural 's' trimmed so "reports" finds "report"."""
    out = []
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        if word in STOP or len(word) < 2:
            continue
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        out.append(word)
    return out


def rank(query: str, docs: list[tuple[str, str]], k: int = 4) -> list[tuple[str, float]]:
    """The k best (key, score) among (key, text) pairs; only ones sharing a word with the query."""
    terms = set(tokens(query))
    if not terms or not docs:
        return []
    bags = [(key, Counter(tokens(text))) for key, text in docs]
    n = len(bags)
    average = sum(sum(b.values()) for _, b in bags) / n or 1
    df = {t: sum(1 for _, b in bags if t in b) for t in terms}
    scored = []
    for key, bag in bags:
        length = sum(bag.values())
        score = 0.0
        for term in terms:
            tf = bag.get(term, 0)
            if not tf:
                continue
            idf = math.log(1 + (n - df[term] + 0.5) / (df[term] + 0.5))
            score += idf * tf * 2.5 / (tf + 1.5 * (0.25 + 0.75 * length / average))
        if score > 0:
            scored.append((key, score))
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:k]


RANK_DAMPING = 5  # low, so the top of one list beats a passage near the bottom of both


def fuse(rankings: list[list[str]], k: int = 4) -> list[str]:
    """The k best keys from several best-first lists (reciprocal rank fusion): a key scores more
    the higher it stands in each list, so one found by words and by meaning comes first."""
    scores: dict[str, float] = {}
    for ranking in rankings:
        for place, key in enumerate(ranking, start=1):
            scores[key] = scores.get(key, 0.0) + 1 / (RANK_DAMPING + place)
    return sorted(scores, key=lambda key: scores[key], reverse=True)[:k]
