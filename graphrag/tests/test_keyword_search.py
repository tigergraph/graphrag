"""BM25 keyword search: tokenizer, index, saved index and per-graph enablement
(GML-2367); scripts, stemming, abbreviations, name initials and
spelling."""
import json
import math
import os
import random
import tempfile
import threading
import time
import unittest
from unittest import mock

from common.utils.keyword_text import find_abbreviations, find_name_initials
from common.utils.keyword_tokens import Analyzer, detect_language, tokenize

try:
    from supportai import keyword_index
    from supportai.keyword_index import BM25Index
    from tools import tool_registry
except ImportError as exc:  # needs the app environment
    raise unittest.SkipTest(f"app environment unavailable: {exc}")


class TestTokenize(unittest.TestCase):
    def test_latin_words_numbers_and_stopwords(self):
        self.assertEqual(
            tokenize("The State Aid decision (Note 5) for U.S. e-commerce"),
            ["state", "aid", "decision", "note", "5", "u.s", "e-commerce", "commerce"],
        )

    def test_compound_words_also_give_their_parts(self):
        self.assertEqual(tokenize("headcount-related keyword_search"),
                         ["headcount-related", "headcount", "related",
                          "keyword_search", "keyword", "search"])

    def test_possessive_matches_the_plain_name(self):
        self.assertEqual(tokenize("Apple’s"), tokenize("Apple's"))
        self.assertEqual(tokenize("Apple's"), ["apple"])

    def test_cjk_runs_become_character_pairs(self):
        self.assertEqual(tokenize("東京都"), ["東京", "京都"])
        self.assertEqual(tokenize("年"), ["年"])

    def test_numbers_split_from_cjk(self):
        self.assertEqual(tokenize("2023年度"), ["2023", "年度"])

    def test_width_and_case_are_normalized(self):
        self.assertEqual(tokenize("２０２１ ＡＢＣ ﾃｽﾄ"), ["2021", "abc", "テス", "スト"])

    def test_repeated_words_are_kept(self):
        self.assertEqual(tokenize("deposit deposit"), ["deposit", "deposit"])


class TestBM25Index(unittest.TestCase):
    def _index(self):
        return BM25Index.build([
            ("c1", tokenize("Apple net sales rose. Apple products.")),
            ("c2", tokenize("Apple income taxes: the State Aid decision, see Note 5.")),
            ("c3", tokenize("Apple services revenue and Apple margins.")),
        ])

    def test_rare_term_outranks_common_term(self):
        hits = self._index().search(tokenize("Apple state aid"), 3)
        self.assertEqual(hits[0][0], "c2")

    def test_only_matching_chunks_are_returned(self):
        hits = self._index().search(tokenize("state aid"), 10)
        self.assertEqual([cid for cid, _ in hits], ["c2"])

    def test_top_k_limits_results(self):
        self.assertEqual(len(self._index().search(tokenize("apple"), 2)), 2)

    def test_empty_index_and_no_match(self):
        self.assertEqual(BM25Index.build([]).search(["x"], 5), [])
        self.assertEqual(self._index().search(tokenize("zebra"), 5), [])


class TestKeywordMatch(unittest.TestCase):
    """How well keyword results cover the question's distinctive words."""

    def _index(self):
        docs = [("c1", tokenize("Apple net sales rose. Apple products.")),
                ("c2", tokenize("Apple income taxes: the State Aid decision, see Note 5.")),
                ("c3", tokenize("Apple services revenue and Apple margins."))]
        docs += [(f"f{i}", tokenize(f"Apple filler passage number {i}.")) for i in range(20)]
        return BM25Index.build(docs)

    def test_all_distinctive_words_in_one_passage_is_strong(self):
        m = self._index().match(tokenize("Apple State Aid decision"), 5)
        self.assertEqual(m.chunks[0][0], "c2")
        self.assertAlmostEqual(m.coverage, 1.0)
        self.assertEqual(m.missing_terms, [])
        self.assertEqual(m.strength, "strong")

    def test_missing_rare_words_are_reported_and_weaken_the_match(self):
        m = self._index().match(tokenize("Apple State Aid escrow appeal"), 5)
        self.assertEqual(set(m.missing_terms), {"escrow", "appeal"})
        self.assertLess(m.coverage, keyword_index.STRONG_COVERAGE)
        self.assertNotEqual(m.strength, "strong")

    def test_only_a_common_word_matches_is_weak(self):
        m = self._index().match(tokenize("Apple quarterly dividend policy"), 5)
        self.assertTrue(m.chunks)
        self.assertEqual(m.strength, "weak")
        self.assertEqual(set(m.missing_terms), {"quarterly", "dividend", "policy"})

    def test_rare_words_weigh_more_than_common_words(self):
        index = self._index()
        rare = index.match(tokenize("state aid"), 5)          # rare words found
        common = index.match(tokenize("apple zebra"), 5)      # common word found, rare missing
        self.assertGreater(rare.coverage, common.coverage)

    def test_no_result_is_none(self):
        m = self._index().match(tokenize("zebra"), 5)
        self.assertEqual(m.strength, "none")
        self.assertEqual(m.missing_terms, ["zebra"])
        self.assertEqual(m.absent_terms, ["zebra"])

    def test_words_in_no_chunk_are_told_apart_from_words_not_returned(self):
        # "filler" is in the graph but not in the one passage returned.
        m = self._index().match(tokenize("state aid escrow filler"), 1)
        self.assertEqual(m.absent_terms, ["escrow"])
        self.assertIn("filler", m.missing_terms)
        from tools.graphrag_tools import describe_keyword_match
        view = describe_keyword_match(m)
        self.assertEqual(view["absent_terms"], ["escrow"])
        self.assertEqual(view["missing_terms"], ["filler"])
        self.assertIn("No passage in the knowledge graph contains these query words: escrow", view["text"])
        self.assertIn("The returned passages do not contain these query words: filler", view["text"])


class TestHybridAddsOnlyStrongMatches(unittest.TestCase):
    def _run(self, strength):
        from supportai.retrievers.HybridRetriever import HybridRetriever
        retriever = HybridRetriever.__new__(HybridRetriever)
        retriever.conn = mock.Mock(graphname="G")
        retriever.logger = mock.Mock()
        match = keyword_index.KeywordMatch(chunks=[("k1", 3.0)], query_terms=2)
        res = [{"final_retrieval": {"v1": ["vector text"]}}]
        with mock.patch("common.config.get_graphrag_config", return_value={"keyword_search": True}), \
             mock.patch("supportai.keyword_index.keyword_match", return_value=match), \
             mock.patch.object(keyword_index.KeywordMatch, "strength", new_callable=mock.PropertyMock,
                               return_value=strength), \
             mock.patch("supportai.keyword_index.chunk_texts", return_value={"k1": "keyword text"}):
            retriever._add_keyword_matches("q", res, 5)
        return res[0]["final_retrieval"]

    def test_strong_match_is_added(self):
        self.assertIn("k1", self._run("strong"))

    def test_weaker_match_is_not_added(self):
        for strength in ("partial", "weak", "none"):
            self.assertEqual(list(self._run(strength)), ["v1"], strength)


