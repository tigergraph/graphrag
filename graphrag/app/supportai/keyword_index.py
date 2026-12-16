# Copyright (c) 2026 TigerGraph, Inc.
#
# This program may be redistributed and/or modified under the terms of the GNU
# Affero General Public License as published by the Free Software Foundation,
# either version 3 of the License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE. See the GNU Affero General Public License for more
# details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""In-memory BM25 keyword index over document chunks (GML-2367).

Keyword search is enabled per graph with the ``keyword_search`` setting. The
index is built from the text of the graph's chunks (their Content vertices);
nothing is written to the graph. One index is kept in memory per graph and
saved with the graph's data (``configs/graph_data/<graph>/``), so a
restart loads it instead of building it again.

Words are stemmed by the language of their script. Latin-script words are
stemmed by the language most of the documents' Latin-script text is written
in, detected when the index is built (``keyword_language`` sets it instead). The index also keeps the abbreviation
pairs the documents define ("Return on Equity (ROE)") and the initials of
the capitalized names in the text ("Martin Luther King"). A query word that
no chunk contains is searched as the closest indexed word. An abbreviation
also searches its long form (and the other way round), and a query word in
capitals ("MLK") also searches the names with those initials, with a lower
weight.

An index is built by ``build_keyword_index`` or on first use, and checked
again at most every ``_RECHECK_SECONDS`` with one small query: chunks added
since the last check are added to the index; a deleted or rewritten chunk
builds the index again. A saved index is used when its tokenizer and, when
the graph sets ``keyword_language``, language match; the check then brings
it up to date. ``invalidate_keyword_index`` drops the index and its file.
"""

from __future__ import annotations

import gzip
import heapq
import json
import logging
import math
import os
import threading
import time
from collections import Counter
from dataclasses import dataclass, field, replace

import regex

from common.config import get_graphrag_config
from common.utils.chunk_context import HEADING_PATH_ATTR
from common.utils.keyword_text import find_abbreviations, find_name_initials
from common.utils import keyword_tokens
from common.utils.keyword_tokens import (
    DEFAULT_LANGUAGE,
    Analyzer,
    detect_language,
    is_word,
    stem_languages,
)

logger = logging.getLogger(__name__)

_RECHECK_SECONDS = 60
# A chunk's epoch_added is taken when ingest creates it, and the chunk is
# written later in a batch, so it can arrive with an epoch older than one a
# check already saw. A check that finds changes also reads chunks this many
# seconds older; a chunk later than that makes the counts differ, and the
# index is built again.
_EPOCH_SLACK_SECONDS = 120
_INDEX_FILE = "keyword_index.json.gz"
# What a saved index holds besides the tokenizer; change it when _load
# indexes other text, so saved indexes are built again.
_INDEX_CONTENT = "path+text"
K1 = 1.2
B = 0.75
# Weight of a term added from an abbreviation pair, against 1 for a query term.
EXPANSION_WEIGHT = 0.5
# Long forms kept for each abbreviation: the most frequent ones.
_MAX_LONG_FORMS = 2
# Names kept for the same initials: the most frequent ones.
_MAX_NAMES = 3


@dataclass
class BM25Index:
    ids: list[str] = field(default_factory=list)
    lengths: list[int] = field(default_factory=list)
    postings: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    avg_length: float = 0.0
    # Abbreviation term -> the term lists of its long forms, from the text.
    abbreviations: dict[str, list[list[str]]] = field(default_factory=dict)
    # Initials term -> the term lists of the names they stand for: "mlk" for
    # "Martin Luther King". Used only for a query word written in capitals.
    initials: dict[str, list[list[str]]] = field(default_factory=dict)
    # The analyzer version the index was built with.
    version: str = ""
    # epoch_added of each chunk, in the order of ``ids``.
    epochs: list[int] = field(default_factory=list)
    # How often the text defines each pair; ``abbreviations`` and
    # ``initials`` keep the most frequent ones.
    pair_counts: dict[str, Counter] = field(default_factory=dict)
    name_counts: dict[str, Counter] = field(default_factory=dict)
    _long_forms: dict | None = field(default=None, repr=False, compare=False)
    _vocab: dict | None = field(default=None, repr=False, compare=False)
    _positions: dict | None = field(default=None, repr=False, compare=False)

    @classmethod
    def build(cls, docs: list[tuple[str, list[str]]],
              epochs: list[int] | None = None) -> "BM25Index":
        index = cls()
        index._append(docs, epochs)
        return index

    def _append(self, docs: list[tuple[str, list[str]]], epochs: list[int] | None) -> None:
        for chunk_id, tokens in docs:
            pos = len(self.ids)
            self.ids.append(chunk_id)
            self.lengths.append(len(tokens))
            for term, tf in Counter(tokens).items():
                self.postings.setdefault(term, []).append((pos, tf))
        self.epochs.extend(epochs if epochs is not None else [0] * len(docs))
        self.avg_length = (sum(self.lengths) / len(self.lengths)) if self.lengths else 0.0

    def with_docs(self, docs: list[tuple[str, list[str]]], epochs: list[int],
                  pairs: dict[str, Counter], names: dict[str, Counter]) -> "BM25Index":
        """A new index with ``docs`` added. Searches read the current index
        without a lock, so it is left as it is: only the posting lists that
        change are copied."""
        index = BM25Index(
            ids=list(self.ids), lengths=list(self.lengths), postings=dict(self.postings),
            version=self.version, epochs=list(self.epochs),
            pair_counts=_merged_counts(self.pair_counts, pairs),
            name_counts=_merged_counts(self.name_counts, names),
        )
        for term in {t for _, tokens in docs for t in tokens}:
            if term in index.postings:
                index.postings[term] = list(index.postings[term])
        index._append(docs, epochs)
        index._set_pairs()
        return index

    def _set_pairs(self) -> None:
        self.abbreviations = {
            abbr: [list(form) for form, _ in forms.most_common(_MAX_LONG_FORMS)]
            for abbr, forms in self.pair_counts.items()
        }
        self.initials = {
            abbr: [list(name) for name, _ in found.most_common(_MAX_NAMES)]
            for abbr, found in self.name_counts.items()
        }

    def position(self, chunk_id: str) -> int | None:
        if self._positions is None:
            self._positions = {cid: pos for pos, cid in enumerate(self.ids)}
        return self._positions.get(chunk_id)

    def __len__(self) -> int:
        return len(self.ids)

    def search(self, tokens: list[str], top_k: int,
               extra: dict[str, float] | None = None) -> list[tuple[str, float]]:
        """``(chunk_id, score)`` of the ``top_k`` best chunks for ``tokens``,
        and for the ``extra`` terms with their weights."""
        n = len(self.ids)
        if not n or top_k <= 0:
            return []
        weights = dict.fromkeys(tokens, 1.0)
        for term, w in (extra or {}).items():
            weights.setdefault(term, w)
        scores: dict[int, float] = {}
        for term, weight in weights.items():
            posting = self.postings.get(term)
            if not posting:
                continue
            df = len(posting)
            idf = weight * math.log(1 + (n - df + 0.5) / (df + 0.5))
            for pos, tf in posting:
                norm = K1 * (1 - B + B * self.lengths[pos] / self.avg_length)
                scores[pos] = scores.get(pos, 0.0) + idf * tf * (K1 + 1) / (tf + norm)
        best = heapq.nlargest(top_k, scores.items(), key=lambda kv: kv[1])
        return [(self.ids[pos], score) for pos, score in best]

    def _idf(self, term: str) -> float:
        n = len(self.ids)
        df = len(self.postings.get(term) or ())
        return math.log(1 + (n - df + 0.5) / (df + 0.5))

    def _holders(self, term: str) -> set[int]:
        return {p for p, _ in self.postings.get(term) or ()}

    def match(self, tokens: list[str], top_k: int, extra: dict[str, float] | None = None,
              forms: dict[str, list[list[str]]] | None = None) -> KeywordMatch:
        """``search`` with the term coverage of its results. Coverage counts
        the query terms only, not the ``extra`` terms. A chunk that holds all
        the terms of one of a query term's ``forms`` (the long form of an
        abbreviation) counts as holding that query term."""
        chunks = self.search(tokens, top_k, extra)
        terms = list(dict.fromkeys(tokens))
        out = KeywordMatch(chunks=chunks, query_terms=len(terms))
        holders = {t: self._holders(t) for t in terms}
        for t, alternatives in (forms or {}).items():
            if t in holders:
                for form in alternatives:
                    holders[t] |= set.intersection(*(self._holders(x) for x in form))
        out.absent_terms = [t for t in terms if not holders[t]]
        if not terms or not chunks:
            out.missing_terms = terms
            return out
        weight = {t: self._idf(t) for t in terms}
        total = sum(weight.values()) or 1.0
        found = {cid: {t for t in terms if self.position(cid) in holders[t]} for cid, _ in chunks}
        best = found[chunks[0][0]]
        union = set().union(*found.values())
        out.coverage = sum(weight[t] for t in best) / total
        out.union_coverage = sum(weight[t] for t in union) / total
        out.top_score_ratio = chunks[0][1] / (total * (K1 + 1))
        out.missing_terms = sorted((t for t in terms if t not in union),
                                   key=lambda t: -weight[t])
        return out

    def forms_of(self, term: str, capitals: frozenset = frozenset()) -> list[list[str]]:
        """The long forms of ``term`` as an abbreviation the documents define;
        for a term in ``capitals`` (written in capitals in the query) that no
        pair defines, the names with those initials."""
        forms = self.abbreviations.get(term)
        if not forms and term in capitals:
            forms = self.initials.get(term)
        return list(forms or ())

    def expansions(self, terms: list[str], capitals: frozenset = frozenset()) -> dict[str, float]:
        """Terms to add with a lower weight: the long forms of an
        abbreviation (see ``forms_of``), and the abbreviation of a long form."""
        present = set(terms)
        extra: dict[str, float] = {}
        for term in present:
            for form in self.forms_of(term, capitals):
                for t in form:
                    if t not in present:
                        extra[t] = EXPANSION_WEIGHT
        if not self.abbreviations:
            return extra
        if self._long_forms is None:
            by_first: dict[str, list[tuple[tuple[str, ...], str]]] = {}
            for abbr, forms in self.abbreviations.items():
                for form in forms:
                    by_first.setdefault(form[0], []).append((tuple(form), abbr))
            self._long_forms = by_first
        for i, term in enumerate(terms):
            for form, abbr in self._long_forms.get(term, ()):
                if tuple(terms[i:i + len(form)]) == form and abbr not in present:
                    extra[abbr] = EXPANSION_WEIGHT
        return extra

    def correction(self, term: str) -> str | None:
        """The indexed word closest to ``term`` (edit distance 1, or 2 for
        words of 8 letters or more), the most frequent one on a tie. Only for
        whole words of 4 letters or more without digits."""
        if (len(term) < 4 or not is_word(term) or any(c.isdigit() for c in term)
                or term in self.postings):
            return None
        if self._vocab is None:
            by_len: dict[int, list[str]] = {}
            for t in self.postings:
                if len(t) >= 3 and is_word(t) and not any(c.isdigit() for c in t):
                    by_len.setdefault(len(t), []).append(t)
            self._vocab = by_len
        from rapidfuzz import process
        from rapidfuzz.distance import Levenshtein
        max_dist = 1 if len(term) < 8 else 2
        best = None
        for length in range(len(term) - max_dist, len(term) + max_dist + 1):
            choices = self._vocab.get(length)
            if not choices:
                continue
            for cand, dist, _ in process.extract(term, choices, scorer=Levenshtein.distance,
                                                 score_cutoff=max_dist, limit=5):
                key = (dist, -len(self.postings[cand]))
                if best is None or key < best[0]:
                    best = (key, cand)
        return best[1] if best else None


@dataclass
class KeywordMatch:
    """Keyword search results with how well they match the query.

    BM25 scores have no fixed scale: they grow with the number and rarity of
    the query words. The match is judged by term coverage instead: the share
    of the query's weight (the IDF of each distinct query word) found in the
    results. A query word that no chunk contains has the highest weight.
    """
    chunks: list[tuple[str, float]] = field(default_factory=list)
    # Weighted share of the query words in the best chunk, and in all results.
    coverage: float = 0.0
    union_coverage: float = 0.0
    # Best score divided by the largest score the query could get.
    top_score_ratio: float = 0.0
    # Query words that no returned chunk contains, most distinctive first.
    missing_terms: list[str] = field(default_factory=list)
    # Query words that no chunk of the graph contains.
    absent_terms: list[str] = field(default_factory=list)
    query_terms: int = 0
    # (query word, indexed word searched instead) for misspelled words.
    corrections: list[tuple[str, str]] = field(default_factory=list)

    @property
    def strength(self) -> str:
        return match_strength(self)


# Coverage cutoffs for the match strength, set from labelled eval questions:
# at STRONG_COVERAGE or more, the passages held every fact of the reference
# answer for most questions; below WEAK_COVERAGE, for few.
STRONG_COVERAGE = 0.45
WEAK_COVERAGE = 0.3


def match_strength(match: "KeywordMatch") -> str:
    """``strong``, ``partial``, ``weak`` or ``none``. Strong means the best
    passage holds nearly all distinctive words of the query; it does not mean
    the passage answers the question."""
    if not match.chunks or not match.query_terms:
        return "none"
    if match.coverage >= STRONG_COVERAGE:
        return "strong"
    if match.coverage >= WEAK_COVERAGE:
        return "partial"
    return "weak"


@dataclass
class _Entry:
    index: BM25Index
    chunk_count: int
    checked_at: float
    built_at: float
    build_seconds: float
    # The largest chunk epoch_added the index has seen.
    max_epoch: int = 0
    # Chunks found without text yet: {chunk id: epoch_added}. A later check
    # reads them again.
    pending: dict[str, int] = field(default_factory=dict)
    updated_at: float = 0.0


_indexes: dict[str, _Entry] = {}
_lock = threading.Lock()
# Saved indexes of another format are built again.
_FORMAT = 2


def _merged_counts(base: dict[str, Counter], more: dict[str, Counter]) -> dict[str, Counter]:
    out = dict(base)
    for key, counts in more.items():
        out[key] = out[key] + counts if key in out else Counter(counts)
    return out


def _counts_to_json(counts: dict[str, Counter]) -> dict:
    return {k: [[list(form), n] for form, n in c.items()] for k, c in counts.items()}


def _counts_from_json(data: dict) -> dict[str, Counter]:
    return {k: Counter({tuple(form): n for form, n in rows}) for k, rows in data.items()}


def _index_path(graphname: str) -> str:
    return os.path.join("configs", "graph_data", graphname, _INDEX_FILE)


def _save(graphname: str, entry: _Entry) -> None:
    path = _index_path(graphname)
    data = {
        "format": _FORMAT,
        "tokenizer": entry.index.version,
        "content": _INDEX_CONTENT,
        "chunk_count": entry.chunk_count,
        "max_epoch": entry.max_epoch,
        "built_at": entry.built_at,
        "build_seconds": entry.build_seconds,
        "updated_at": entry.updated_at,
        "pending": entry.pending,
        "ids": entry.index.ids,
        "epochs": entry.index.epochs,
        "lengths": entry.index.lengths,
        "postings": entry.index.postings,
        "pair_counts": _counts_to_json(entry.index.pair_counts),
        "name_counts": _counts_to_json(entry.index.name_counts),
    }
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp"
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    except OSError as e:
        logger.warning(f"keyword index for {graphname} not saved: {e}")


def _load_saved(graphname: str, now: float) -> _Entry | None:
    """The saved index, if it matches the analyzer. It may miss chunks
    added since it was saved; the next check adds them."""
    path = _index_path(graphname)
    if not os.path.exists(path):
        return None
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        logger.warning(f"saved keyword index for {graphname} unreadable: {e}")
        return None
    if (data.get("format") != _FORMAT
            or not _version_fits(str(data.get("tokenizer") or ""), graphname)
            or data.get("content") != _INDEX_CONTENT):
        return None
    ids, lengths = data["ids"], data["lengths"]
    index = BM25Index(
        ids=ids,
        lengths=lengths,
        postings={t: [tuple(p) for p in ps] for t, ps in data["postings"].items()},
        avg_length=(sum(lengths) / len(lengths)) if lengths else 0.0,
        version=data["tokenizer"],
        epochs=data["epochs"],
        pair_counts=_counts_from_json(data.get("pair_counts") or {}),
        name_counts=_counts_from_json(data.get("name_counts") or {}),
    )
    index._set_pairs()
    logger.info(f"keyword index for {graphname}: loaded {len(index)} chunks from {path}")
    return _Entry(index, data["chunk_count"], now, data.get("built_at", now),
                  data.get("build_seconds", 0.0), int(data.get("max_epoch") or 0),
                  pending=data.get("pending") or {}, updated_at=data.get("updated_at") or 0.0)


def _remove_saved(graphname: str) -> None:
    try:
        os.remove(_index_path(graphname))
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.warning(f"saved keyword index for {graphname} not removed: {e}")


def keyword_search_enabled(graphname: str) -> bool:
    return bool(get_graphrag_config(graphname).get("keyword_search", False))


_analyzers: dict[str, Analyzer] = {}


def _analyzer(language: str) -> Analyzer:
    analyzer = _analyzers.get(language)
    if analyzer is None:
        analyzer = _analyzers.setdefault(language, Analyzer(language))
    return analyzer


def language_setting(graphname: str) -> str | None:
    """The graph's ``keyword_language`` setting, or ``None`` when the
    language is detected from the documents (the default)."""
    value = str(get_graphrag_config(graphname).get("keyword_language") or "").strip().lower()
    if not value or value == "auto":
        return None
    if value != "none" and value not in stem_languages():
        logger.warning(f"keyword_language '{value}' of {graphname} is unknown; "
                       "the language is detected from the documents")
        return None
    return value


def _version_fits(version: str, graphname: str) -> bool:
    """An index built with ``version`` can serve the graph: same tokenizer,
    and the language of the graph's setting when it has one."""
    if not version.startswith(keyword_tokens.TOKENIZER_VERSION + "/"):
        return False
    language = language_setting(graphname)
    return language is None or version == _analyzer(language).version


