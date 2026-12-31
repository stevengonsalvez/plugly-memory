"""Word search over the notes: what `reflect search` falls back to when the
graph extras (networkx, nano-graphrag, sentence-transformers) are not installed.

Standard library only. SQLite FTS5 ranks the notes with BM25 (title counts
five times a body word, plural and verb endings are folded by the porter
stemmer). When this SQLite was built without FTS5 a plain ranked word match
does the same job, only slower and without stemming beyond a trailing "s".

The result has the shape the graph engine gives back (whole notes joined by
the chunk separator), so every caller of `reflect search --format json`
reads it the same way.
"""

from __future__ import annotations

import math
import re
import sqlite3
from collections import Counter
from pathlib import Path

CHUNK_SEPARATOR = "--New Chunk--"

# Words that carry no topic. A query made only of these matches nothing.
_STOP = frozenset(
    "a an and are as at be but by can could do does for from had has have how i if in into is it its "
    "me my no not of on or our so than that the their then there these this to up was we were what "
    "when where which who why will with would you your about after again all also any been before "
    "being both did doing down each few get got just more most now off once only other out over own "
    "same should some such too under until very while".split()
)
_WORD = re.compile(r"\w+")
_TITLE = re.compile(r"^title:\s*[\"']?(.+?)[\"']?\s*$", re.MULTILINE)


def query_words(query: str) -> list[str]:
    """Distinct topic words of a query, in order; hyphens and dots split words."""
    seen: dict[str, None] = {}
    for w in _WORD.findall(query.lower()):
        if len(w) > 1 and w not in _STOP:
            seen.setdefault(w)
    return list(seen)


def _read_notes(docs_dir: Path) -> list[tuple[str, str, str]]:
    """(name, title, text) for each readable note; an unreadable file is skipped."""
    notes = []
    for path in sorted(docs_dir.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        m = _TITLE.search(text[:2000])
        notes.append((path.name, m.group(1) if m else "", text))
    return notes


def _need(distinct_words: int) -> int:
    """Query words a note must hold: two, or one for a query of fewer than three words.

    A single shared word such as "time" is not a match."""
    return 2 if distinct_words >= 3 else 1


def _rank_fts5(notes: list[tuple[str, str, str]], words: list[str], limit: int) -> list[int]:
    db = sqlite3.connect(":memory:")
    try:
        # Words that stem alike ("cache", "caches") are one word for the coverage count.
        db.execute("CREATE VIRTUAL TABLE q USING fts5(w, tokenize='porter unicode61')")
        db.executemany("INSERT INTO q(rowid, w) VALUES (?, ?)", list(enumerate(words)))
        db.execute("CREATE VIRTUAL TABLE v USING fts5vocab(q, 'instance')")
        stems: dict[int, list[str]] = {}
        for term, doc, _col, _off in db.execute("SELECT term, doc, col, offset FROM v ORDER BY doc, offset"):
            stems.setdefault(int(doc), []).append(term)
        words = _first_per_stem(words, stems)
        db.execute("CREATE VIRTUAL TABLE n USING fts5(title, body, tokenize='porter unicode61')")
        db.executemany("INSERT INTO n(rowid, title, body) VALUES (?, ?, ?)",
                       [(i, t, x) for i, (_, t, x) in enumerate(notes)])
        quoted = ['"' + w.replace('"', "") + '"' for w in words]
        covered: Counter[int] = Counter()  # note -> how many distinct query words it holds
        for q in quoted:
            covered.update(r[0] for r in db.execute("SELECT rowid FROM n WHERE n MATCH ?", (q,)))
        rows = db.execute("SELECT rowid FROM n WHERE n MATCH ? ORDER BY bm25(n, 5.0, 1.0)",
                          (" OR ".join(quoted),)).fetchall()
        need = _need(len(words))
        return [r[0] for r in rows if covered[r[0]] >= need][:limit]
    finally:
        db.close()


def _first_per_stem(words: list[str], stems: dict[int, list[str]]) -> list[str]:
    seen: dict[tuple[str, ...], str] = {}
    for i, w in enumerate(words):
        seen.setdefault(tuple(stems.get(i, [w])), w)
    return list(seen.values())


def _stem(w: str) -> str:
    return w[:-1] if len(w) > 3 and w.endswith("s") else w


def _rank_plain(notes: list[tuple[str, str, str]], words: list[str], limit: int) -> list[int]:
    stems = list(dict.fromkeys(_stem(w) for w in words))
    counts = []
    df: Counter[str] = Counter()
    for _, title, text in notes:
        seen = Counter(_stem(w) for w in _WORD.findall(text.lower()))
        df.update(seen.keys())
        counts.append((seen, {_stem(w) for w in _WORD.findall(title.lower())}))
    n, need = len(notes), _need(len(stems))
    scored = []
    for i, (seen, in_title) in enumerate(counts):
        score, covered = 0.0, 0
        for s in stems:
            tf = seen.get(s, 0)
            if tf:
                covered += 1
                idf = math.log(1 + (n - df[s] + 0.5) / (df[s] + 0.5))
                score += idf * (1 + math.log(tf)) * (5.0 if s in in_title else 1.0)
        if covered >= need:
            scored.append((-score, i))
    return [i for _, i in sorted(scored)[:limit]]


def search_context(docs_dir: Path, query: str, limit: int = 10) -> str:
    """Whole notes best matching the query, best first, joined by the chunk separator.

    Empty string when the query has no topic words or nothing matches.
    """
    words = query_words(query)
    if not words or limit < 1 or not docs_dir.is_dir():
        return ""
    notes = _read_notes(docs_dir)
    try:
        order = _rank_fts5(notes, words, limit)
    except sqlite3.Error:  # no FTS5 in this SQLite build
        order = _rank_plain(notes, words, limit)
    return f"\n{CHUNK_SEPARATOR}\n".join(notes[i][2].strip() for i in order)