_CONN_LOCK = threading.Lock()


class _Conn:
    """A graph with chunk Content and one document Content vertex. With
    ``paths``, its chunks have the heading_path attribute; without, asking
    for it fails as on a graph created before chunk section paths. Each
    chunk has an epoch_added; ``add`` gives a new chunk the next one."""
    def __init__(self, chunks, graphname="G", paths=None):
        self.chunks, self.graphname = dict(chunks), graphname
        self.paths = paths
        self.clock = 1_000_000
        self.epochs = {c: self.clock for c in self.chunks}
        self.loads = 0
        self.checks = 0

    def add(self, chunk_id, text, epoch=None):
        self.clock += 1
        self.chunks[chunk_id] = text
        self.epochs[chunk_id] = self.clock if epoch is None else epoch

    def delete(self, chunk_id):
        del self.chunks[chunk_id]
        del self.epochs[chunk_id]

    def getVertexCount(self, vtype, where=""):
        return len(self.chunks)

    def getVertices(self, vtype, select=""):
        if vtype == "DocumentChunk":
            if "heading_path" in select and self.paths is None:
                raise Exception("invalid attribute name 'heading_path'")
            self.loads += 1
            return [{"v_id": c, "attributes": {"heading_path": (self.paths or {}).get(c, ""),
                                               "epoch_added": self.epochs[c]}}
                    for c in self.chunks]
        rows = [{"v_id": c, "attributes": {"text": t}} for c, t in self.chunks.items()]
        return rows + [{"v_id": "doc1", "attributes": {"text": "state aid " * 50}}]

    def runInterpretedQuery(self, query, params=None):
        self.checks += 1
        if "since" not in query:
            return [{"chunks": len(self.chunks), "total": sum(self.epochs.values())}]
        if "s.heading_path" in query and self.paths is None:
            raise Exception("'heading_path' is not an attribute of DocumentChunk")
        self.recent_reads = getattr(self, "recent_reads", 0) + 1
        recent = {c: e for c, e in self.epochs.items() if e > params["since"]}
        return [{"recent": recent, "paths": {c: (self.paths or {}).get(c, "") for c in recent}}]

    def runInstalledQuery(self, name, params=None, usePost=False):
        time.sleep(getattr(self, "read_delay", 0))
        with _CONN_LOCK:  # the index reads batches from several threads
            self.batches = getattr(self, "batches", 0) + 1
            self.threads = getattr(self, "threads", set()) | {threading.get_ident()}
        ids = [d["v"] for d in json.loads(params["json_list_vts"])]
        return [{"results": [{"v_id": c, "attributes": {"context": [self.chunks[c]]}}
                             for c in ids if c in self.chunks and self.chunks[c]]}]


class _CacheTest(unittest.TestCase):
    """Runs in a temporary working directory, so saved indexes go there."""
    enabled = True

    def setUp(self):
        keyword_index._indexes.clear()
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        patcher = mock.patch.object(
            keyword_index, "get_graphrag_config",
            side_effect=lambda g=None: {"keyword_search": self.enabled},
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()
        keyword_index._indexes.clear()


_SAVED = "configs/graph_data/G/keyword_index.npz"
_ADDED = "configs/graph_data/G/keyword_index.added.jsonl"


class TestKeywordIndexCache(_CacheTest):
    def test_builds_from_chunk_text_only(self):
        conn = _Conn({"c1": "state aid", "c2": "net sales"})
        hits = keyword_index.keyword_search(conn, "state aid", 5)
        self.assertEqual([c for c, _ in hits], ["c1"])  # document Content is not indexed
        keyword_index.keyword_search(conn, "aid", 5)
        self.assertEqual(conn.loads, 1)

    def test_new_chunks_are_added_without_a_build(self):
        conn = _Conn({"c1": "state aid"})
        keyword_index.keyword_search(conn, "aid", 5)
        conn.add("c2", "state aid note")
        keyword_index._indexes["G"].checked_at = 0
        self.assertEqual(len(keyword_index.keyword_search(conn, "aid", 5)), 2)
        self.assertEqual(conn.loads, 1)
        self.assertTrue(os.path.exists(_SAVED))

    def test_status_after_build(self):
        conn = _Conn({"c1": "state aid", "c2": "net sales"})
        keyword_index.build_keyword_index(conn)
        status = keyword_index.keyword_index_status("G")
        self.assertTrue(status["enabled"] and status["built"])
        self.assertEqual((status["chunks"], status["terms"]), (2, 4))


class TestSavedIndex(_CacheTest):
    def test_restart_loads_the_saved_index(self):
        conn = _Conn({"c1": "state aid", "c2": "net sales"})
        keyword_index.build_keyword_index(conn)
        self.assertTrue(os.path.exists(_SAVED))
        keyword_index._indexes.clear()  # a restart
        hits = keyword_index.keyword_search(conn, "state aid", 5)
        self.assertEqual([c for c, _ in hits], ["c1"])
        self.assertEqual(conn.loads, 1)  # read from the file, not built again

    def test_status_after_a_restart_shows_the_saved_index(self):
        conn = _Conn({"c1": "state aid", "c2": "net sales"})
        keyword_index.build_keyword_index(conn)
        keyword_index._indexes.clear()  # a restart
        self.assertFalse(keyword_index.keyword_index_status("G")["built"])
        status = keyword_index.keyword_index_status("G", load_saved=True)
        self.assertTrue(status["built"])
        self.assertEqual((status["chunks"], status["terms"]), (2, 4))
        keyword_index.keyword_search(conn, "state aid", 5)
        self.assertEqual(conn.loads, 1)  # the search uses the index the status read

    def test_status_after_a_restart_shows_the_saved_index_before_new_chunks(self):
        conn = _Conn({"c1": "state aid"})
        keyword_index.build_keyword_index(conn)
        keyword_index._indexes.clear()
        conn.add("c2", "state aid note")
        status = keyword_index.keyword_index_status("G", load_saved=True)
        self.assertTrue(status["built"])
        self.assertEqual(status["chunks"], 1)
        self.assertEqual((conn.loads, conn.checks), (1, 0))  # the status reads only the file

    def test_status_without_a_saved_index_is_not_built(self):
        conn = _Conn({"c1": "state aid"})
        self.assertFalse(keyword_index.keyword_index_status("G", load_saved=True)["built"])
        self.assertEqual(conn.loads, 0)

    def test_saved_index_gets_the_chunks_added_after_it(self):
        conn = _Conn({"c1": "state aid"})
        keyword_index.build_keyword_index(conn)
        keyword_index._indexes.clear()
        conn.add("c2", "state aid note")
        self.assertEqual(len(keyword_index.keyword_search(conn, "aid", 5)), 2)
        self.assertEqual(conn.loads, 1)

    def test_saved_index_of_an_older_format_is_rebuilt(self):
        conn = _Conn({"c1": "state aid"})
        keyword_index.build_keyword_index(conn)
        keyword_index._indexes.clear()
        with mock.patch.object(keyword_index, "_FORMAT", keyword_index._FORMAT + 1):
            keyword_index.keyword_search(conn, "aid", 5)
        self.assertEqual(conn.loads, 2)

    def test_a_file_of_the_previous_format_is_removed_by_the_next_save(self):
        os.makedirs("configs/graph_data/G")
        old = "configs/graph_data/G/keyword_index.json.gz"
        open(old, "wb").close()
        keyword_index.build_keyword_index(_Conn({"c1": "state aid"}))
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(_SAVED))

    def test_an_unreadable_file_is_built_again(self):
        conn = _Conn({"c1": "state aid"})
        keyword_index.build_keyword_index(conn)
        keyword_index._indexes.clear()
        with open(_SAVED, "wb") as f:
            f.write(b"not an index")
        self.assertEqual(len(keyword_index.keyword_search(conn, "aid", 5)), 1)
        self.assertEqual(conn.loads, 2)

    def test_saved_index_from_another_tokenizer_is_rebuilt(self):
        conn = _Conn({"c1": "state aid"})
        keyword_index.build_keyword_index(conn)
        keyword_index._indexes.clear()
        with mock.patch("common.utils.keyword_tokens.TOKENIZER_VERSION", "other"):
            keyword_index.keyword_search(conn, "aid", 5)
        self.assertEqual(conn.loads, 2)

    def test_saved_index_of_other_content_is_rebuilt(self):
        conn = _Conn({"c1": "state aid"})
        keyword_index.build_keyword_index(conn)
        keyword_index._indexes.clear()
        with mock.patch.object(keyword_index, "_INDEX_CONTENT", "text"):
            keyword_index.keyword_search(conn, "aid", 5)
        self.assertEqual(conn.loads, 2)

    def test_invalidate_removes_the_saved_index(self):
        conn = _Conn({"c1": "state aid"})
        keyword_index.build_keyword_index(conn)
        conn.add("c2", "aid escrow")
        keyword_index.recheck_keyword_index("G")
        with mock.patch.object(keyword_index, "_DELTA_SHARE", 100):
            keyword_index.keyword_search(conn, "aid", 5)
        self.assertTrue(os.path.exists(_ADDED))
        keyword_index.invalidate_keyword_index("G")
        self.assertFalse(os.path.exists(_SAVED))
        self.assertFalse(os.path.exists(_ADDED))