def index_analyzer(index: BM25Index) -> Analyzer:
    """The analyzer the index was built with; queries use it too."""
    return _analyzer(index.version.partition("/")[2] or DEFAULT_LANGUAGE)


def _chunk_rows(conn) -> dict[str, tuple[str, int]]:
    """``{chunk id: (section path, epoch_added)}``. A graph whose chunks
    have no ``heading_path`` attribute keeps the path at the start of the
    chunk text, so its paths are empty here."""
    try:
        rows = conn.getVertices("DocumentChunk", select=f"{HEADING_PATH_ATTR},epoch_added")
    except Exception:
        rows = conn.getVertices("DocumentChunk", select="epoch_added")
    out = {}
    for r in rows:
        attrs = r.get("attributes") or {}
        out[r["v_id"]] = (attrs.get(HEADING_PATH_ATTR) or "", int(attrs.get("epoch_added") or 0))
    return out


def _read_texts(conn, chunk_ids: list[str]) -> dict[str, str]:
    """Text of each chunk, read in batches that fit the database's response
    size limit; one response with every chunk's text passes it on a large
    graph."""
    texts: dict[str, str] = {}
    for i in range(0, len(chunk_ids), _LOAD_BATCH):
        texts.update(_texts_within_limit(conn, chunk_ids[i:i + _LOAD_BATCH]))
    return texts


