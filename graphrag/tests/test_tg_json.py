import json
import unittest
from unittest import mock

import pyTigerGraph.common.base as tg_base

from common.utils.tg_json import _JiterBackend, use_jiter_for_tigergraph

RESPONSE = {
    "version": {"edition": "enterprise", "api": "v2"},
    "error": False,
    "message": "",
    "results": [{"v_id": "c1", "attributes": {"text": "a \"quoted\" é 漢 line\n", "score": 0.25,
                                               "big": 184467440737095516160, "ok": True}}],
}


class TestJiterBackend(unittest.TestCase):
    def test_bytes_and_text_parse_like_json(self):
        raw = json.dumps(RESPONSE)
        self.assertEqual(_JiterBackend.loads(raw.encode()), RESPONSE)
        self.assertEqual(_JiterBackend.loads(raw), RESPONSE)

    def test_input_jiter_rejects_is_parsed_by_json(self):
        deep = "[" * 600 + "]" * 600          # deeper than jiter allows
        self.assertEqual(_JiterBackend.loads(deep.encode()), json.loads(deep))
        self.assertEqual(_JiterBackend.loads(b'{"a":"\\ud800"}'), {"a": "\ud800"})

    def test_invalid_json_still_fails(self):
        with self.assertRaises(ValueError):
            _JiterBackend.loads(b'{"a":')


class TestHook(unittest.TestCase):
    def setUp(self):
        saved = (tg_base._orjson, tg_base._HAS_ORJSON)
        self.addCleanup(lambda: (setattr(tg_base, "_orjson", saved[0]),
                                 setattr(tg_base, "_HAS_ORJSON", saved[1])))

    def test_pytigergraph_parses_responses_with_jiter(self):
        self.assertTrue(use_jiter_for_tigergraph())
        self.assertIs(tg_base._orjson, _JiterBackend)
        from pyTigerGraph import TigerGraphConnection
        conn = TigerGraphConnection(host="http://127.0.0.1")
        with mock.patch("jiter.from_json", wraps=__import__("jiter").from_json) as spy:
            res = conn._parse_req(json.dumps(RESPONSE).encode(), True, True, False, "results")
        self.assertEqual(res, RESPONSE["results"])
        spy.assert_called_once()

    def test_unknown_pytigergraph_is_left_alone(self):
        with mock.patch.object(tg_base, "_HAS_ORJSON", new=None):
            delattr(tg_base, "_HAS_ORJSON")
            self.assertFalse(use_jiter_for_tigergraph())