class TestKeywordSearchOff(_CacheTest):
    enabled = False

    def test_search_returns_nothing_and_builds_nothing(self):
        conn = _Conn({"c1": "state aid"})
        self.assertEqual(keyword_index.keyword_search(conn, "aid", 5), [])
        self.assertEqual(conn.loads, 0)
        self.assertFalse(keyword_index.keyword_index_status("G")["enabled"])


class TestChunkTexts(unittest.TestCase):
    def test_reads_all_texts_in_one_query(self):
        conn = mock.Mock()
        conn.runInstalledQuery.return_value = [{"results": [
            {"v_id": "c1", "attributes": {"context": ["state aid"]}},
            {"v_id": "c2", "attributes": {"context": ["net sales"]}},
        ]}]
        self.assertEqual(keyword_index.chunk_texts(conn, ["c1", "c2"]),
                         {"c1": "state aid", "c2": "net sales"})
        conn.runInstalledQuery.assert_called_once()
        conn.getVerticesById.assert_not_called()

    def test_reads_one_by_one_when_the_query_fails(self):
        conn = mock.Mock()
        conn.runInstalledQuery.side_effect = RuntimeError("c9 is not valid DocumentChunk vertex")
        conn.getVerticesById.side_effect = lambda vt, cid: (
            [{"attributes": {"text": f"text of {cid}"}}] if cid != "c9" else []
        )
        self.assertEqual(keyword_index.chunk_texts(conn, ["c1", "c9"]), {"c1": "text of c1"})

    def test_no_ids_makes_no_request(self):
        conn = mock.Mock()
        self.assertEqual(keyword_index.chunk_texts(conn, []), {})
        conn.runInstalledQuery.assert_not_called()


class TestAgentToolFollowsTheSetting(unittest.TestCase):
    def _ctx(self, enabled):
        return mock.Mock(graphrag_cfg={"keyword_search": enabled}, external_tools={})

    def test_tool_offered_only_when_enabled(self):
        self.assertIn(tool_registry.KEYWORD_SEARCH_TOOL, tool_registry.tool_names(self._ctx(True)))
        self.assertNotIn(tool_registry.KEYWORD_SEARCH_TOOL, tool_registry.tool_names(self._ctx(False)))
        self.assertNotIn(tool_registry.KEYWORD_SEARCH_TOOL, tool_registry.tool_names(None))

    def test_other_tools_stay(self):
        names = tool_registry.tool_names(self._ctx(False))
        self.assertIn("graphrag__hybrid_search", names)


if __name__ == "__main__":
    unittest.main()


class TestSectionPathsAreIndexed(_CacheTest):
    def test_a_word_only_in_the_section_path_finds_the_chunk(self):
        conn = _Conn({"c1": "The company recorded an escrow balance.", "c2": "Net sales rose."},
                     paths={"c1": "Annual Report > Note 5 – Income Taxes > State Aid"})
        hits = keyword_index.keyword_search(conn, "income taxes", 5)
        self.assertEqual([cid for cid, _ in hits], ["c1"])

    def test_a_graph_without_the_attribute_indexes_the_text(self):
        conn = _Conn({"c1": "Note 5 – Income Taxes\n\nThe escrow balance.", "c2": "Net sales."})
        hits = keyword_index.keyword_search(conn, "income taxes", 5)
        self.assertEqual([cid for cid, _ in hits], ["c1"])


class TestIndexBuildInBatches(_CacheTest):
    def test_chunk_text_is_read_in_batches(self):
        conn = _Conn({f"c{i}": f"word{i} common" for i in range(5)}, paths={})
        with mock.patch.object(keyword_index, "_LOAD_BATCH", 2):
            entry = keyword_index.build_keyword_index(conn)
        self.assertEqual(conn.batches, 3)
        self.assertEqual(len(entry.index), 5)

    def test_a_batch_too_large_for_the_database_is_split(self):
        conn = _Conn({f"c{i}": f"word{i}" for i in range(4)}, paths={})
        answer = conn.runInstalledQuery

        def limited(name, params=None, usePost=False):
            if len(json.loads(params["json_list_vts"])) > 1:
                raise Exception("('The query response size is 30MB, which exceeds limit 4MB.', 'REST-4000')")
            return answer(name, params, usePost)

        conn.runInstalledQuery = limited
        with mock.patch.object(keyword_index, "_LOAD_BATCH", 4):
            entry = keyword_index.build_keyword_index(conn)
        self.assertEqual(len(entry.index), 4)