def _analyze(analyzer: Analyzer, chunks: list[tuple[str, str, str]]):
    """Index terms of each ``(chunk id, section path, text)``, and the
    abbreviation pairs and name initials the texts define."""
    # Each chunk is indexed as its section path and its text: the path holds
    # the document's own headings, which keyword search should find. The
    # model-written summary is left out, so a match is always on words the
    # document contains.
    docs = []
    pairs: dict[str, Counter] = {}
    names: dict[str, Counter] = {}
    for c, path, text in chunks:
        docs.append((c, analyzer.terms(path) + analyzer.terms(text)))
        for abbr, long_form in find_abbreviations(text):
            abbr_terms, form_terms = analyzer.terms(abbr), analyzer.terms(long_form)
            if len(abbr_terms) == 1 and form_terms and form_terms != abbr_terms:
                pairs.setdefault(abbr_terms[0], Counter())[tuple(form_terms)] += 1
        for initials, name in find_name_initials(text):
            abbr_terms = analyzer.terms(initials)
            name_terms = [t for t in analyzer.terms(name) if len(t) > 1]
            if len(abbr_terms) == 1 and len(name_terms) >= 2:
                names.setdefault(abbr_terms[0], Counter())[tuple(name_terms)] += 1
    return docs, pairs, names


# 200 chunks at the default chunk size stay well under TigerGraph's default
# 4 MB response limit. Chunkers can exceed the configured size, so a batch the
# database rejects as too large is split again.
_LOAD_BATCH = 200


