"""Generic REST call options a custom connector's JSON can use: a JSON
filter in a query parameter, a cursor taken from the last item of a page,
and times sent as epoch seconds. Run against a made-up API."""

import json
import unittest
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import httpx

from connectors.framework.definition import load_builtin
from connectors.framework.expr import FILTERS
from connectors.framework.filters import parse_time
from connectors.framework.rest_adapter import RestAdapter
from connectors.framework.rest_spec import Call
from test_zendesk_definition import zendesk_source

ROWS = [{"id": n} for n in range(1, 6)]


class FakeApi:
    def __init__(self):
        self.queries = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        query = parse_qs(urlparse(str(request.url)).query)
        self.queries.append(query)
        after = int(query.get("after", ["0"])[0])
        page = [row for row in ROWS if row["id"] > after][:2]
        return httpx.Response(200, json={"items": page, "done": page[-1]["id"] == ROWS[-1]["id"] if page else True})


class RestCallOptionTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeApi()
        self.adapter = RestAdapter(load_builtin("zendesk"), zendesk_source(), chunk=lambda text: [text],
                                   transport=httpx.MockTransport(self.api), sleep=lambda _: None)

    def items(self, call: dict):
        return self.adapter._items(Call.model_validate(call), self.adapter.scope)

    def test_a_structured_parameter_is_sent_as_json_with_its_templates_filled(self):
        self.items({"path": "/things", "items": "items",
                    "params": {"filter": [{"field": "account", "value": "{$conn.subdomain}"}], "tag": ["a", "b"]}})
        query = self.api.queries[0]
        self.assertEqual(json.loads(query["filter"][0]), [{"field": "account", "value": "acme"}])
        # A list of plain values is still the parameter repeated.
        self.assertEqual(query["tag"], ["a", "b"])

    def test_a_cursor_can_be_the_last_item_of_the_page(self):
        rows = self.items({"path": "/things", "items": "items", "params": {"limit": 2},
                           "paging": {"cursor": "{items|last|get:id}", "cursor_param": "after",
                                      "keep_params": True, "stop": "done"}})
        self.assertEqual([row["id"] for row in rows], [1, 2, 3, 4, 5])
        self.assertEqual([q.get("after", [""])[0] for q in self.api.queries], ["", "2", "4"])
        self.assertTrue(all(q["limit"] == ["2"] for q in self.api.queries))

    def test_last_and_epoch_times(self):
        self.assertEqual(FILTERS["last"]([1, 2, 3]), 3)
        self.assertIsNone(FILTERS["last"]([]))
        self.assertEqual(parse_time(1767225600), datetime(2026, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(parse_time("2026-01-01"), datetime(2026, 1, 1, tzinfo=timezone.utc))