class TestTokenizeScripts(unittest.TestCase):
    """Words keep their combining marks; scripts without spaces become
    character pairs; spelling variants are unified."""

    def test_indic_words_keep_their_vowel_signs(self):
        self.assertEqual(tokenize("शेयरधारकों की इक्विटी"), ["शेयरधारकों", "की", "इक्विटी"])

    def test_thai_becomes_pairs_of_whole_characters(self):
        tokens = tokenize("ผู้ถือหุ้น")
        self.assertEqual(tokens, ["ผู้ถื", "ถือ", "อหุ้", "หุ้น"])

    def test_arabic_vowel_points_and_letter_variants(self):
        self.assertEqual(tokenize("الْعَائِد"), tokenize("العائد"))
        self.assertEqual(tokenize("إدارة مدرسة"), tokenize("ادارة مدرسه"))

    def test_arabic_conjunction_before_the_article(self):
        self.assertEqual(tokenize("والمستثمرين"), tokenize("المستثمرين"))
        self.assertEqual(tokenize("وزارة"), ["وزاره"])  # not a conjunction here

    def test_hebrew_points(self):
        self.assertEqual(tokenize("הַתְּשׁוּאָה"), tokenize("התשואה"))

    def test_case_folding(self):
        self.assertEqual(tokenize("İSTANBUL"), tokenize("istanbul"))
        self.assertEqual(tokenize("Straße"), tokenize("STRASSE"))

    def test_korean_and_japanese_stay_pairs(self):
        self.assertEqual(tokenize("자기자본"), ["자기", "기자", "자본"])
        self.assertEqual(tokenize("東京都"), ["東京", "京都"])


class TestAnalyzer(unittest.TestCase):
    def test_english_word_forms_match(self):
        a = Analyzer("english")
        self.assertEqual(a.terms("plans"), a.terms("planned"))
        self.assertEqual(a.terms("planning"), a.terms("plan"))

    def test_words_with_digits_are_not_stemmed(self):
        self.assertEqual(Analyzer("english").terms("IFRS16 2026s"), ["ifrs16", "2026s"])

    def test_script_selects_the_stemmer(self):
        a = Analyzer("english")
        self.assertEqual(a.terms("المساهمين"), a.terms("المساهم"))
        self.assertEqual(a.terms("акционеров"), a.terms("акционеры"))

    def test_latin_language_setting(self):
        self.assertEqual(Analyzer("french").terms("actionnaires"), Analyzer("french").terms("actionnaire"))
        self.assertEqual(Analyzer("none").terms("plans"), ["plans"])

    def test_a_cyrillic_language_replaces_russian(self):
        self.assertEqual(Analyzer("serbian").by_script["Cyrillic"], "serbian")
        self.assertEqual(Analyzer("serbian").by_script["Latin"], "english")

    def test_version_names_the_language(self):
        self.assertNotEqual(Analyzer("english").version, Analyzer("french").version)

    def test_character_pairs_are_not_stemmed(self):
        self.assertEqual(Analyzer("english").terms("東京都"), ["東京", "京都"])


class TestAbbreviations(unittest.TestCase):
    def test_long_form_before_the_abbreviation(self):
        self.assertEqual(find_abbreviations("The Return on Equity (ROE) rose."),
                         [("ROE", "Return on Equity")])

    def test_japanese_long_form_without_the_particle(self):
        self.assertEqual(find_abbreviations("当社の自己資本利益率（ROE）は上昇"), [("ROE", "自己資本利益率")])

    def test_an_abbreviation_does_not_contain_japanese(self):
        self.assertEqual(find_abbreviations("技術（AI等）と勧告（CA勧告）"), [])

    def test_a_name_in_parentheses_is_not_an_abbreviation(self):
        self.assertEqual(find_abbreviations("the company (Apple) said"), [])
        self.assertEqual(find_abbreviations("net income (in USD)"), [])


class TestNameInitials(unittest.TestCase):
    def test_a_name_gives_its_initials(self):
        self.assertEqual(find_name_initials("She met Martin Luther King there."),
                         [("MLK", "Martin Luther King")])
        self.assertIn(("MLK", "Martin L. King"), find_name_initials("Martin L. King spoke."))

    def test_a_small_word_inside_a_name(self):
        self.assertEqual(find_name_initials("The Bank of Japan raised rates."),
                         [("BJ", "Bank of Japan"), ("BOJ", "Bank of Japan")])

    def test_the_first_word_of_a_sentence_is_optional(self):
        self.assertIn(("MLK", "Martin Luther King"),
                      find_name_initials("Yesterday Martin Luther King spoke."))

    def test_names_are_separate_at_and_and_punctuation(self):
        self.assertEqual(find_name_initials("we saw Jane Doe and John Smith, Mary Ann Lee."),
                         [("JD", "Jane Doe"), ("JS", "John Smith"), ("MAL", "Mary Ann Lee")])

    def test_single_words_and_long_headings_give_nothing(self):
        self.assertEqual(find_name_initials("Revenue rose in Japan."), [])
        self.assertEqual(find_name_initials("Segment Operating Income Total Net Sales"), [])