def _too_large(e: Exception) -> bool:
    msg = str(e).lower()
    return "response size" in msg and "exceeds limit" in msg


def _texts_within_limit(conn, chunk_ids: list[str]) -> dict[str, str]:
    """Text of each chunk; a batch the database rejects as too large is read
    in two halves."""
    if not chunk_ids:
        return {}
    try:
        return _query_texts(conn, chunk_ids)
    except Exception as e:
        if len(chunk_ids) > 1 and _too_large(e):
            half = len(chunk_ids) // 2
            return {**_texts_within_limit(conn, chunk_ids[:half]),
                    **_texts_within_limit(conn, chunk_ids[half:])}
        logger.info(f"keyword index: batch content fetch failed ({e}); reading chunks one by one")
    return _chunk_texts_one_by_one(conn, chunk_ids)


def _build(conn, now: float) -> _Entry:
    """Build the graph's index from all its chunks. A chunk's Content vertex
    has the chunk's id; other Content vertices hold whole documents."""
    started = time.perf_counter()
    rows = _chunk_rows(conn)
    ids = list(rows)
    texts = _read_texts(conn, ids)
    language = language_setting(conn.graphname) or detect_language(texts.values())
    analyzer = _analyzer(language)
    indexed = [c for c in ids if c in texts]
    docs, pairs, names = _analyze(analyzer, [(c, rows[c][0], texts[c]) for c in indexed])
    index = BM25Index.build(docs, [rows[c][1] for c in indexed])
    index.version = analyzer.version
    index.pair_counts, index.name_counts = pairs, names
    index._set_pairs()
    seconds = time.perf_counter() - started
    logger.info(
        f"keyword index for {conn.graphname}: {len(index)} chunks, "
        f"{len(index.postings)} terms, {len(index.abbreviations)} abbreviations "
        f"in {seconds:.2f}s ({index.version})"
    )
    entry = _Entry(index, len(ids), now, now, seconds,
                   max_epoch=max((e for _, e in rows.values()), default=0),
                   pending={c: rows[c][1] for c in ids if c not in texts}, updated_at=now)
    _save(conn.graphname, entry)
    return entry


# Interpreted queries, so the graph needs no installed query. _SUMMARY is
# all a check reads when nothing changed: the chunk count and the sum of the
# chunks' epoch_added. An added, deleted or rewritten chunk changes the sum,
# also when the count stays the same. _RECENT reads the chunks added since
# ``since`` with their section paths; graphs created before chunk section
# paths have no heading_path attribute and use its second form.
_SUMMARY = """INTERPRET QUERY () FOR GRAPH @graphname@ {
  SumAccum<INT> @@total;
  S = {DocumentChunk.*};
  S = SELECT s FROM S:s ACCUM @@total += s.epoch_added;
  PRINT S.size() AS chunks, @@total AS total;
}"""
_RECENT = """INTERPRET QUERY (UINT since) FOR GRAPH @graphname@ {
  MapAccum<STRING, UINT> @@recent; MapAccum<STRING, STRING> @@paths;
  S = {DocumentChunk.*};
  S = SELECT s FROM S:s WHERE s.epoch_added > since
      ACCUM @@recent += (s.id -> s.epoch_added), @@paths += (s.id -> %s);
  PRINT @@recent AS recent, @@paths AS paths;
}"""
_no_heading_path: set[str] = set()


def _recent(conn, since: int) -> dict:
    graph = conn.graphname
    if graph not in _no_heading_path:
        try:
            return conn.runInterpretedQuery(_RECENT % f"s.{HEADING_PATH_ATTR}", {"since": since})[0]
        except Exception as e:
            if HEADING_PATH_ATTR not in str(e):
                raise
            _no_heading_path.add(graph)
    return conn.runInterpretedQuery(_RECENT % '""', {"since": since})[0]