class TestQueryExpansionAndSpelling(_CacheTest):
    def _conn(self):
        return _Conn({
            "c1": "The Return on Equity (ROE) rose to 12 percent.",
            "c2": "Management discussed investment in new plants.",
            "c3": "Dividends were paid in March.",
            "c4": "当社の自己資本利益率（ROE）は上昇した。",
        })

    def test_abbreviation_finds_its_long_form(self):
        conn = self._conn()
        keyword_index.build_keyword_index(conn)
        hits = [c for c, _ in keyword_index.keyword_search(conn, "ROE", 5)]
        self.assertIn("c1", hits)
        self.assertIn("c4", hits)
        hits = [c for c, _ in keyword_index.keyword_search(conn, "自己資本利益率", 5)]
        self.assertEqual(hits[0], "c4")

    def test_long_form_also_searches_the_abbreviation(self):
        index = keyword_index.BM25Index.build([("x", ["roe"])])
        index.abbreviations = {"roe": [["return", "equiti"]]}
        self.assertEqual(index.expansions(["return", "equiti"]), {"roe": keyword_index.EXPANSION_WEIGHT})
        self.assertEqual(index.expansions(["roe"]),
                         {"return": keyword_index.EXPANSION_WEIGHT, "equiti": keyword_index.EXPANSION_WEIGHT})

    def test_expansion_does_not_change_the_coverage(self):
        conn = self._conn()
        keyword_index.build_keyword_index(conn)
        match = keyword_index.keyword_match(conn, "ROE", 5)
        self.assertEqual(match.query_terms, 1)
        self.assertAlmostEqual(match.coverage, 1.0)

    def test_misspelled_word_is_searched_as_the_closest_word(self):
        conn = self._conn()
        keyword_index.build_keyword_index(conn)
        match = keyword_index.keyword_match(conn, "dividnds", 5)
        self.assertEqual(match.chunks[0][0], "c3")
        self.assertEqual(match.corrections, [("dividnds", "dividend")])
        self.assertEqual(match.absent_terms, [])

    def test_short_words_and_numbers_are_not_corrected(self):
        index = keyword_index.BM25Index.build([("x", ["plant", "march", "2025"])])
        self.assertIsNone(index.correction("pla"))
        self.assertIsNone(index.correction("2024"))
        self.assertEqual(index.correction("plnt"), "plant")

    def test_words_are_reported_as_typed(self):
        conn = self._conn()
        keyword_index.build_keyword_index(conn)
        match = keyword_index.keyword_match(conn, "dividends escrows", 5)
        self.assertEqual(match.absent_terms, ["escrows"])

    def test_tool_text_names_the_correction(self):
        from tools.graphrag_tools import describe_keyword_match
        conn = self._conn()
        keyword_index.build_keyword_index(conn)
        view = describe_keyword_match(keyword_index.keyword_match(conn, "dividnds escrow", 5))
        self.assertIn("'dividend' instead of 'dividnds'", view["text"])

    def test_status_reports_abbreviations(self):
        conn = self._conn()
        keyword_index.build_keyword_index(conn)
        status = keyword_index.keyword_index_status("G")
        self.assertEqual(status["abbreviations"], 1)
        self.assertEqual(status["language"], "english")
        self.assertTrue(status["current"])


class TestInitialsFindTheName(_CacheTest):
    def _conn(self):
        return _Conn({
            "c1": "Yesterday Martin Luther King spoke at the town hall.",
            "c2": "The town hall was built in 1901.",
            "c3": "The Return on Equity (ROE) rose. Rita Olsen Evans joined.",
        })

    def test_initials_in_capitals_find_the_name(self):
        conn = self._conn()
        keyword_index.build_keyword_index(conn)
        match = keyword_index.keyword_match(conn, "MLK", 5)
        self.assertEqual(match.chunks[0][0], "c1")
        self.assertEqual(match.absent_terms, [])
        self.assertAlmostEqual(match.coverage, 1.0)

    def test_lowercase_word_does_not_use_initials(self):
        conn = self._conn()
        keyword_index.build_keyword_index(conn)
        self.assertEqual(keyword_index.keyword_search(conn, "mlk", 5), [])

    def test_a_defined_abbreviation_wins(self):
        conn = self._conn()
        keyword_index.build_keyword_index(conn)
        index = keyword_index.get_keyword_index(conn)
        self.assertIn("roe", index.initials)
        self.assertEqual(index.forms_of("roe", frozenset({"roe"})), [["return", "equiti"]])

    def test_initials_are_saved(self):
        conn = self._conn()
        keyword_index.build_keyword_index(conn)
        keyword_index._indexes.clear()
        index = keyword_index.get_keyword_index(conn)
        self.assertEqual(index.initials["mlk"], [["martin", "luther", "king"]])
        self.assertEqual(keyword_index.keyword_index_status("G")["names"], len(index.initials))


_FRENCH = ("Les actionnaires de la société ont approuvé le plan et les comptes pour "
           "l'exercice. Le conseil est composé de membres qui sont élus pour trois ans "
           "et la direction présente les résultats dans le rapport annuel avec les "
           "chiffres du marché. ")


class TestDocumentLanguage(_CacheTest):
    def test_french_documents_stem_as_french(self):
        conn = _Conn({"c1": _FRENCH * 2, "c2": "Le marché des obligations est stable et les taux sont bas."})
        keyword_index.build_keyword_index(conn)
        index = keyword_index.get_keyword_index(conn)
        self.assertEqual(index.version.partition("/")[2], "french")
        self.assertEqual(keyword_index.keyword_index_status("G")["language"], "french")
        # "annuelle" matches "annuel" only with French stemming.
        hits = keyword_index.keyword_search(conn, "annuelle", 5)
        self.assertEqual([c for c, _ in hits], ["c1"])
        self.assertNotEqual(Analyzer("english").stem("annuelle"), Analyzer("english").stem("annuel"))

    def test_little_latin_text_is_english(self):
        self.assertEqual(detect_language(["当社の自己資本利益率（ROE）は上昇した。Net sales rose."]), "english")
        self.assertEqual(detect_language([]), "english")

    def test_english_wins_over_a_few_foreign_words(self):
        text = "The company said that the sales of the new plans in the market were up. " * 3
        self.assertEqual(detect_language([text, "le plan"]), "english")

    def test_detected_language_is_kept_after_a_restart(self):
        conn = _Conn({"c1": _FRENCH * 2})
        keyword_index.build_keyword_index(conn)
        keyword_index._indexes.clear()
        keyword_index.keyword_search(conn, "actionnaire", 5)
        self.assertEqual(conn.loads, 1)

    def test_unknown_setting_uses_the_detected_language(self):
        with mock.patch.object(keyword_index, "get_graphrag_config",
                               side_effect=lambda g=None: {"keyword_search": True,
                                                           "keyword_language": "klingon"}):
            self.assertIsNone(keyword_index.language_setting("G"))


class TestLanguageSettingRebuilds(_CacheTest):
    def test_another_language_builds_the_index_again(self):
        conn = _Conn({"c1": "les actionnaires", "c2": "net sales"})
        keyword_index.build_keyword_index(conn)
        language = {"value": "french"}
        with mock.patch.object(keyword_index, "get_graphrag_config",
                               side_effect=lambda g=None: {"keyword_search": True,
                                                           "keyword_language": language["value"]}):
            hits = keyword_index.keyword_search(conn, "actionnaire", 5)
            self.assertEqual([c for c, _ in hits], ["c1"])
            self.assertEqual(conn.loads, 2)
            keyword_index._indexes.clear()  # a restart keeps the french index
            keyword_index.keyword_search(conn, "actionnaire", 5)
            self.assertEqual(conn.loads, 2)