def _sync(conn, entry: _Entry, now: float) -> _Entry:
    """``entry`` brought up to date with the graph: chunks added since the
    last check are added; when a chunk was deleted or written again, the
    index is built again."""
    graph = conn.graphname
    summary = conn.runInterpretedQuery(_SUMMARY)[0]
    count, total = int(summary["chunks"]), int(summary["total"])
    index = entry.index
    if (not entry.pending and count == len(index)
            and total == sum(index.epochs)):
        entry.checked_at = now
        return entry
    found = _recent(conn, max(0, entry.max_epoch - _EPOCH_SLACK_SECONDS))
    recent, paths = found.get("recent") or {}, found.get("paths") or {}
    new = dict(entry.pending)
    for c, epoch in recent.items():
        pos = index.position(c)
        if pos is None:
            new[c] = int(epoch)
        elif index.epochs[pos] != int(epoch):
            logger.info(f"keyword index for {graph}: chunk {c} was written again; building it again")
            return _build(conn, now)
    if count != len(index) + len(new) or total != sum(index.epochs) + sum(new.values()):
        # A chunk was deleted, or added longer ago than the window reads.
        logger.info(f"keyword index for {graph}: {count} chunks in the graph, "
                    f"{len(index) + len(new)} known; building it again")
        return _build(conn, now)
    entry = replace(entry, checked_at=now, chunk_count=count,
                    max_epoch=max([entry.max_epoch, *new.values()]))
    if not new:
        return entry
    started = time.perf_counter()
    ids = list(new)
    texts = _read_texts(conn, ids)
    added = [c for c in ids if c in texts]
    if added:
        docs, pairs, names = _analyze(index_analyzer(index),
                                      [(c, paths.get(c) or "", texts[c]) for c in added])
        entry.index = index.with_docs(docs, [new[c] for c in added], pairs, names)
        entry.updated_at = now
    entry.pending = {c: new[c] for c in ids if c not in texts}
    if added:
        logger.info(f"keyword index for {graph}: added {len(added)} chunks "
                    f"in {time.perf_counter() - started:.2f}s")
        _save(graph, entry)
    return entry


def build_keyword_index(conn) -> _Entry:
    """Build the graph's index now, replacing any cached one."""
    now = time.time()
    with _lock:
        entry = _build(conn, now)
        _indexes[conn.graphname] = entry
    return entry


def get_keyword_index(conn) -> BM25Index | None:
    """The graph's keyword index, or ``None`` when keyword search is off for
    the graph, it has no chunks, or it cannot be read."""
    graph = conn.graphname
    if not keyword_search_enabled(graph):
        return None
    now = time.time()
    entry = _indexes.get(graph)
    if entry and now - entry.checked_at < _RECHECK_SECONDS and _current(entry, graph):
        return entry.index if len(entry.index) else None
    with _lock:
        entry = _indexes.get(graph)
        if entry and now - entry.checked_at < _RECHECK_SECONDS and _current(entry, graph):
            return entry.index if len(entry.index) else None
        try:
            if entry is None or entry.chunk_count < 0 or not _current(entry, graph):
                entry = _load_saved(graph, now)
            entry = _build(conn, now) if entry is None else _sync(conn, entry, now)
        except Exception as e:
            logger.warning(f"keyword index unavailable for {graph}: {e}")
            entry = _Entry(BM25Index(), -1, now, 0.0, 0.0)
        _indexes[graph] = entry
    return entry.index if len(entry.index) else None


def _current(entry: _Entry, graphname: str) -> bool:
    """The entry was built with the current tokenizer and the graph's
    language setting (an entry for an unreadable index is kept until its
    recheck)."""
    return entry.chunk_count < 0 or _version_fits(entry.index.version, graphname)


def invalidate_keyword_index(graphname: str) -> None:
    """Drop the graph's index and its saved file; the next use builds it.
    For changes the check cannot see, such as chunk text rewritten in place."""
    with _lock:
        _indexes.pop(graphname, None)
        _remove_saved(graphname)


def recheck_keyword_index(graphname: str) -> None:
    """Check the graph for changed chunks on the next use, without waiting
    for ``_RECHECK_SECONDS``."""
    entry = _indexes.get(graphname)
    if entry is not None:
        entry.checked_at = 0.0


def _load_saved_into_cache(graphname: str) -> None:
    """Keep the saved index in memory when none is there yet, as the next
    search would."""
    if graphname in _indexes:
        return
    now = time.time()
    with _lock:
        if graphname in _indexes:
            return
        entry = _load_saved(graphname, now)
        if entry is not None:
            _indexes[graphname] = entry