class TestIncrementalUpdates(_CacheTest):
    """The index follows chunk changes found by one small query."""

    def _search(self, conn, q="aid"):
        keyword_index.recheck_keyword_index("G")
        return [c for c, _ in keyword_index.keyword_search(conn, q, 10)]

    def test_no_change_reads_no_chunk(self):
        conn = _Conn({"c1": "state aid"})
        self._search(conn)
        batches = conn.batches
        self._search(conn)
        self.assertEqual((conn.loads, conn.batches, conn.checks), (1, batches, 1))
        self.assertEqual(getattr(conn, "recent_reads", 0), 0)  # only the summary

    def test_a_deleted_chunk_builds_the_index_again(self):
        conn = _Conn({"c1": "state aid", "c2": "aid note"})
        self._search(conn)
        conn.delete("c2")
        self.assertEqual(self._search(conn), ["c1"])
        self.assertEqual(conn.loads, 2)

    def test_delete_and_add_with_the_same_count_is_seen(self):
        conn = _Conn({"c1": "state aid", "c2": "aid note"})
        self._search(conn)
        conn.delete("c2")
        conn.add("c3", "aid escrow")
        self.assertEqual(sorted(self._search(conn)), ["c1", "c3"])
        self.assertEqual(conn.loads, 2)

    def test_a_chunk_written_again_builds_the_index_again(self):
        conn = _Conn({"c1": "state aid", "c2": "net sales"})
        self._search(conn)
        conn.add("c2", "aid escrow")  # same id, new text and epoch
        self.assertEqual(sorted(self._search(conn)), ["c1", "c2"])
        self.assertEqual(conn.loads, 2)

    def test_delete_and_add_of_a_late_chunk_with_the_same_count_is_seen(self):
        conn = _Conn({"c1": "state aid"})
        conn.add("c2", "net sales")
        self._search(conn)
        conn.delete("c1")
        conn.add("c3", "aid escrow", epoch=conn.clock - 5)
        self.assertEqual(self._search(conn), ["c3"])
        self.assertEqual(conn.loads, 2)

    def test_a_late_chunk_with_an_older_epoch_is_added(self):
        conn = _Conn({"c1": "state aid"})
        conn.add("c2", "net sales")
        self._search(conn)
        conn.add("c3", "aid escrow", epoch=conn.clock - 5)
        self.assertEqual(sorted(self._search(conn)), ["c1", "c3"])
        self.assertEqual(conn.loads, 1)

    def test_a_chunk_older_than_the_window_builds_the_index_again(self):
        conn = _Conn({"c1": "state aid"})
        self._search(conn)
        conn.add("c2", "aid escrow", epoch=conn.clock - keyword_index._EPOCH_SLACK_SECONDS - 10)
        self.assertEqual(sorted(self._search(conn)), ["c1", "c2"])
        self.assertEqual(conn.loads, 2)

    def test_a_chunk_without_text_yet_is_added_when_its_text_arrives(self):
        conn = _Conn({"c1": "state aid"})
        self._search(conn)
        conn.add("c2", "")
        self.assertEqual(self._search(conn), ["c1"])
        conn.chunks["c2"] = "aid escrow"
        self.assertEqual(sorted(self._search(conn)), ["c1", "c2"])
        self.assertEqual(conn.loads, 1)

    def test_added_chunks_score_as_in_a_full_build(self):
        texts = {"c1": "Return on Equity (ROE) rose. State aid.",
                 "c2": "Net sales rose in Europe.",
                 "c3": "The ROE target and the state aid decision.",
                 "c4": "Martin Luther King spoke. Return on Equity (ROE) fell."}
        conn = _Conn({c: texts[c] for c in ("c1", "c2")})
        self._search(conn)
        for c in ("c3", "c4"):
            conn.add(c, texts[c])
        keyword_index.recheck_keyword_index("G")
        incremental = keyword_index.keyword_search(conn, "ROE state aid", 10)
        inc_index = keyword_index.get_keyword_index(conn)
        self.assertEqual(conn.loads, 1)
        full = _Conn(texts)
        keyword_index._indexes.clear()
        keyword_index.build_keyword_index(full)
        self.assertEqual(incremental, keyword_index.keyword_search(full, "ROE state aid", 10))
        full_index = keyword_index._indexes["G"].index
        self.assertEqual(inc_index.abbreviations, full_index.abbreviations)
        self.assertEqual(inc_index.initials, full_index.initials)
        self.assertAlmostEqual(inc_index.avg_length, full_index.avg_length)

    def test_adding_leaves_the_index_in_use_unchanged(self):
        conn = _Conn({"c1": "state aid"})
        self._search(conn)
        before = keyword_index._indexes["G"].index
        arrays = [a.copy() for a in (before.offsets, before.positions, before.counts,
                                     before.lengths, before.epochs)]
        terms = dict(before.terms)
        conn.add("c2", "aid escrow")
        self._search(conn)
        self.assertIsNot(keyword_index._indexes["G"].index, before)
        self.assertEqual((before.ids, before.terms), (["c1"], terms))
        for a, b in zip(arrays, (before.offsets, before.positions, before.counts,
                                 before.lengths, before.epochs)):
            self.assertTrue((a == b).all())

    def test_a_graph_without_section_paths_uses_the_plain_query(self):
        conn = _Conn({"c1": "state aid"})  # no heading_path attribute
        self._search(conn)
        conn.add("c2", "aid escrow")
        self.assertEqual(sorted(self._search(conn)), ["c1", "c2"])
        self.assertEqual(conn.loads, 1)

    def test_added_chunks_keep_their_section_path(self):
        conn = _Conn({"c1": "state aid"}, paths={})
        self._search(conn)
        conn.paths["c2"] = "Note 5 > Income Taxes"
        conn.add("c2", "The escrow balance.")
        self.assertEqual(self._search(conn, "income taxes"), ["c2"])
        self.assertEqual(conn.loads, 1)

    def test_the_check_waits_for_the_interval(self):
        conn = _Conn({"c1": "state aid"})
        keyword_index.keyword_search(conn, "aid", 5)
        conn.add("c2", "aid escrow")
        self.assertEqual(len(keyword_index.keyword_search(conn, "aid", 5)), 1)
        keyword_index.recheck_keyword_index("G")
        self.assertEqual(len(keyword_index.keyword_search(conn, "aid", 5)), 2)


def _reference_search(docs, tokens, top_k, extra=None):
    """BM25 over Python dicts, as the index scored before its arrays: the
    array search must return the same chunks, scores and order."""
    lengths = {c: len(t) for c, t in docs}
    avg = sum(lengths.values()) / len(lengths)
    postings = {}
    for pos, (c, t) in enumerate(docs):
        for term in dict.fromkeys(t):
            postings.setdefault(term, []).append((pos, t.count(term)))
    weights = dict.fromkeys(tokens, 1.0)
    for term, w in (extra or {}).items():
        weights.setdefault(term, w)
    n, scores = len(docs), {}
    for term, weight in weights.items():
        posting = postings.get(term) or []
        df = len(posting)
        if not df:
            continue
        idf = weight * math.log(1 + (n - df + 0.5) / (df + 0.5))
        for pos, tf in posting:
            norm = 1.2 * (1 - 0.75 + 0.75 * lengths[docs[pos][0]] / avg)
            scores[pos] = scores.get(pos, 0.0) + idf * tf * 2.2 / (tf + norm)
    import heapq
    best = heapq.nlargest(top_k, scores.items(), key=lambda kv: kv[1])
    return [(docs[pos][0], score) for pos, score in best]


class TestArraySearch(unittest.TestCase):
    """The posting arrays give the results of plain BM25, also with equal
    scores, and an index built in steps equals one built at once."""

    def _docs(self, n, seed):
        rng = random.Random(seed)
        words = [f"w{i}" for i in range(40)]
        docs = [(f"c{i}", [rng.choice(words) for _ in range(rng.randint(1, 30))])
                for i in range(n)]
        docs += [("d1", ["w1", "w2"]), ("d2", ["w1", "w2"]), ("d3", ["w2", "w1"])]  # ties
        return docs

    def test_results_match_plain_bm25(self):
        for seed in range(5):
            docs = self._docs(200, seed)
            index = BM25Index.build(docs)
            for query in (["w1"], ["w1", "w2"], ["w2", "w1", "w3"], ["w39", "nothing"]):
                for k in (1, 3, 10, 500):
                    self.assertEqual(index.search(query, k), _reference_search(docs, query, k))
            extra = {"w5": 0.5, "w1": 0.5}
            self.assertEqual(index.search(["w1", "w7"], 20, extra),
                             _reference_search(docs, ["w1", "w7"], 20, extra))

    def test_an_index_built_in_steps_equals_one_built_at_once(self):
        docs = self._docs(120, 7)
        stepped = BM25Index.build(docs[:50])
        for lo, hi in ((50, 51), (51, 90), (90, len(docs))):
            stepped = stepped.with_docs(docs[lo:hi], [0] * (hi - lo), {}, {})
        whole = BM25Index.build(docs)
        self.assertEqual(stepped.ids, whole.ids)
        for term in whole.terms:
            a, b = stepped._posting(term), whole._posting(term)
            self.assertEqual((a[0].tolist(), a[1].tolist()), (b[0].tolist(), b[1].tolist()))
        self.assertEqual(stepped.search(["w3", "w4"], 50), whole.search(["w3", "w4"], 50))

    def test_document_frequency_and_holders(self):
        index = BM25Index.build([("a", ["x", "y", "x"]), ("b", ["y"])])
        self.assertEqual((index.df("x"), index.df("y"), index.df("z")), (1, 2, 0))
        self.assertEqual(index._holders("y"), {0, 1})
        self.assertEqual(index.search(["x"], 5)[0][0], "a")


class _Growing(_CacheTest):
    """A graph that gets chunks after its index is built."""

    def _texts(self):
        return {"c1": "state aid decision", "c2": "net sales rose",
                "c3": "Return on Equity (ROE) improved", "c4": "income taxes and state aid"}

    def _grow(self, conn, texts, ids):
        for c in ids:
            conn.add(c, texts[c])
        keyword_index.recheck_keyword_index("G")
        keyword_index.keyword_search(conn, "aid", 5)


class TestSavedAdditions(_Growing):
    """Chunks a check adds are appended to a second file; a restart reads
    both."""

    def test_a_check_appends_and_leaves_the_full_file(self):
        texts = self._texts()
        conn = _Conn({c: texts[c] for c in ("c1", "c2")})
        keyword_index.build_keyword_index(conn)
        before = os.stat(_SAVED).st_mtime_ns
        with mock.patch.object(keyword_index, "_DELTA_SHARE", 100):  # a tiny full file
            self._grow(conn, texts, ["c3"])
            self._grow(conn, texts, ["c4"])
        self.assertEqual(os.stat(_SAVED).st_mtime_ns, before)
        with open(_ADDED) as f:
            self.assertEqual(len(f.read().splitlines()), 2)

    def test_a_restart_reads_the_appended_chunks(self):
        texts = self._texts()
        conn = _Conn({c: texts[c] for c in ("c1", "c2")})
        keyword_index.build_keyword_index(conn)
        with mock.patch.object(keyword_index, "_DELTA_SHARE", 100):
            self._grow(conn, texts, ["c3", "c4"])
        self.assertTrue(os.path.exists(_ADDED))
        expected = keyword_index.keyword_search(conn, "ROE state aid", 10)
        keyword_index._indexes.clear()  # a restart
        self.assertEqual(keyword_index.keyword_search(conn, "ROE state aid", 10), expected)
        index = keyword_index._indexes["G"].index
        self.assertEqual(sorted(index.ids), ["c1", "c2", "c3", "c4"])
        self.assertIn("roe", index.abbreviations)
        self.assertEqual(conn.loads, 1)  # nothing built again

    def test_a_large_append_writes_the_full_file(self):
        texts = self._texts()
        conn = _Conn({c: texts[c] for c in ("c1", "c2")})
        keyword_index.build_keyword_index(conn)
        with mock.patch.object(keyword_index, "_DELTA_SHARE", 0):
            self._grow(conn, texts, ["c3"])
        self.assertFalse(os.path.exists(_ADDED))
        keyword_index._indexes.clear()
        self.assertEqual(len(keyword_index.get_keyword_index(conn)), 3)

    def test_a_line_cut_short_is_ignored_and_read_again(self):
        texts = self._texts()
        conn = _Conn({c: texts[c] for c in ("c1", "c2")})
        keyword_index.build_keyword_index(conn)
        with mock.patch.object(keyword_index, "_DELTA_SHARE", 100):
            self._grow(conn, texts, ["c3"])
            self._grow(conn, texts, ["c4"])
        with open(_ADDED, "rb") as f:
            lines = f.read().split(b"\n")
        with open(_ADDED, "wb") as f:
            f.write(lines[0] + b"\n" + lines[1][:20])
        keyword_index._indexes.clear()  # a restart after a write cut short
        index = keyword_index.get_keyword_index(conn)
        self.assertEqual(sorted(index.ids), ["c1", "c2", "c3", "c4"])  # c4 read again
        self.assertEqual(conn.loads, 1)
        self.assertFalse(os.path.exists(_ADDED))  # the next save wrote the full file

    def test_lines_of_an_older_full_file_are_ignored(self):
        texts = self._texts()
        conn = _Conn({c: texts[c] for c in ("c1", "c2")})
        keyword_index.build_keyword_index(conn)
        with mock.patch.object(keyword_index, "_DELTA_SHARE", 100):
            self._grow(conn, texts, ["c3"])
        with open(_ADDED, "rb") as f:
            stale = f.read()
        keyword_index.build_keyword_index(conn)  # a new full file
        with open(_ADDED, "wb") as f:
            f.write(stale)
        keyword_index._indexes.clear()
        entry = keyword_index._load_saved("G", 0)
        self.assertEqual(sorted(entry.index.ids), ["c1", "c2", "c3"])  # from the new full file
        self.assertIsNone(entry.base_id)