def keyword_index_status(graphname: str, load_saved: bool = False) -> dict:
    """What the setup page shows for the graph's keyword index. With
    ``load_saved``, a saved index that the next search would use counts as
    built, also before the first search after a restart."""
    if load_saved and keyword_search_enabled(graphname):
        _load_saved_into_cache(graphname)
    entry = _indexes.get(graphname)
    built = entry is not None and entry.built_at > 0
    return {
        "enabled": keyword_search_enabled(graphname),
        "built": built,
        "chunks": len(entry.index) if built else 0,
        "terms": len(entry.index.postings) if built else 0,
        "built_at": entry.built_at if built else None,
        "build_seconds": round(entry.build_seconds, 2) if built else None,
        "abbreviations": len(entry.index.abbreviations) if built else 0,
        "names": len(entry.index.initials) if built else 0,
        "language": index_analyzer(entry.index).language if built else None,
        "current": built and _version_fits(entry.index.version, graphname),
    }


@dataclass
class _Query:
    terms: list[str]
    extra: dict[str, float]
    words: dict[str, str]
    corrections: list[tuple[str, str]]
    forms: dict[str, list[list[str]]]


# A query word written in capitals: "MLK", "IMF".
_CAPITALS = regex.compile(r"(?<![\p{L}\p{N}])\p{Lu}{2,6}(?![\p{L}\p{N}])")


def _query(index: BM25Index, analyzer: Analyzer, question: str) -> _Query:
    """The query terms of ``question``: misspelled words replaced by the
    closest indexed word, and the other form of each abbreviation pair
    added with a lower weight."""
    capitals = set()
    for word in _CAPITALS.findall(question or ""):
        found = analyzer.terms(word)
        if len(found) == 1:
            capitals.add(found[0])
    terms, words, corrections = [], {}, []
    for term, word in analyzer.terms_with_words(question):
        fixed = None if term in capitals and term in index.initials else index.correction(term)
        if fixed:
            corrections.append((word, fixed))
            term = fixed
        terms.append(term)
        words.setdefault(term, word)
    caps = frozenset(capitals)
    forms = {t: f for t in dict.fromkeys(terms) if (f := index.forms_of(t, caps))}
    return _Query(terms, index.expansions(terms, caps), words, corrections, forms)


def keyword_search(conn, question: str, top_k: int) -> list[tuple[str, float]]:
    """``(chunk_id, score)`` of the chunks that best match the words of
    ``question``; empty when keyword search is off for the graph."""
    index = get_keyword_index(conn)
    if index is None:
        return []
    q = _query(index, index_analyzer(index), question)
    return index.search(q.terms, top_k, q.extra)


def keyword_match(conn, question: str, top_k: int) -> KeywordMatch | None:
    """``keyword_search`` with how well the results match ``question``;
    ``None`` when keyword search is off for the graph. Terms are reported
    as the query words they came from."""
    index = get_keyword_index(conn)
    if index is None:
        return None
    q = _query(index, index_analyzer(index), question)
    match = index.match(q.terms, top_k, q.extra, q.forms)
    match.missing_terms = [q.words.get(t, t) for t in match.missing_terms]
    match.absent_terms = [q.words.get(t, t) for t in match.absent_terms]
    match.corrections = q.corrections
    return match


def chunk_texts(conn, chunk_ids: list[str]) -> dict[str, str]:
    """Text of each chunk, read in one request."""
    if not chunk_ids:
        return {}
    try:
        return _query_texts(conn, chunk_ids)
    except Exception as e:
        # The query fails as a whole when one chunk no longer exists, for
        # example after a delete that the index has not seen yet.
        logger.info(f"keyword search: batch content fetch failed ({e}); reading chunks one by one")
    return _chunk_texts_one_by_one(conn, chunk_ids)


def _query_texts(conn, chunk_ids: list[str]) -> dict[str, str]:
    res = conn.runInstalledQuery(
        "Selected_Set_Display",
        params={"json_list_vts": json.dumps([{"v": c, "t": "DocumentChunk"} for c in chunk_ids])},
        usePost=True,
    )
    out = {}
    for row in res[0].get("results", []):
        text = "\n".join(row.get("attributes", {}).get("context") or [])
        if text:
            out[row["v_id"]] = text
    return out


def _chunk_texts_one_by_one(conn, chunk_ids: list[str]) -> dict[str, str]:
    out = {}
    for chunk_id in chunk_ids:
        try:
            rows = conn.getVerticesById("Content", chunk_id)
        except Exception as e:
            logger.warning(f"keyword search: content fetch failed for {chunk_id}: {e}")
            continue
        text = rows[0].get("attributes", {}).get("text", "") if rows else ""
        if text:
            out[chunk_id] = text
    return out