class TestParallelReads(_CacheTest):
    def test_batches_are_read_on_several_threads(self):
        texts = {f"c{i}": f"state aid note {i}" for i in range(9)}
        conn = _Conn(texts)
        conn.read_delay = 0.05
        with mock.patch.object(keyword_index, "_LOAD_BATCH", 2):
            entry = keyword_index.build_keyword_index(conn)
        self.assertEqual(sorted(entry.index.ids), sorted(texts))
        self.assertEqual(conn.batches, 5)
        self.assertGreater(len(conn.threads), 1)


class TestBuildInBatches(unittest.TestCase):
    """An index built from many small batches, and merged in small copy
    steps, equals one built at once."""

    def test_small_batches_and_copy_steps_give_the_same_index(self):
        docs = TestArraySearch()._docs(150, 3)
        whole = BM25Index.build(docs)
        with mock.patch.object(keyword_index, "_BUILD_BATCH", 7), \
                mock.patch.object(keyword_index, "_COPY_STEP", 5):
            batched = BM25Index.build(docs[:60])
            batched = batched.with_docs(docs[60:], [0] * (len(docs) - 60), {}, {})
        self.assertEqual(batched.ids, whole.ids)
        self.assertEqual(batched.lengths.tolist(), whole.lengths.tolist())
        for term in whole.terms:
            a, b = batched._posting(term), whole._posting(term)
            self.assertEqual((a[0].tolist(), a[1].tolist()), (b[0].tolist(), b[1].tolist()))
        for query in (["w1", "w2"], ["w7"], ["w3", "w39"]):
            self.assertEqual(batched.search(query, 30), _reference_search(docs, query, 30))

    def test_a_build_takes_the_chunk_text_batch_by_batch(self):
        texts = {f"c{i}": f"state aid note {i}" for i in range(9)}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(keyword_index, "_BUILD_BATCH", 2), \
                mock.patch.object(keyword_index, "_graph_dir", lambda g: tmp), \
                mock.patch.object(keyword_index, "get_graphrag_config",
                                  side_effect=lambda g=None: {"keyword_search": True}), \
                mock.patch.object(keyword_index, "_analyze", wraps=keyword_index._analyze) as analyze:
            entry = keyword_index._build(_Conn(texts), time.time())
        self.assertEqual(sorted(entry.index.ids), sorted(texts))
        self.assertEqual([len(call.args[1]) for call in analyze.call_args_list], [2, 2, 2, 2, 1])


class TestAppendShare(_Growing):
    """The full file is written again when the appended chunks pass a share
    of its chunks."""

    def test_appends_until_the_share_of_chunks_is_passed(self):
        texts = self._texts()
        conn = _Conn({c: texts[c] for c in ("c1", "c2")})
        keyword_index.build_keyword_index(conn)
        before = os.stat(_SAVED).st_mtime_ns
        with mock.patch.object(keyword_index, "_DELTA_SHARE", 0.5):  # 1 of 2 chunks
            self._grow(conn, texts, ["c3"])
            self.assertTrue(os.path.exists(_ADDED))
            self.assertEqual(os.stat(_SAVED).st_mtime_ns, before)
            self._grow(conn, texts, ["c4"])
        self.assertFalse(os.path.exists(_ADDED))  # written into a new full file
        keyword_index._indexes.clear()
        self.assertEqual(sorted(keyword_index.get_keyword_index(conn).ids),
                         ["c1", "c2", "c3", "c4"])
        self.assertEqual(conn.loads, 1)


class TestSaveFailures(_Growing):
    """A save that fails leaves the index in use, no partial file, and a full
    save at the next change."""

    def test_a_full_save_that_fails_leaves_no_partial_file(self):
        texts = self._texts()
        conn = _Conn({c: texts[c] for c in ("c1", "c2")})
        with mock.patch.object(keyword_index.np, "savez_compressed",
                               side_effect=OSError("No space left on device")), \
                self.assertLogs(keyword_index.logger, "WARNING"):
            entry = keyword_index.build_keyword_index(conn)
        self.assertIsNone(entry.base_id)
        self.assertEqual(os.listdir(os.path.dirname(_SAVED)), [])
        self.assertEqual(keyword_index.keyword_search(conn, "aid", 5)[0][0], "c1")
        with mock.patch.object(keyword_index, "_DELTA_SHARE", 100):
            self._grow(conn, texts, ["c3"])
        self.assertTrue(os.path.exists(_SAVED))  # a full save, not an append
        self.assertFalse(os.path.exists(_ADDED))

    def test_an_append_that_fails_is_saved_in_full_at_the_next_change(self):
        texts = self._texts()
        conn = _Conn({c: texts[c] for c in ("c1", "c2")})
        keyword_index.build_keyword_index(conn)
        with mock.patch.object(keyword_index, "_DELTA_SHARE", 100):
            with mock.patch.object(keyword_index, "_delta_path",
                                   lambda g: os.path.join("missing", "dir", "added.jsonl")), \
                    self.assertLogs(keyword_index.logger, "WARNING"):
                self._grow(conn, texts, ["c3"])
            self.assertIsNone(keyword_index._indexes["G"].base_id)
            self._grow(conn, texts, ["c4"])
        self.assertFalse(os.path.exists(_ADDED))
        keyword_index._indexes.clear()  # a restart
        self.assertEqual(sorted(keyword_index.get_keyword_index(conn).ids),
                         ["c1", "c2", "c3", "c4"])
        self.assertEqual(conn.loads, 1)


class _BlockedConn(_Conn):
    """Reading the chunk list waits until ``release`` is set."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.started, self.release = threading.Event(), threading.Event()

    def getVertices(self, vtype, select=""):
        if vtype == "DocumentChunk":
            self.started.set()
            self.release.wait(5)
        return super().getVertices(vtype, select)


class TestOneLockPerGraph(_CacheTest):
    def test_a_build_of_one_graph_does_not_hold_up_another(self):
        slow = _BlockedConn({"a1": "state aid"}, graphname="A")
        fast = _Conn({"b1": "net sales"}, graphname="B")
        worker = threading.Thread(target=keyword_index.build_keyword_index, args=(slow,))
        worker.start()
        try:
            self.assertTrue(slow.started.wait(5))
            started = time.monotonic()
            self.assertEqual(keyword_index.keyword_search(fast, "sales", 5)[0][0], "b1")
            self.assertLess(time.monotonic() - started, 2)
        finally:
            slow.release.set()
            worker.join(5)
        self.assertEqual(keyword_index._indexes["A"].index.ids, ["a1"])
